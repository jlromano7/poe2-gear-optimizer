"""Gear upgrades for one slot (or two) from the official PoE2 trade site, estimated exactly in Path of Building 2.

    python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --slots Boots
    python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --slots "Belt,Gloves"   # + pairs
    python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --slots Boots --cached

Nothing is bought: the output is a ranked list of listings (trade search link, price, estimated DPS / EHP change)
to check by hand.
1. Candidates for the slot of this run (--slots; two slots also list pairs; Ring 1 + Ring 2 count as one search;
   empty armour / jewellery slots use their highest-level base only for the weight filter). Two searches, each run
   for listings priced in exalted and in divine (<= budget):
   a. weighted: the trade site's "weighted sum" stat group, sorted by it. Weights are ONLY a search filter: the score
      change of each affix at mid roll on a blank item of the slot's base, one at a time (PoB's Trader idea);
   b. the cheapest listings that have the key stats of the best item found in (a), relaxed until enough match.
   Every listing fetched is then recalculated exactly in PoB (whole character with that item in the slot): the
   weights decide what to look at, the exact recalculation decides what is good. Hard requirements: boots keep at
   least the current movement speed (PoB scores it as nothing); the slot's item category (bow stays a bow).
2. Options: every listing within the budget (and, for two slots, every pair, equipped together and recalculated)
   that the character can wear (level requirement), that keeps the build feasible (elemental resistances not below
   the current ones, capped at 75; no new attribute shortfall; unreserved Spirit not below min(0, current)) and
   beats the current gear, ranked by w*ln(DPS) + (1-w)*ln(EHP) (--rank dps / balanced / ehp). A pair is listed only
   if it beats each of its listings alone, in whichever slot that listing does best.
DPS counts the part of the main skill selected in the build (PoB's sidebar); --stat-sets all adds every part, which
is right only when they all hit (e.g. Ice Shot's arrow and shards), not for alternative modes. EHP is PoB's total
EHP without its rounding steps ("smoothed"), so small upgrades rank smoothly; it can differ slightly from PoB's UI.
Trade access: an OAuth access token in the environment variable POE2_TRADE_TOKEN (sent as "Authorization: Bearer"),
or your session cookie in POESESSID. The token / cookie is passed to curl on stdin, never on the command line, and is
never printed. Requests follow GGG's X-Rate-Limit headers (never faster). Seller names are not kept.
User agent: POE2_USER_AGENT, default "poe2-gear-optimizer/0.1".
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from pobengine import Optimizer, PoBEngine  # noqa: E402

CURL = shutil.which("curl") or "curl"
USER_AGENT = os.environ.get("POE2_USER_AGENT", "poe2-gear-optimizer/0.1")


def trade_auth_header() -> str:
    tok, sess = os.environ.get("POE2_TRADE_TOKEN"), os.environ.get("POESESSID")
    if tok:
        return f"Authorization: Bearer {tok}"
    if sess:
        return f"Cookie: POESESSID={sess}"
    sys.exit("set POE2_TRADE_TOKEN (OAuth access token) or POESESSID to search the trade site (or use --cached)")

TRADE = "https://www.pathofexile.com/api/trade2"
ELE = ("FireResist", "ColdResist", "LightningResist")
MS_STAT = "explicit.stat_2250533757"            # "#% increased Movement Speed"
DEFAULT_SLOTS = ("Weapon 1", "Weapon 2", "Helmet", "Body Armour", "Gloves", "Boots", "Amulet", "Ring 1", "Ring 2", "Belt")
MAX_SEARCH_SLOTS = 2                             # 1 slot per run, or 2 for pairs (Ring 1 + Ring 2: one search)


# ----- trade site client ----------------------------------------------------------------------------------------
class Trade:
    def __init__(self, league: str):
        self.league, self.auth, self.wait_until, self.calls = league, trade_auth_header(), 0.0, 0

    def _request(self, url: str, body: dict | None = None) -> dict:
        now = time.time()
        if self.wait_until > now:
            time.sleep(self.wait_until - now)
        cfg = [f'url = "{url}"', f'user-agent = "{USER_AGENT}"', "silent", "show-error",
               "dump-header = -", f'header = "{self.auth}"']
        if body is not None:
            cfg += ['header = "Content-Type: application/json"', "data = " + json.dumps(json.dumps(body))]
        out = subprocess.run([CURL, "-K", "-"], input="\n".join(cfg).encode("utf-8"), capture_output=True)
        self.calls += 1
        raw = out.stdout.decode("utf-8", "replace")
        head, _, text = raw.partition("\r\n\r\n")
        while text.startswith("HTTP/"):
            head, _, text = text.partition("\r\n\r\n")
        mm = re.match(r"HTTP/[\d.]+ (\d+)", head)
        code = int(mm.group(1)) if mm else 0
        self._throttle(head, code)
        if code == 429:
            return self._request(url, body)
        if code != 200:
            raise RuntimeError(f"trade API HTTP {code}: {text[:300]}")
        return json.loads(text)

    def _throttle(self, head: str, code: int):
        """X-Rate-Limit-<rule>: max:period:penalty,... and -State: hits:period:active. Stay one hit under every
        limit; on 429 wait Retry-After."""
        h = {k.lower(): v.strip() for k, v in re.findall(r"^([\w-]+):\s*(.*)$", head, re.M)}
        wait = float(h.get("retry-after", 60)) if code == 429 else 0.0
        for name in (h.get("x-rate-limit-rules") or "").split(","):
            name = name.strip().lower()
            lim, st = h.get(f"x-rate-limit-{name}"), h.get(f"x-rate-limit-{name}-state")
            if not lim or not st:
                continue
            for (mx, per, _), (hits, _, active) in zip((x.split(":") for x in lim.split(",")),
                                                        (x.split(":") for x in st.split(","))):
                if int(active) > 0:
                    wait = max(wait, float(active))
                elif int(hits) >= int(mx) - 1:
                    wait = max(wait, float(per))
        if wait:
            self.wait_until = time.time() + wait

    def search(self, query: dict) -> tuple[str, list[str], int]:
        r = self._request(f"{TRADE}/search/poe2/{urllib.parse.quote(self.league)}", query)
        return r["id"], r.get("result", []), r.get("total", 0)

    def fetch(self, qid: str, ids: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(ids), 10):
            r = self._request(f"{TRADE}/fetch/{','.join(ids[i:i + 10])}?query={qid}")
            out += [x for x in r.get("result", []) if x]
        return out


def unmark(s) -> str:
    """GGG markup -> plain text (PoB's escapeGGGString). Mod lines may come as {"description": ...}."""
    if isinstance(s, dict):
        s = s.get("description") or s.get("text") or ""
    s = re.sub(r"<[^>]+>\{([^}]+)\}", r"\1", s)
    s = re.sub(r"\[([^|\]]+)\]", r"\1", s)
    return re.sub(r"\[[^|]+\|([^|\]]+)\]", r"\1", s)


def mod_lines(it: dict, field: str, tag: str) -> list[str]:
    """One PoB item-text line per mod line of a listing field. An entry can be a string or a dict with a
    "description" and flags (fractured / crafted / mutated / desecrated), and can hold several lines."""
    out = []
    for x in it.get(field) or []:
        flags = "".join(f"{{{f}}}" for f in ("fractured", "crafted", "mutated", "desecrated")
                        if isinstance(x, dict) and x.get(f) and f"{{{f}}}" not in tag)
        for line in unmark(x).split("\n"):
            if line.strip():
                out.append(tag + flags + line.strip())
    return out


def movement_speed(raw: str) -> int:
    """Total '% increased Movement Speed' on an item's lines (0 if none)."""
    return sum(int(x) for x in re.findall(r"(\d+)% increased Movement Speed", raw))


def listing_to_raw(entry: dict) -> str:
    """Trade listing -> PoB item text (same fields as PoB2's TradeQueryRequests:FetchResultBlock)."""
    it = entry["item"]
    props = {unmark(p["name"]): p["values"][0][0] for p in it.get("properties", []) if p.get("values")}
    lines = [f"Rarity: {it['rarity']}"]
    if it.get("name"):
        lines.append(it["name"])
    lines.append(it["typeLine"])
    for key, label in (("Spirit", "Spirit"), ("Armour", "Armour"), ("Evasion Rating", "Evasion"),
                       ("Energy Shield", "Energy Shield")):
        if key in props:
            lines.append(f"{label}: {props[key]}")
    if it.get("ilvl"):
        lines.append(f"Item Level: {it['ilvl']}")
    if "Quality" in props:
        lines.append("Quality: " + props["Quality"].strip("+%"))
    if it.get("sockets"):
        lines.append("Sockets: " + " ".join("S" for _ in it["sockets"]))
    for r in it.get("requirements", []):
        if r.get("name") == "Level":
            lines.append(f"LevelReq: {r['values'][0][0]}")
    implicit = mod_lines(it, "enchantMods", "{enchant}") + mod_lines(it, "runeMods", "{enchant}{rune}") + \
        mod_lines(it, "implicitMods", "")
    # explicit-type mods come in several fields; same fields and order as PoB's own importer (ImportTab.lua)
    explicit = mod_lines(it, "fracturedMods", "{fractured}") + mod_lines(it, "explicitMods", "") + \
        mod_lines(it, "desecratedMods", "{desecrated}") + mod_lines(it, "mutatedMods", "{mutated}") + \
        mod_lines(it, "craftedMods", "{crafted}")
    lines.append(f"Implicits: {len(implicit)}")
    lines += implicit + explicit
    if it.get("corrupted"):
        lines.append("Corrupted")
    return "\n".join(lines)


def price_ex(listing: dict, rates: dict) -> float | None:
    p = (listing.get("listing") or {}).get("price") or {}
    amt, cur = p.get("amount"), p.get("currency")
    if amt is None:
        return None
    if cur == "exalted":
        return float(amt)
    if cur == "divine":
        return float(amt) * rates["exalted"]
    if cur == "chaos" and rates.get("chaos"):
        return float(amt) * rates["exalted"] / rates["chaos"]
    return None


# ----- PoB side ---------------------------------------------------------------------------------------------------
KEYS = ("EffectiveDPS", "TotalEHPSmooth", "FireResist", "ColdResist", "LightningResist", "AttrShortfall",
        "SpiritUnreserved")


class GearOpt:
    def __init__(self, build_xml: Path, skill: int | None, stat_sets: str = "selected"):
        self.xml = build_xml.read_text(encoding="utf-8")
        self.e = PoBEngine()
        self.skill = skill
        self.stat_sets_arg = stat_sets
        self.reload()
        self.level = int(self.e.lua.execute("return build.characterLevel") or 1)
        self.base = self.metrics(self.o.eval([], []))
        self.min_res = {k: min(75.0, self.base[k]) for k in ELE}
        self.min_spirit = min(0.0, self.base["SpiritUnreserved"])
        self.max_short = self.base["AttrShortfall"]
        self._qm = {}

    def reload(self):
        self.e.load_xml(self.xml)
        self.o = Optimizer(self.e)
        if self.skill:
            self.o.set_main_skill(self.skill)
        self.o.single_pass = True
        self.labels = self.o.stat_set_labels()
        self.stat_sets = self._resolve_stat_sets()
        self.o.set_stat_sets(self.stat_sets)        # None = all; also resets

    def _resolve_stat_sets(self) -> list[int] | None:
        """Which parts (stat sets) of the main skill count. Default: the one selected in the build, as PoB's sidebar
        shows it; several parts of one skill can be alternative modes (Oil Barrage's empowered barrage replaces the
        normal attack), so adding them up is an explicit choice (--stat-sets all, or e.g. 1,2)."""
        arg = (self.stat_sets_arg or "selected").strip().lower()
        if len(self.labels) <= 1 or arg == "all":
            return None
        if arg == "selected":
            sel = self.e.lua.execute('''
                local grp = build.skillsTab.socketGroupList[build.mainSocketGroup]
                if not grp then return 1 end
                local idx, n = grp.mainActiveSkill or 1, 0
                for _, gem in ipairs(grp.gemList) do
                  if gem.gemData and not gem.gemData.grantedEffect.support then
                    n = n + 1
                    if n == idx then
                      local ss = gem.statSet or {}
                      return ss[gem.gemData.grantedEffect.id] or ss.index or 1
                    end
                  end
                end
                return 1''')
            return [int(sel or 1)]
        try:
            want = [int(x) for x in arg.split(",") if x.strip()]
        except ValueError:
            sys.exit(f'--stat-sets: "selected", "all" or part numbers like 1,3 (got {self.stat_sets_arg!r})')
        n = len(self.labels)
        bad = [i for i in want if not 1 <= i <= n]
        if not want or bad:
            parts = ", ".join(f"{i} {lab}" for i, lab in enumerate(self.labels, 1))
            sys.exit(f"--stat-sets: the main skill has parts {parts}; got {self.stat_sets_arg!r}")
        return sorted(set(want))                    # each part counted once (1,1 would double it)

    def stat_set_text(self) -> str:
        if len(self.labels) <= 1:
            return ""
        use = self.stat_sets or list(range(1, len(self.labels) + 1))
        return "skill parts counted: " + " + ".join(f"{i} {self.labels[i - 1]}" for i in use if i <= len(self.labels)) + \
            f" (of {len(self.labels)}; --stat-sets)"

    @staticmethod
    def metrics(m: dict) -> dict:
        return {k: float(m.get(k) or 0) for k in KEYS}

    def score(self, m: dict, w: float) -> float:
        """Ranking score. The penalties only steer the weight filter of the searches; packages must also pass
        feasible() (hard limits), so a big DPS gain can never buy its way past a resistance / attribute / Spirit loss."""
        pen = sum(max(0.0, self.min_res[k] - m[k]) for k in ELE) * 0.02
        pen += max(0.0, m["AttrShortfall"] - self.max_short) * 0.05 + max(0.0, self.min_spirit - m["SpiritUnreserved"]) * 0.05
        # floors: a build whose main skill deals 0 DPS now (or 0 EHP) must not divide by zero
        return w * math.log(max(m["EffectiveDPS"], 1e-9) / max(self.base["EffectiveDPS"], 1e-9)) + \
            (1 - w) * math.log(max(m["TotalEHPSmooth"], 1e-9) / max(self.base["TotalEHPSmooth"], 1e-9)) - pen

    def feasible(self, m: dict) -> bool:
        """Hard limits for a purchase: elemental resistances not below the current ones (capped at 75), no new
        attribute shortfall, unreserved Spirit not below min(0, current)."""
        return all(m[k] >= self.min_res[k] - 1e-6 for k in ELE) and m["AttrShortfall"] <= self.max_short + 1e-6 \
            and m["SpiritUnreserved"] >= self.min_spirit - 1e-6

    def wearable(self, raw: str) -> bool:
        """The item's level requirement against the character's level (PoB reads it but does not enforce it)."""
        mm = re.search(r"^LevelReq: (\d+)", raw, re.M)
        return not mm or int(mm.group(1)) <= self.level

    def slot_item_id(self, slot: str) -> int:
        return int(self.e.lua.execute(f"local s = build.itemsTab.slots[ [[{slot}]] ]; return s and s.selItemId or 0") or 0)

    def restore_slot(self, slot: str, item_id: int):
        """Put back the item a slot had (0 = empty) and recalculate."""
        self.e.lua.execute(f'''
            local it = build.itemsTab
            it.slots[ [[{slot}]] ]:SetSelItemId({int(item_id)})
            it:PopulateSlots()
            build.buildFlag = true
            runCallback("OnFrame")''')
        self.o.reset()

    def slot_info(self, slot: str) -> dict | None:
        r = self.e.lua.execute(f'''
            local it = build.itemsTab; local s = it.slots[ [[{slot}]] ]
            local item = s and it.items[s.selItemId]
            if not s then return nil end
            local th = LoadModule("Classes/TradeHelpers")
            if not item then
              -- empty slot: trade category from the slot alone; a representative base (highest level the character
              -- can wear) only for the weight filter's blank item. Weapon slots stay out (the weapon type is a choice).
              local types = {{Helmet="Helmet", ["Body Armour"]="Body Armour", Gloves="Gloves", Boots="Boots",
                              Amulet="Amulet", ["Ring 1"]="Ring", ["Ring 2"]="Ring", Belt="Belt"}}
              local typ = types["{slot}"]
              if not typ then return nil end
              local q, cat = th.getTradeCategory("{slot}", nil)
              local best, bl = nil, -1
              for name, b in pairs(data.itemBases) do
                local lv = (b.req and b.req.level) or 0
                if b.type == typ and not b.hidden and lv <= build.characterLevel and lv > bl then best, bl = name, lv end
              end
              if not best then return nil end
              return "", best, q, cat, "EMPTY", "(empty)", ""
            end
            local q, cat = th.getTradeCategory("{slot}", item)
            local g = {{}}
            for _, x in ipairs(item.grantedSkills or {{}}) do g[#g+1] = x.skillId end
            return item:BuildRaw(), item.baseName, q, cat, item.rarity, item.name, table.concat(g, ",")''')
        if not r or not r[2]:
            return None
        raw, base, q, cat, rarity, name, granted = r
        return {"slot": slot, "raw": raw, "base": base, "query": q, "category": cat, "rarity": rarity,
                "name": name, "granted": granted, "ms": movement_speed(raw) if slot == "Boots" else 0}

    def eval_raw(self, slot: str, raw: str) -> dict:
        return self.metrics(self.o.eval_item_text(slot, raw))

    def try_eval(self, slot: str, raw: str) -> dict | None:
        """eval_raw, or None if PoB can't calculate the item (e.g. a base this PoB version doesn't know)."""
        try:
            return self.eval_raw(slot, raw)
        except Exception as ex:                       # lupa.LuaError
            name = " / ".join(raw.split("\n")[1:3])
            print(f"   skipped (PoB can't calculate it: {str(ex).splitlines()[0][:120]}): {name}")
            self.o.reset()
            return None

    def query_mods(self, category: str) -> list[dict]:
        if category not in self._qm:
            out = []
            for group in ("Explicit", "Rune"):
                t = self.e.lua.execute(f'local q = LoadModule("Data/QueryMods"); return q["{group}"]')
                for _, entry in t.items():
                    rng = entry[category]
                    if rng:
                        out.append({"id": entry.tradeMod.id, "text": entry.tradeMod.text, "min": float(rng.min),
                                    "max": float(rng.max), "plus": bool(entry.usePositiveSign)})
            self._qm[category] = out
        return self._qm[category]

    def weights(self, info: dict, w: float) -> list[tuple[float, dict, float]]:
        """(score per unit, mod, mid value) for affixes that help, on a blank item of the slot's base."""
        blank = f"Rarity: RARE\nBlank\n{info['base']}\nItem Level: 84\nQuality: 20\nImplicits: 0"
        f_blank = self.score(self.eval_raw(info["slot"], blank), w)
        out = []
        for md in self.query_mods(info["category"]):
            v = math.ceil((md["max"] - md["min"]) * 0.5 + md["min"])
            if v == 0:
                continue
            line = md["text"].replace("+#", f"+{v}") if "+#" in md["text"] else md["text"].replace(
                "#", (f"+{v}" if md["plus"] and v > 0 else str(v)))
            f = self.score(self.eval_raw(info["slot"], blank + "\n" + line.replace("(Local)", "").strip()), w)
            if f - f_blank > 1e-6:
                out.append(((f - f_blank) / v, md, v))
        out.sort(key=lambda x: -x[0] * x[2])
        return out


# ----- candidates ---------------------------------------------------------------------------------------------------
def collect(g: GearOpt, tr: Trade, info: dict, budget_ex: float, rates: dict, fetch: int, status: str, log) -> list:
    """Listings for one slot (searched with the slot's own item in place), each recalculated exactly."""
    slot = info["slot"]
    found, seen = [], set()
    filters = {"type_filters": {"filters": {"category": {"option": info["query"]}, "rarity": {"option": "nonunique"}}}}
    req = [{"id": MS_STAT, "value": {"min": info["ms"]}}] if info["ms"] else []
    # the trade site's price filter "option" selects the listing's CURRENCY (exalted -> only listings priced in
    # exalted), so every search runs twice: priced in exalted <= budget, priced in divine <= budget
    budget_div = budget_ex / rates["exalted"]

    def priced(query, cur, mx):
        q = json.loads(json.dumps(query))
        q["query"]["filters"]["trade_filters"] = {"filters": {"price": {"max": mx, "option": cur}}}
        return q

    def run(label, query, n):
        total_all, n_all = 0, 0
        for cur, mx in (("exalted", round(budget_ex)), ("divine", round(budget_div, 1))):
            qid, ids, total = tr.search(priced(query, cur, mx))
            ids = [i for i in ids if i not in seen][:max(1, n // 2)]
            total_all, n_all = total_all + total, n_all + len(ids)
            for entry in tr.fetch(qid, ids):
                seen.add(entry["id"])
                p = price_ex(entry, rates)
                if p is None or p > budget_ex:
                    continue
                raw = listing_to_raw(entry)
                m = g.try_eval(slot, raw)
                if m is None:
                    continue
                price = (entry.get("listing") or {}).get("price") or {}
                found.append({"id": entry["id"], "slot": slot, "raw": raw, "price_ex": p, "how": label,
                              "amount": price.get("amount"), "currency": price.get("currency"), "qid": qid, "m": m})
        log(f"   {slot}: {label}: {total_all} match, {n_all} recalculated")

    best_w = {}
    for name, w in (("balanced", 0.5),):          # one weighted search per slot (fewer requests); exact recalc decides
        ws = g.weights(info, w)
        best_w[name] = ws
        if not ws:
            continue
        q = {"query": {"status": {"option": status}, "filters": filters,
                       "stats": [{"type": "weight", "value": {"min": 0},
                                  "filters": [{"id": md["id"], "value": {"weight": round(wt * 1000, 3)}} for wt, md, v in ws[:35]]}]
                       + ([{"type": "and", "filters": req}] if req else [])},
             "sort": {"statgroup.0": "desc"}}
        run(f"weighted {name}", q, fetch)
    # cheapest listings with the key stats of the best balanced item found
    if found:
        best = max(found, key=lambda c: g.score(c["m"], 0.5))
        ws = [x for v in best_w.values() for x in v]
        need, used = [], set()
        for wt, md, v in sorted(ws, key=lambda x: -x[0] * x[2]):
            if md["id"] in used:
                continue
            pat = re.escape(md["text"]).replace(r"\#", r"([\d.]+)").replace(r"\+", r"\+?").replace(r"\ \(Local\)", "")
            mm = re.search(pat, best["raw"])
            if mm:
                used.add(md["id"])
                need.append((md, float(mm.group(1))))
        for n_req, frac in ((3, 0.75), (2, 0.7), (1, 0.6)):
            if not need:
                break
            filt = [{"id": md["id"], "value": {"min": math.floor(val * frac)}} for md, val in need[:n_req]] + req
            q = {"query": {"status": {"option": status}, "filters": filters, "stats": [{"type": "and", "filters": filt}]},
                 "sort": {"price": "asc"}}
            qid, ids, total = tr.search(q)                    # no price filter: just how many exist
            if total >= 15 or n_req == 1:
                run("cheapest with key stats", q, fetch)
                break
    return found


# ----- candidates within the budget: single items, and pairs with --slots A,B ----------------------------------------
MIN_GAIN = 0.002                                 # score gain below this is not worth listing
RANKS = {"dps": 0.8, "balanced": 0.5, "ehp": 0.2}


def pair_states(g: GearOpt, s1: str, l1: list, s2: str, l2: list, max_price: float) -> list:
    """Exact metrics of every (c1 in s1, c2 in s2) that fits max_price: c1 is equipped for real, c2 evaluated on top,
    then s1 gets its item back. Pairs matter when neither item helps alone (e.g. they swap resistances)."""
    out, keep = [], g.slot_item_id(s1)
    try:
        for c1 in l1:
            l2_ok = [c2 for c2 in l2 if c2["id"] != c1["id"] and c1["price_ex"] + c2["price_ex"] <= max_price]
            if not l2_ok:
                continue
            g.o.commit_item_text(s1, c1["raw"])
            for c2 in l2_ok:
                out.append(({s1: c1, s2: c2}, g.eval_raw(s2, c2["raw"])))
    finally:
        g.restore_slot(s1, keep)
    return out


def options(g: GearOpt, cands: dict, budget_ex: float, w: float) -> list:
    """Every option within the budget, evaluated exactly: each single listing and, for two slots, each pair (no
    pre-selection: a pair's best item can rank low alone). Kept only if feasible (resistances / attributes / Spirit)
    and better than the current gear by the ranking score. Sorted by that score. Nothing is bought: this is a list
    to check by hand."""
    pre = {s: [c for c in lst if c["price_ex"] <= budget_ex] for s, lst in cands.items() if lst}
    states = [({s: c}, c["m"]) for s, lst in pre.items() for c in lst]   # c["m"]: exact, listing on current build
    if len(pre) == 2:
        (s1, l1), (s2, l2) = pre.items()
        states += pair_states(g, s1, l1, s2, l2, budget_ex)
    f0, out = g.score(g.base, w), []
    for items, m in states:
        gain = g.score(m, w) - f0
        if g.feasible(m) and gain > MIN_GAIN:
            out.append({"items": items, "m": m, "gain": gain, "price": sum(c["price_ex"] for c in items.values())})
    out.sort(key=lambda o: -o["gain"])
    if len(pre) == 2:
        # a pair is listed only if it beats each of its listings alone, in whichever slot that listing does best
        # (Ring 1 and Ring 2 share listings and one ring can be worth more in one slot: buying just that ring and
        # putting it there beats a dearer pair that is worse)
        single = {}
        for o in out:
            if len(o["items"]) == 1:
                lid = next(iter(o["items"].values()))["id"]
                single[lid] = max(single.get(lid, -1e9), o["gain"])
        out = [o for o in out if len(o["items"]) == 1 or
               o["gain"] > max(single.get(c["id"], -1e9) for c in o["items"].values()) + MIN_GAIN]
    return out


def pct(new: float, old: float) -> str:
    if old <= 0:
        return f"{old:.0f} -> {new:.0f}"
    return f"{(new / old - 1) * 100:+.1f}%"


def trade_link(league: str, c: dict) -> str:
    """The trade search that found the listing (GGG has no per-listing link): look for the item name and price."""
    return f"https://www.pathofexile.com/trade2/search/poe2/{urllib.parse.quote(league)}/{c['qid']}" if c.get("qid") else "-"


def item_name(c: dict) -> str:
    lines = c["raw"].split("\n")
    return f"{lines[1]} / {lines[2]}" if len(lines) > 2 and not lines[2].startswith(("Item Level", "Armour", "Evasion")) \
        else lines[1]


def price_text(c: dict) -> str:
    if c.get("amount") is not None and c.get("currency"):
        return f"{c['amount']:g} {c['currency']}"
    return f"{c['price_ex']:.0f} exalted"


# ----- cache: listings per slot, with the league and the original price --------------------------------------------
def load_cache(path: Path, league: str) -> dict:
    if not path.exists():
        return {}
    d = json.loads(path.read_text(encoding="utf-8"))
    if d.get("version") != 2:
        print(f"(ignoring {path.name}: written by an older version, without the league)")
        return {}
    if d.get("league") != league:
        print(f"(ignoring {path.name}: listings from league {d.get('league')!r}, not {league!r})")
        return {}
    return d.get("slots", {})


def save_cache(path: Path, league: str, slots: dict):
    path.write_text(json.dumps({"version": 2, "league": league, "slots": slots}, ensure_ascii=False), encoding="utf-8")


def reprice(c: dict, rates: dict) -> dict:
    """Original amount + currency -> exalted with the current rates (cached listings keep the price they were
    listed at, not an old conversion)."""
    if c.get("amount") is not None and c.get("currency"):
        p = price_ex({"listing": {"price": {"amount": c["amount"], "currency": c["currency"]}}}, rates)
        if p is not None:
            c["price_ex"] = p
    return c


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("build")
    ap.add_argument("--skill", type=int)
    ap.add_argument("--budget", type=float, required=True, help="budget in divine (for one item, or a pair)")
    ap.add_argument("--slots", default=None,
                    help=f'the slot to search, e.g. "Boots", or two for pairs, e.g. "Belt,Gloves" '
                         '(Ring 1 + Ring 2 count as one search: same listings)')
    ap.add_argument("--league", required=True, help='trade league, e.g. "Standard"')
    ap.add_argument("--rank", choices=sorted(RANKS), default="balanced",
                    help="ranking: dps (w 0.8), balanced (0.5), ehp (0.2) of w*ln(DPS) + (1-w)*ln(EHP)")
    ap.add_argument("--top", type=int, default=10, help="options shown")
    ap.add_argument("--stat-sets", default="selected",
                    help='parts of the main skill that count: "selected" (as in the build, default), "all", or e.g. 1,3')
    ap.add_argument("--fetch", type=int, default=10, help="listings recalculated per search (10 = one fetch request per currency)")
    ap.add_argument("--status", default="online", help="trade status: online / securable / any ...")
    ap.add_argument("--cached", action="store_true", help="reuse the listings already found for these slots (no requests)")
    a = ap.parse_args()
    build = Path(a.build).resolve()
    char, league = build.stem, a.league
    rates_file = ROOT / "data" / "ninja_runes.json"
    if not rates_file.exists():
        sys.exit("data/ninja_runes.json missing: run  python fetch_ninja.py --league \"<league>\"  first")
    rd = json.loads(rates_file.read_text(encoding="utf-8"))
    if rd.get("league") and rd["league"] != league:
        sys.exit(f"exchange rates are for league {rd['league']!r}: run  python fetch_ninja.py --league \"{league}\"")
    rates = rd["rates_per_divine"]
    budget_ex = a.budget * rates["exalted"]
    cache = ROOT / "cache" / f"gear_{build.stem}_candidates.json"
    cache.parent.mkdir(exist_ok=True)
    t0 = time.time()

    g = GearOpt(build, a.skill, a.stat_sets)
    b = g.base
    print(f"{char} ({league}) level {g.level} | DPS {b['EffectiveDPS']:.0f}  EHP (smoothed) {b['TotalEHPSmooth']:.0f}"
          f"  res {[round(b[k]) for k in ELE]} | budget {a.budget:g} div = {budget_ex:.0f} ex")
    if g.stat_set_text():
        print("   " + g.stat_set_text())
    slots = [s.strip() for s in a.slots.split(",")] if a.slots else []
    infos = {s: g.slot_info(s) for s in slots}
    infos = {s: i for s, i in infos.items() if i and i["query"]}
    if not infos or len(infos) > MAX_SEARCH_SLOTS:
        print(f"\nOne slot per run (--slots Boots), or two for pairs (--slots \"Belt,Gloves\"). Slots:")
        for s in DEFAULT_SLOTS:
            i = g.slot_info(s)
            if i and i["query"]:
                print(f"   {s:12s} {i['name']} ({i['rarity']})")
        sys.exit(2)

    stored = load_cache(cache, league)
    if a.cached:
        missing = [s for s in infos if s not in stored]
        if missing:
            sys.exit(f"--cached: no listings cached for {', '.join(missing)} in league {league!r}: search them first")
        cands = {}
        for s in infos:                                # rescore with this build (listings stay as found)
            cands[s] = []
            for c in stored[s]:
                c["m"] = g.try_eval(s, c["raw"])
                if c["m"] is not None:
                    cands[s].append(reprice(c, rates))
    else:
        tr = Trade(league)
        cands, by_query = {}, {}
        for s, info in infos.items():
            if info["query"] in by_query and s.startswith("Ring"):
                src = by_query[info["query"]]          # Ring 2 shares Ring 1's listings, rescored in its own slot
                cands[s] = [dict(c, slot=s, m=m) for c in cands[src] if (m := g.try_eval(s, c["raw"])) is not None]
                continue
            print(f"{s}: {info['name']} ({info['rarity']}){' | grants ' + info['granted'] if info['granted'] else ''}")
            cands[s] = collect(g, tr, info, budget_ex, rates, a.fetch, a.status, print)
            by_query[info["query"]] = s
        stored.update(cands)
        save_cache(cache, league, stored)
        print(f"{sum(len(v) for v in cands.values())} listings, {tr.calls} trade requests, {time.time() - t0:.0f} s")

    too_high = {s: sum(1 for c in lst if not g.wearable(c["raw"])) for s, lst in cands.items()}
    cands = {s: [c for c in lst if g.wearable(c["raw"])] for s, lst in cands.items()}
    if any(too_high.values()):
        print(f"left out (level requirement above {g.level}): " +
              ", ".join(f"{s} {n}" for s, n in too_high.items() if n))
    # boots: at least the current movement speed, checked here too (cached listings were searched against the boots
    # equipped back then; PoB scores movement speed as nothing, so a slower pair could otherwise rank as an upgrade)
    for s, info in infos.items():
        if info["ms"]:
            slow = [c for c in cands.get(s, []) if movement_speed(c["raw"]) < info["ms"]]
            if slow:
                cands[s] = [c for c in cands[s] if c not in slow]
                print(f"left out (movement speed below the current {info['ms']}%): {s} {len(slow)}")
    w = RANKS[a.rank]
    opts = options(g, cands, budget_ex, w)
    print(f"\n{len(opts)} options better than the current gear (ranking: {a.rank}; feasible: resistances >= "
          f"{[round(g.min_res[k]) for k in ELE]}, no new attribute shortfall, Spirit >= {g.min_spirit:g}). "
          f"Estimates from PoB; nothing is bought.")
    for i, o in enumerate(opts[:a.top], 1):
        m = o["m"]
        print(f"\n[{i}] DPS {pct(m['EffectiveDPS'], b['EffectiveDPS'])}  "
              f"EHP {pct(m['TotalEHPSmooth'], b['TotalEHPSmooth'])}  res {[round(m[k]) for k in ELE]}  "
              f"| {o['price'] / rates['exalted']:.2f} div")
        for s, c in o["items"].items():
            lost = f"  (replaces an item that grants {infos[s]['granted']})" if infos.get(s, {}).get("granted") else ""
            print(f"     {s:12s} {price_text(c):>14s}  {item_name(c)}{lost}")
            print(f"     {'':12s} {trade_link(league, c)}")
    (ROOT / "cache" / f"gear_{build.stem}_options.json").write_text(json.dumps(
        [{"items": {s: {k: c[k] for k in ("id", "raw", "price_ex", "amount", "currency", "qid") if k in c}
                    for s, c in o["items"].items()},
          "m": o["m"], "gain": o["gain"], "price_ex": o["price"]} for o in opts], ensure_ascii=False, indent=1),
        encoding="utf-8")


if __name__ == "__main__":
    main()
