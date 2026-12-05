# poe2-gear-optimizer

Gear upgrades for a Path of Exile 2 character from the official trade site, scored by Path of Building 2 itself.
It returns several purchase packages within a budget, trading DPS against EHP.

The idea: **affix weights only decide what to search for; PoB decides what is good.**

PoB2's own Trader (`Classes/TradeQueryGenerator.lua`) computes one weight per affix (each affix alone, at a mid roll,
on the current build), searches the trade site sorted by the weighted sum, and recalculates the top 20 or so.
A weighted sum can't see interactions: resistance caps, attribute requirements, Spirit, conversion, and
"more" multipliers that stack. So the cheap item that caps your fire resistance ranks below an expensive one with
three damage affixes you can't use.

Here the weighted search is only the first filter:

1. **Weights (search filter only).** For each slot, every trade-searchable affix is scored on a blank item of the
   slot's base: score change at mid roll, one affix at a time. The score is
   `w·ln(DPS/DPS₀) + (1−w)·ln(EHP/EHP₀)` minus penalties for elemental resistances below the current ones (capped at
   75), new attribute shortfalls, or negative unreserved Spirit.
2. **Searches per slot.** Two searches, each run twice:
   - a weighted-sum search (the trade API's `weight` stat group, sorted by it);
   - the cheapest listings that have the key stats of the best item found in the weighted search, relaxed until
     enough listings match.

   The price filter's `option` field selects the listing currency (`exalted` returns only exalted-priced listings),
   so each search runs once for exalted and once for divine, both capped at the budget. Boots must keep at least the
   current movement speed, which PoB scores as nothing. The item category is kept (a bow stays a bow).
3. **Exact recalculation.** Every fetched listing is converted to PoB item text and put in the slot, and the whole
   character is recalculated in PoB. No weights from here on.
4. **Packages.** Starting from the current gear, the optimizer buys the upgrade with the best score gain per exalted
   (or the best gain) that still fits the budget. Everything is re-evaluated exactly on top of what was already
   bought, so caps, attributes and Spirit interact correctly across slots. It runs for DPS-heavy (w = 0.8),
   balanced (0.5) and EHP-heavy (0.2) objectives, at full and half budget, and prints the distinct packages.

Empty armour and jewellery slots are searched too. They use the highest-level base the character can wear, only for
the weight filter.

Each run searches only 1 or 2 slots (`--slots`; Ring 1 + Ring 2 count as one, since they share listings): about
11 trade requests per slot, 20–60 s. Requests follow GGG's `X-Rate-Limit-*` headers and never go faster.
Every run adds its listings to the cache, and `--cached` builds packages over all slots searched so far without any
request, so several small runs add up to a whole character.

## Example

Real run, 5 divine budget, an Ice Shot Mercenary with no belt equipped:

```
MyChar (Runes of Aldur) | DPS 182497  EHP 44071  res [15, 76, 75] | budget 5 div = 2020 ex
...
[1] DPS, full budget, best per exalted: 1 ex (0.00 div) | DPS +0.0%  EHP +21.8%  res [53, 76, 75]
     Belt               1 ex  Carrion Tether / Rawhide Belt
[2] DPS, full budget, best gain: 808 ex (2.00 div) | DPS +0.0%  EHP +27.1%  res [75, 76, 75]
     Belt             404 ex  Rage Lock / Fine Belt
     Boots            404 ex  Vengeance Pace / Daggerfoot Shoes
```

After the 1 ex belt, the boots alone add nothing. They cap fire resistance, but they replace boots that already
give life and defences, so EHP goes from +21.8% to +20.2%. A weighted sum would still rank them as an upgrade.

## Setup

```
git clone --branch v0.23.1 --depth 1 https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2.git pob
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt      # lupa (LuaJIT 2.1)
python fetch_ninja.py --league "Standard"           # divine / exalted rates (data/ninja_runes.json)
```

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
python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --slots "Ring 1,Ring 2"
python gear_trade.py builds/MyChar.xml --league "Standard" --skill 7 --budget 5 --cached
```

- `--skill N`: the socket group of the main skill, as in PoB's sidebar list.
- `--slots`: the 1 or 2 slots to search this run. Without it, the script lists the slots and their current items.
- `--cached`: no requests; packages over every slot in the cache (or the ones given with `--slots`). Listings get
  stale, so search again before buying.
- `--fetch`: listings recalculated per search (default 10).

Listings are cached in `cache/`. Seller names and whispers are not kept.

## Limitations

- Only as good as PoB's model of the items. Unique mechanics PoB doesn't model are scored as whatever PoB does
  model. Example: Cadiro's Gambit ("each arrow is a ... arrow") is scored as attack speed only, so exclude that slot
  with `--slots`.
- The search filter can still miss a good item that ranks low on the weighted sum and isn't the cheapest with the
  key stats. Raising `--fetch` recalculates more listings per search, at more requests.
- PoB calculates the active weapon set only.
