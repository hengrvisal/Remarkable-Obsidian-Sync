#!/usr/bin/env python3
"""Offline unit tests for the pure logic in remarkable_sync.py / install_cron.py.

These run on any OS with no reMarkable account, no rmapi, and no cron - they
exercise the deterministic logic (cron composition, frontmatter, path safety,
healthcheck skip behaviour) that the deployment depends on.

Run::

    python -m unittest tests -v
"""

from __future__ import annotations

import unittest

import os
import tempfile
import unittest.mock as mock
from pathlib import Path, PurePosixPath

import install_cron as ic
import ocr
import remarkable_sync as rs


class CronComposeTests(unittest.TestCase):
    def setUp(self):
        self.entry = ("*/30 * * * * cd /home/notvisal/repo && /usr/bin/python3 "
                      "/home/notvisal/repo/remarkable_sync.py >> /home/notvisal/repo/cron.out 2>&1"
                      f"  {ic.MARKER}")

    def test_append_preserves_existing(self):
        existing = "*/15 * * * * /usr/bin/python3 /home/notvisal/backup.py\n0 6 * * * /home/notvisal/m.sh\n"
        out = ic.compose_crontab(existing, self.entry)
        self.assertIn("backup.py", out)
        self.assertIn("m.sh", out)
        self.assertEqual(out.count("remarkable_sync.py"), 1)
        self.assertIn(self.entry, out)

    def test_idempotent(self):
        existing = "0 6 * * * /home/notvisal/m.sh\n"
        once = ic.compose_crontab(existing, self.entry)
        twice = ic.compose_crontab(once, self.entry)
        self.assertEqual(twice.count("remarkable_sync.py"), 1)
        self.assertEqual(twice.count(ic.MARKER), 1)

    def test_updates_in_place(self):
        once = ic.compose_crontab("", self.entry)
        new_entry = self.entry.replace("*/30", "*/60")
        out = ic.compose_crontab(once, new_entry)
        self.assertEqual(out.count("remarkable_sync.py"), 1)
        self.assertIn("*/60", out)
        self.assertNotIn("*/30", out)

    def test_empty_crontab(self):
        out = ic.compose_crontab("", self.entry)
        self.assertEqual(out.count("remarkable_sync.py"), 1)

    def test_detect_schedule_matches_interval_style(self):
        self.assertEqual(ic.detect_schedule("*/15 * * * * x\n", 30), "*/30 * * * *")

    def test_build_entry_is_posix(self):
        entry = ic.build_entry(Path("/home/n/repo"), "/usr/bin/python3",
                               "*/30 * * * *", Path("/home/n/repo/cron.out"))
        self.assertNotIn("\\", entry)
        self.assertTrue(entry.endswith(ic.MARKER))
        self.assertIn("cd /home/n/repo && /usr/bin/python3 /home/n/repo/remarkable_sync.py", entry)


class FrontmatterTests(unittest.TestCase):
    def test_has_all_required_fields(self):
        doc = rs.RemarkableDoc(doc_id="uuid-1", name="My Note", folder="Work/Sub", version="v1")
        fm = rs.build_frontmatter(doc, "2026-06-14T00:00:00+00:00")
        for field in ("title:", "source: remarkable", "synced_at:",
                      "remarkable_path:", "document_id:"):
            self.assertIn(field, fm)
        self.assertIn('"Work/Sub/My Note"', fm)
        self.assertTrue(fm.startswith("---\n") and fm.rstrip().endswith("---"))

    def test_quotes_escape_special_chars(self):
        doc = rs.RemarkableDoc(doc_id='a"b', name='Quote "x"', folder="", version="v")
        fm = rs.build_frontmatter(doc, "t")
        self.assertIn(r'\"', fm)  # quotes escaped


class PathSafetyTests(unittest.TestCase):
    def test_sanitizes_illegal_chars(self):
        self.assertEqual(rs._safe_component('a:b/c*d'), "a_b_c_d")
        self.assertEqual(rs._safe_component('a<b>c|d'), "a_b_c_d")

    def test_empty_becomes_untitled(self):
        self.assertEqual(rs._safe_component("..."), "untitled")

    def test_target_dir_mirrors_folders(self):
        cfg = _fake_cfg(Path("/vault/Raw/ReMarkable"))
        doc = rs.RemarkableDoc(doc_id="i", name="N", folder="A/B", version="v")
        out = rs.target_dir(cfg, doc)
        self.assertEqual(PurePosixPath(out.as_posix()).parts[-2:], ("A", "B"))


