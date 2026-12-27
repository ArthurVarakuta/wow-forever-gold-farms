"""End-to-end tests for the WoW Forever gold-farm dashboard project.

Run from the project root:

    python -m unittest discover -s tests -v

The tests are offline: they inspect the committed data/artifacts, exercise the
build helpers with synthetic inputs, and run fetch_prices.main() against a
mocked Umbral Market API in a temporary directory.
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build  # noqa: E402
import fetch_prices  # noqa: E402

DATA = ROOT / "data"
FARMS = json.loads((DATA / "farms.json").read_text(encoding="utf-8"))
PRICES = json.loads((DATA / "prices_latest.json").read_text(encoding="utf-8"))
HISTORY = json.loads((DATA / "price_history.json").read_text(encoding="utf-8"))
TRACKED_IDS = {d["id"] for f in FARMS["farms"] for m in f["mobs"] for d in m["drops"]}
EXPECTED_SHEETS = ["Overview", "Farms", "Mobs", "Prices", "Price History", "Assumptions", "Sources"]


def load_farms_doc():
    return json.loads((DATA / "farms.json").read_text(encoding="utf-8"))


def load_prices_doc():
    return json.loads((DATA / "prices_latest.json").read_text(encoding="utf-8"))


def load_history_doc():
    return json.loads((DATA / "price_history.json").read_text(encoding="utf-8"))


class DataIntegrityTests(unittest.TestCase):
    def test_farms_metadata(self):
        meta = FARMS["meta"]
        self.assertEqual(meta["region"], "eu")
        self.assertEqual(meta["set"], "D")
        self.assertEqual(meta["default_faction"], "alliance")
        self.assertEqual(meta["houses"], {"alliance": 119, "horde": 120, "neutral": 121})
        self.assertTrue(meta["credit"].strip())

    def test_farms_structure(self):
        self.assertGreaterEqual(len(FARMS["farms"]), 8)
        farm_ids = set()
        mob_keys = set()
        for farm in FARMS["farms"]:
            self.assertNotIn(farm["id"], farm_ids)
            farm_ids.add(farm["id"])
            for key in ("zone", "continent", "level_range", "mobs"):
                self.assertIn(key, farm)
                self.assertTrue(farm[key])
            self.assertRegex(farm.get("umbral_url", ""), r"^https://umbralmarket\.com/")
            self.assertTrue(farm["mobs"])
            for mob in farm["mobs"]:
                mob_key = (farm["id"], mob["name"])
                self.assertNotIn(mob_key, mob_keys)
                mob_keys.add(mob_key)
                self.assertRegex(mob["wowhead"], r"^https://www\.wowhead\.com/forever/(npc=\d+|search\?q=)")
                self.assertTrue(mob["lvl"] is None or re.fullmatch(r"\d+-\d+", str(mob["lvl"])))
                if mob["spawns"] is not None:
                    self.assertGreater(mob["spawns"], 0)
                self.assertTrue(mob["coin"] is None or mob["coin"] >= 0)
                self.assertTrue(mob["drops"])
                for d in mob["drops"]:
                    self.assertIsInstance(d["id"], int)
                    self.assertGreater(d["id"], 0)
                    self.assertTrue(d["name"].strip())
                    if d["rate"] is not None:
                        self.assertGreater(d["rate"], 0)
                        self.assertLessEqual(d["rate"], 1)
                    if d.get("qty") is not None:
                        self.assertGreaterEqual(d["qty"], 1)
        self.assertEqual(len(TRACKED_IDS), 32)

    def test_prices_document_shape(self):
        self.assertEqual(PRICES["region"], "eu")
        self.assertEqual(PRICES["set"], "D")
        self.assertEqual(set(PRICES["factions"]), {"alliance", "horde", "neutral"})
        self.assertEqual(PRICES["houses_meta"]["houses"], FARMS["meta"]["houses"])
        self.assertEqual(PRICES["factions"]["alliance"]["house"], 119)
        self.assertEqual(PRICES["factions"]["horde"]["house"], 120)
        self.assertEqual(PRICES["factions"]["neutral"]["house"], 121)
        for fac, doc in PRICES["factions"].items():
            self.assertGreaterEqual(doc["rows_total"], len(doc["items"]))
            for item_id, row in doc["items"].items():
                self.assertRegex(item_id, r"^\d+$")
                self.assertIn(int(item_id), TRACKED_IDS)
                self.assertEqual(set(row), {
                    "name", "icon", "q", "minp", "mkt", "med", "qty", "n", "chg24",
                    "sold_per_day", "sale_rate", "avg_sale",
                })
                self.assertGreaterEqual(row["q"], 0)
                self.assertLessEqual(row["q"], 7)
                for key in ("qty", "n", "sold_per_day"):
                    self.assertGreaterEqual(row[key], 0)
                self.assertTrue(row["name"].strip())

    def test_prices_names_match_farms(self):
        farm_names = {d["id"]: d["name"] for f in FARMS["farms"] for m in f["mobs"] for d in m["drops"]}
        for fac in ("alliance", "horde", "neutral"):
            for item_id, row in PRICES["factions"][fac]["items"].items():
                self.assertEqual(row["name"], farm_names[int(item_id)])

    def test_price_history_shape(self):
        self.assertEqual(HISTORY["region"], "eu")
        self.assertEqual(HISTORY["set"], "D")
        self.assertEqual(HISTORY["faction"], "alliance")
        self.assertEqual(HISTORY["house"], 119)
        self.assertEqual(HISTORY["res"], "1d")
        self.assertIn("mkt", HISTORY["fields"])
        days = HISTORY["days"]
        self.assertGreaterEqual(len(days), 20)
        self.assertEqual(days, sorted(days))
        self.assertEqual(len(days), len(set(days)))
        for ts in days:
            self.assertIsInstance(ts, int)
            self.assertGreater(ts, 0)
        for item_id, rows in HISTORY["items"].items():
            self.assertRegex(item_id, r"^\d+$")
            self.assertIn(int(item_id), TRACKED_IDS)
            self.assertGreaterEqual(len(rows), 2)
            for row in rows:
                if row is None:
                    continue
                self.assertEqual(len(row), len(HISTORY["fields"]))
                for value in row:
                    if value is not None:
                        self.assertGreaterEqual(value, 0)


class BuildHelperTests(unittest.TestCase):
    def test_unit_price(self):
        self.assertEqual(build.unit_price({"mkt": 1000}), 950)
        self.assertEqual(build.unit_price({"mkt": None, "med": 1000}), 950)
        self.assertEqual(build.unit_price({"mkt": None, "med": None, "avg_sale": 1000}), 950)
        self.assertIsNone(build.unit_price({"mkt": None, "med": None}))
        self.assertIsNone(build.unit_price(None))

    def test_density(self):
        self.assertEqual(build.density(None), "unknown")
        self.assertEqual(build.density(4), "sparse")
        self.assertEqual(build.density(15), "medium")
        self.assertEqual(build.density(40), "dense")

    def test_mob_calc_missing_price_and_unverified(self):
        mob = {
            "name": "Test Mob",
            "coin": 10,
            "drops": [
                {"id": 1, "name": "Priced", "rate": 0.5, "qty": 2},
                {"id": 2, "name": "Missing", "rate": 0.5, "qty": 1},
                {"id": 3, "name": "Unverified", "rate": None, "qty": 1},
            ],
        }
        calc = build.mob_calc(mob, {"1": {"mkt": 1000}})
        self.assertIsNone(calc["total"])
        self.assertEqual(calc["missing"], ["Missing"])
        self.assertTrue(calc["unverified"])
        self.assertEqual(calc["parts"][0]["unit"], 950)
        self.assertEqual(calc["parts"][0]["contrib"], 950)
        self.assertEqual(calc["parts"][1]["unit"], None)
        self.assertEqual(calc["parts"][1]["contrib"], 0)

    def test_mob_calc_verified_total(self):
        mob = {
            "name": "Test Mob",
            "coin": 10,
            "drops": [{"id": 1, "name": "Priced", "rate": 0.5, "qty": 2}],
        }
        calc = build.mob_calc(mob, {"1": {"mkt": 1000}})
        self.assertEqual(calc["total"], 960)  # 0.5 * 2 * 950 + 10 coin
        self.assertFalse(calc["unverified"])
        self.assertEqual(calc["missing"], [])

    def test_history_helpers(self):
        history = {
            "fields": ["minp", "mkt", "med", "qty"],
            "days": [1, 2, 3, 4, 5, 6, 7, 8, 9],
            "items": {
                "42": [
                    [None, 100, None, None], None, None, None, None, None, None,
                    [None, 120, None, None], [None, 90, None, None],
                ]
            },
        }
        self.assertEqual(build.hist_series(history, 42)[0], 100)
        self.assertEqual(build.hist_change(history, 42, 7, 90), -10.0)
        self.assertEqual(build.hist_change(history, 42, 8, 90), -10.0)
        self.assertIsNone(build.hist_change(history, 42, 9, 90))
        stats = build.hist_stats(history, 42, 90)
        self.assertEqual(stats["low30"], 90)
        self.assertEqual(stats["high30"], 120)
        self.assertEqual(stats["chg7"], -10.0)
        self.assertGreater(stats["vol30"], 0)
        self.assertIsNone(build.hist_stats(None, 42)["chg7"])


class ArtifactTests(unittest.TestCase):
    def test_dataset_matches_source_documents(self):
        dataset = json.loads((DATA / "dataset.json").read_text(encoding="utf-8"))
        expected = build.build_dataset(load_farms_doc(), load_prices_doc())
        expected["history"] = load_history_doc()
        self.assertEqual(dataset, expected)

    def _dashboard_snapshot(self):
        html = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        self.assertNotIn("/*__SNAPSHOT__*/null", html)
        line = next(line for line in html.splitlines() if line.startswith("const SNAPSHOT = "))
        payload = line[len("const SNAPSHOT = "):]
        self.assertTrue(payload.endswith(";"))
        return json.loads(payload[:-1])

    def test_dashboard_snapshot_and_alliance_only_wiring(self):
        snapshot = self._dashboard_snapshot()
        self.assertEqual(snapshot["meta"], FARMS["meta"])
        self.assertEqual(snapshot["farms"], FARMS["farms"])
        self.assertEqual(sorted(snapshot["prices"]["factions"]["alliance"]["items"].keys()),
                         sorted(PRICES["factions"]["alliance"]["items"].keys()))
        self.assertEqual(snapshot["history"], HISTORY)
        self.assertEqual(sorted(snapshot["trackedIds"]), sorted(TRACKED_IDS))

        html = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("fetchFaction('alliance')", html)
        self.assertNotIn("fetchFaction('horde')", html)
        self.assertNotIn("fetchFaction('neutral')", html)
        self.assertNotIn('id="faction"', html)
        self.assertIn("Alliance AH", html)
        for marker in ("stMom", "itemPanel", "itemTbl", "itemSort", "movers", "exportItems", "table-scroll"):
            self.assertIn(marker, html)

    def test_index_is_same_dashboard(self):
        dashboard = (ROOT / "dashboard.html").read_bytes()
        index = (ROOT / "index.html").read_bytes()
        self.assertEqual(index, dashboard)

    def test_excel_workbook(self):
        from openpyxl import load_workbook

        wb = load_workbook(ROOT / "WoW_Forever_Gold_Farms.xlsx", data_only=True)
        self.assertEqual(wb.sheetnames, EXPECTED_SHEETS)

        overview = wb["Overview"]
        self.assertEqual(overview.cell(1, 1).value, "WoW Forever — Level 60 Mob-Killing Gold Farms")
        self.assertEqual(overview.cell(6, 2).value, "Mob")
        overview_links = sum(1 for row in overview.iter_rows(min_row=7, max_row=21, min_col=2, max_col=2)
                             for cell in row if cell.hyperlink and "wowhead.com" in cell.hyperlink.target)
        self.assertEqual(overview_links, 15)

        farms = wb["Farms"]
        self.assertEqual(farms.max_row, len(FARMS["farms"]) + 1)

        mobs = wb["Mobs"]
        self.assertEqual(mobs.max_row, 45)
        self.assertEqual(mobs.max_column, 18)
        self.assertEqual(mobs.cell(1, 16).value, "7d trend %")
        self.assertEqual(mobs.cell(1, 17).value, "Top drop share %")
        self.assertEqual(mobs.cell(1, 18).value, "Supply pressure @250kph %")
        mob_links = sum(1 for row in mobs.iter_rows(min_row=2, max_row=45, min_col=2, max_col=2)
                        for cell in row if cell.hyperlink and "wowhead.com" in cell.hyperlink.target)
        self.assertEqual(mob_links, 44)

        prices = wb["Prices"]
        self.assertEqual(prices.max_column, 26)
        self.assertEqual(prices.cell(1, 22).value, "Alliance: 7d Δ%")
        self.assertEqual(prices.cell(1, 23).value, "Alliance: 30d Δ%")
        self.assertEqual(prices.cell(1, 26).value, "Alliance: 30d volatility %")
        item_rows = {prices.cell(r, 1).value for r in range(2, 34)}
        self.assertEqual(item_rows, set(TRACKED_IDS))

        history = wb["Price History"]
        self.assertEqual(history.max_column, 2 + len(HISTORY["days"]))
        # one header row, 32 item rows, then a source note two rows below the table
        self.assertEqual(history.max_row, len(TRACKED_IDS) + 3)
        self.assertEqual(history.cell(1, 3).value, "2026-11-10")

        assumptions = "\n".join(str(wb["Assumptions"].cell(r, 1).value or "")
                                 for r in range(1, wb["Assumptions"].max_row + 1))
        self.assertIn("Supply pressure", assumptions)
        self.assertIn("Alliance daily price history", assumptions)

        sources = "\n".join(str(wb["Sources"].cell(r, c).value or "")
                            for r in range(1, wb["Sources"].max_row + 1) for c in (1, 2))
        self.assertIn("/history", sources)


class FetchPricesMockTests(unittest.TestCase):
    FIELDS = ["bkey", "sfx", "id", "name", "icon", "q", "minp", "mkt", "med", "qty", "n",
              "chg24", "sold_per_day", "sale_rate", "avg_sale"]

    def _items_payload(self, faction, rows):
        return {"house": {"alliance": 119, "horde": 120, "neutral": 121}[faction], "ts": 1797915600,
                "scanned": 1797915750, "fields": self.FIELDS, "rows": rows}

    def _row(self, item_id, name, mkt, *, bkey="", sfx=""):
        return [bkey, sfx, item_id, name, "icon", 2, mkt, mkt, mkt, 10, 5, 1.0, 20.0, 0.8, mkt]

    def test_fetch_main_with_mocked_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            farms = {
                "farms": [{
                    "id": "test-zone", "zone": "Test Zone", "continent": "Test", "level_range": "60",
                    "mobs": [{
                        "name": "Test Mob", "wowhead": "https://www.wowhead.com/forever/npc=1",
                        "lvl": "60", "spawns": 10, "coin": 0,
                        "drops": [{"id": 14047, "name": "Runecloth", "rate": 0.5, "qty": 1},
                                  {"id": 3404, "name": "Buzzard Wing", "rate": 0.2, "qty": 1}],
                    }],
                }]
            }
            (tmp_path / "farms.json").write_text(json.dumps(farms), encoding="utf-8")

            def fake_get_json(url):
                if "/houses" in url:
                    return {
                        "region": "eu", "credit": "Data by Umbral Market", "home": "https://umbralmarket.com/forever",
                        "scanned": 1797915750,
                        "sets": [{
                            "set": "D", "label": "Roleplay", "ruleset": None,
                            "houses": {"alliance": 119, "horde": 120, "neutral": 121},
                            "updated": 1797915600,
                            "listings": {"alliance": 1, "horde": 1, "neutral": 1},
                            "n_items": {"alliance": 1, "horde": 1, "neutral": 1},
                        }],
                    }
                if "faction=alliance" in url:
                    return self._items_payload("alliance", [
                        self._row(14047, "Runecloth", 1000),
                        self._row(14047, "Runecloth", 1000, sfx="of x"),      # ignored: suffix
                        self._row(99999, "Untracked", 500),                    # ignored: not tracked
                        self._row(14047, "Runecloth", 1000, bkey="xyz"),       # ignored: bkey
                    ])
                if "faction=horde" in url:
                    return self._items_payload("horde", [
                        self._row(3404, "Buzzard Wing", 500),
                        self._row(14047, "Runecloth", 900),
                    ])
                if "faction=neutral" in url:
                    return self._items_payload("neutral", [self._row(3404, "Buzzard Wing", 400)])
                if "/history" in url:
                    return {
                        "res": "1d", "ts": 1797915600,
                        "days": [1, 2, 3, 4, 5, 6, 7, 8],
                        "fields": ["minp", "mkt", "med", "qty"],
                        "items": {
                            "14047": [[None, 900, None, None], [None, 1000, None, None]],
                            "3404": [[None, 400, None, None], [None, 500, None, None]],
                            "99999": [[None, 100, None, None], [None, 200, None, None]],
                        },
                        "credit": "Data by Umbral Market",
                        "home": "https://umbralmarket.com/forever",
                    }
                raise AssertionError(f"unexpected URL: {url}")

            old_data, old_out, old_hist = fetch_prices.DATA, fetch_prices.OUT, fetch_prices.OUT_HISTORY
            fetch_prices.DATA = str(tmp_path)
            fetch_prices.OUT = str(tmp_path / "prices_latest.json")
            fetch_prices.OUT_HISTORY = str(tmp_path / "price_history.json")
            try:
                with mock.patch.object(fetch_prices, "get_json", fake_get_json), \
                     mock.patch.object(fetch_prices.time, "sleep", lambda _seconds: None), \
                     contextlib.redirect_stdout(io.StringIO()) as output:
                    fetch_prices.main()
                prices_out = json.loads((tmp_path / "prices_latest.json").read_text(encoding="utf-8"))
                history_out = json.loads((tmp_path / "price_history.json").read_text(encoding="utf-8"))
            finally:
                fetch_prices.DATA, fetch_prices.OUT, fetch_prices.OUT_HISTORY = old_data, old_out, old_hist

            self.assertEqual(prices_out["region"], "eu")
            self.assertEqual(prices_out["set"], "D")
            self.assertEqual(prices_out["factions"]["alliance"]["house"], 119)
            self.assertEqual(prices_out["factions"]["alliance"]["rows_total"], 4)
            self.assertEqual(set(prices_out["factions"]["alliance"]["items"]), {"14047"})
            self.assertEqual(prices_out["factions"]["alliance"]["items"]["14047"]["mkt"], 1000)
            self.assertEqual(set(prices_out["factions"]["horde"]["items"]), {"3404", "14047"})
            self.assertIn("missing: [3404]", output.getvalue())

            self.assertEqual(history_out["faction"], "alliance")
            self.assertEqual(history_out["house"], 119)
            self.assertEqual(set(history_out["items"]), {"14047", "3404"})
            self.assertNotIn("99999", history_out["items"])


class SecurityTests(unittest.TestCase):
    """Regressions for the pentest findings (DOM XSS, CSV injection, headers)."""

    TEMPLATE = (ROOT / "dashboard_template.html").read_text(encoding="utf-8")

    def test_url_builders_validate_api_fields(self):
        self.assertRegex(
            self.TEMPLATE,
            r"const ICON_URL = ic => \(typeof ic === 'string' && /\^\[a-zA-Z0-9_-\]\+\$/i\.test\(ic\)\)",
        )
        self.assertIn("Number.isInteger(id) && id > 0", self.TEMPLATE)
        # No call site may interpolate ICON_URL directly into a src= attribute.
        self.assertNotRegex(self.TEMPLATE, r'src="\$\{ICON_URL\(')

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_icon_and_item_url_builders_reject_malicious_input(self):
        lines = re.findall(r"^const (?:ITEM|ICON)_URL = .*$", self.TEMPLATE, re.M)
        self.assertEqual(len(lines), 2)
        script = "\n".join(lines) + """
