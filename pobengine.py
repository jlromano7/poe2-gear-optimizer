"""Run Path of Building 2 headless inside Python via lupa (LuaJIT).

Usage:
    eng = PoBEngine()
    eng.load_xml(xml_text)
    out = eng.output()          # dict of main-skill player output
"""
from __future__ import annotations

import os
import zlib
from pathlib import Path

from lupa import luajit21

ROOT = Path(__file__).resolve().parent
POB_SRC = ROOT / "pob" / "src"
POB_RUNTIME_LUA = ROOT / "pob" / "runtime" / "lua"

# Minimal pure-Lua stand-in for the native lua-utf8 module.
# PoB2 only uses it for UI text; byte-wise string functions are enough headless.
_UTF8_SHIM = r"""
local s = string
local M = {}
M.find, M.gsub, M.match, M.sub, M.reverse, M.len, M.lower, M.upper, M.format, M.byte, M.char, M.gmatch =
  s.find, s.gsub, s.match, s.sub, s.reverse, s.len, s.lower, s.upper, s.format, s.byte, s.char, s.gmatch
function M.next(str, i)
  i = (i or 0) + 1
  if i > #str then return nil end
  return i, s.byte(str, i)
end
M.charpattern = "[%z\1-\127\194-\244][\128-\191]*"
return M
"""


class PoBEngine:
    def __init__(self) -> None:
        self.lua = luajit21.LuaRuntime(unpack_returned_tuples=True)
        g = self.lua.globals()
        os.chdir(POB_SRC)
        g.package.path = ";".join([
            str(POB_RUNTIME_LUA / "?.lua").replace("\\", "/"),
            str(POB_RUNTIME_LUA / "?" / "init.lua").replace("\\", "/"),
            g.package.path,
        ])
        g.package.preload["lua-utf8"] = self.lua.eval("function(...) " + _UTF8_SHIM + " end")
        # Python-backed Inflate/Deflate (the wrapper's are stubs returning "").
        self._py_inflate = lambda data: self._inflate(data)
        self._py_deflate = lambda data: self._deflate(data)
        self.lua.execute("arg = {}")
        g._py_inflate = self._py_inflate
        g._py_deflate = self._py_deflate
        wrapper = (POB_SRC / "HeadlessWrapper.lua").read_text(encoding="utf-8")
        # Re-point the stubs before Launch.lua runs.
        # Make the wrapper's main object global so errors (promptMsg) can be read.
        wrapper = wrapper.replace("local mainObject\n", "mainObject = nil\n", 1)
        wrapper = wrapper.replace('dofile("Launch.lua")',
                                  'Inflate = function(d) return _py_inflate(d) end\n'
                                  'Deflate = function(d) return _py_deflate(d) end\n'
                                  'dofile("Launch.lua")', 1)
        self.lua.execute(wrapper)
        self.g = g

    # zlib helpers: Lua strings arrive as bytes
    @staticmethod
    def _inflate(data):
        if data is None:
            return None
        b = data if isinstance(data, bytes) else data.encode("latin-1")
        try:
            return zlib.decompress(b)
        except zlib.error:
            return zlib.decompress(b, -15)

    @staticmethod
    def _deflate(data):
        b = data if isinstance(data, bytes) else data.encode("latin-1")
        return zlib.compress(b, 9)

    # --- build loading -------------------------------------------------
    def load_xml(self, xml_text: str, name: str = "build") -> None:
        self.g.loadBuildFromXML(xml_text, name)

    @property
    def build(self):
        return self.g.build

    def output(self) -> dict:
        out = self.build.calcsTab.mainOutput
        return {k: v for k, v in out.items() if isinstance(v, (int, float, str, bool))}


