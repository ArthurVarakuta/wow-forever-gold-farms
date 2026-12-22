"""
fetch_prices.py — pull WoW: Forever auction house prices from the Umbral Market API.

Region EU, realm set D (Roleplay), all three houses (alliance / horde / neutral).
Saves data/prices_latest.json with every item tracked in data/farms.json plus
house/scan metadata. No API key needed; be gentle: run at most ~once per hour.

Usage:  python scripts/fetch_prices.py
"""
import gzip
import io
import json
import os
import sys
import time
import urllib.request

BASE = "https://umbralmarket.com/api/forever/v1"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
OUT = os.path.join(DATA, "prices_latest.json")
OUT_HISTORY = os.path.join(DATA, "price_history.json")
REGION = "eu"
SET = "D"  # Roleplay realm type
FACTIONS = ["alliance", "horde", "neutral"]
UA = "wow-forever-gold-farm-tool/1.0 (personal gold-farm dashboard; one request per house per run)"


def get_json(url: str):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        return json.loads(raw.decode("utf-8"))


def tracked_ids(farms_path: str):
    with open(farms_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    ids = {}
    for farm in data["farms"]:
        for mob in farm["mobs"]:
            for d in mob["drops"]:
                ids[d["id"]] = d["name"]
    return ids


def main():
    farms_path = os.path.join(DATA, "farms.json")
    want = tracked_ids(farms_path)
    print(f"Tracking {len(want)} items in region={REGION} set={SET}")

    houses = get_json(f"{BASE}/houses?region={REGION}")
    set_info = next((s for s in houses.get("sets", []) if s.get("set") == SET), None)
    if not set_info:
        sys.exit(f"Set {SET} not found in EU houses response")
    print(f"Set {SET} = {set_info.get('label')} ({set_info.get('ruleset')}); "
          f"houses {set_info.get('houses')}; Blizzard published {set_info.get('updated')}")

    out = {
        "retrieved_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "region": REGION,
        "set": SET,
        "set_label": set_info.get("label"),
        "houses_meta": {
            "houses": set_info.get("houses"),
            "updated": set_info.get("updated"),
            "scanned": houses.get("scanned"),
            "listings": set_info.get("listings"),
            "n_items": set_info.get("n_items"),
        },
        "credit": houses.get("credit", "Data by Umbral Market"),
        "home": houses.get("home", "https://umbralmarket.com/forever"),
        "factions": {},
    }

    for fac in FACTIONS:
        url = f"{BASE}/items?region={REGION}&set={SET}&faction={fac}"
        payload = get_json(url)
        fields = payload.get("fields", [])
        idx = {name: i for i, name in enumerate(fields)}
        keep = {}
        n_rows = 0
        for row in payload.get("rows", []):
            n_rows += 1
            if row[idx["bkey"]] != "" or row[idx["sfx"]] != "":
                continue  # plain items only
            item_id = row[idx["id"]]
            if item_id in want:
                keep[str(item_id)] = {
                    "name": row[idx["name"]],
                    "icon": row[idx["icon"]],
                    "q": row[idx["q"]],
                    "minp": row[idx["minp"]],
                    "mkt": row[idx["mkt"]],
                    "med": row[idx["med"]],
                    "qty": row[idx["qty"]],
                    "n": row[idx["n"]],
                    "chg24": row[idx["chg24"]],
                    "sold_per_day": row[idx["sold_per_day"]],
                    "sale_rate": row[idx["sale_rate"]],
                    "avg_sale": row[idx["avg_sale"]],
                }
        out["factions"][fac] = {
            "house": payload.get("house"),
            "ts": payload.get("ts"),
            "scanned": payload.get("scanned"),
            "rows_total": n_rows,
            "items": keep,
        }
        missing = sorted(set(want) - {int(k) for k in keep})
        print(f"  {fac}: {n_rows} rows scanned, {len(keep)}/{len(want)} tracked items listed"
              + (f", missing: {missing}" if missing else ""))
        time.sleep(1)

    os.makedirs(DATA, exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"Wrote {OUT}")

    # Daily price history for the Alliance house (one call for the whole house,
    # then keep only the tracked items).
    try:
        house = (set_info.get("houses") or {}).get("alliance")
        if not house:
            raise RuntimeError("Alliance house id missing from houses metadata")
        hist = get_json(f"{BASE}/history?region={REGION}&house={house}")
        hist_items = hist.get("items", {})
        keep_hist = {str(i): hist_items[str(i)] for i in want if str(i) in hist_items}
        history = {
            "retrieved_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "region": REGION,
            "set": SET,
            "faction": "alliance",
            "house": house,
            "res": hist.get("res", "1d"),
            "ts": hist.get("ts"),
            "days": hist.get("days", []),
            "fields": hist.get("fields", []),
            "items": keep_hist,
            "credit": hist.get("credit", "Data by Umbral Market"),
            "home": hist.get("home", "https://umbralmarket.com/forever"),
        }
        with open(OUT_HISTORY, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=1)
        print(f"  history: {len(hist.get('days', []))} days, {len(keep_hist)}/{len(want)} tracked items "
              f"-> {OUT_HISTORY}")
    except Exception as e:
        print(f"  WARNING: could not fetch price history ({e}); keeping previous file if any")


if __name__ == "__main__":
    main()