"""End-to-end tests: generate samples, then exercise the HTTP contract."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

TMP = Path(tempfile.mkdtemp(prefix="chartaudit-test-"))
from backend import config, pipeline, samplegen, security  # noqa: E402
from backend.app import create_app  # noqa: E402


def wait_done(client, audit_id, timeout=90):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get("/api/audits/%s" % audit_id)
        last = resp.get_json()
        if last["status"] in ("completed", "awaiting_review", "failed"):
            return last
        time.sleep(0.15)
    raise AssertionError("audit %s did not finish: %s" % (audit_id, last))


class ChartAuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # This suite can also run via unittest without the pytest session fixture.
        data = TMP / "data"
        cls.enterClassContext(mock.patch.multiple(
            config, DATA_DIR=data, AUDITS_DIR=data / "audits", DB_PATH=data / "chartaudit.sqlite3",
            MASTER_KEY_PATH=data / "master.key", ADMIN_TOKEN_PATH=data / "admin-token"))
        cls.enterClassContext(mock.patch.multiple(security, _MASTER=None, _FERNET=None, _ADMIN_CACHE=None))
        cls.enterClassContext(mock.patch.dict(os.environ, {"CHARTAUDIT_ADMIN_TOKEN": "test-admin-token"}))
        os.environ.pop("CHARTAUDIT_AI_KEY", None)
        cls.app = create_app()
        cls.app.testing = True
        cls.client = cls.app.test_client()

    def upload(self, kind, source="xlsx", rows=None, mode="manual"):
        pdf = TMP / ("%s.pdf" % kind)
        samplegen.build_sample(pdf, kind)
        data = {"pdf": (open(pdf, "rb"), "paper.pdf"), "mode": mode}
        if source:
            src = TMP / ("%s.%s" % (kind, "csv" if source == "csv" else "xlsx"))
            use_rows = rows if rows is not None else samplegen.SHEET_ROWS
            if source == "csv":
                samplegen.write_csv(src, use_rows)
            else:
                samplegen.write_xlsx(src, use_rows)
            data["source"] = (open(src, "rb"), src.name)
        resp = self.client.post("/api/audits", data=data,
                                content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True))
        return wait_done(self.client, resp.get_json()["id"])

    def start_demo(self, case):
        resp = self.client.post("/api/demo?case=%s" % case)
        self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True))
        queued = resp.get_json()
        self.assertEqual(queued["status"], "queued")
        return wait_done(self.client, queued["id"], timeout=240)

    # ------------------------------------------------------------------ api
    def test_health(self):
        resp = self.client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "ok")

    def test_providers_flow(self):
        listing = self.client.get("/api/providers").get_json()
        self.assertIn("providers", listing)
        self.assertEqual(listing["default_id"], "ecloud")
        ecloud = [p for p in listing["providers"] if p["id"] == "ecloud"][0]
        self.assertEqual(ecloud["base_url"], "https://zhenze-huhehaote.cmecloud.cn/v1")
        self.assertEqual(ecloud["model"], "deepseek-v4.1-flash")
        self.assertFalse(ecloud["has_key"])
        self.assertNotIn("api_key", json.dumps(listing))

        bad = self.client.post("/api/providers", json={"name": "x"})
        self.assertEqual(bad.status_code, 401)

        unsafe = self.client.post(
            "/api/providers",
            json={"name": "x", "base_url": "http://127.0.0.1:9/v1", "model": "m",
                  "api_key": "k"},
            headers={"X-Admin-Token": "test-admin-token"})
        self.assertEqual(unsafe.status_code, 400)

        created = self.client.post(
            "/api/providers",
            json={"name": "demo", "base_url": "https://example.com/v1",
                  "model": "demo-model", "api_key": "secret-key-value"},
            headers={"X-Admin-Token": "test-admin-token"})
        self.assertEqual(created.status_code, 201, created.get_data(as_text=True))
        provider = created.get_json()["provider"]
        self.assertTrue(provider["has_key"])
        self.assertNotIn("secret-key-value", created.get_data(as_text=True))

        # the key must not be readable from the database file either
        db_path = config.DB_PATH
        for candidate in (db_path, db_path.with_name(db_path.name + "-wal")):
            if candidate.is_file():
                self.assertNotIn(b"secret-key-value", candidate.read_bytes())
        self.assertTrue(config.MASTER_KEY_PATH.is_file())

        deleted = self.client.delete("/api/providers/%s" % provider["id"],
                                     headers={"X-Admin-Token": "test-admin-token"})
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(
            self.client.delete("/api/providers/%s" % provider["id"],
                               headers={"X-Admin-Token": "test-admin-token"}).status_code, 404)
        self.assertEqual(
            self.client.delete("/api/providers/ecloud",
                               headers={"X-Admin-Token": "test-admin-token"}).status_code, 400)

    @mock.patch.dict(os.environ, {"CHARTAUDIT_CODEX_CLI": "1"})
    def test_codex_session_rejects_mutations_before_accessing_sqlite(self):
        from backend import db, providers

        self.assertEqual(providers.get_config("codex-session")["id"], "codex-session")
        with mock.patch.object(db, "connect", side_effect=AssertionError("unexpected database access")):
            with self.assertRaisesRegex(providers.ProviderError, "^预配置供应商不能删除$"):
                providers.delete_provider("codex-session")
            with self.assertRaisesRegex(providers.ProviderError, "^请在本地环境配置中修改此供应商$"):
                providers.update_provider("codex-session", {"name": "changed"})

    def test_rejects_non_pdf(self):
        data = {"pdf": (io.BytesIO(b"not a pdf"), "a.pdf")}
        resp = self.client.post("/api/audits", data=data,
                                content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("error", resp.get_json())

    def test_unknown_audit(self):
        resp = self.client.get("/api/audits/nope")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("error", resp.get_json())

    # -------------------------------------------------------------- samples
    def test_pass_case(self):
        audit = self.upload("pass")
        self.assertEqual(audit["status"], "completed", audit.get("error"))
        self.assertEqual(audit["pdf_name"], "paper.pdf")
        self.assertIsNotNone(audit["source_name"])
        statuses = {f["status"] for f in audit["findings"]}
        self.assertIn("pass", statuses)
        self.assertFalse([f for f in audit["findings"] if f["status"] == "fail"])
        for finding in audit["findings"]:
            for ref in finding["pdf"]:
                self.assertGreaterEqual(ref["page"], 1)
                self.assertEqual(len(ref["rect"]), 4)
                for v in ref["rect"]:
                    self.assertGreaterEqual(v, 0.0)
                    self.assertLessEqual(v, 1.0)
        events = audit["events"]
        self.assertTrue(any(e["actor"] == "program" for e in events))
        self.assertTrue(any(e["actor"] == "human" for e in events))
        ids = [e["id"] for e in events]
        self.assertEqual(len(ids), len(set(ids)))

    def test_unit_mismatch(self):
        # the chart plots 600/850/700 with an axis labelled "s", while the
        # source column is in milliseconds: the legal drawing would be 0.6/0.85/0.7
        rows = [["group", "time (ms)"], ["A", 600], ["B", 850], ["C", 700]]
        audit = self.upload("unit", rows=rows)
        self.assertEqual(audit["status"] in ("completed", "awaiting_review"), True)
        unit_findings = [f for f in audit["findings"] if f["kind"] == "unit"]
        self.assertTrue(unit_findings, [f["title"] for f in audit["findings"]])
        failed = [f for f in unit_findings if f["status"] == "fail"]
        self.assertTrue(failed, [f["summary"] for f in unit_findings])
        finding = failed[0]
        self.assertTrue(finding["pdf"])
        self.assertTrue(finding["source"])
        self.assertRegex(finding["source"][0]["range"], r"^[A-Z]+[0-9]+(:[A-Z]+[0-9]+)?$")
        self.assertEqual(finding["source"][0]["sheet"], "Results")

    def test_missing_series(self):
        rows = [["group", "accuracy (%)"], ["A", 60], ["B", 85], ["C", 70]]
        audit = self.upload("missing", rows=rows)
        missing = [f for f in audit["findings"] if f["kind"] == "missing_series"]
        self.assertTrue(missing, [f["title"] for f in audit["findings"]])

    def test_direction_conflict(self):
        audit = self.upload("direction")
        text_findings = [f for f in audit["findings"] if f["kind"] == "text_chart"]
        self.assertTrue(text_findings)
        self.assertTrue(any(f["status"] == "fail" for f in text_findings),
                        [f["summary"] for f in text_findings])
        fail = [f for f in text_findings if f["status"] == "fail"][0]
        self.assertTrue(any(ref.get("line") for ref in fail["pdf"]))

    def test_source_mismatch(self):
        rows = [["group", "accuracy (%)"], ["A", 60], ["B", 75], ["C", 70]]
        audit = self.upload("value_mismatch", rows=rows)
        value_findings = [f for f in audit["findings"] if f["kind"] == "value"]
        self.assertTrue(value_findings)
        self.assertTrue(any(f["status"] == "fail" for f in value_findings),
                        [f["summary"] for f in value_findings])
        fail = [f for f in value_findings if f["status"] == "fail"][0]
        self.assertTrue(fail["source"])
        self.assertRegex(fail["source"][0]["range"], r"^[A-Z]+[0-9]+(:[A-Z]+[0-9]+)?$")

    def test_no_source(self):
        audit = self.upload("no_source", source=None)
        self.assertTrue(any(f["kind"] == "no_source" and f["status"] == "no_source"
                            for f in audit["findings"]))
        resp = self.client.get("/api/audits/%s/source" % audit["id"])
        self.assertEqual(resp.get_json(), {"sheets": []})

    def test_architecture(self):
        audit = self.upload("architecture", source=None)
        self.assertTrue(audit["findings"])
        kinds = {f["kind"] for f in audit["findings"]}
        self.assertIn("structure", kinds)

    def test_resolve_flow(self):
        audit = self.upload("direction")
        review = [f for f in audit["findings"] if f["status"] == "review"]
        target = review[0] if review else audit["findings"][0]
        resp = self.client.post("/api/audits/%s/resolve" % audit["id"],
                                json={"finding_id": target["id"],
                                      "action": "human",
                                      "choice": (target.get("options") or [{}])[0].get("id")})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertIn("finding", body)
        self.assertIn("resolution", body["finding"])
        refreshed = self.client.get("/api/audits/%s" % audit["id"]).get_json()
        found = [f for f in refreshed["findings"] if f["id"] == target["id"]][0]
        self.assertEqual(found["resolution"]["action"], "human")
        self.assertTrue(any(e["actor"] == "human" and e["finding_id"] == target["id"]
                            for e in refreshed["events"]))

        bad = self.client.post("/api/audits/%s/resolve" % audit["id"],
                               json={"finding_id": target["id"], "action": "nope"})
        self.assertEqual(bad.status_code, 400)
        missing = self.client.post("/api/audits/%s/resolve" % audit["id"],
                                   json={"finding_id": "f999", "action": "human"})
        self.assertEqual(missing.status_code, 404)

    def test_source_endpoint_preserves_cells(self):
        audit = self.upload("pass")
        resp = self.client.get("/api/audits/%s/source" % audit["id"])
        sheets = resp.get_json()["sheets"]
        self.assertEqual(len(sheets), 1)
        self.assertEqual(sheets[0]["name"], "Results")
        self.assertEqual(sheets[0]["rows"][0], ["group", "accuracy (%)"])
        self.assertEqual(sheets[0]["rows"][2], ["B", 85])

    def test_pdf_endpoint(self):
        audit = self.upload("pass")
        resp = self.client.get("/api/audits/%s/pdf" % audit["id"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "application/pdf")
        self.assertTrue(resp.data.startswith(b"%PDF-"))

    def test_spa_fallback(self):
        resp = self.client.get("/some/client/route")
        self.assertEqual(resp.status_code, 200)
        api = self.client.get("/api/definitely-not-there")
        self.assertEqual(api.status_code, 404)
        self.assertIn("error", api.get_json())


    def test_repeated_uploads_have_unique_event_ids(self):
        first = self.upload("pass")
        second = self.upload("pass")
        ids = [e["id"] for e in first["events"] + second["events"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(second["findings"]), len(first["findings"]))

    def test_real_paper_figure2_subchart(self):
        """The open-access eLife pair: read sub-chart 2B T60 from the graphics."""
        paper = BASE / "论文" / "Rudgalvyte-et-al-eLife-103497.pdf"
        source = BASE / "论文" / "elife-103497-fig2-data1.xlsx"
        if not paper.is_file() or not source.is_file():
            self.skipTest("sample paper not present")
        with open(paper, "rb") as fh_pdf, open(source, "rb") as fh_src:
            resp = self.client.post(
                "/api/audits",
                data={"pdf": (fh_pdf, paper.name), "source": (fh_src, source.name),
                      "mode": "manual"},
                content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True))
        audit = wait_done(self.client, resp.get_json()["id"], timeout=180)
        self.assertIn(audit["status"], ("completed", "awaiting_review"),
                      audit.get("error"))
        # Uploads are never narrowed to the demo scope; only the demo route is.
        self.assertIsNone(audit["demo"])
        self.assertIsNone(audit["demo_scope"])

        values = [f for f in audit["findings"] if f["kind"] == "value"]
        self.assertTrue(values, [f["title"] for f in audit["findings"]])
        finding = values[0]
        self.assertEqual(finding["status"], "pass", finding["summary"])
        details = finding["details"]
        self.assertAlmostEqual(details["source_value"], 80.2895, places=3)
        self.assertEqual(details["source_n"], 106)
        self.assertEqual(details["source_range"], "P4:P109")
        # normalised page coordinates for the grey T60 bar of panel B
        self.assertTrue(0.30 <= details["bar_rect_normalized"][0] <= 0.38)
        self.assertTrue(0.30 <= details["bar_rect_normalized"][1] <= 0.38)
        self.assertTrue(0.33 <= details["bar_rect_normalized"][2] <= 0.38)
        self.assertTrue(0.41 <= details["bar_rect_normalized"][3] <= 0.46)
        self.assertIsNotNone(details["pixel_value"])
        self.assertLess(abs(details["pixel_value"] - details["vector_value"]), 3.0)

        for item in audit["findings"]:
            item_details = item.get("details") or {}
            for name in item_details.get("expected") or []:
                self.assertNotRegex(str(name), r"^n\s*=")
        composites = [f for f in audit["findings"] if f["kind"] == "composite"]
        self.assertTrue(composites, "expected composite figures to be reported")
        for item in composites:
            self.assertEqual(item["status"], "review")
            self.assertGreaterEqual(len(item["pdf"]), 2)

    def test_mapping_can_be_supplied_per_upload(self):
        from backend import profiles

        profile = dict(profiles.BUILTIN[0])
        profile["pdf_sha256"] = None
        profile["figure_number"] = "1"
        profile["page"] = 1
        profile["roi"] = [0.18, 0.11, 0.80, 0.42]
        profile["axis_tick_values"] = [100, 80, 60, 40, 20, 0]
        profile["bar_index"] = 1
        profile["group"] = "B"
        profile["sheet"] = "Results"
        profile["column"] = "B"
        profile["rows"] = [3, 3]
        profile["unit"] = "%"

        pdf = TMP / "mapped.pdf"
        samplegen.build_sample(pdf, "pass")
        src = TMP / "mapped.xlsx"
        samplegen.write_xlsx(src, samplegen.SHEET_ROWS)
        with open(pdf, "rb") as fh_pdf, open(src, "rb") as fh_src:
            resp = self.client.post(
                "/api/audits",
                data={"pdf": (fh_pdf, pdf.name), "source": (fh_src, src.name),
                      "mode": "manual", "mapping": json.dumps([profile])},
                content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True))
        audit = wait_done(self.client, resp.get_json()["id"])
        values = [f for f in audit["findings"] if f["kind"] == "value"]
        self.assertTrue(values, [f["title"] for f in audit["findings"]])

    def test_bad_mapping_is_rejected(self):
        pdf = TMP / "badmap.pdf"
        samplegen.build_sample(pdf, "pass")
        with open(pdf, "rb") as fh:
            resp = self.client.post(
                "/api/audits",
                data={"pdf": (fh, pdf.name), "mode": "manual",
                      "mapping": json.dumps([{"roi": [1, 2, 3, 4]}])},
                content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("error", resp.get_json())

    def test_ai_resolve_without_key_is_recorded(self):
        audit = self.upload("pass")
        target = audit["findings"][0]
        resp = self.client.post("/api/audits/%s/resolve" % audit["id"],
                                json={"finding_id": target["id"], "action": "ai"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertFalse(body["ai"]["ok"])
        refreshed = self.client.get("/api/audits/%s" % audit["id"]).get_json()
        self.assertTrue(any(e["actor"] == "ai" and e["finding_id"] == target["id"]
                            for e in refreshed["events"]))

    # ------------------------------------------------------------- demo cases
    def test_demo_complete_scope_passes(self):
        audit = self.start_demo("complete")
        self.assertEqual(audit["status"], "completed", audit.get("error"))
        self.assertEqual(audit["demo"], "complete")
        self.assertEqual(audit["demo_scope"], {"page": 6, "figure": "2"})
        self.assertEqual(len(audit["findings"]), 1,
                         [f["title"] for f in audit["findings"]])
        finding = audit["findings"][0]
        self.assertEqual(finding["kind"], "value")
        self.assertEqual(finding["status"], "pass", finding["summary"])
        details = finding["details"]
        self.assertEqual(details["source_range"], "P4:P109")
        self.assertEqual(details["source_n"], 106)
        self.assertAlmostEqual(details["source_value"], 80.2895, places=3)
        for ref in finding["pdf"]:
            self.assertEqual(ref["page"], 6)
        self.assertEqual(finding["source"][0]["sheet"], "Figure 2a")
        self.assertEqual(finding["source"][0]["range"], "P4:P109")
        # the route and the pipeline must not both enqueue the same scope event
        scope_events = [e for e in audit["events"] if e["title"] == "演示范围已收窄"]
        self.assertEqual(len(scope_events), 1, [e["title"] for e in audit["events"]])

    def test_demo_incomplete_gap_stays_review(self):
        audit = self.start_demo("incomplete")
        self.assertEqual(audit["status"], "awaiting_review", audit.get("error"))
        self.assertEqual(audit["demo"], "incomplete")
        self.assertEqual(audit["demo_scope"], {"page": 6, "figure": "2"})
        gaps = [f for f in audit["findings"]
                if (f.get("details") or {}).get("demo_gap") == "incomplete"]
        self.assertEqual(len(gaps), 1, [f["title"] for f in audit["findings"]])
        gap = gaps[0]
        self.assertEqual(gap["status"], "review")
        self.assertEqual(gap["kind"], "missing_data")
        details = gap["details"]
        self.assertFalse(details["values_read"])
        self.assertEqual(details["blank_cells"], 23)
        self.assertEqual(details["blank_runs"][0]["range"], "P30:P52")
        self.assertEqual(details["source_rows"], [4, 109])
        self.assertEqual(gap["pdf"][0]["page"], 6)
        self.assertEqual(gap["source"][0]["sheet"], "Figure 2a")
        self.assertEqual(gap["source"][0]["range"], "P30:P52")
        # the missing bar must not produce a numeric reading anywhere
        self.assertNotIn("source_value", details)
        self.assertNotIn("pixel_value", details)
        self.assertNotRegex(gap["summary"], r"\d+\.\d+")
        self.assertFalse(any(f["status"] in ("pass", "fail") for f in audit["findings"]))
        self.assertEqual({f["status"] for f in audit["findings"]}, {"review"})

        sheets = self.client.get("/api/audits/%s/source" % audit["id"]).get_json()["sheets"]
        self.assertEqual([s["name"] for s in sheets],
                         ["Figure 2a", "Figure 2b", "Figure 2c"])
        sheet = sheets[0]
        blank_rows = []
        for row in range(4, 110):
            values = sheet["rows"][row - 1]
            value = values[15] if len(values) > 15 else None
            if value is None or (isinstance(value, str) and not value.strip()):
                blank_rows.append(row)
        self.assertEqual(blank_rows, list(range(30, 53)))

    def test_demo_gap_ai_is_clickable_without_inventing_value(self):
        audit = self.start_demo("incomplete")
        gap = [f for f in audit["findings"]
               if (f.get("details") or {}).get("demo_gap") == "incomplete"][0]
        original_options = [o["id"] for o in gap["options"]]
        original_summary = gap["summary"]
        original_details = json.dumps(gap["details"], sort_keys=True, ensure_ascii=False)

        # Without a key the click is still handled, recorded, and leaves review.
        with mock.patch.dict(os.environ, {"CHARTAUDIT_AI_KEY": ""}):
            resp = self.client.post(
                "/api/audits/%s/resolve" % audit["id"],
                json={"finding_id": gap["id"], "action": "ai"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertFalse(resp.get_json()["ai"]["ok"])
        refreshed = self.client.get("/api/audits/%s" % audit["id"]).get_json()
        gap2 = [f for f in refreshed["findings"] if f["id"] == gap["id"]][0]
        self.assertEqual(gap2["status"], "review")
        self.assertNotIn("resolution", gap2)
        self.assertTrue(any(e["actor"] == "ai" and e["finding_id"] == gap["id"]
                            for e in refreshed["events"]))

        # A model that tries to invent the missing number must be refused.
        def fake_guess(*args, **kwargs):
            return {"ok": True,
                    "content": json.dumps({"choice": "80.29",
                                           "reason": "缺口附近柱高约 80",
                                           "evidence": "缺口处"},
                                          ensure_ascii=False),
                    "error": None, "model": "fake-model"}

        with mock.patch.dict(os.environ, {"CHARTAUDIT_AI_KEY": "test-key"}), \
                mock.patch.object(pipeline.pdfdoc, "load_document",
                                  side_effect=RuntimeError("skip OCR")), \
                mock.patch.object(pipeline.ai, "chat", side_effect=fake_guess):
            resp = self.client.post(
                "/api/audits/%s/resolve" % audit["id"],
                json={"finding_id": gap["id"], "action": "ai"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertFalse(body["ai"]["ok"])
        self.assertIn("缺失", body["ai"]["error"])
        refreshed = self.client.get("/api/audits/%s" % audit["id"]).get_json()
        gap3 = [f for f in refreshed["findings"] if f["id"] == gap["id"]][0]
        self.assertEqual(gap3["status"], "review")
        self.assertNotIn("resolution", gap3)
        self.assertNotIn("ai_suggestion", gap3)
        self.assertEqual([o["id"] for o in gap3["options"]], original_options)
        self.assertEqual(gap3["summary"], original_summary)
        self.assertEqual(json.dumps(gap3["details"], sort_keys=True, ensure_ascii=False),
                         original_details)
        self.assertNotIn("80.29", json.dumps(gap3, ensure_ascii=False))
        self.assertTrue(any(e["title"] == "AI 建议包含推测值，已拒绝"
                            for e in refreshed["events"]))

        # A provider may return only the exact candidate ID as plain text.
        def fake_pick(*args, **kwargs):
            return {"ok": True,
                    "content": "confirm_gap",
                    "error": None, "model": "fake-model"}

        with mock.patch.dict(os.environ, {"CHARTAUDIT_AI_KEY": "test-key"}), \
                mock.patch.object(pipeline.pdfdoc, "load_document",
                                  side_effect=RuntimeError("skip OCR")), \
                mock.patch.object(pipeline.ai, "chat", side_effect=fake_pick):
            resp = self.client.post(
                "/api/audits/%s/resolve" % audit["id"],
                json={"finding_id": gap["id"], "action": "ai"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertTrue(resp.get_json()["ai"]["ok"])
        refreshed = self.client.get("/api/audits/%s" % audit["id"]).get_json()
        gap4 = [f for f in refreshed["findings"] if f["id"] == gap["id"]][0]
        self.assertEqual(gap4["status"], "review")
        self.assertNotIn("resolution", gap4)
        self.assertEqual(gap4["ai_suggestion"]["choice"], "confirm_gap")
        self.assertFalse(gap4["ai_suggestion"]["adopted"])
        self.assertEqual(gap4["summary"], original_summary)
        self.assertEqual(refreshed["status"], "awaiting_review")

    def test_demo_downloads(self):
        expected = {
            ("complete", "xlsx"): (b"PK\x03\x04",
                                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ("incomplete", "xlsx"): (b"PK\x03\x04",
                                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ("incomplete", "pdf"): (b"%PDF-", "application/pdf"),
        }
        for (case, kind), (magic, mimetype) in expected.items():
            resp = self.client.get("/api/demo/%s/%s" % (case, kind))
            self.assertEqual(resp.status_code, 200, (case, kind))
            self.assertTrue(resp.data.startswith(magic), (case, kind))
            self.assertEqual(resp.mimetype, mimetype, (case, kind))
            disposition = resp.headers.get("Content-Disposition", "")
            self.assertIn("attachment", disposition)
            self.assertIn("filename", disposition)

        # The workbook download must not depend on the original paper existing.
        with mock.patch.dict(os.environ,
                             {"CHARTAUDIT_DEMO_PDF": str(TMP / "missing-paper.pdf")}):
            resp = self.client.get("/api/demo/complete/xlsx")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data.startswith(b"PK\x03\x04"))

        for path in ("/api/demo/complete/pdf", "/api/demo/unknown/xlsx",
                     "/api/demo/complete/exe"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_demo_legacy_cases_remain_compatible(self):
        original = self.start_demo("original")
        self.assertEqual(original["demo"], "original")
        self.assertIsNone(original["demo_scope"])
        self.assertGreater(len(original["findings"]), 1)
        value = [f for f in original["findings"] if f["kind"] == "value"][0]
        self.assertEqual(value["status"], "pass", value["summary"])
        self.assertEqual(value["details"]["source_range"], "P4:P109")
        self.assertEqual(value["details"]["source_n"], 106)
        self.assertEqual(value["pdf"][0]["page"], 6)
        self.assertTrue(any(f["kind"] == "composite" for f in original["findings"]))

        mismatch = self.start_demo("source-mismatch")
        self.assertEqual(mismatch["demo"], "source-mismatch")
        self.assertIsNone(mismatch["demo_scope"])
        mvalue = [f for f in mismatch["findings"] if f["kind"] == "value"][0]
        self.assertEqual(mvalue["status"], "fail", mvalue["summary"])
        self.assertEqual(mvalue["details"]["source_range"], "P4:P109")
        self.assertEqual(mvalue["pdf"][0]["page"], 6)

        self.assertEqual(self.client.post("/api/demo?case=nope").status_code, 400)

    def test_demo_endpoint_is_safe(self):
        resp = self.client.post("/api/demo")
        self.assertIn(resp.status_code, (202, 503))
        body = resp.get_json()
        if resp.status_code == 503:
            self.assertIn("error", body)
        else:
            self.assertIn("id", body)
            self.assertEqual(body["status"], "queued")


if __name__ == "__main__":
    unittest.main(verbosity=2)
