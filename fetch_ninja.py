"""Fetch PoE2 unique prices (data/ninja_uniques.json) and rune / soul core / idol prices (data/ninja_runes.json)
from poe.ninja.

    python fetch_ninja.py                       # league "Forbidden Rites"
    python fetch_ninja.py --league "Standard"

Prices are in Divine Orbs (poe.ninja's primary value). Runeforged / Runemastered copies (league mechanics, other base) are left out:
the builder generates plain uniques, keyed like PoB ("Name, Base"). Only the league and the item category are sent.
"""
from __future__ import annotations

import argparse
import json
import shutil
import ssl
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent / "data" / "ninja_uniques.json"
TYPES = ("UniqueWeapons", "UniqueArmours", "UniqueAccessories", "UniqueJewels", "UniqueFlasks", "UniqueCharms")
URL = "https://poe.ninja/poe2/api/economy/stash/current/item/overview?league={league}&type={type}"
OUT_RUNES = OUT.parent / "ninja_runes.json"
RUNE_TYPES = ("Runes", "SoulCores", "Idols")
URL_EXCHANGE = "https://poe.ninja/poe2/api/economy/exchange/current/overview?league={league}&type={type}"


def fetch(league: str, typ: str, url: str = URL) -> dict:
    url = url.format(league=urllib.parse.quote_plus(league), type=typ)
    ua = "poe2-gear-optimizer/0.1"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except ssl.SSLError:
        # some Windows certificate stores break Python's ssl; curl (schannel on Windows) works there
        out = subprocess.run([shutil.which("curl") or "curl", "-sSf", "-A", ua, url], capture_output=True, check=True)
        return json.loads(out.stdout.decode("utf-8"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--league", default="Forbidden Rites")
    a = ap.parse_args()
    prices, listings, rates = {}, {}, None
    for typ in TYPES:
        d = fetch(a.league, typ)
        rates = rates or d.get("core", {}).get("rates")
        n = 0
        for x in d.get("lines", []):
            if x.get("corrupted") or x["baseType"].startswith(("Runeforged ", "Runemastered ")):
                continue
            key = f'{x["name"]}, {x["baseType"]}'
            # several lines for one key (variants): keep the cheapest, it is what a budget build would buy
            if key not in prices or x["primaryValue"] < prices[key]:
                prices[key] = x["primaryValue"]
                listings[key] = x.get("listingCount")
            n += 1
        print(f"{typ}: {n} lines")
        time.sleep(1.0)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({"league": a.league, "fetched": time.strftime("%Y-%m-%d %H:%M"), "unit": "divine",
                               "rates_per_divine": rates, "prices": prices, "listings": listings},
                              ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"{len(prices)} uniques -> {OUT}")
    # runes, soul cores, idols: currency exchange; volumePrimaryValue = traded value per day in divine
    rprices, volume = {}, {}
    for typ in RUNE_TYPES:
        d = fetch(a.league, typ, URL_EXCHANGE)
        names = {i["id"]: i["name"] for i in d.get("items", [])}
        for x in d.get("lines", []):
            n = names.get(x["id"])
            if n:
                rprices[n] = x["primaryValue"]
                volume[n] = x.get("volumePrimaryValue")
        time.sleep(1.0)
    OUT_RUNES.write_text(json.dumps({"league": a.league, "fetched": time.strftime("%Y-%m-%d %H:%M"), "unit": "divine",
                                     "rates_per_divine": rates, "prices": rprices, "volume_per_day": volume},
                                    ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"{len(rprices)} runes / soul cores / idols -> {OUT_RUNES}")


if __name__ == "__main__":
    main()
