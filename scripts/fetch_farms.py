"""
fetch_farms.py — refresh mob farm-spot data from the Umbral Market farming-spots page.

Scrapes https://umbralmarket.com/forever/gold/farming-spots (server-rendered HTML;
Umbral exposes no API endpoint for farming spots) and updates the game-data fields
in data/farms.json:

    coin   grey coin drop listed by the source
    spawns recorded spawn points
    lvl    mob level range
    drops  item id / name / drop chance / expected stack (qty)
    ref    loot-per-kill shown by Umbral (informational, set B)
    umbral_zone_avg_c   zone average loot per kill (informational)

It MERGES into the existing curated dataset rather than replacing it:

  * mobs present on the page get their fields refreshed;
  * Forever-only drops (rate == null) are preserved;
  * curated mobs the page no longer lists are kept and reported (not deleted);
  * wowhead links, notes and zone assignments are preserved;
  * the meta.drop_source retrieval timestamp is updated.

Drop tables and spawn points are static game data (they change only on patches),
so this is an on-demand script — it is intentionally NOT part of the hourly price
refresh. Preview changes without writing:  python scripts/fetch_farms.py --dry-run

Usage:  python scripts/fetch_farms.py [--dry-run]
"""
import gzip
import html as H
import io
import json
import os
import re
import sys
import time
import urllib.request

URL = "https://umbralmarket.com/forever/gold/farming-spots"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
FARMS = os.path.join(DATA, "farms.json")
UA = "wow-forever-gold-farm-tool/1.0 (personal gold-farm dashboard; one request per run)"