class HealthcheckTests(unittest.TestCase):
    def test_unset_is_silent_noop(self):
        # No env var -> returns immediately, never raises, makes no request.
        import os
        old = os.environ.pop(rs.HEALTHCHECK_ENV, None)
        try:
            rs.ping_healthcheck("/start")  # must not raise
            rs.ping_healthcheck(body="x")
        finally:
            if old is not None:
                os.environ[rs.HEALTHCHECK_ENV] = old


class OcrEngineTests(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.pop(ocr.OCR_ENGINE_ENV, None)

    def tearDown(self):
        os.environ.pop(ocr.OCR_ENGINE_ENV, None)
        if self._old is not None:
            os.environ[ocr.OCR_ENGINE_ENV] = self._old

    def test_env_overrides_config(self):
        os.environ[ocr.OCR_ENGINE_ENV] = "gcv"
        self.assertEqual(ocr.resolve_engine("auto"), "gcv")

    def test_config_used_when_no_env(self):
        self.assertEqual(ocr.resolve_engine("tesseract"), "tesseract")
        self.assertEqual(ocr.resolve_engine(None), "auto")

    def test_off_engine_skips(self):
        res = ocr.ocr_pdf(Path("nope.pdf"), engine="off")
        self.assertEqual(res["status"], "skipped")

    def test_auto_skips_when_ocrmypdf_absent(self):
        with mock.patch.object(ocr, "ocrmypdf_available", return_value=False):
            res = ocr.ocr_pdf(Path("nope.pdf"), engine="auto")
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["engine"], "auto")

    def test_explicit_tesseract_skips_when_absent(self):
        with mock.patch.object(ocr, "ocrmypdf_available", return_value=False):
            res = ocr.ocr_pdf(Path("nope.pdf"), engine="tesseract")
        self.assertEqual(res["status"], "skipped")
        self.assertIn("Tesseract", res["detail"])

    def test_tesseract_runs_when_available(self):
        # Mock ocrmypdf as installed; fake subprocess writes the temp output.
        with tempfile.TemporaryDirectory() as d:
            pdf = Path(d) / "note.pdf"
            pdf.write_bytes(b"%PDF-1.4 original")

            def fake_run(cmd, **kw):
                out = Path(cmd[-1])  # last arg is the tmp output path
                out.write_bytes(b"%PDF-1.4 with text layer")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(ocr, "ocrmypdf_available", return_value=True), \
                 mock.patch.object(ocr.subprocess, "run", side_effect=fake_run):
                res = ocr.ocr_pdf(pdf, engine="auto")
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["engine"], "tesseract")
            self.assertEqual(pdf.read_bytes(), b"%PDF-1.4 with text layer")  # replaced in place

    def test_tesseract_failure_is_caught(self):
        with tempfile.TemporaryDirectory() as d:
            pdf = Path(d) / "note.pdf"
            pdf.write_bytes(b"%PDF original")
            with mock.patch.object(ocr, "ocrmypdf_available", return_value=True), \
                 mock.patch.object(ocr.subprocess, "run",
                                   return_value=mock.Mock(returncode=2, stdout="", stderr="boom")):
                res = ocr.ocr_pdf(pdf, engine="auto")
            self.assertEqual(res["status"], "failed")
            self.assertEqual(pdf.read_bytes(), b"%PDF original")  # original untouched

    def test_gcv_skips_without_credentials(self):
        old = os.environ.pop(ocr.GCV_CREDENTIALS_ENV, None)
        try:
            res = ocr.ocr_pdf(Path("x.pdf"), engine="gcv")
            self.assertEqual(res["status"], "skipped")
            self.assertIn(ocr.GCV_CREDENTIALS_ENV, res["detail"])
        finally:
            if old is not None:
                os.environ[ocr.GCV_CREDENTIALS_ENV] = old


def _fake_cfg(vault: Path) -> rs.Config:
    return rs.Config(
        source="local", vault_raw_path=vault, cache_dir=Path("/tmp/c"),
        log_path=Path("/tmp/l.log"), rmapi_binary="rmapi", fixture_dir=None,
    )


if __name__ == "__main__":
    unittest.main(verbosity=2)
