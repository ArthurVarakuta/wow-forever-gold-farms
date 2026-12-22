"""
build.py — merge farms.json + prices_latest.json into:
  - data/dataset.json        (auditable computed dataset, all three houses)
  - dashboard.html           (template + embedded price snapshot)
  - index.html               (same dashboard, served at the site root)
  - WoW_Forever_Gold_Farms.xlsx (openpyxl workbook)

Offline: no network access needed. Run scripts/fetch_prices.py first for fresh prices.
"""
import json
import os
import re
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
FACTIONS = ["alliance", "horde", "neutral"]
FAC_LABEL = {"alliance": "Alliance", "horde": "Horde", "neutral": "Blackwater"}
KPH_SCENARIOS = [150, 250, 400]


def load(name):
    with open(os.path.join(DATA, name), "r", encoding="utf-8") as f:
        return json.load(f)


def unit_price(it):
    """Copper per unit after the 5% house cut: mkt, else median, else TSM avg sale."""
    if not it:
        return None
    base = it.get("mkt")
    if base is None:
        base = it.get("med")
    if base is None:
        base = it.get("avg_sale")
    if base is None:
        return None
    return round(base * 0.95)


def density(spawns):
    if spawns is None:
        return "unknown"
    if spawns >= 40:
        return "dense"
    if spawns >= 15:
        return "medium"
    return "sparse"


def mob_calc(mob, prices):
    """prices: {str(id): row} for one faction. Returns dict with total copper or None."""
    total = mob.get("coin") or 0
    parts, missing, unverified = [], [], False
    for d in mob["drops"]:
        it = prices.get(str(d["id"]))
        if d.get("rate") is None:
            unverified = True
            parts.append({**d, "unit": None, "contrib": None})
            continue
        u = unit_price(it)
        if u is None:
            missing.append(d["name"])
            parts.append({**d, "unit": None, "contrib": 0})
            continue
        qty = d.get("qty") or 1
        contrib = d["rate"] * qty * u
        total += contrib
        parts.append({**d, "unit": u, "contrib": round(contrib)})
    return {
        "total": None if unverified else round(total),
        "parts": parts,
        "missing": missing,
        "unverified": unverified,
    }


def fmt_c(c):
    if c is None:
        return "—"
    g, rem = divmod(round(c), 10000)
    s, cu = divmod(rem, 100)
    if g:
        return f"{g}g {s}s" if s else f"{g}g"
    if s:
        return f"{s}s {cu}c" if cu else f"{s}s"
    return f"{cu}c"


def fmt_g(c):
    return None if c is None else round(c / 10000.0, 2)


def gold_text(c):
    return None if c is None else fmt_c(c)


# ---------------------------------------------------------------- dataset
def build_dataset(farms_doc, prices_doc):
    farms = farms_doc["farms"]
    computed = {}
    for fac in FACTIONS:
        pm = prices_doc["factions"][fac]["items"]
        computed[fac] = {}
        for farm in farms:
            for mob in farm["mobs"]:
                key = f"{farm['id']}/{mob['name']}"
                computed[fac][key] = mob_calc(mob, pm)
    return {"meta": farms_doc["meta"], "farms": farms,
            "prices": prices_doc, "computed": computed}


