-- Optimizer API on top of a build loaded in the PoB2 headless wrapper.
-- Loaded once per engine; exposes the global table `opt`.
opt = {}

local calcFunc, baseOut

-- ===== Smoothed defence formulas ==========================================
-- PoB rounds the enemy hit chance, deflect chance and armour reduction to whole percents, which makes
-- EHP a step function (e.g. +20 evasion = +4.8% EHP at a threshold). With opt.smooth = true the same
-- formulas are used without the rounding (clamps kept). Only these three functions change.
opt.smooth = false
-- PoB creates a new calcs table whenever a build is (re)loaded, so the patch is (re)applied by
-- opt.reset(); opt.patched() tells whether the current table carries it.
local function patchDefence()
	local calcs = build.calcsTab.calcs
	if calcs._optSmoothPatched then return end
	local m_max, m_min = math.max, math.min
	local orig = {
		monsterHitChance = calcs.monsterHitChance,
		deflectChance = calcs.deflectChance,
		armourReduction = calcs.armourReduction,
	}
	calcs.monsterHitChance = function(evasion, accuracy)
		if not opt.smooth then return orig.monsterHitChance(evasion, accuracy) end
		if accuracy < 0 then return 5 end
		local rawChance = (1 - (0.95 * evasion) / (evasion + 4 * accuracy)) * 100
		return m_max(m_min(rawChance, 100), 5)
	end
	calcs.deflectChance = function(deflection, accuracy)
		if not opt.smooth then return orig.deflectChance(deflection, accuracy) end
		if deflection < 1 then return 0 end
		local chanceToNotDeflect = accuracy / (accuracy + deflection * 0.12) * 150 - 50
		return m_max(m_min(100 - chanceToNotDeflect, data.misc.DeflectionChanceCap), 0)
	end
	calcs.armourReduction = function(armour, raw)
		if not opt.smooth then return orig.armourReduction(armour, raw) end
		return calcs.armourReductionF(armour, raw)
	end
	calcs._optSmoothPatched = true
end
function opt.patched() return build.calcsTab.calcs._optSmoothPatched == true end

local function fullDps(out)
	if out.FullDPS and out.FullDPS > 0 then return out.FullDPS end
	return (out.CombinedDPS or 0) + (out.Minion and out.Minion.CombinedDPS or 0)
end

