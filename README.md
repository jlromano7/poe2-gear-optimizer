# poe2-gear-optimizer

Gear upgrades for a Path of Exile 2 character from the official trade site, estimated by Path of Building 2 itself.
It searches one slot at a time (or two, to find pairs). The output is a ranked list of listings, each with its trade
search link, its price and the estimated DPS / EHP change. **Nothing is bought.** You check the list and decide.

The idea: **affix weights only decide what to search for; PoB decides what is good.**

PoB2's own Trader (`Classes/TradeQueryGenerator.lua`) computes one weight per affix (each affix alone, at a mid roll,
on the current build), searches the trade site sorted by the weighted sum, and recalculates the top 20 or so.
A weighted sum can't see interactions: resistance caps, attribute requirements, Spirit, conversion, and
"more" multipliers that stack. So the cheap item that caps your fire resistance ranks below an expensive one with
three damage affixes you can't use.

Here the weighted search is only the first filter:

1. **Weights (search filter only).** Every trade-searchable affix for the slot is scored on a blank item of the
   slot's base: score change at mid roll, one affix at a time. The score is `w·ln(DPS/DPS₀) + (1−w)·ln(EHP/EHP₀)`.
   The base only matters here, for local defence affixes. The search itself takes any base of the slot's category,
   and every listing is judged on its actual stats.
2. **Searches.** Two searches, each run twice:
   - a weighted-sum search (the trade API's `weight` stat group, sorted by it);
   - the cheapest listings that have the key stats of the best item found in the weighted search, relaxed until
     enough listings match.

   The price filter's `option` field selects the listing currency (`exalted` returns only exalted-priced listings),
   so each search runs once for exalted and once for divine, both capped at the budget. Boots must keep at least the
   current movement speed, which PoB scores as nothing. The item category is kept (a bow stays a bow).
3. **Exact recalculation.** Every fetched listing is converted to PoB item text and put in the slot, and the whole
   character is recalculated in PoB. No weights from here on.
4. **Options.** A listing is shown if it meets all of these:
   - the character can wear it (level requirement);
   - it keeps the build feasible: elemental resistances not below the current ones (capped at 75), no new
     attribute shortfall, unreserved Spirit not below min(0, current);
   - it beats the current gear.

   These are hard limits, so a large DPS gain can't buy its way past a resistance loss. Options are ranked by the
   score with w = 0.5 (`--rank dps` uses 0.8, `--rank ehp` 0.2).

   With two slots (`--slots "Belt,Gloves"`), every pair within the budget is also equipped together and
   recalculated, with no pre-selection. A pair is listed only if it beats each of its listings alone, in whichever
   slot that listing does best (Ring 1 and Ring 2 share listings). This finds two items that only work together,
   for example when each one alone breaks a resistance the other one fixes.

**What DPS counts.** Only the part of the main skill selected in the build, as PoB's sidebar shows it. Some skills
have alternative modes: Oil Barrage's empowered barrage replaces the normal attack, so adding the parts up would
inflate it. `--stat-sets all` adds every part, which is right when they all hit (e.g. Ice Shot's arrow and its
shards). The output says which parts were counted.

**EHP** is PoB's total EHP without three rounding steps ("smoothed"), so small upgrades rank smoothly. It can
differ slightly from the number in PoB's interface.

About 11 trade requests per slot, 20–60 s. Requests follow GGG's `X-Rate-Limit-*` headers and never go faster.
Listings are cached with their league and original price; `--cached` re-ranks them without any request.

## Example

Real run, 2 divine budget, an Ice Shot Mercenary with no belt equipped, `--slots Belt --top 5`
(links shortened here):

```
MyChar (Runes of Aldur) level 97 | DPS 87741  EHP (smoothed) 44071  res [15, 76, 75] | budget 2 div = 1115 ex
   skill parts counted: 1 Arrow (of 2; --stat-sets)
...
[2] DPS +0.0%  EHP +24.4%  res [58, 76, 75]  | 0.36 div
     Belt            200 exalted  Blood Clasp / Utility Belt
                  https://www.pathofexile.com/trade2/search/poe2/Runes%20of%20Aldur/H4sIAAAA...

[3] DPS +0.0%  EHP +24.3%  res [57, 76, 75]  | 0.02 div
     Belt             10 exalted  Horror Locket / Double Belt
                  https://www.pathofexile.com/trade2/search/poe2/Runes%20of%20Aldur/H4sIAAAA...
```

GGG's trade site has no link to a single listing, so each link opens the search that found it. Find the item by
its name and price.

## Setup

```
git clone --branch v0.23.1 --depth 1 https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2.git pob
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt      # lupa (LuaJIT 2.1)
python fetch_ninja.py --league "Standard"           # divine / exalted rates for that league (data/ninja_runes.json)
```

The exchange rates must be for the league you search: the script stops if they aren't.

`pobengine.py` runs PoB2's `HeadlessWrapper.lua` in-process through lupa. `optapi.lua` adds fast evaluation
overrides: an item in a slot, or nodes added to the tree, without committing them.

Trade access: set `POE2_TRADE_TOKEN` (an OAuth access token with the trade scope, sent as `Authorization: Bearer`)
or `POESESSID` (your session cookie). They are passed to curl on stdin and never printed. Use your own credentials and
respect GGG's API terms.

## Usage

Export your character from PoB2 as XML (or save the build file), then:

```
python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --slots Boots
python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --slots "Belt,Gloves"
python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --slots Boots --cached --rank dps
```

- `--skill N`: the socket group of the main skill, as in PoB's sidebar list.
- `--slots`: one slot, or two to also get pairs (Ring 1 + Ring 2 share one search). Without it, the script lists
  the slots and their current items.
- `--rank dps | balanced | ehp`, `--top N`: ranking and how many options to show.
- `--stat-sets selected | all | 1,3`: which parts of the main skill count for DPS.
- `--cached`: no requests; re-rank the listings already found for these slots in this league. Listings get stale,
  so search again before buying.

Seller names and whispers are not kept.

## Limitations

- Only as good as PoB's model of the items. Unique mechanics PoB doesn't model are scored as whatever PoB does
  model. Example: Cadiro's Gambit ("each arrow is a ... arrow") is scored as attack speed only.
- Listings PoB can't calculate (e.g. a base newer than PoB 0.23.1) are skipped with a notice.
- Listing mods are read from the same fields as PoB's own importer (explicit, fractured, desecrated, mutated,
  crafted, plus enchant, rune and implicit), with their markers.
- Boots must keep the current movement speed, also when re-ranking cached listings.
- The search filter can still miss a good item that ranks low on the weighted sum and isn't the cheapest with the
  key stats. Raising `--fetch` recalculates more listings per search, at more requests.
- PoB calculates the active weapon set only.