# ---------------------------------------------------------------- dashboard
def build_dashboard(snapshot):
    tpl_path = os.path.join(ROOT, "dashboard_template.html")
    with open(tpl_path, "r", encoding="utf-8") as f:
        tpl = f.read()
    ids = sorted({d["id"] for farm in snapshot["farms"] for mob in farm["mobs"] for d in mob["drops"]})
    snap = {"meta": snapshot["meta"], "farms": snapshot["farms"],
            "prices": snapshot["prices"], "trackedIds": ids}
    if snapshot.get("history"):
        snap["history"] = snapshot["history"]
    payload = json.dumps(snap, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("</", "<\\/")  # keep it safe inside <script>
    out = tpl.replace("/*__SNAPSHOT__*/null", payload, 1)
    if out == tpl:
        raise SystemExit("snapshot token not found in template")
    with open(os.path.join(ROOT, "dashboard.html"), "w", encoding="utf-8") as f:
        f.write(out)
    # GitHub Pages / static hosts look for index.html at the root.
    with open(os.path.join(ROOT, "index.html"), "w", encoding="utf-8") as f:
        f.write(out)


# ---------------------------------------------------------------- history helpers
def hist_series(history_doc, iid):
    if not history_doc:
        return None
    raw = (history_doc.get("items") or {}).get(str(iid))
    if not raw:
        return None
    fields = history_doc.get("fields") or ["minp", "mkt", "med", "qty"]
    mi = fields.index("mkt") if "mkt" in fields else 1
    return [None if (row is None or len(row) <= mi) else row[mi] for row in raw]


def hist_change(history_doc, iid, days_back, current=None):
    vals = hist_series(history_doc, iid)
    if not vals:
        return None
    latest = current
    if latest is None:
        latest = next((v for v in reversed(vals) if v is not None), None)
    if latest is None or len(vals) <= days_back:
        return None
    idx = len(vals) - 1 - days_back
    old = None
    for i in range(idx, max(-1, idx - 6), -1):
        if vals[i] is not None:
            old = vals[i]
            break
    if not old:
        return None
    return (latest - old) / old * 100


def hist_stats(history_doc, iid, current=None):
    vals = hist_series(history_doc, iid)
    last30 = [v for v in (vals[-30:] if vals else []) if v is not None]
    if last30:
        mean = sum(last30) / len(last30)
        var = sum((v - mean) ** 2 for v in last30) / len(last30)
        vol = (var ** 0.5) / mean * 100 if mean else None
        low, high = min(last30), max(last30)
    else:
        vol = low = high = None
    return {
        "chg7": hist_change(history_doc, iid, 7, current),
        "chg30": hist_change(history_doc, iid, 30, current),
        "low30": low,
        "high30": high,
        "vol30": vol,
    }


# ---------------------------------------------------------------- excel
def build_excel(dataset, prices_doc, farms_doc, history_doc=None):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    DARK = "1F2937"
    GOLD = "B8860B"
    HDR_FONT = Font(bold=True, color="FFFFFF", size=10)
    HDR_FILL = PatternFill("solid", fgColor=DARK)
    GOLD_FONT = Font(bold=True, color=GOLD, size=14)
    MUTED = Font(color="6B7280", size=9)
    THIN = Border(bottom=Side(style="thin", color="D1D5DB"))

    meta = farms_doc["meta"]
    pm_all = prices_doc["factions"]["alliance"]["items"]
    computed = dataset["computed"]

    # flat mob list (alliance default) with computed values
    flat = []
    for farm in farms_doc["farms"]:
        for mob in farm["mobs"]:
            key = f"{farm['id']}/{mob['name']}"
            c = computed["alliance"][key]
            drops_txt = "; ".join(
                (f"{d['name']} {d['rate']*100:.1f}%" if d.get("rate") is not None else f"{d['name']} (rate unverified)")
                for d in mob["drops"])
            flat.append({
                "farm": farm, "mob": mob, "calc": c, "key": key, "drops_txt": drops_txt,
                "g150": None if c["total"] is None else c["total"] * 150 / 10000,
                "g250": None if c["total"] is None else c["total"] * 250 / 10000,
                "g400": None if c["total"] is None else c["total"] * 400 / 10000,
            })
    ranked = sorted([r for r in flat if r["calc"]["total"] is not None],
                    key=lambda r: -r["calc"]["total"])

    wb = Workbook()

    def header_row(ws, row, headers, widths=None):
        for i, h in enumerate(headers, 1):
            cell = ws.cell(row=row, column=i, value=h)
            cell.font = HDR_FONT
            cell.fill = HDR_FILL
            cell.alignment = Alignment(vertical="center", wrap_text=True)
        if widths:
            for i, w in enumerate(widths, 1):
                ws.column_dimensions[get_column_letter(i)].width = w

    def ts_txt(ts):
        if not ts:
            return "unknown"
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # ---- Overview
    ws = wb.active
    ws.title = "Overview"
    ws["A1"] = "WoW Forever — Level 60 Mob-Killing Gold Farms"
    ws["A1"].font = GOLD_FONT
    ws["A2"] = (f"{meta['realm_label']} · realm set {meta['set']} ({meta['set_label']}) · "
                f"patch {meta['patch']} · prices: EU RP houses "
                f"{meta['houses']['alliance']}/{meta['houses']['horde']}/{meta['houses']['neutral']}")
    ws["A2"].font = MUTED
    ws["A3"] = (f"Prices snapshot: {prices_doc['retrieved_utc']} · Blizzard scan "
                f"{ts_txt(prices_doc['houses_meta'].get('updated'))} · Data by Umbral Market "
                f"(https://umbralmarket.com/forever)")
    ws["A3"].font = MUTED
    ws["A4"] = "Values are gross AH income after the estimated 5% house cut; repairs/food not deducted. Kill rates are your assumption."
    ws["A4"].font = MUTED

    hdr = 6
    header_row(ws, hdr, ["#", "Mob", "Zone", "Level", "Spawns", "Loot/kill (gold)",
                         "Loot/kill", "Gold/h @150", "Gold/h @250", "Gold/h @400", "Key drops"],
               [4, 26, 22, 8, 8, 14, 12, 11, 11, 11, 60])
    r = hdr + 1
    for i, row in enumerate(ranked[:15], 1):
        c = row["calc"]["total"]
        vals = [i, row["mob"]["name"], row["farm"]["zone"], row["mob"]["lvl"],
                row["mob"]["spawns"] if row["mob"]["spawns"] is not None else "?",
                fmt_g(c), gold_text(c),
                round(row["g150"], 1), round(row["g250"], 1), round(row["g400"], 1),
                row["drops_txt"]]
        for j, v in enumerate(vals, 1):
            cell = ws.cell(row=r, column=j, value=v)
            cell.border = THIN
            if j in (6, 8, 9, 10):
                cell.number_format = "0.00" if j == 6 else "0.0"
            if j == 11:
                cell.font = Font(size=9)
            if j == 2 and row["mob"].get("wowhead"):
                cell.hyperlink = row["mob"]["wowhead"]
                cell.font = Font(color="0563C1", size=10)
        r += 1
    ws.cell(row=r + 1, column=1,
            value="Blackmaw Hold (Forever-only dungeon, Azshara): Blackmaw Pouch sells on the AH but its drop rate is unpublished — see Mobs sheet.").font = MUTED

    # ---- Farms
    ws = wb.create_sheet("Farms")
    header_row(ws, 1, ["Zone", "Continent", "Levels", "Mobs listed", "Best mob",
                       "Best loot/kill (gold)", "Avg loot/kill of listed mobs (gold)",
                       "Umbral zone avg, set B (copper)", "Umbral link"],
               [30, 20, 9, 11, 26, 16, 18, 16, 55])
    r = 2
    for farm in farms_doc["farms"]:
        mobs = [x for x in flat if x["farm"] is farm and x["calc"]["total"] is not None]
        best = max(mobs, key=lambda x: x["calc"]["total"]) if mobs else None
        avg = (sum(x["calc"]["total"] for x in mobs) / len(mobs)) if mobs else None
        vals = [farm["zone"], farm["continent"], farm["level_range"], len(farm["mobs"]),
                best["mob"]["name"] if best else "—", fmt_g(best["calc"]["total"]) if best else None,
                fmt_g(round(avg)) if avg else None,
                farm.get("umbral_zone_avg_c"), farm.get("umbral_url")]
        for j, v in enumerate(vals, 1):
            cell = ws.cell(row=r, column=j, value=v)
            cell.border = THIN
            if j in (6, 7):
                cell.number_format = "0.00"
            if j == 9 and v:
                cell.hyperlink = v
                cell.font = Font(color="0563C1", size=9)
        r += 1
    ws.freeze_panes = "A2"

    # ---- Mobs
    ws = wb.create_sheet("Mobs")
    header_row(ws, 1, ["Zone", "Mob", "Level", "Spawn points", "Density", "Coin (c)",
                       "Drops (chance)", "Loot/kill (copper)", "Loot/kill", "Gold/h @150",
                       "Gold/h @250", "Gold/h @400", "Umbral ref set B (c)",
                       "Missing on AH", "Notes", "7d trend %", "Top drop share %",
                       "Supply pressure @250kph %"],
               [24, 26, 8, 9, 9, 8, 55, 12, 12, 10, 10, 10, 12, 24, 50, 10, 11, 13])
    r = 2
    for row in sorted(flat, key=lambda x: (x["farm"]["zone"], -(x["calc"]["total"] or 0))):
        c = row["calc"]
        m = row["mob"]
        # thin-market flags from raw price rows (alliance house)
        pm = prices_doc["factions"]["alliance"]["items"]
        thin_names = []
        for p in c["parts"]:
            it = pm.get(str(p["id"]))
            if it and p.get("contrib"):
                if (it.get("qty") is not None and it["qty"] < 5) or \
                   (it.get("sold_per_day") is not None and it["sold_per_day"] < 3):
                    thin_names.append(f"{p['name']} ({it.get('qty')} listed, {round(it.get('sold_per_day') or 0)}/day)")
        note = m.get("note") or row["farm"].get("notes")
        if thin_names:
            note = (note + " | " if note else "") + "Thin/low-liq market: " + "; ".join(thin_names)
        priced = [p for p in c["parts"] if p.get("contrib") and p["contrib"] > 0 and pm.get(str(p["id"]))]
        psum = sum(p["contrib"] for p in priced)
        top_share = round(max(p["contrib"] for p in priced) / psum * 100, 1) if priced and psum else None
        t7s = t7w = 0.0
        for p in priced:
            it = pm.get(str(p["id"]))
            h7 = hist_change(history_doc, p["id"], 7, it.get("mkt"))
            if h7 is not None:
                t7s += p["contrib"] * h7
                t7w += p["contrib"]
        trend7 = round(t7s / t7w, 2) if t7w else None
        max_press = None
        for p in c["parts"]:
            it = pm.get(str(p["id"]))
            if it and p.get("rate") is not None and (it.get("sold_per_day") or 0) > 0:
                units = p["rate"] * (p.get("qty") or 1) * 250
                pct = units / it["sold_per_day"] * 100
                max_press = pct if max_press is None else max(max_press, pct)
        max_press = round(max_press, 1) if max_press is not None else None
        vals = [row["farm"]["zone"], m["name"], m["lvl"],
                m["spawns"] if m["spawns"] is not None else "?",
                density(m["spawns"]), m.get("coin"),
                row["drops_txt"], c["total"], gold_text(c["total"]),
                round(row["g150"], 1) if row["g150"] else None,
                round(row["g250"], 1) if row["g250"] else None,
                round(row["g400"], 1) if row["g400"] else None,
                m.get("ref"), ", ".join(c["missing"]) or None,
                note, trend7, top_share, max_press]
        for j, v in enumerate(vals, 1):
            cell = ws.cell(row=r, column=j, value=v)
            cell.border = THIN
            if j in (10, 11, 12, 16, 17, 18):
                cell.number_format = "0.0"
            if j == 15:
                cell.font = Font(size=9, color="6B7280")
            if j == 2 and m.get("wowhead"):
                cell.hyperlink = m["wowhead"]
                cell.font = Font(color="0563C1", size=10)
        r += 1
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:R{r-1}"

    # ---- Prices
    ws = wb.create_sheet("Prices")
    heads = ["Item ID", "Item", "Quality"]
    for fac in FACTIONS:
        heads += [f"{FAC_LABEL[fac]}: mkt (gold)", f"{FAC_LABEL[fac]}: unit after cut (gold)",
                  f"{FAC_LABEL[fac]}: listed", f"{FAC_LABEL[fac]}: auctions",
                  f"{FAC_LABEL[fac]}: sales/day", f"{FAC_LABEL[fac]}: 24h Δ%"]
    heads += ["Alliance: 7d Δ%", "Alliance: 30d Δ%", "Alliance: 30d low (gold)",
              "Alliance: 30d high (gold)", "Alliance: 30d volatility %"]
    header_row(ws, 1, heads, [9, 38, 8] + [13, 13, 9, 9, 10, 9] * 3 + [11, 11, 12, 12, 12])
    ids = sorted({d["id"] for farm in farms_doc["farms"] for mob in farm["mobs"] for d in mob["drops"]})
    r = 2
    for iid in ids:
        name = next((d["name"] for farm in farms_doc["farms"] for mob in farm["mobs"]
                     for d in mob["drops"] if d["id"] == iid), str(iid))
        any_it = next((prices_doc["factions"][f]["items"][str(iid)] for f in FACTIONS
                       if str(iid) in prices_doc["factions"][f]["items"]), None)
        q = any_it["q"] if any_it else None
        vals = [iid, name, q]
        for fac in FACTIONS:
            it = prices_doc["factions"][fac]["items"].get(str(iid))
            if it:
                u = unit_price(it)
                vals += [round(it["mkt"] / 10000, 2) if it.get("mkt") is not None else None,
                         round(u / 10000, 2) if u is not None else None,
                         it.get("qty"), it.get("n"),
                         round(it["sold_per_day"], 1) if it.get("sold_per_day") is not None else None,
                         it.get("chg24")]
            else:
                vals += [None] * 6
        ally_it = prices_doc["factions"]["alliance"]["items"].get(str(iid))
        hs = hist_stats(history_doc, iid, ally_it.get("mkt") if ally_it else None)
        vals += [
            round(hs["chg7"], 2) if hs["chg7"] is not None else None,
            round(hs["chg30"], 2) if hs["chg30"] is not None else None,
            round(hs["low30"] / 10000, 2) if hs["low30"] is not None else None,
            round(hs["high30"] / 10000, 2) if hs["high30"] is not None else None,
            round(hs["vol30"], 2) if hs["vol30"] is not None else None,
        ]
        for j, v in enumerate(vals, 1):
            cell = ws.cell(row=r, column=j, value=v)
            cell.border = THIN
            if j in (4, 5, 10, 11, 16, 17, 24, 25):
                cell.number_format = "0.00"
            if j in (22, 23, 26):
                cell.number_format = "0.0"
        r += 1
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(heads))}{r-1}"
    ws.cell(row=r + 1, column=1,
            value="Unit after cut = market value × 0.95 (or median / TSM average sale when unlisted). "
                  "Blank = not listed on that house. Sales/day = TradeSkillMaster region average. "
                  "7d/30d Δ, range and volatility use Alliance AH daily price history only.").font = MUTED

    # ---- Price History (Alliance AH daily market values, gold)
    if history_doc and history_doc.get("days"):
        ws = wb.create_sheet("Price History")
        days = history_doc.get("days") or []
        labels = []
        for ts in days:
            try:
                labels.append(datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d"))
            except Exception:
                labels.append(str(ts))
        header_row(ws, 1, ["Item ID", "Item"] + labels, [9, 38] + [10] * len(labels))
        r = 2
        for iid in ids:
            name = next((d["name"] for farm in farms_doc["farms"] for mob in farm["mobs"]
                         for d in mob["drops"] if d["id"] == iid), str(iid))
            ser = hist_series(history_doc, iid) or []
            if len(ser) < len(days):
                ser = [None] * (len(days) - len(ser)) + ser
            vals = [iid, name] + [round(v / 10000, 2) if v is not None else None for v in ser[:len(days)]]
            for j, v in enumerate(vals, 1):
                cell = ws.cell(row=r, column=j, value=v)
                cell.border = THIN
                if j >= 3:
                    cell.number_format = "0.00"
            r += 1
        ws.freeze_panes = "C2"
        ws.cell(row=r + 1, column=1,
                value=f"Alliance AH daily market value (gold), {history_doc.get('faction', 'alliance')} house "
                      f"{history_doc.get('house', '')}, region {str(history_doc.get('region', 'eu')).upper()}. "
                      f"Source: {history_doc.get('credit', 'Data by Umbral Market')} /history endpoint.").font = MUTED

    # ---- Assumptions
    ws = wb.create_sheet("Assumptions")
    ws.column_dimensions["A"].width = 120
    lines = [
        "Method & assumptions",
        "",
        f"Realm/price set: EU Roleplay (set {meta['set']}), houses alliance={meta['houses']['alliance']}, "
        f"horde={meta['houses']['horde']}, neutral/Blackwater={meta['houses']['neutral']}. Default view: Alliance.",
        "Unit price: market value (cheapest 15% of units) × 0.95 (5% AH cut). Fallbacks: median, then TSM regional average sale.",
        "Loot per kill = Σ(drop chance × expected stack × unit price) + grey coin. Gross value; repairs, food, travel and reagent costs are NOT deducted.",
        "Gold/hour scenarios: 150 (casual), 250 (standard), 400 (focused) kills per hour. Adjust to your class/gear: "
        "dense spots (40+ spawn points) can exceed 400 kph for AoE classes; sparse camps (5–15 spawns) sit near 100–200.",
        "Drop chances & spawn counts: CMaNGOS ClassicDB 1.12 via Umbral Market's farming guide (Forever runs the Classic world). "
        "Blizzard may have tuned drop tables in Forever — verify high-value spots in game before investing gear time.",
        "Only ordinary solo mobs: elites, rares and bosses excluded (per source methodology). Mobs with <5 recorded spawn points are marked '?' or omitted.",
        "Items not listed on the chosen house count as 0 gold and are flagged in the 'Missing on AH' column — their true value may be the vendor price.",
        "Thin markets (few listings, low sales/day) can swing: e.g. Formula: Enchant Weapon - Icy Chill had a single listing at snapshot time.",
        "Faction choice matters: some items differ 2–6× between Alliance, Horde and Blackwater houses on RP realms. Compare the Prices sheet.",
        "Blackmaw Hold (Forever-only dungeon): Blackmaw Pouch is unbound and sells, but its drop rate is not published in ClassicDB, "
        "so no per-kill value is computed. Pouch price is live in the Prices sheet; 5 pouches per turn-in to Ekkal (Ruins of Eldarath) for Timbermaw rep.",
        "Prices refresh: Blizzard publishes each house about hourly; run update_all.ps1 (or the two scripts) to refresh the snapshot and this workbook.",
        "Alliance daily price history: fetched from Umbral Market /history for the Alliance house (about 43 days available). "
        "7d/30d Δ compares the current Alliance market value with the daily point about 7/30 days earlier. Volatility = standard deviation / mean of the last 30 daily market values.",
        "Supply pressure = (drop chance × stack size × kills/hour) / TSM average sales/day × 100. It compares one hour of farming at that pace with total daily sales; ≥25% is flagged. "
        "Supply pressure in the Mobs sheet is calculated at 250 kills/hour; the dashboard uses your current slider/auto pace.",
        "Top drop share = share of item loot value (excluding grey coin) from the single most valuable drop; ≥60% means the farm depends heavily on one item's price.",
        "",
        "Price data: Data by Umbral Market — https://umbralmarket.com/forever (Blizzard Game Data API; TSM sales data).",
        "Alliance AH daily price history: https://umbralmarket.com/api/forever/v1/history?region=eu&house=119",
        "Drop/spawn data: https://umbralmarket.com/forever/gold/farming-spots",
        "WoW: Forever © Blizzard Entertainment. Fan tool; not affiliated with or endorsed by Blizzard.",
    ]
    for i, line in enumerate(lines, 1):
        cell = ws.cell(row=i, column=1, value=line)
        if i == 1:
            cell.font = Font(bold=True, size=13)
        elif line.startswith("Price data") or line.startswith("Drop/spawn"):
            cell.font = Font(color="0563C1", size=10)
        else:
            cell.font = Font(size=10)
        cell.alignment = Alignment(wrap_text=True, vertical="top")

    # ---- Sources
    ws = wb.create_sheet("Sources")
    header_row(ws, 1, ["What", "Link"], [46, 90])
    src = [
        ("Price API (free JSON, hourly Blizzard scans)", "https://umbralmarket.com/api/forever/v1"),
        ("Alliance AH daily price history API", "https://umbralmarket.com/api/forever/v1/history?region=eu&house=119"),
        ("Umbral Market — Forever auction house", "https://umbralmarket.com/forever"),
        ("Farming spots by zone (drop chances, spawn counts)", "https://umbralmarket.com/forever/gold/farming-spots"),
        ("Gold guide overview", "https://umbralmarket.com/forever/gold"),
        ("Blackmaw Pouch guide", "https://umbralmarket.com/forever/secrets/blackmaw-pouch"),
        ("API terms & attribution rules", "https://umbralmarket.com/forever/developers#terms"),
    ]
    r = 2
    for what, link in src:
        ws.cell(row=r, column=1, value=what).border = THIN
        c = ws.cell(row=r, column=2, value=link)
        c.hyperlink = link
        c.font = Font(color="0563C1")
        c.border = THIN
        r += 1

    out = os.path.join(ROOT, "WoW_Forever_Gold_Farms.xlsx")
    wb.save(out)
    return out


# ---------------------------------------------------------------- main
def main():
    farms_doc = load("farms.json")
    prices_doc = load("prices_latest.json")
    history_doc = load("price_history.json") if os.path.exists(os.path.join(DATA, "price_history.json")) else None
    dataset = build_dataset(farms_doc, prices_doc)
    if history_doc:
        dataset["history"] = history_doc

    with open(os.path.join(DATA, "dataset.json"), "w", encoding="utf-8") as f:
        json.dump(dataset, f, ensure_ascii=False, indent=1)

    build_dashboard(dataset)
    xlsx = build_excel(dataset, prices_doc, farms_doc, history_doc)

    # console summary (alliance default)
    print("Top mobs by loot/kill — EU RP-PvE Alliance house:")
    rows = []
    for farm in farms_doc["farms"]:
        for mob in farm["mobs"]:
            c = dataset["computed"]["alliance"][f"{farm['id']}/{mob['name']}"]
            if c["total"] is not None:
                rows.append((c["total"], mob["name"], farm["zone"], mob["lvl"]))
    for total, name, zone, lvl in sorted(rows, reverse=True)[:12]:
        print(f"  {fmt_c(total):>12}  {name:28s} {zone:22s} Lv {lvl}")
    print(f"\nWrote data/dataset.json, dashboard.html, index.html, {os.path.basename(xlsx)}")


if __name__ == "__main__":
    main()