-- Scalar metrics the optimizer scores or constrains on.
function opt.metrics(out)
	local m = {
		TotalDPS = out.TotalDPS or 0,
		CombinedDPS = out.CombinedDPS or 0,
		FullDPS = fullDps(out),
		TotalEHP = out.TotalEHP or 0,
		Life = out.Life or 0,
		EnergyShield = out.EnergyShield or 0,
		Mana = out.Mana or 0,
		SpiritUnreserved = out.SpiritUnreserved or 0,
		Evasion = out.Evasion or 0,
		Armour = out.Armour or 0,
		DeflectChance = out.DeflectChance or 0,
		EvadeChance = out.EvadeChance or 0,
		BlockChance = out.BlockChance or 0,
		Str = out.Str or 0, Dex = out.Dex or 0, Int = out.Int or 0,
		ReqStr = out.ReqStr or 0, ReqDex = out.ReqDex or 0, ReqInt = out.ReqInt or 0,
	}
	for _, t in ipairs({ "Physical", "Fire", "Cold", "Lightning", "Chaos" }) do
		m[t .. "MaximumHitTaken"] = out[t .. "MaximumHitTaken"] or 0
	end
	for _, t in ipairs({ "Fire", "Cold", "Lightning", "Chaos" }) do
		m[t .. "Resist"] = out[t .. "Resist"] or 0
	end
	-- Attribute requirement shortfall as PoB judges it: when the build has
	-- "GemAttributeRequirementsSatisfiedByHighestAttribute" (Gemling), a requirement that comes from a gem
	-- is checked against the highest attribute. Only the largest requirement per attribute is kept by PoB
	-- (output.Req<Attr>Item = its source row), so a smaller item requirement hidden behind it is not seen.
	local highest = math.max(m.Str, m.Dex, m.Int)
	local short = 0
	for _, a in ipairs({ "Str", "Dex", "Int" }) do
		local req = out["Req" .. a] or 0
		local src = out["Req" .. a .. "Item"]
		local have = m[a]
		if opt.gemReqByHighest and type(src) == "table" and src.source == "Gem" then have = highest end
		short = short + math.max(0, req - have)
	end
	m.AttrShortfall = short
	-- Mana sustain of the main skill: PoB computes cost and regeneration but does not stop a skill when
	-- the pool runs dry, so the search constrains the net drain (cost/s minus regen/s minus leech/s).
	m.ManaPerSecondCost = out.ManaPerSecondCost or 0
	m.ManaRegenRecovery = out.ManaRegenRecovery or 0
	m.ManaDeficit = m.ManaPerSecondCost - m.ManaRegenRecovery - (out.ManaLeechGainRate or 0) - (out.ManaOnHitRate or 0)
	-- Same for skills that cost life (e.g. Lifetap)
	m.LifePerSecondCost = out.LifePerSecondCost or 0
	m.LifeDeficit = m.LifePerSecondCost - (out.LifeRegenRecovery or 0) - (out.LifeLeechGainRate or 0) - (out.LifeOnHitRate or 0)
	-- Ailments. Damaging ones (ignite, bleed, poison) are already in CombinedDPS. Shock is not valued by
	-- PoB unless the config says the enemy is shocked, so add its expected value:
	--   uptime u = 1 - exp(-hits/s * chance * duration)   (hits/s = attack/cast rate, 1 hit per use)
	--   magnitude s = min(BaseShockMagnitude * ShockEffectMod, MaximumShock) / 100
	--   EffectiveDPS = CombinedDPS * (1 + u * s)
	-- "vs Shocked" modifiers are not counted (conservative). Skipped if the config already has the enemy shocked.
	local cs = build.configTab.configSets[build.configTab.activeConfigSetId]
	local shockedInConfig = cs and cs.input and cs.input.conditionEnemyShocked
	m.ShockChance = out.ShockChance or 0
	m.ShockDuration = out.ShockDuration or 0
	m.ShockMagnitude = math.min((data.gameConstants["BaseShockMagnitude"] or 20) * (out.ShockEffectMod or 1), out.MaximumShock or 100)
	m.Speed = out.Speed or 0
	local rate = m.Speed * m.ShockChance / 100
	m.ShockUptime = (shockedInConfig or m.ShockDuration <= 0) and 0 or (1 - math.exp(-rate * m.ShockDuration))
	-- Minion.CombinedDPS is PER MINION. PoB's Full DPS multiplies by a count typed in by hand; here every
	-- minion slot of the skill is assumed filled: x ActiveMinionLimit.
	m.MinionCount = out.Minion and math.max(1, out.ActiveMinionLimit or 1) or 0
	m.MinionDPS = out.Minion and (out.Minion.CombinedDPS or 0) * m.MinionCount or 0
	m.EffectiveDPS = (m.CombinedDPS + m.MinionDPS) * (1 + m.ShockUptime * m.ShockMagnitude / 100)
	return m
end

-- (Re)build the fast calculator from the build's current state.
-- ===== Stat sets ============================================================
-- Many PoE2 skills have several stat sets that are parts of ONE use (Fireball: projectile, explosion,
-- firebolts; Lightning Arrow: projectile, beam; Essence Drain: projectile, damage over time). PoB scores only
-- the selected set, so every evaluation computes each set in opt.statSets (nil = all sets of the main
-- skill) and merges them like PoB's Full DPS: hits/DoT/everything else ADD, ignite/bleed/poison take the MAX
-- (they don't stack between sources), shock chance becomes the summed shock rate.
opt.statSets = nil
local AILMENT_MAX = { "IgniteDPS", "BleedDPS", "PoisonDPS" }

local function mainGemInstance()
	local grp = build.skillsTab.socketGroupList[build.mainSocketGroup]
	if not grp then return nil end
	local idx = grp.mainActiveSkill or 1
	local n = 0
	for _, gem in ipairs(grp.gemList) do
		if gem.gemData and not gem.gemData.grantedEffect.support then
			n = n + 1
			if n == idx then return gem end
		end
	end
	return grp.gemList[1]
end

function opt.statSetLabels()
	local gem = mainGemInstance()
	local labels = {}
	if gem and gem.gemData and gem.gemData.grantedEffect.statSets then
		for i, ss in ipairs(gem.gemData.grantedEffect.statSets) do labels[i] = ss.label or tostring(i) end
	end
	return labels
end

-- Some skills/parts are calculated in PoB's "show average" mode (skillData.showAverage, e.g. Earthquake's
-- Aftershock): then CombinedDPS = AverageDamage, i.e. damage PER USE, and ailments/DoT are left out of it.
-- PoB does not expose the flag in its output, so it is recognised by its signature (CombinedDPS ==
-- AverageDamage while TotalDPS ~= AverageDamage) and converted to a DPS the way normal mode builds it:
-- TotalDPS + TotalDotDPS (which already contains bleed/poison/ignite).
local function near(a, b) return math.abs(a - b) <= 1e-6 * math.max(1, math.abs(a), math.abs(b)) end
local function asDPS(out)
	local avg, comb, tot = out.AverageDamage or 0, out.CombinedDPS or 0, out.TotalDPS or 0
	if avg <= 0 or not near(comb, avg) or near(tot, avg) then return out end
	local m = copyTable(out, true)
	-- normal mode: CombinedDPS = TotalDPS + TotalDotDPS, and TotalDotDPS already includes bleed/poison/ignite
	m.CombinedDPS = tot + (out.TotalDotDPS or 0)
	m.AverageModeConverted = true
	return m
