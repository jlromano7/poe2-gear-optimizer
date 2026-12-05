"""Gear optimizer on the official PoE2 trade site: several upgrade packages within a budget.

    python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --slots Boots        # 1-2 slots
    python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --slots "Belt,Gloves"
    python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --cached  # all slots searched so far

1. Candidates for the 1-2 slots of this run (--slots; Ring 1 + Ring 2 count as one; empty armour / jewellery slots
   use their highest-level base only for the weight filter). Earlier runs stay in the cache, so --cached combines
   every slot searched so far. Per slot, two searches, each run for
   listings priced in exalted and in divine (<= budget):
   a. weighted: the trade site's "weighted sum" stat group, sorted by it. Weights are ONLY a search filter: the score
      change of each affix at mid roll on a blank item of the slot's base, one at a time (PoB's Trader idea);
   b. the cheapest listings that have the key stats of the best item found in (a), relaxed until enough match.
   Every listing fetched is then recalculated exactly in PoB (whole character with that item in the slot): the
   weights decide what to look at, the exact recalculation decides what is good. Hard requirements: boots keep at
   least the current movement speed (PoB scores it as nothing); the slot's item category (bow stays a bow).
2. Packages: from the current gear, repeatedly buy the upgrade with the best score gain per exalted (or, in the
   "gain" variant, the best gain) that still fits the budget, re-evaluating everything exactly on top of what was
   already bought (resistance caps, attributes and Spirit interact across slots). Objectives: DPS-heavy, balanced,
   EHP-heavy; full and half budget. Constraints: elemental resistances never below the current ones (capped at 75),
   no new attribute shortfall, unreserved Spirit not below min(0, current).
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
OBJECTIVES = (("DPS", 0.8), ("balanced", 0.5), ("EHP", 0.2))
MAX_SEARCH_SLOTS = 2                             # slots searched per run (Ring 1 + Ring 2 count as one)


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
    ench, runes, imp, exp = (it.get(k) or [] for k in ("enchantMods", "runeMods", "implicitMods", "explicitMods"))
    lines.append(f"Implicits: {len(ench) + len(runes) + len(imp)}")
    lines += ["{enchant}" + unmark(x) for x in ench] + ["{enchant}{rune}" + unmark(x) for x in runes]
    lines += [unmark(x) for x in imp] + [unmark(x) for x in exp]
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
    def __init__(self, build_xml: Path, skill: int | None):
        self.xml = build_xml.read_text(encoding="utf-8")
        self.e = PoBEngine()
        self.skill = skill
        self.reload()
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
        self.o.reset()

    @staticmethod
    def metrics(m: dict) -> dict:
        return {k: float(m.get(k) or 0) for k in KEYS}

    def score(self, m: dict, w: float) -> float:
        pen = sum(max(0.0, self.min_res[k] - m[k]) for k in ELE) * 0.02
        pen += max(0.0, m["AttrShortfall"] - self.max_short) * 0.05 + max(0.0, self.min_spirit - m["SpiritUnreserved"]) * 0.05
        return w * math.log(max(m["EffectiveDPS"], 1e-9) / self.base["EffectiveDPS"]) + \
            (1 - w) * math.log(max(m["TotalEHPSmooth"], 1e-9) / self.base["TotalEHPSmooth"]) - pen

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
        ms = re.search(r"(\d+)% increased Movement Speed", raw)
        return {"slot": slot, "raw": raw, "base": base, "query": q, "category": cat, "rarity": rarity,
                "name": name, "granted": granted, "ms": int(ms.group(1)) if (ms and slot == "Boots") else 0}

    def eval_raw(self, slot: str, raw: str) -> dict:
        return self.metrics(self.o.eval_item_text(slot, raw))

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
                found.append({"id": entry["id"], "slot": slot, "raw": raw, "price_ex": p, "how": label,
                              "m": g.eval_raw(slot, raw)})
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


# ----- packages -------------------------------------------------------------------------------------------------------
def package(g: GearOpt, cands: dict, budget_ex: float, w: float, by: str, top_n: int = 25) -> dict:
    """Greedy purchase plan: each step buys the upgrade with the best gain per exalted ("ratio") or the best gain
    ("gain") that fits the remaining budget, re-evaluated exactly on top of what was bought. One item per slot; a
    listing is bought once (rings share a pool)."""
    g.reload()
    chosen, spent, used = {}, 0.0, set()
    pre = {s: sorted(lst, key=lambda c: -g.score(c["m"], w))[:top_n] for s, lst in cands.items()}
    cur = g.metrics(g.o.eval([], []))
    f_cur = g.score(cur, w)
    while True:
        best = None
        for slot, lst in pre.items():
            if slot in chosen:
                continue
            for c in lst:
                if c["id"] in used or spent + c["price_ex"] > budget_ex:
                    continue
                m = g.eval_raw(slot, c["raw"])
                gain = g.score(m, w) - f_cur
                if gain <= 0.002:
                    continue
                val = gain / max(c["price_ex"], 1.0) if by == "ratio" else gain
                if best is None or val > best[0]:
                    best = (val, slot, c, m, gain)
        if best is None:
            break
        _, slot, c, m, gain = best
        g.o.commit_item_text(slot, c["raw"])
        chosen[slot] = c
        used.add(c["id"])
        spent += c["price_ex"]
        cur, f_cur = m, g.score(m, w)
    return {"w": w, "by": by, "budget": budget_ex, "spent": spent, "items": chosen, "m": cur, "score": f_cur}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("build")
    ap.add_argument("--skill", type=int)
    ap.add_argument("--budget", type=float, required=True, help="total budget in divine")
    ap.add_argument("--slots", default=None,
                    help=f'1 or {MAX_SEARCH_SLOTS} slots to search, comma-separated, e.g. "Boots" or "Belt,Gloves" '
                         '(Ring 1 + Ring 2 count as one: same listings). With --cached: any cached slots (default all)')
    ap.add_argument("--league", required=True, help='trade league, e.g. "Standard"')
    ap.add_argument("--fetch", type=int, default=10, help="listings recalculated per search (10 = one fetch request per currency)")
    ap.add_argument("--status", default="online", help="trade status: online / securable / any ...")
    ap.add_argument("--cached", action="store_true", help="reuse the listings of the last run (no trade requests)")
    a = ap.parse_args()
    build = Path(a.build).resolve()
    char, league = build.stem, a.league
    rates_file = ROOT / "data" / "ninja_runes.json"
    if not rates_file.exists():
        sys.exit("data/ninja_runes.json missing: run  python fetch_ninja.py --league \"<league>\"  first")
    rates = json.loads(rates_file.read_text(encoding="utf-8"))["rates_per_divine"]
    budget_ex = a.budget * rates["exalted"]
    cache = ROOT / "cache" / f"gear_{build.stem}_candidates.json"
    cache.parent.mkdir(exist_ok=True)
    t0 = time.time()

    g = GearOpt(build, a.skill)
    b = g.base
    print(f"{char} ({league}) | DPS {b['EffectiveDPS']:.0f}  EHP {b['TotalEHPSmooth']:.0f}  res {[round(b[k]) for k in ELE]}"
          f" | budget {a.budget:g} div = {budget_ex:.0f} ex")
    slots = [s.strip() for s in a.slots.split(",")] if a.slots else list(DEFAULT_SLOTS)
    infos = {s: g.slot_info(s) for s in slots}
    infos = {s: i for s, i in infos.items() if i and i["query"]}
    if not a.cached:
        # one run searches 1-2 slots: ~11 trade requests each, a minute or less instead of several
        searches = {i["query"] if s.startswith("Ring") else s for s, i in infos.items()}
        if not a.slots or len(searches) > MAX_SEARCH_SLOTS:
            print(f"\nSearch 1 or {MAX_SEARCH_SLOTS} slots per run, e.g. --slots Boots  or  --slots \"Belt,Gloves\" "
                  "(Ring 1 + Ring 2 count as one). Earlier runs stay cached: --cached builds packages over all of them.")
            for s in DEFAULT_SLOTS:
                i = g.slot_info(s)
                if i and i["query"]:
                    print(f"   {s:12s} {i['name']} ({i['rarity']})")
            sys.exit(2)
    if a.cached and cache.exists():
        cands = {s: v for s, v in json.loads(cache.read_text(encoding="utf-8")).items() if s in infos}
        for s, lst in cands.items():                   # rescore with this build (listings stay as found)
            for c in lst:
                c["m"] = g.eval_raw(s, c["raw"])
    else:
        tr = Trade(league)
        cands, by_query = {}, {}
        for s, info in infos.items():
            if info["query"] in by_query and s.startswith("Ring"):
                src = by_query[info["query"]]          # Ring 2 shares Ring 1's listings, rescored in its own slot
                cands[s] = [dict(c, slot=s, m=g.eval_raw(s, c["raw"])) for c in cands[src]]
                continue
            print(f"{s}: {info['name']} ({info['rarity']}){' | grants ' + info['granted'] if info['granted'] else ''}")
            cands[s] = collect(g, tr, info, budget_ex, rates, a.fetch, a.status, print)
            by_query[info["query"]] = s
        old = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
        old.update(cands)                                  # a partial run (--slots) adds to the cache, never wipes it
        cache.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        print(f"{sum(len(v) for v in cands.values())} listings, {tr.calls} trade requests, {time.time() - t0:.0f} s -> {cache}")

    plans = []
    for label, w in OBJECTIVES:
        for frac in (1.0, 0.5):
            for by in ("ratio", "gain"):
                p = package(g, cands, budget_ex * frac, w, by)
                p["label"] = f"{label}, {'full' if frac == 1 else 'half'} budget, best {'per exalted' if by == 'ratio' else 'gain'}"
                plans.append(p)
    # distinct packages only
    seen, out = set(), []
    for p in plans:
        key = tuple(sorted((s, c["id"]) for s, c in p["items"].items()))
        if key and key not in seen:
            seen.add(key)
            out.append(p)
    print(f"\n{len(out)} distinct packages:")
    for i, p in enumerate(out, 1):
        m = p["m"]
        print(f"\n[{i}] {p['label']}: {p['spent']:.0f} ex ({p['spent'] / rates['exalted']:.2f} div) | "
              f"DPS {(m['EffectiveDPS'] / b['EffectiveDPS'] - 1) * 100:+.1f}%  EHP {(m['TotalEHPSmooth'] / b['TotalEHPSmooth'] - 1) * 100:+.1f}%"
              f"  res {[round(m[k]) for k in ELE]}")
        for s, c in p["items"].items():
            name = c["raw"].split("\n")[1] + " / " + c["raw"].split("\n")[2] if c["raw"].count("\n") > 2 else s
            lost = f"  (replaces an item that grants {infos[s]['granted']})" if infos.get(s, {}).get("granted") else ""
            print(f"     {s:12s} {c['price_ex']:7.0f} ex  {name}{lost}")
    (ROOT / "cache" / f"gear_{build.stem}_packages.json").write_text(json.dumps(
        [{k: v for k, v in p.items()} for p in out], ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