# ---------- fetch ----------
def get_page(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        return raw.decode("utf-8", "replace")


# ---------- parsing helpers ----------
def coin_from_text(t):
    """'1s 24c' / '24c' / '1s' -> copper int."""
    s = re.search(r"(\d+)\s*s", t)
    c = re.search(r"(\d+)\s*c", t)
    return (int(s.group(1)) if s else 0) * 100 + (int(c.group(1)) if c else 0)


def coin_from_spans(t):
    """Parse a <span class=\"fv-coin\"> block (silver/copper sub-spans) -> copper."""
    s = re.search(r'<span class="s">(\d+)<i', t)
    c = re.search(r'<span class="c">(\d+)<i', t)
    return (int(s.group(1)) if s else 0) * 100 + (int(c.group(1)) if c else 0)


def norm_qty(q):
    """Store whole stacks as int (matches existing file style), else float."""
    q = float(q)
    return int(q) if q == int(q) else q


def parse_page(doc: str):
    """Return a list of zone dicts: {zone, lvl_range, continent, avg_c, mobs:[...]}."""
    zones = []
    parts = re.split(r'(<article class="fvg-zone" id="([^"]+)">)', doc)
    # parts layout: [pre, open_tag, id, body, open_tag, id, body, ...]
    for i in range(1, len(parts), 3):
        zid, body = parts[i + 1], parts[i + 2]
        hm = re.search(r"<h3>([^<]+?)\s*<small>levels\s*([\d\u2013]+)\s*\u00b7\s*([^<]+?)</small></h3>", body)
        zone = H.unescape(hm.group(1).strip()) if hm else H.unescape(zid[2:].replace("-", " ").title())
        lvl_range = hm.group(2).replace("\u2013", "-") if hm else None
        continent = H.unescape(hm.group(3).strip()) if hm else None
        zm = re.search(r'<span class="fvg-zone-v">(.*?)</span>\s*<small>average', body, re.S)
        avg_c = coin_from_spans(zm.group(1)) if zm else None

        mobs = []
        row_re = re.compile(
            r'<tr><td><b class="fvg-mob">([^<]+)</b><small>(.*?)</small></td>(.*?)</tr>', re.S)
        for row in row_re.finditer(body):
            name = H.unescape(row.group(1).strip())
            small = row.group(2)
            cells = row.group(3)

            sm = re.search(r"(\d+)\s+spawn", small)
            spawns = int(sm.group(1)) if sm else None
            cm = re.search(r"coin\s+([^<]+)", small)
            coin = coin_from_text(cm.group(1)) if cm else None

            lm = re.search(r'<td data-title="Level"[^>]*>([^<]+)</td>', cells)
            lvl = lm.group(1).strip().replace("\u2013", "-") if lm else None

            lkm = re.search(r'<td data-title="Loot per kill"[^>]*>(.*?)</td>', cells, re.S)
            ref = coin_from_spans(lkm.group(1)) if lkm else None

            drops = []
            li_re = re.compile(
                r'<li><a class="fvg-mini" href="/forever/item/(\d+)-[^"]*"[^>]*>.*?'
                r'<span>([^<]+)</span></a><span class="fvg-ch">([\d.]+)%\s*(?:\u00d7\s*([\d.]+))?</span>',
                re.S)
            for li in li_re.finditer(cells):
                drops.append({
                    "id": int(li.group(1)),
                    "name": H.unescape(li.group(2).strip()),
                    "rate": round(float(li.group(3)) / 100.0, 4),
                    "qty": norm_qty(li.group(4)) if li.group(4) else 1,
                })
            mobs.append({"name": name, "spawns": spawns, "coin": coin,
                         "lvl": lvl, "ref": ref, "drops": drops})
        zones.append({"zone": zone, "lvl_range": lvl_range, "continent": continent,
                      "avg_c": avg_c, "mobs": mobs})
    return zones


# ---------- merge ----------
def merge(cur, page, dry_run):
    by_zn, by_name = {}, {}
    for z in page:
        for m in z["mobs"]:
            by_zn.setdefault((z["zone"], m["name"]), m)
            by_name.setdefault(m["name"], []).append((z["zone"], m))
    zone_avg = {z["zone"]: z["avg_c"] for z in page if z["avg_c"] is not None}

    rep = {"field": [], "drops": [], "missing": [], "zone": [], "unchanged": 0}

    for farm in cur["farms"]:
        if farm["zone"] in zone_avg:
            old = farm.get("umbral_zone_avg_c")
            if old != zone_avg[farm["zone"]]:
                rep["field"].append(f"zone avg {farm['zone']}: {old} -> {zone_avg[farm['zone']]}")
                if not dry_run:
                    farm["umbral_zone_avg_c"] = zone_avg[farm["zone"]]

        for mob in farm["mobs"]:
            pm = by_zn.get((farm["zone"], mob["name"]))
            if pm is None:
                cands = by_name.get(mob["name"], [])
                if len(cands) == 1:
                    pm = cands[0][1]
                    if cands[0][0] != farm["zone"]:
                        rep["zone"].append(f"{farm['zone']} / {mob['name']} is listed by Umbral under {cands[0][0]}")
                else:
                    rep["missing"].append(f"{farm['zone']} / {mob['name']}")
                    continue

            changed = False
            # coin: source is authoritative (None when the page lists no coin)
            if pm["coin"] != mob.get("coin"):
                rep["field"].append(f"{farm['zone']} / {mob['name']}: coin {mob.get('coin')} -> {pm['coin']}")
                if not dry_run:
                    mob["coin"] = pm["coin"]
                changed = True
            # spawns / lvl / ref: only update when the page provides a value
            for fld in ("spawns", "lvl", "ref"):
                if pm[fld] is not None and pm[fld] != mob.get(fld):
                    rep["field"].append(f"{farm['zone']} / {mob['name']}: {fld} {mob.get(fld)} -> {pm[fld]}")
                    if not dry_run:
                        mob[fld] = pm[fld]
                    changed = True
            # drops: replace with the page table, preserving Forever-only (rate null) drops
            page_ids = {d["id"] for d in pm["drops"]}
            new_drops = [dict(d) for d in pm["drops"]]
            for d in mob["drops"]:
                if d.get("rate") is None and d["id"] not in page_ids:
                    new_drops.append(d)
            if _drops_differ(new_drops, mob["drops"]):
                rep["drops"].append(_drop_diff(farm["zone"], mob["name"], mob["drops"], new_drops))
                if not dry_run:
                    mob["drops"] = new_drops
                changed = True
            if not changed:
                rep["unchanged"] += 1
    return rep


def _drops_differ(a, b):
    if len(a) != len(b):
        return True
    ai = {d["id"]: d for d in a}
    for d in b:
        o = ai.get(d["id"])
        if o is None:
            return True
        if abs((o.get("rate") or 0) - (d.get("rate") or 0)) > 1e-6:
            return True
        if (o.get("qty") or 1) != (d.get("qty") or 1):
            return True
    return False


def _drop_diff(zone, name, old, new):
    oi = {d["id"]: d for d in old}
    ni = {d["id"]: d for d in new}
    parts = []
    for i in ni:
        if i not in oi:
            parts.append(f"+ {ni[i]['name']}({i}) {ni[i]['rate']}x{ni[i]['qty']}")
        elif (abs((oi[i].get('rate') or 0) - (ni[i].get('rate') or 0)) > 1e-6
              or (oi[i].get('qty') or 1) != (ni[i].get('qty') or 1)):
            parts.append(f"~ {ni[i]['name']}({i}) {oi[i].get('rate')}x{oi[i].get('qty')} -> {ni[i]['rate']}x{ni[i]['qty']}")
    for i in oi:
        if i not in ni and oi[i].get("rate") is not None:
            parts.append(f"- {oi[i]['name']}({i})")
    return f"{zone} / {name}: " + "; ".join(parts)


# ---------- serialization (reproduces the hand-curated layout) ----------
DROP_PREFIX = '          "drops": [ '   # 10-space indent + '"drops": [ '
CONT = " " * len(DROP_PREFIX)            # continuation drops align under the first
HEAD = ["name", "wowhead", "lvl", "spawns", "coin", "ref"]
MOB_KEYS = set(HEAD) | {"note", "drops"}


def _fmt(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return json.dumps(v)
    raise TypeError(f"unsupported type {type(v)}")


def _fmt_drop(d):
    return ('{ "id": %s, "name": %s, "rate": %s, "qty": %s }' %
            (_fmt(d["id"]), _fmt(d["name"]), _fmt(d["rate"]), _fmt(d["qty"])))


def serialize(doc):
    """Render farms.json in its curated layout: inline mob heads, aligned drops,
    inline meta.houses, per-mob note. Byte-compatible with the hand-formatted file
    (only float trailing zeros normalize, e.g. 0.050 -> 0.05)."""
    L = ["{", '  "meta": {']
    mkeys = list(doc["meta"].keys())
    for i, k in enumerate(mkeys):
        comma = "," if i < len(mkeys) - 1 else ""
        v = doc["meta"][k]
        if isinstance(v, dict):
            inner = ", ".join(f"{json.dumps(hk)}: {_fmt(hv)}" for hk, hv in v.items())
            L.append(f'    {json.dumps(k)}: {{ {inner} }}{comma}')
        else:
            L.append(f'    {json.dumps(k)}: {_fmt(v)}{comma}')
    L.append("  },")
    farms = doc["farms"]
    L.append('  "farms": [')
    for fi, farm in enumerate(farms):
        fcomma = "," if fi < len(farms) - 1 else ""
        L.append("    {")
        for k in farm:
            if k != "mobs":
                L.append(f'      {json.dumps(k)}: {_fmt(farm[k])},')
        mobs = farm["mobs"]
        L.append('      "mobs": [')
        for mi, mob in enumerate(mobs):
            extra = set(mob) - MOB_KEYS
            if extra:
                raise ValueError(f"unexpected mob keys {extra} in {mob.get('name')!r}")
            mcomma = "," if mi < len(mobs) - 1 else ""
            head = ", ".join(f"{json.dumps(k)}: {_fmt(mob[k])}" for k in HEAD if k in mob)
            L.append(f'        {{ {head},')
            if "note" in mob:
                L.append(f'          "note": {_fmt(mob["note"])},')
            ds = [_fmt_drop(d) for d in mob["drops"]]
            if len(ds) == 1:
                L.append(f'{DROP_PREFIX}{ds[0]} ] }}{mcomma}')
            else:
                L.append(f'{DROP_PREFIX}{ds[0]},')
                for di in range(1, len(ds)):
                    if di == len(ds) - 1:
                        L.append(f'{CONT}{ds[di]} ] }}{mcomma}')
                    else:
                        L.append(f'{CONT}{ds[di]},')
        L.append("      ]")
        L.append("    }" + fcomma)
    L += ["  ]", "}"]
    return "\n".join(L) + "\n"


def main():
    dry_run = "--dry-run" in sys.argv
    print(f"Fetching {URL} ...")
    doc = get_page(URL)
    page = parse_page(doc)
    n_mobs = sum(len(z["mobs"]) for z in page)
    print(f"Parsed {len(page)} zones, {n_mobs} mobs from the page.")

    with open(FARMS, "r", encoding="utf-8") as f:
        cur = json.load(f)

    rep = merge(cur, page, dry_run)

    print("\n=== FIELD CHANGES ===")
    for line in rep["field"]:
        print("  ", line)
    print("\n=== DROP-TABLE CHANGES ===")
    for line in rep["drops"]:
        print("  ", line)
    if rep["zone"]:
        print("\n=== ZONE MISMATCHES (kept in current zone) ===")
        for line in rep["zone"]:
            print("  ", line)
    if rep["missing"]:
        print("\n=== MOBS NOT ON THE PAGE (kept as-is) ===")
        for line in rep["missing"]:
            print("  ", line)
    print(f"\n{rep['unchanged']} mobs unchanged.")

    if dry_run:
        print("\n--dry-run: no files written.")
        return

    # update retrieval timestamp
    now = time.strftime("%Y-%m-%d %H:%M", time.gmtime())
    cur["meta"]["drop_source"] = (
        "Umbral Market forever/gold/farming-spots (drop chances from CMaNGOS ClassicDB 1.12), "
        f"retrieved {now} UTC")
    with open(FARMS, "w", encoding="utf-8") as f:
        f.write(serialize(cur))
    print(f"\nWrote {FARMS} (drop_source retrieved {now} UTC).")
    print("Next: re-run scripts/fetch_prices.py (tracked item ids may have changed), then scripts/build.py.")


if __name__ == "__main__":
    main()