end

local function mergeOutputs(outs)
	if #outs == 1 then return outs[1] end
	-- (each out has already been through asDPS)
	local m = setmetatable({}, { __index = outs[1] })     -- defences etc. from set 1 (identical across sets)
	local rest, totalHit, totalDot, shockRate, speed = 0, 0, 0, 0, outs[1].Speed or 0
	local ail = {}
	for _, out in ipairs(outs) do
		local a = 0
		for _, k in ipairs(AILMENT_MAX) do
			a = a + (out[k] or 0)
			ail[k] = math.max(ail[k] or 0, out[k] or 0)
		end
		rest = rest + (out.CombinedDPS or 0) - a
		totalHit = totalHit + (out.TotalDPS or 0)
		totalDot = totalDot + (out.TotalDot or 0)
		shockRate = shockRate + (out.Speed or 0) * (out.ShockChance or 0) / 100
	end
	local combined = rest
	for _, k in ipairs(AILMENT_MAX) do m[k] = ail[k]; combined = combined + ail[k] end
	m.CombinedDPS = combined
	m.TotalDPS = totalHit
	m.TotalDot = totalDot
	m.ShockChance = speed > 0 and math.min(100, shockRate / speed * 100) or 0
	m.Speed = speed
	return m
end

local function wrapCalc(raw)
	return function(override, ...)
		local gem = mainGemInstance()
		local ge = gem and gem.gemData and gem.gemData.grantedEffect
		local n = ge and ge.statSets and #ge.statSets or 1
		if n <= 1 then return asDPS(raw(override, ...)) end
		-- CalcSetup reads gemInstance.statSet[grantedEffect.id] / statSetCalcs[grantedEffect.id]
		gem.statSet = gem.statSet or {}
		gem.statSetCalcs = gem.statSetCalcs or {}
		local key = ge.id
		local saved, savedCalcs = gem.statSet[key], gem.statSetCalcs[key]
		local sets = {}
		for _, i in ipairs(opt.statSets or {}) do sets[#sets + 1] = i end
		if #sets == 0 then for i = 1, n do sets[i] = i end end
		local outs = {}
		for _, i in ipairs(sets) do
			if i <= n then
				gem.statSet[key], gem.statSetCalcs[key] = i, i
				local ok, out = pcall(raw, override, ...)
				if not ok then
					gem.statSet[key], gem.statSetCalcs[key] = saved, savedCalcs
					error(out)
				end
				outs[#outs + 1] = asDPS(copyTable(out, true))
			end
		end
		gem.statSet[key], gem.statSetCalcs[key] = saved, savedCalcs
		return mergeOutputs(outs)
	end
end

function opt.reset()
	patchDefence()
	local env = build.calcsTab.mainEnv
	opt.gemReqByHighest = env and env.modDB:Flag(nil, "GemAttributeRequirementsSatisfiedByHighestAttribute") or false
	local raw
	raw, baseOut = build.calcsTab:GetMiscCalculator()
	calcFunc = wrapCalc(raw)
	return opt.metrics(calcFunc(nil))
end

local function nodeSet(ids)
	local set = nil
	for _, id in ipairs(ids or {}) do
		local node = build.spec.nodes[id]
		if not node then error("unknown node id " .. tostring(id)) end
		set = set or {}
		set[node] = true
	end
	return set
end

-- Score a hypothetical tree change without touching the build.
-- addModes[i] is the allocMode for addIds[i] (0 = both weapon sets, 1/2 = that set only).
-- Callers must only pass legal moves (connectivity is NOT checked here).
function opt.eval(addIds, removeIds, addModes)
	local addSet = nodeSet(addIds)
	local saved = {}
	if addSet then
		for i, id in ipairs(addIds) do
			local node = build.spec.nodes[id]
			saved[node] = node.allocMode
			node.allocMode = (addModes and addModes[i]) or 0
		end
	end
	local out = calcFunc({ addNodes = addSet, removeNodes = nodeSet(removeIds) })
	for node, mode in pairs(saved) do node.allocMode = mode end
	return opt.metrics(out)
end

-- Score a tree change together with an item (raw text) in a slot, e.g. a path to a jewel socket plus the
-- jewel in it ("Jewel <nodeId>"; PoB only counts the jewel when the socket is allocated, which addNodes does).
function opt.evalTreeItem(addIds, removeIds, addModes, slotName, raw)
	local item = opt.itemFromRaw(raw)
	item:BuildModList()
	local addSet = nodeSet(addIds)
	local saved = {}
	if addSet then
		for i, id in ipairs(addIds) do
			local node = build.spec.nodes[id]
			saved[node] = node.allocMode
			node.allocMode = (addModes and addModes[i]) or 0
		end
	end
	local out = calcFunc({ addNodes = addSet, removeNodes = nodeSet(removeIds), repSlotName = slotName, repItem = item })
	for node, mode in pairs(saved) do node.allocMode = mode end
	return opt.metrics(out)
end

-- Exact: put a jewel (raw text; "" = empty the socket) in the tree socket nodeId and recalculate.
function opt.commitJewel(nodeId, raw)
	local it = build.itemsTab
	local slot = it.sockets[nodeId]
	if not slot then error("no jewel socket " .. tostring(nodeId)) end
	if raw and raw ~= "" then
		local item = opt.itemFromRaw(raw)
		it:AddItem(item, true)
		slot:SetSelItemId(item.id)
	else
		slot:SetSelItemId(0)
	end
	it:PopulateSlots()
	build.buildFlag = true
	runCallback("OnFrame")
	return opt.reset()
end

-- Passive tree as plain data: id -> { name, type, alloc, asc, linked = {ids}, empty }
function opt.graph()
	local g = {}
	for id, node in pairs(build.spec.nodes) do
		local linked = {}
		for _, other in ipairs(node.linked or {}) do linked[#linked + 1] = other.id end
		g[id] = {
			name = node.dn or "",
			type = node.type or "",
			alloc = node.alloc and true or false,
			asc = node.ascendancyName or false,
			linked = linked,
			empty = (node.modKey == nil or node.modKey == ""),
			attribute = node.isAttribute and true or false,
			mode = node.alloc and (node.allocMode or 0) or -1,
			connected = node.connectedToStart and true or false,
			free = node.isFreeAllocate and true or false,
			-- PoB forces these to allocMode 0 (PassiveSpec:AllocNode)
			forceNormal = (node.type == "Keystone" or node.type == "Socket" or node.containJewelSocket) and true or false,
		}
	end
	return g
end

-- Actually apply a tree change to the build and recalculate everything (slow, exact).
function opt.commitTree(addIds, removeIds, addModes)
	local spec = build.spec
	for _, id in ipairs(removeIds or {}) do
		spec:DeallocSingleNode(spec.nodes[id])   -- same as PoB: alloc=false, allocMode=0
	end
	for i, id in ipairs(addIds or {}) do
		local node = spec.nodes[id]
		node.alloc = true
		node.allocMode = (addModes and addModes[i]) or 0
		spec.allocNodes[id] = node
	end
	spec:BuildAllDependsAndPaths()
	build.buildFlag = true
	runCallback("OnFrame")
	return opt.reset()
end

-- ===== Gems ===============================================================
local function gemInfo(gemData)
	local ge = gemData.grantedEffect
	return {
		id = gemData.id, name = gemData.name, family = gemData.gemFamily or gemData.name,
		tier = gemData.Tier or 0, lineage = ge.isLineage and true or false,
		support = ge.support and true or false, legacy = ge.legacy and true or false,
		description = ge.description or "",
	}
end

-- Socket groups as plain data.
function opt.groups()
	local res = {}
	for gi, grp in ipairs(build.skillsTab.socketGroupList) do
		local gems = {}
		for si, gem in ipairs(grp.gemList) do
			local info = gem.gemData and gemInfo(gem.gemData) or { name = gem.nameSpec or "?" }
			info.slot, info.level, info.quality, info.enabled = si, gem.level, gem.quality, gem.enabled and true or false
			gems[#gems + 1] = info
		end
		res[gi] = { label = grp.label or "", enabled = grp.enabled and true or false,
		            slot = grp.slot or false, gems = gems, main = (gi == build.mainSocketGroup) }
	end
	return res
end

-- Support gems that can support the active skill(s) of group gi.
function opt.supportCandidates(gi)
	local grp = build.skillsTab.socketGroupList[gi]
	local skills = grp.displaySkillList or {}
	local res = {}
	for gemId, gemData in pairs(build.data.gems) do
		local ge = gemData.grantedEffect
		if ge.support and not ge.legacy then
			for _, activeSkill in ipairs(skills) do
				if calcLib.canGrantedEffectSupportActiveSkill(ge, activeSkill) then
					res[#res + 1] = gemInfo(gemData)
					break
				end
			end
		end
	end
	return res
end

-- Put gemId into group gi at slot si (si = #gemList+1 appends). Returns a restore function.
local function placeGem(gi, si, gemId)
	local grp = build.skillsTab.socketGroupList[gi]
	local gemList = grp.gemList
	local gemData = build.data.gems[gemId]
	if not gemData then error("unknown gem id " .. tostring(gemId)) end
	local old = gemList[si] and copyTable(gemList[si], true)
	if not gemList[si] then
		gemList[si] = { level = 1, quality = 0, count = 1, enabled = true, enableGlobal1 = true, enableGlobal2 = true }
	end
	local g = gemList[si]
	g.gemData, g.gemId, g.nameSpec, g.skillId = gemData, gemData.id, gemData.name, gemData.grantedEffectId
	g.level = build.skillsTab:ProcessGemLevel(gemData)
	g.displayEffect = nil
	-- CalcSetup only refreshes supportEffect in MAIN mode; the calculator would otherwise keep the
	-- replaced gem's effect, e.g. its colour in the support-colour counts (Gemling notables).
	if gemData.grantedEffect.support then
		g.supportEffect = { grantedEffect = gemData.grantedEffect, level = g.level, quality = g.quality,
		                    srcInstance = g, gemData = gemData, superseded = false, isSupporting = {} }
	else
		g.supportEffect = nil
	end
	return function()
		if old then
			for k in pairs(g) do g[k] = nil end
			for k, v in pairs(old) do g[k] = v end
		else
			gemList[si] = nil
		end
	end
end

-- Fast: score a gem swap with the calculator (same method as PoB's gem-sort-by-DPS, without the
-- accelerated options so EHP is included). Build is restored afterwards.
function opt.evalGem(gi, si, gemId)
	local grp = build.skillsTab.socketGroupList[gi]
	local restore = placeGem(gi, si, gemId)
	-- PoB's gem sort skips this; without it support cost multipliers are stale (wrong mana cost,
	-- and anything conditional on it, e.g. EHP via crit damage reduction).
	build.skillsTab:ProcessSocketGroup(grp)
	local ok, out = pcall(calcFunc, nil)
	restore()
	build.skillsTab:ProcessSocketGroup(grp)
	if not ok then error(out) end
	return opt.metrics(out)
end

-- Fast: score a combined state = tree change + any number of gem placements, in one calculation.
-- gemGi/gemSi/gemIds are parallel arrays. Everything is restored afterwards.
function opt.evalState(addIds, removeIds, addModes, gemGi, gemSi, gemIds)
	local restores, groups = {}, {}
	for k = 1, #(gemIds or {}) do
		restores[#restores + 1] = placeGem(gemGi[k], gemSi[k], gemIds[k])
		groups[gemGi[k]] = build.skillsTab.socketGroupList[gemGi[k]]
	end
	for _, grp in pairs(groups) do build.skillsTab:ProcessSocketGroup(grp) end
	local ok, res = pcall(opt.eval, addIds, removeIds, addModes)
	for k = #restores, 1, -1 do restores[k]() end
	for _, grp in pairs(groups) do build.skillsTab:ProcessSocketGroup(grp) end
	if not ok then error(res) end
	return res
end

-- Exact: apply a combined state for real (gems, then tree) and recalculate once.
function opt.commitState(addIds, removeIds, addModes, gemGi, gemSi, gemIds)
	for k = 1, #(gemIds or {}) do
		placeGem(gemGi[k], gemSi[k], gemIds[k])
		build.skillsTab:ProcessSocketGroup(build.skillsTab.socketGroupList[gemGi[k]])
	end
	return opt.commitTree(addIds, removeIds, addModes)
end

-- Exact: apply a gem swap for real and recalculate.
function opt.commitGem(gi, si, gemId)
	placeGem(gi, si, gemId)
	build.skillsTab:ProcessSocketGroup(build.skillsTab.socketGroupList[gi])
	build.buildFlag = true
	runCallback("OnFrame")
	return opt.reset()
end

-- PoB warnings after the last full calculation (e.g. lineage support limit).
function opt.warnings()
	local w = build.calcsTab.mainEnv and build.calcsTab.mainEnv.itemWarnings or {}
	local res = {}
	for k, v in pairs(w) do res[#res + 1] = k end
	return res
end

-- ===== Items ==============================================================
local tradeHelpers
local queryMods

-- Equipped (non-jewel) slots with their items.
function opt.slots()
	tradeHelpers = tradeHelpers or LoadModule("Classes/TradeHelpers")
	local it = build.itemsTab
	local res = {}
	for _, slot in ipairs(it.orderedSlots) do
		local item = it.items[slot.selItemId]
		if item and not slot.nodeId then
			local _, cat = tradeHelpers.getTradeCategory(slot.slotName, item)
			res[#res + 1] = { slot = slot.slotName, name = item.name, base = item.baseName or "",
			                  rarity = item.rarity or "", category = cat or false, raw = item:BuildRaw(),
			                  shown = slot:IsShown() and true or false }
		end
	end
	return res
end

local function slotItem(slotName)
	local it = build.itemsTab
	local slot = it.slots[slotName]
	if not slot then error("unknown slot " .. tostring(slotName)) end
	return it.items[slot.selItemId], slot
end

-- Explicit mods the trade site lists for this slot's item category, with their value range.
function opt.modCandidates(slotName)
	tradeHelpers = tradeHelpers or LoadModule("Classes/TradeHelpers")
	queryMods = queryMods or LoadModule("Data/QueryMods.lua")
	local item = slotItem(slotName)
	local _, cat = tradeHelpers.getTradeCategory(slotName, item)
	local res = {}
	if not cat then return res end
	for _, group in ipairs({ "Explicit" }) do
		for hash, entry in pairs(queryMods[group] or {}) do
			local r = entry[cat]
			if r then
				res[#res + 1] = { id = entry.tradeMod.id, text = entry.tradeMod.text, min = r.min, max = r.max,
				                  group = group, usePositiveSign = entry.usePositiveSign and true or false,
				                  invertOnNegative = entry.invertOnNegative and true or false,
				                  overrideModLine = entry.specialCaseData and entry.specialCaseData.overrideModLine or false,
				                  overrideModLineSingular = entry.specialCaseData and entry.specialCaseData.overrideModLineSingular or false,
				                  overrideModLinePlural = entry.specialCaseData and entry.specialCaseData.overrideModLinePlural or false }
			end
		end
	end
	return res
end

-- Item text with extra explicit lines added (hypothetical: may exceed the real affix limit).
local function itemWithExtraLines(slotName, lines)
	local item = slotItem(slotName)
	if not item then error("no item in " .. slotName) end
	local copy = new("Item", item:BuildRaw())
	for _, line in ipairs(lines) do
		table.insert(copy.explicitModLines, { line = line, custom = true })
	end
	copy:BuildAndParseRaw()
	return copy
end

local function parsedOk(item)
	if item.modList and #item.modList > 0 then return true end
	if item.slotModList and (#item.slotModList[1] > 0 or #item.slotModList[2] > 0) then return true end
	return false
end

-- Item from raw text. PoB rebuilds rune modifiers from "Rune: X" lines only when the text already has rune
-- mod lines, so a generated item (sockets + rune names only) gets them built here.
local function itemFromRaw(raw)
	local item = new("Item", raw)
	if #item.runes > 0 and #item.runeModLines == 0 then
		item:UpdateRunes()
		item:BuildAndParseRaw()
	end
	return item
end
opt.itemFromRaw = itemFromRaw

-- Fast: score an item (raw text) in a slot.
function opt.evalItemText(slotName, raw)
	local item = itemFromRaw(raw)
	item:BuildModList()
	return opt.metrics(calcFunc({ repSlotName = slotName, repItem = item }))
end

-- Fast: score the current item plus extra mod lines. Returns metrics and whether the lines parsed.
function opt.evalAddLines(slotName, lines)
	local before = slotItem(slotName)
	local item = itemWithExtraLines(slotName, lines)
	local nBefore = before.modList and #before.modList or 0
	local nAfter = item.modList and #item.modList or 0
	return opt.metrics(calcFunc({ repSlotName = slotName, repItem = item })), (nAfter > nBefore) or parsedOk(item)
end

-- Exact: equip an item (raw text) in a slot for real and recalculate.
function opt.commitItemText(slotName, raw)
	local it = build.itemsTab
	local item = itemFromRaw(raw)
	it:AddItem(item, true)
	it.slots[slotName]:SetSelItemId(item.id)
	it:PopulateSlots()
	build.buildFlag = true
	runCallback("OnFrame")
	return opt.reset()
end

function opt.itemWithExtraLinesRaw(slotName, lines)
	return itemWithExtraLines(slotName, lines):BuildRaw()
end

-- ===== Config =============================================================
-- Config options currently shown in PoB's Configuration tab (i.e. relevant to this build).
local configVarList
function opt.configOptions()
	configVarList = configVarList or LoadModule("Modules/ConfigOptions")
	local ct = build.configTab
	local cs = ct.configSets[ct.activeConfigSetId]
	local res = {}
	local section = false
	for _, vd in ipairs(configVarList) do
		if vd.section then section = vd.section end
		local ctrl = vd.var and ct.varControls[vd.var]
		if ctrl and ctrl.IsShown and ctrl:IsShown() and vd.type ~= "text" then
			res[#res + 1] = {
				var = vd.var, type = vd.type,
				label = ((vd.label or vd.var):gsub("%^x%x%x%x%x%x%x", ""):gsub("%^%d", "")),
				value = cs.input[vd.var], placeholder = cs.placeholder[vd.var],
				section = section,
			}
		end
	end
	return res
end

-- Config: read / set an input of the active config set, then rebuild (slow, exact).
function opt.getConfig(var)
	local cs = build.configTab.configSets[build.configTab.activeConfigSetId]
	return cs.input[var], cs.placeholder[var]
end

function opt.setConfig(var, value)
	local cs = build.configTab.configSets[build.configTab.activeConfigSetId]
	cs.input[var] = value
	build.configTab:BuildModList()
	build.buildFlag = true
	runCallback("OnFrame")
	return opt.reset()
end



-- ===== Main skill ===========================================================
-- Make socket group gi the main skill (same as PoB's "Main skill" dropdown) and recalculate.
function opt.setMainSkill(gi, activeIndex)
	local grp = build.skillsTab.socketGroupList[gi]
	if not grp then error("no socket group " .. tostring(gi)) end
	build.mainSocketGroup = gi
	if activeIndex then grp.mainActiveSkill = activeIndex end
	build.modFlag = true
	build.buildFlag = true
	runCallback("OnFrame")
	return opt.reset()
end

-- ===== Attribute nodes ========================================================
-- "+5 to any Attribute" nodes give nothing until a choice is made. Set every attribute node of the tree
-- to attribute idx (1 = Str, 2 = Dex, 3 = Int), exactly as PoB's own SwitchAttributeNode does.
function opt.setAllAttributes(idx)
	local spec = build.spec
	for id, node in pairs(spec.tree.nodes) do
		if node.isAttribute then spec:SwitchAttributeNode(id, idx) end
	end
	spec:BuildAllDependsAndPaths()
	build.buildFlag = true
	runCallback("OnFrame")
	return opt.reset()
end

-- ===== Extra socket groups (Spirit buffs) =====================================
-- Persistent skills that could run alongside the main skill: non-support gems tagged "persistent",
-- excluding minions/companions/commands and meta/trigger/invocation gems (they need other skills linked).
function opt.persistentCandidates()
	local res = {}
	for gemId, g in pairs(build.data.gems) do
		local ge = g.grantedEffect
		local t = g.tags or {}
		if not ge.support and not ge.legacy and t.persistent
			and not (t.minion or t.companion or t.command or t.meta or t.trigger or t.invocation) then
			local wt = {}
			for k in pairs(ge.weaponTypes or {}) do wt[#wt + 1] = k end
			local tags = {}
			for k, v in pairs(t) do if v == true then tags[#tags + 1] = k end end
			table.sort(tags)
			res[#res + 1] = { id = gemId, name = g.name, weapons = wt, tags = tags, description = ge.description or "" }
		end
	end
	return res
end

-- Add a one-gem socket group (same structure PoB's PasteSocketGroup builds) and recalculate.
-- Returns a HANDLE (not an index): some gems make PoB create further groups on its own (skills granted by
-- the buff), so "the last group" is not necessarily the one that was added.
opt._addedGroups = {}
local function groupIndex(grp)
	for i, g in ipairs(build.skillsTab.socketGroupList) do
		if g == grp then return i end
	end
end

function opt.addGroup(gemId, level)
	local gd = build.data.gems[gemId]
	if not gd then error("unknown gem id " .. tostring(gemId)) end
	local grp = { label = "", enabled = true, gemList = { {
		level = level or build.skillsTab:ProcessGemLevel(gd), quality = 0, count = 1, enabled = true,
		enableGlobal1 = true, enableGlobal2 = true,
		gemId = gd.id, nameSpec = gd.name, skillId = gd.grantedEffectId, gemData = gd,
	} } }
	table.insert(build.skillsTab.socketGroupList, grp)
	build.skillsTab:ProcessSocketGroup(grp)
	build.buildFlag = true
	runCallback("OnFrame")
	local handle = #opt._addedGroups + 1
	opt._addedGroups[handle] = grp
	return handle, opt.reset()
end

-- Remove a group added with opt.addGroup, plus any group PoB generated from it (groups whose `source`
-- is set are rebuilt by PoB itself; groups left with no gems are dropped here).
function opt.removeGroup(handle)
	local grp = opt._addedGroups[handle]
	if not grp then error("unknown group handle " .. tostring(handle)) end
	local list = build.skillsTab.socketGroupList
	local idx = groupIndex(grp)
	if idx then
		if idx == build.mainSocketGroup then error("refusing to remove the main skill group") end
		table.remove(list, idx)
		if build.mainSocketGroup > idx then build.mainSocketGroup = build.mainSocketGroup - 1 end
	end
	opt._addedGroups[handle] = false
	build.buildFlag = true
	runCallback("OnFrame")
	return opt.reset()
end

-- Names of the first gem of every socket group, in order (to check add/remove restores the list).
function opt.groupNames()
	local res = {}
	for i, g in ipairs(build.skillsTab.socketGroupList) do
		res[i] = (g.gemList[1] and g.gemList[1].nameSpec or "") .. (g.source and (" <" .. tostring(g.source) .. ">") or "")
	end
	return res
end

-- ===== Unique items ===========================================================
-- Uniques of one base type from PoB's unique database, as raw item text (PoB's default rolls).
function opt.uniques(itemType, maxLevel)
	local res = {}
	for _, item in pairs(mainObject.main.uniqueDB.list) do
		if item.type == itemType then
			local req = item.requirements and item.requirements.level or 0
			if not maxLevel or req <= maxLevel then
				res[#res + 1] = { name = item.name, base = item.baseName or "", level = req,
				                  subType = item.base and item.base.subType or false, raw = item:BuildRaw() }
			end
		end
	end
	table.sort(res, function(a, b) return a.name < b.name end)
	return res
end

return opt
