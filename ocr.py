#!/usr/bin/env python3
"""ocr.py - optional OCR for handwritten/annotated PDFs (Phase 3).

Adds a searchable text layer to exported PDFs. Two engines:

* **tesseract** (default, fully offline) via ``ocrmypdf``. Used automatically
  when ``ocrmypdf``/Tesseract are installed. If they are not installed, OCR is
  skipped and the sync still completes end-to-end - OCR is never required.
* **gcv** (optional, higher handwriting accuracy) via Google Cloud Vision,
  enabled only when ``REMARKABLE_SYNC_OCR_ENGINE=gcv`` and
  ``GOOGLE_APPLICATION_CREDENTIALS`` are set and ``google-cloud-vision`` is
  installed. Never required.

Engine selection (highest priority first):
1. ``REMARKABLE_SYNC_OCR_ENGINE`` env var (``auto`` | ``tesseract`` | ``gcv`` | ``off``)
2. ``ocr.engine`` in config.yaml
3. default ``auto`` (= tesseract when available, otherwise skip)

Every function here is best-effort and never raises - a failed OCR must not
break the sync.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("remarkable_sync")

OCR_ENGINE_ENV = "REMARKABLE_SYNC_OCR_ENGINE"
GCV_CREDENTIALS_ENV = "GOOGLE_APPLICATION_CREDENTIALS"
DEFAULT_LANGUAGE = "eng"


def resolve_engine(configured: str | None) -> str:
    """Resolve the OCR engine from the env var, then config, then default."""
    env = os.environ.get(OCR_ENGINE_ENV, "").strip().lower()
    if env:
        return env
    return (configured or "auto").strip().lower()


def ocrmypdf_available() -> bool:
    return shutil.which("ocrmypdf") is not None


def ocr_pdf(pdf_path: Path, language: str = DEFAULT_LANGUAGE, engine: str | None = "auto") -> dict:
    """Add a searchable text layer to ``pdf_path`` (best-effort, never raises).

    Returns a dict ``{"engine", "status", "detail"}`` where status is one of
    ``done`` | ``skipped`` | ``failed``.
    """
    pdf_path = Path(pdf_path)
    engine = resolve_engine(engine)

    if engine in {"off", "none", "false", "disabled"}:
        return _result("off", "skipped", "OCR disabled")

    if engine == "gcv":
        return _ocr_gcv(pdf_path, language)

    # auto / tesseract
    if ocrmypdf_available():
        return _ocr_tesseract(pdf_path, language)
    if engine == "tesseract":
        return _result("tesseract", "skipped", "ocrmypdf/Tesseract not installed")
    return _result("auto", "skipped", "ocrmypdf/Tesseract not installed; OCR skipped")


def _result(engine: str, status: str, detail: str) -> dict:
    return {"engine": engine, "status": status, "detail": detail}


def _ocr_tesseract(pdf_path: Path, language: str) -> dict:
    """Embed a Tesseract text layer in place via ocrmypdf.

    ``--skip-text`` keeps it idempotent: pages that already carry text (e.g. a
    re-run, or a PDF that already had a layer) are left untouched.
    """
    tmp = pdf_path.with_suffix(".ocr.tmp.pdf")
    cmd = ["ocrmypdf", "--skip-text", "-l", language, str(pdf_path), str(tmp)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return _result("tesseract", "skipped", "ocrmypdf not installed")
    if proc.returncode == 0 and tmp.exists():
        os.replace(tmp, pdf_path)
        return _result("tesseract", "done", "Tesseract text layer added")
    if tmp.exists():
        tmp.unlink()
    return _result("tesseract", "failed", (proc.stderr or proc.stdout).strip()[:200])


def _ocr_gcv(pdf_path: Path, language: str) -> dict:
    """Higher-accuracy OCR via Google Cloud Vision; writes a ``.ocr.txt`` sidecar.

    Optional and never required. Skips cleanly if credentials or the client
    library are missing.
    """
    if not os.environ.get(GCV_CREDENTIALS_ENV):
        return _result("gcv", "skipped", f"{GCV_CREDENTIALS_ENV} not set")
    try:
        from google.cloud import vision
    except ImportError:
        return _result("gcv", "skipped", "google-cloud-vision not installed")
    try:
        client = vision.ImageAnnotatorClient()
        content = Path(pdf_path).read_bytes()
        input_config = vision.InputConfig(content=content, mime_type="application/pdf")
        feature = vision.Feature(type_=vision.Feature.Type.DOCUMENT_TEXT_DETECTION)
        request = vision.AnnotateFileRequest(input_config=input_config, features=[feature])
        response = client.batch_annotate_files(requests=[request])
        chunks: list[str] = []
        for file_resp in response.responses:
            for page in file_resp.responses:
                text = page.full_text_annotation.text
                if text:
                    chunks.append(text)
        sidecar = Path(pdf_path).with_suffix(".ocr.txt")
        sidecar.write_text("\n\n".join(chunks), encoding="utf-8")
        return _result("gcv", "done", f"wrote {sidecar.name}")
    except Exception as exc:  # noqa: BLE001 - never break the sync
        return _result("gcv", "failed", str(exc)[:200])