console.log(JSON.stringify({
  goodIcon: ICON_URL('inv_polearm_2h_artifactwarhammersend_d_01'),
  badIcon: ICON_URL('x" onerror="alert(1)'),
  nullIcon: ICON_URL(null),
  goodItem: ITEM_URL(14047),
  badItem: ITEM_URL('14047<script>'),
  negItem: ITEM_URL(-5),
}));
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        r = json.loads(out.stdout)
        self.assertEqual(r["goodIcon"], "https://wow.zamimg.com/images/wow/icons/small/inv_polearm_2h_artifactwarhammersend_d_01.jpg")
        self.assertEqual(r["badIcon"], "")
        self.assertEqual(r["nullIcon"], "")
        self.assertEqual(r["goodItem"], "https://umbralmarket.com/forever/item/14047")
        self.assertEqual(r["badItem"], "#")
        self.assertEqual(r["negItem"], "#")

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_csv_cell_neutralizes_formula_prefixes(self):
        m = re.search(r"function csvCell\(v\)\{.*?\n\}", self.TEMPLATE, re.S)
        self.assertIsNotNone(m, "csvCell function not found in template")
        script = m.group(0) + """
const cases = ['=1+1', '+cmd', '-2+cmd', '@SUM(A1)', 'a,b', 'has"quote', 'plain', ''];
console.log(JSON.stringify(cases.map(csvCell)));
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        result = json.loads(out.stdout)
        self.assertEqual(result[0], "'=1+1")
        self.assertEqual(result[1], "'+cmd")
        self.assertEqual(result[2], "'-2+cmd")
        self.assertEqual(result[3], "'@SUM(A1)")
        self.assertEqual(result[4], '"a,b"')
        self.assertEqual(result[5], '"has""quote"')
        self.assertEqual(result[6], "plain")
        self.assertEqual(result[7], "")

    def test_security_headers_file(self):
        headers = (ROOT / "_headers").read_text(encoding="utf-8")
        self.assertIn("/*", headers)
        self.assertIn("Content-Security-Policy:", headers)
        self.assertIn("frame-ancestors 'none'", headers)
        self.assertIn("connect-src 'self' https://umbralmarket.com", headers)
        self.assertIn("img-src 'self' https://wow.zamimg.com", headers)
        self.assertIn("script-src 'self' 'unsafe-inline'", headers)
        self.assertIn("object-src 'none'", headers)
        self.assertIn("X-Frame-Options: DENY", headers)
        self.assertIn("X-Content-Type-Options: nosniff", headers)
        self.assertIn("Strict-Transport-Security: max-age=31536000", headers)
        self.assertIn("Permissions-Policy:", headers)
        self.assertIn("Referrer-Policy:", headers)

    def test_deploy_bundle_includes_headers_and_history_file(self):
        deploy = (ROOT / "scripts" / "deploy.ps1").read_text(encoding="utf-8")
        self.assertIn("_headers", deploy)
        self.assertIn("price_history.json", deploy)
        wf = (ROOT / ".github" / "workflows" / "refresh.yml").read_text(encoding="utf-8")
        self.assertIn("_headers", wf)
        self.assertIn("price_history.json", wf)


class FarmingGuideTests(unittest.TestCase):
    """Per-item farming guide modal (🎯 guide): markup, wiring, and ranking logic."""

    TEMPLATE = (ROOT / "dashboard_template.html").read_text(encoding="utf-8")

    def test_guide_ui_wired(self):
        tpl = self.TEMPLATE
        self.assertIn('id="guideOverlay"', tpl)
        self.assertIn('id="guideBody"', tpl)
        self.assertIn("function openFarmingGuide(itemId)", tpl)
        self.assertIn("function farmingGuideRows(itemId)", tpl)
        self.assertIn("function closeFarmingGuide()", tpl)
        # trigger buttons in the item panel and the per-mob breakdown table
        self.assertIn('data-guide="${a.id}"', tpl)
        self.assertIn('data-guide="${p.id}"', tpl)
        # star sync inside the guide reuses farming-plan favorites
        self.assertIn("data-guidefav", tpl)
        # Esc closes the guide; overlay click-away closes it
        self.assertIn("e.key === 'Escape'", tpl)
        self.assertIn("closeFarmingGuide()", tpl)
        # built artifacts ship the feature too
        dash = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("function openFarmingGuide(itemId)", dash)
        self.assertIn('id="guideOverlay"', dash)
        index = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("function openFarmingGuide(itemId)", index)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_farming_guide_rows_ranking(self):
        m = re.search(r"function farmingGuideRows\(itemId\)\{.*?\n\}", self.TEMPLATE, re.S)
        self.assertIsNotNone(m, "farmingGuideRows not found in template")
        script = """