class Optimizer:
    """Python face of optapi.lua. Node ids are ints; metrics come back as dicts.

    With report_smooth=True (default) every evaluation also returns <key>Smooth for SMOOTH_KEYS:
    the same calculation with PoB's rounding of enemy hit chance, deflect chance and armour reduction
    removed (see optapi.lua). That costs a second fast calculation per evaluation.
    """

    SMOOTH_KEYS = ("TotalEHP", "EvadeChance", "DeflectChance")

    def __init__(self, engine: PoBEngine, report_smooth: bool = True) -> None:
        self.report_smooth = report_smooth
        self.single_pass = False      # see _measure(): halves the cost of eval / eval_state / eval_gem / eval_item_text
        self.e = engine
        self.lua = engine.lua
        self.lua.execute((ROOT / "optapi.lua").read_text(encoding="utf-8"))
        self.api = self.lua.globals().opt

    def _tbl(self, ids):
        return self.lua.table_from(list(ids or []))

    @staticmethod
    def _dict(t):
        return {k: v for k, v in t.items()}

    def error(self):
        """PoB's error prompt, if the last recalculation crashed (PoB then keeps the OLD output)."""
        return self.lua.eval("mainObject and mainObject.promptMsg")

    def _add_smooth(self, m: dict, rerun) -> dict:
        if not self.report_smooth:
            return m
        if not self.api.patched():
            raise RuntimeError("smoothing patch missing: call reset() after loading a build")
        self.lua.execute("opt.smooth = true")
        try:
            ms = self._dict(rerun())
        finally:
            self.lua.execute("opt.smooth = false")
        for k in self.SMOOTH_KEYS:
            m[k + "Smooth"] = ms[k]
        return m

    def _measure(self, call) -> dict:
        """One fast evaluation. Normal mode: two calculations (PoB's rounded defences + smoothed ones).
        single_pass mode: ONE calculation with smoothing on; DPS and every non-defence metric are the same
        either way (tests/test_smooth_ehp.py), so <key>Smooth is exact and the rounded TotalEHP /
        EvadeChance / DeflectChance are simply not available (NaN) until a full evaluation is asked for."""
        if self.single_pass and self.report_smooth:
            if not self.api.patched():
                raise RuntimeError("smoothing patch missing: call reset() after loading a build")
            self.lua.execute("opt.smooth = true")
            try:
                m = self._dict(call())
            finally:
                self.lua.execute("opt.smooth = false")
            for k in self.SMOOTH_KEYS:
                m[k + "Smooth"] = m[k]
                m[k] = float("nan")
            return m
        return self._add_smooth(self._dict(call()), call)

    def _unchanged(self):
        e = self._tbl([])
        return self.api.eval(e, e, e)

    def _checked(self, m: dict) -> dict:
        if self.error():
            raise RuntimeError("PoB recalculation failed: " + str(self.error()))
        return self._add_smooth(m, self._unchanged)

    def reset(self) -> dict:
        return self._add_smooth(self._dict(self.api.reset()), self._unchanged)

    def eval(self, add=(), remove=(), modes=None) -> dict:
        """add: node ids; modes: allocMode per added id (default 0). Moves must be legal (see tree.TreeState)."""
        call = lambda: self.api.eval(self._tbl(add), self._tbl(remove), self._tbl(modes or [0] * len(add)))
        return self._measure(call)

    def eval_tree_item(self, add, slot: str, raw: str, remove=(), modes=None) -> dict:
        """Tree change plus an item in a slot (e.g. a path to a jewel socket and the jewel in it)."""
        call = lambda: self.api.evalTreeItem(self._tbl(add), self._tbl(remove), self._tbl(modes or [0] * len(add)),
                                             slot, raw)
        return self._measure(call)

    def commit_jewel(self, node_id: int, raw: str | None) -> dict:
        return self._checked(self._dict(self.api.commitJewel(int(node_id), raw or "")))

    def commit_tree(self, add=(), remove=(), modes=None) -> dict:
        return self._checked(self._dict(self.api.commitTree(self._tbl(add), self._tbl(remove), self._tbl(modes or [0] * len(add)))))

    def graph(self) -> dict:
        g = {}
        for nid, n in self.api.graph().items():
            g[int(nid)] = {
                "name": n.name, "type": n.type, "alloc": bool(n.alloc),
                "asc": n.asc or None, "empty": bool(n.empty), "attribute": bool(n.attribute),
                "mode": int(n.mode), "connected": bool(n.connected), "free": bool(n.free),
                "force_normal": bool(n.forceNormal),
                "linked": [int(x) for x in n.linked.values()],
            }
        return g

    # ----- gems -----
    @staticmethod
    def _plain(t):
        """Recursively convert a Lua table to Python (list if keys are 1..n)."""
        if t is None or isinstance(t, (int, float, str, bool, bytes)):
            return t
        keys = list(t.keys())
        if keys and all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys) + 1)):
            return [Optimizer._plain(t[k]) for k in sorted(keys)]
        return {k: Optimizer._plain(v) for k, v in t.items()}

    def groups(self) -> dict:
        return self._plain(self.api.groups())

    def support_candidates(self, group: int) -> list:
        return sorted(self._plain(self.api.supportCandidates(group)) or [], key=lambda c: str(c.get("id")))

    def eval_gem(self, group: int, slot: int, gem_id: str) -> dict:
        call = lambda: self.api.evalGem(group, slot, gem_id)
        return self._measure(call)

    def _gem_tbls(self, gems):
        gems = list((gems or {}).items())   # {(group, slot): gem_id}
        return (self._tbl([g for (g, _), _ in gems]), self._tbl([s for (_, s), _ in gems]),
                self._tbl([i for _, i in gems]))

    def eval_state(self, add=(), remove=(), modes=None, gems=None) -> dict:
        """Tree change + gem placements {(group, slot): gem_id} in one fast calculation."""
        add, remove = list(add), list(remove)
        gi, si, ids = self._gem_tbls(gems)
        call = lambda: self.api.evalState(self._tbl(add), self._tbl(remove), self._tbl(modes or [0] * len(add)), gi, si, ids)
        return self._measure(call)

    def commit_state(self, add=(), remove=(), modes=None, gems=None) -> dict:
        gi, si, ids = self._gem_tbls(gems)
        add, remove = list(add), list(remove)
        return self._checked(self._dict(self.api.commitState(self._tbl(add), self._tbl(remove), self._tbl(modes or [0] * len(add)), gi, si, ids)))

    def commit_gem(self, group: int, slot: int, gem_id: str) -> dict:
        return self._checked(self._dict(self.api.commitGem(group, slot, gem_id)))

    def warnings(self) -> list:
        return self._plain(self.api.warnings()) or []

    # ----- items -----
    def slots(self) -> list:
        return self._plain(self.api.slots()) or []

    def mod_candidates(self, slot: str) -> list:
        return sorted(self._plain(self.api.modCandidates(slot)) or [], key=lambda c: (str(c.get("id")), str(c.get("text"))))

    @staticmethod
    def mod_line(cand: dict, value) -> str:
        """Turn a trade mod template ('#% increased ...') into an item line, as PoB's trade generator does."""
        line = cand["text"]
        if (value in (1, -1)) and cand.get("overrideModLineSingular"):
            line = cand["overrideModLineSingular"]
        elif value not in (1, -1) and cand.get("overrideModLinePlural"):
            line = cand["overrideModLinePlural"]
        elif cand.get("overrideModLine"):
            line = cand["overrideModLine"]
        v = value
        # PoB's generator uses gsub, i.e. EVERY '#' gets the same value ("Adds # to # ...").
        if "+#" in line and v >= 0:
            line = line.replace("#", str(v))
        elif cand.get("usePositiveSign") and v >= 0:
            line = line.replace("#", "+" + str(v))
        else:
            line = line.replace("+#", str(v)).replace("#", str(v))
        return line.replace("(Local)", "").strip()

    def eval_item_text(self, slot: str, raw: str) -> dict:
        call = lambda: self.api.evalItemText(slot, raw)
        return self._measure(call)

    def eval_add_lines(self, slot: str, lines) -> tuple[dict, bool]:
        lines = list(lines)
        call = lambda: self.api.evalAddLines(slot, self.lua.table_from(lines))
        m, ok = call()
        return self._add_smooth(self._dict(m), lambda: call()[0]), bool(ok)

    def item_with_lines(self, slot: str, lines) -> str:
        return self.api.itemWithExtraLinesRaw(slot, self.lua.table_from(list(lines)))

    def commit_item_text(self, slot: str, raw: str) -> dict:
        return self._checked(self._dict(self.api.commitItemText(slot, raw)))

    def set_main_skill(self, group: int, active_index: int | None = None) -> dict:
        """Optimise for socket group `group` (1-based, as in groups())."""
        return self._checked(self._dict(self.api.setMainSkill(group, active_index)))

    def uniques(self, item_type: str, max_level: int | None = None) -> list:
        return sorted(self._plain(self.api.uniques(item_type, max_level)) or [], key=lambda u: (u["name"], u.get("raw", "")))

    # ----- extra socket groups (Spirit buffs) -----
    def persistent_candidates(self) -> list:
        return sorted(self._plain(self.api.persistentCandidates()) or [], key=lambda c: str(c["id"]))

    def add_group(self, gem_id: str, level: int | None = None) -> tuple[int, dict]:
        """Returns (handle, metrics). The handle identifies the added group for remove_group.
        level: gem level (default: PoB's default level for the gem)."""
        handle, m = self.api.addGroup(gem_id, level)
        return int(handle), self._checked(self._dict(m))

    def remove_group(self, handle: int) -> dict:
        return self._checked(self._dict(self.api.removeGroup(handle)))

    def group_names(self) -> list:
        return self._plain(self.api.groupNames()) or []

    def stat_set_labels(self) -> list:
        return self._plain(self.api.statSetLabels()) or []

    def set_stat_sets(self, sets=None) -> dict:
        """Which stat sets of the main skill count (1-based list); None = all of them (default)."""
        self.lua.globals().opt.statSets = self.lua.table_from(list(sets)) if sets else None
        return self.reset()

    def set_all_attributes(self, attr: str) -> dict:
        """Every '+5 to any Attribute' node becomes +5 of `attr` ('Str', 'Dex' or 'Int')."""
        return self._checked(self._dict(self.api.setAllAttributes({"Str": 1, "Dex": 2, "Int": 3}[attr])))

    def save_xml(self) -> str:
        return self.lua.eval("build:SaveDB('optimizer')")

    def config_options(self) -> list:
        return self._plain(self.api.configOptions()) or []

    def config_sensitivity(self, keys=("TotalDPS", "TotalEHP")) -> list:
        """Flip every shown on/off option, and zero every shown count that is set, one at a time.
        Each change is a full PoB rebuild (~150 ms); the original value is restored after each."""
        base = self.reset()
        rows = []
        for opt_ in self.config_options():
            var, typ, cur = opt_["var"], opt_["type"], opt_.get("value")
            if typ == "check":
                new = not bool(cur)
            elif typ in ("count", "integer", "countAllowZero", "float") and cur not in (None, 0):
                new = 0
            else:
                continue
            m = self.set_config(var, new)
            if self.error():
                raise RuntimeError(f"PoB failed on {var}: {self.error()}")
            self.set_config(var, cur)
            row = {"var": var, "label": opt_["label"], "from": cur, "to": new}
            for k in keys:
                row[k] = (m[k] / base[k] - 1) if base[k] else 0.0
            rows.append(row)
        after = self.reset()
        if any(abs(after[k] - base[k]) > 1e-6 * max(1, abs(base[k])) for k in keys):
            raise RuntimeError("config sensitivity did not restore the build")
        return rows

    def get_config(self, var):
        return self.api.getConfig(var)

    def set_config(self, var, value) -> dict:
        return self._checked(self._dict(self.api.setConfig(var, value)))