const SNAPSHOT = {farms:[
  {id:'z1', zone:'Zone One', mobs:[
    {name:'Mob A', lvl:'55-56', spawns:40, coin:10, wowhead:'https://x/npc=1',
     drops:[{id:14047, name:'Runecloth', rate:0.3, qty:2}]},
    {name:'Mob B', lvl:'50-52', spawns:5, coin:0, wowhead:'',
     drops:[{id:14047, name:'Runecloth', rate:0.2, qty:1}, {id:999, name:'Other', rate:0.5, qty:1}]}
  ]},
  {id:'z2', zone:'Zone Two', mobs:[
    {name:'Mob C', lvl:'57-58', spawns:16, coin:0, wowhead:'',
     drops:[{id:14047, name:'Runecloth', rate:0.35, qty:2}]}
  ]}
]};
const state = {kph:250, autoKph:false};
const PRICES = {items:{'14047':{mkt:1000, sold_per_day:200}}};
function priceMap(){ return PRICES.items; }
function density(spawns){
  if (spawns == null) return {label:'?', cls:'unknown', title:'x', kph:200};
  if (spawns >= 40) return {label:'dense', cls:'dense', title:'x', kph:380};
  if (spawns >= 15) return {label:'medium', cls:'medium', title:'x', kph:250};
  return {label:'sparse', cls:'sparse', title:'x', kph:150};
}
function unitPrice(it){
  if (!it) return null;
  let base = (it.mkt != null) ? it.mkt : (it.med != null ? it.med : it.avg_sale);
  if (base == null) return null;
  return Math.round(base * 0.95);
}
""" + m.group(0) + """
const fixed = farmingGuideRows(14047).map(x => ({mob:x.mob.name, perH:x.perH, gph:x.gph, zone:x.farm.zone, pressure:x.pressure}));
state.autoKph = true;
const auto = farmingGuideRows(14047).map(x => ({mob:x.mob.name, kph:x.kph, perH:x.perH}));
console.log(JSON.stringify({fixed, auto, missing:farmingGuideRows(555).length}));
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        r = json.loads(out.stdout)
        # fixed 250 kph: C 0.35*2*250=175 > A 0.3*2*250=150 > B 0.2*1*250=50
        self.assertEqual([x["mob"] for x in r["fixed"]], ["Mob C", "Mob A", "Mob B"])
        self.assertAlmostEqual(r["fixed"][0]["perH"], 175)
        self.assertAlmostEqual(r["fixed"][0]["gph"], 175 * 950 / 10000)
        self.assertAlmostEqual(r["fixed"][0]["pressure"], 175 / 200 * 100)
        self.assertEqual(r["fixed"][0]["zone"], "Zone Two")
        self.assertEqual(r["missing"], 0)
        # auto density kph: A dense(380) 0.3*2*380=228 > C medium(250) 175 > B sparse(150) 30
        self.assertEqual([x["mob"] for x in r["auto"]], ["Mob A", "Mob C", "Mob B"])
        self.assertEqual([x["kph"] for x in r["auto"]], [380, 250, 150])


class RankFilterTests(unittest.TestCase):
    """Filter the mob table by its # column (table number) via the search box."""

    TEMPLATE = (ROOT / "dashboard_template.html").read_text(encoding="utf-8")

    def _node(self, script):
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def _extract(self, pattern):
        m = re.search(pattern, self.TEMPLATE, re.S)
        self.assertIsNotNone(m, "template function not found: " + pattern)
        return m.group(0)

    def test_rank_filter_ui_wired(self):
        tpl = self.TEMPLATE
        self.assertIn("function parseRankFilter(q)", tpl)
        self.assertIn("function viewRows(src)", tpl)
        # search box advertises the syntax
        self.assertIn("mob, zone, drop or #rank", tpl)
        # render and both CSV exports go through viewRows() so exports match the view
        self.assertIn("const {list, byLoot, rankOf} = viewRows(allRows);", tpl)
        self.assertIn("const {list, rankOf} = viewRows();", tpl)
        self.assertIn("const {list} = viewRows();", tpl)
        # rank expressions are excluded from plain text search
        self.assertIn("if (state.q && !parseRankFilter(state.q)){", tpl)
        # built artifacts ship the feature too
        for name in ("dashboard.html", "index.html"):
            built = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("function parseRankFilter(q)", built, name)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_parse_rank_filter(self):
        fn = self._extract(r"function parseRankFilter\(q\)\{.*?\n\}")
        script = fn + """
const cases = ['#5', '5', '#1-3', '3,7,9', '#1-2,5', '#10-8', '#1\\u20133', '# 5',
               '#', '0', 'runecloth', '#5-abc', '5 - 8', '#1-2000', '55-56'];
console.log(JSON.stringify(cases.map(q => {
  const s = parseRankFilter(q);
  return s ? Array.from(s).sort((a, b) => a - b) : null;
})));
"""
        r = json.loads(self._node(script))
        self.assertEqual(r[0], [5])            # '#5'
        self.assertEqual(r[1], [5])            # bare '5' works too
        self.assertEqual(r[2], [1, 2, 3])      # range
        self.assertEqual(r[3], [3, 7, 9])      # list
        self.assertEqual(r[4], [1, 2, 5])      # range + list mix
        self.assertEqual(r[5], [8, 9, 10])     # reversed range is swapped
        self.assertEqual(r[6], [1, 2, 3])      # en-dash range
        self.assertEqual(r[7], [5])            # space after '#'
        self.assertIsNone(r[8])                # bare '#' → text search
        self.assertIsNone(r[9])                # rank 0 doesn't exist → text search
        self.assertIsNone(r[10])               # plain text
        self.assertIsNone(r[11])               # partial garbage → text search
        self.assertIsNone(r[12])               # spaced range → text search
        self.assertIsNone(r[13])               # huge range capped → text search
        self.assertEqual(r[14], [55, 56])      # valid expression even if past the table

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_view_rows_rank_filtering(self):
        parts = [
            self._extract(r"function matches\(r\)\{.*?\n\}"),
            self._extract(r"function sortRows\(list\)\{.*?\n\}"),
            self._extract(r"function parseRankFilter\(q\)\{.*?\n\}"),
            self._extract(r"function viewRows\(src\)\{.*?\n\}"),
        ]
        script = """
function rows(){
  const mk = (id, zone, name, total) => ({farm:{id, zone},
    mob:{name, lvl:'58', spawns:10, drops:[]},
    calc:{total, parts:[], missing:[]}, gph:total/100, kph:100, trend:{}});
  return [mk('z1','Z1','Alpha',100), mk('z1','Z1','Bravo',80),
          mk('z2','Z2','Cyrus',60), mk('z2','Z2','Delta',40)];
}
const state = {zone:'all', q:'', show:'all', sortK:'loot', sortDir:-1, favs:new Set()};
""" + "\n".join(parts) + """
let v = viewRows();
console.log(JSON.stringify({all:v.list.map(r=>r.mob.name), ranks:v.list.map(r=>v.rankOf.get(r))}));
state.q = '#2-3';
v = viewRows();
console.log(JSON.stringify({range:v.list.map(r=>r.mob.name), rangeRanks:v.list.map(r=>v.rankOf.get(r)), byLootLen:v.byLoot.length}));
state.q = '#1'; state.zone = 'z2';
v = viewRows();
console.log(JSON.stringify({zoneRank:v.list.map(r=>r.mob.name)}));
state.q = 'cyr'; state.zone = 'all';
v = viewRows();
console.log(JSON.stringify({text:v.list.map(r=>r.mob.name)}));
state.q = '99';
v = viewRows();
console.log(JSON.stringify({none:v.list.length}));
"""
        lines = [json.loads(x) for x in self._node(script).strip().splitlines()]
        self.assertEqual(lines[0]["all"], ["Alpha", "Bravo", "Cyrus", "Delta"])
        self.assertEqual(lines[0]["ranks"], [1, 2, 3, 4])
        # range keeps the original table numbers and the loot-bar scale stays the
        # broader (pre-rank-filter) view
        self.assertEqual(lines[1]["range"], ["Bravo", "Cyrus"])
        self.assertEqual(lines[1]["rangeRanks"], [2, 3])
        self.assertEqual(lines[1]["byLootLen"], 4)
        # ranks are recomputed inside the zone filter
        self.assertEqual(lines[2]["zoneRank"], ["Cyrus"])
        # non-numeric queries still text-search
        self.assertEqual(lines[3]["text"], ["Cyrus"])
        # a rank past the table shows nothing
        self.assertEqual(lines[4]["none"], 0)


if __name__ == "__main__":
    unittest.main()