#!/usr/bin/env python3
"""remarkable_sync.py - sync reMarkable Cloud documents into an Obsidian vault.

Phase 1 (MVP): list documents from the reMarkable Cloud (via the ``rmapi`` Go
binary), download new/changed ones, convert typed-text pages to Markdown and
export handwritten/annotated notebooks as PDF, mirroring the reMarkable folder
structure under ``vault_raw_path``.

Everything machine-specific is read from ``config.yaml`` (see
``config.example.yaml``). Paths are handled with :mod:`pathlib` throughout so the
same code runs on the Windows dev machine and the Fedora deployment machine.

Two document sources are supported (``source:`` in config):

* ``rmapi``  - the real reMarkable Cloud, via the ``rmapi`` binary. Used in
  production on Jethro's machine and for real testing on Windows once rmapi is
  authenticated.
* ``local``  - a folder of fixture documents on disk. This needs no reMarkable
  account and is meant for development/testing of the sync pipeline itself
  (listing, caching, folder mirroring, frontmatter, dry-run/force). See the
  README and ``fixtures/`` for the fixture layout.

Usage::

    python remarkable_sync.py [--config config.yaml] [--dry-run] [--force]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    import yaml
except ImportError:  # pragma: no cover - dependency missing
    sys.stderr.write(
        "Missing dependency 'pyyaml'. Install requirements: pip install -r requirements.txt\n"
    )
    raise

try:
    import platformdirs
except ImportError:  # pragma: no cover - dependency missing
    sys.stderr.write(
        "Missing dependency 'platformdirs'. Install requirements: pip install -r requirements.txt\n"
    )
    raise

import ocr

APP_NAME = "remarkable-obsidian-sync"
HEALTHCHECK_ENV = "REMARKABLE_SYNC_HEALTHCHECK_URL"
log = logging.getLogger("remarkable_sync")


def ping_healthcheck(suffix: str = "", body: str = "") -> None:
    """Ping a healthchecks.io-style URL if ``REMARKABLE_SYNC_HEALTHCHECK_URL`` is set.

    ``suffix`` is appended to the base URL: "" = success, "/start" = run begin,
    "/fail" = failure (healthchecks.io convention). Skipped silently if the env
    var is unset, and never raises - a monitoring ping must not break the sync.
    """
    base = os.environ.get(HEALTHCHECK_ENV, "").strip()
    if not base:
        return
    url = base.rstrip("/") + suffix
    try:
        data = body.encode("utf-8") if body else None
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - user-configured URL
            resp.read()
        log.debug("healthcheck ping ok: %s", url)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log.warning("healthcheck ping failed (%s): %s", url, exc)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
@dataclass
class Config:
    source: str
    vault_raw_path: Path
    cache_dir: Path
    log_path: Path
    rmapi_binary: str
    fixture_dir: Optional[Path]
    ocr_engine: str = "auto"
    ocr_language: str = "eng"

    @property
    def state_path(self) -> Path:
        return self.cache_dir / "state.json"

    @property
    def work_dir(self) -> Path:
        return self.cache_dir / "work"


def _as_path(value, default: Path) -> Path:
    """Return ``value`` as an expanded absolute Path, or ``default`` if blank."""
    if value is None or str(value).strip() == "":
        return default
    return Path(str(value)).expanduser()


def load_config(path: Path) -> Config:
    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found: {path}\n"
            f"Copy config.example.yaml to {path.name} and fill it in."
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    source = str(raw.get("source", "rmapi")).strip().lower()
    if source not in {"rmapi", "local"}:
        raise ValueError(f"config 'source' must be 'rmapi' or 'local', got: {source!r}")

    vault_raw = raw.get("vault_raw_path")
    if not vault_raw or str(vault_raw).strip() == "" or "REPLACE" in str(vault_raw):
        raise ValueError(
            "config 'vault_raw_path' is required and must point to your vault's "
            "Raw/ReMarkable folder (it is still set to the placeholder)."
        )

    # OS-appropriate defaults so the tool works on Windows and Fedora unconfigured.
    default_cache = Path(platformdirs.user_cache_dir(APP_NAME))
    default_log = Path(platformdirs.user_log_dir(APP_NAME)) / "remarkable_sync.log"

    cache_dir = _as_path(raw.get("cache_dir"), default_cache)
    log_path = _as_path(raw.get("log_path"), default_log)

    rmapi_cfg = raw.get("rmapi") or {}
    local_cfg = raw.get("local") or {}
    ocr_cfg = raw.get("ocr") or {}
    fixture_dir = local_cfg.get("fixture_dir")

    return Config(
        source=source,
        vault_raw_path=Path(str(vault_raw)).expanduser(),
        cache_dir=cache_dir,
        log_path=log_path,
        rmapi_binary=str(rmapi_cfg.get("binary") or "rmapi"),
        fixture_dir=(Path(str(fixture_dir)).expanduser() if fixture_dir else None),
        ocr_engine=str(ocr_cfg.get("engine") or "auto").strip().lower(),
        ocr_language=str(ocr_cfg.get("language") or "eng").strip(),
    )


# ---------------------------------------------------------------------------
# Documents & backends
# ---------------------------------------------------------------------------
@dataclass
class RemarkableDoc:
    """A document/notebook on the reMarkable, independent of the backend."""

    doc_id: str
    name: str
    # Folder path on the reMarkable, e.g. "Work/Meetings" ("" for root).
    folder: str
    # Opaque version key used for change detection (hash / version / lastModified).
    version: str
    last_modified: str = ""

    @property
    def remarkable_path(self) -> str:
        return f"{self.folder}/{self.name}".lstrip("/") if self.folder else self.name


class Backend:
    """Abstract source of reMarkable documents."""

    def list_documents(self) -> list[RemarkableDoc]:
        raise NotImplementedError

    def download(self, doc: RemarkableDoc, dest_dir: Path) -> Path:
        """Materialise the document into ``dest_dir``; return the path to it."""
        raise NotImplementedError


class RmapiBackend(Backend):
    """Real reMarkable Cloud access via the ``rmapi`` Go binary.

    This shells out to ``rmapi`` using its default token storage location on the
    machine (it is not relocated). rmapi must already be authenticated; see the
    README for the one-time-code device registration flow.
    """

    def __init__(self, binary: str):
        self.binary = binary

    def _run(self, *args: str, cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
        cmd = [self.binary, *args]
        log.debug("rmapi: %s", " ".join(cmd))
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            check=False,
        )

    def _ensure_available(self) -> None:
        if shutil.which(self.binary) is None and not Path(self.binary).exists():
            raise RuntimeError(
                f"rmapi binary not found: {self.binary!r}. Install rmapi and run "
                f"'{self.binary}' once to authenticate, or set rmapi.binary in config."
            )

    def list_documents(self) -> list[RemarkableDoc]:
        self._ensure_available()
        docs: list[RemarkableDoc] = []
        self._walk("/", "", docs)
        return docs

    def _walk(self, rm_path: str, folder: str, out: list[RemarkableDoc]) -> None:
        result = self._run("ls", rm_path)
        if result.returncode != 0:
            log.warning("rmapi ls %s failed: %s", rm_path, result.stderr.strip())
            return
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            # rmapi ls prints "[d]\tName" for dirs and "[f]\tName" for files.
            kind, _, name = line.partition("\t")
            name = name.strip()
            if not name:
                # Some rmapi versions use "[d] Name" with spaces.
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                kind, name = parts[0], parts[1].strip()
            child_path = f"{rm_path.rstrip('/')}/{name}"
            if kind.startswith("[d]"):
                sub_folder = f"{folder}/{name}".lstrip("/") if folder else name
                self._walk(child_path, sub_folder, out)
            elif kind.startswith("[f]"):
                out.append(self._stat(child_path, name, folder))

    def _stat(self, rm_path: str, name: str, folder: str) -> RemarkableDoc:
        doc_id = rm_path
        version = ""
        last_modified = ""
        result = self._run("stat", rm_path)
        if result.returncode == 0:
            try:
                meta = json.loads(result.stdout)
                doc_id = str(meta.get("ID") or meta.get("id") or rm_path)
                version = str(
                    meta.get("Version")
                    or meta.get("CurrentPage")  # fallback signals
                    or meta.get("ModifiedClient")
                    or ""
                )
                last_modified = str(meta.get("ModifiedClient") or "")
            except (json.JSONDecodeError, AttributeError):
                log.debug("Could not parse rmapi stat for %s", rm_path)
        if not version:
            version = last_modified or "unknown"
        return RemarkableDoc(
            doc_id=doc_id,
            name=name,
            folder=folder,
            version=version,
            last_modified=last_modified,
        )

    def download(self, doc: RemarkableDoc, dest_dir: Path) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        rm_path = doc.doc_id if doc.doc_id.startswith("/") else f"/{doc.remarkable_path}"
        result = self._run("get", rm_path, cwd=dest_dir)
        if result.returncode != 0:
            raise RuntimeError(f"rmapi get {rm_path} failed: {result.stderr.strip()}")
        # rmapi writes "<name>.zip" (or .rmdoc) into dest_dir. Extract it.
        archives = list(dest_dir.glob("*.zip")) + list(dest_dir.glob("*.rmdoc"))
        if not archives:
            raise RuntimeError(f"rmapi get produced no archive for {rm_path}")
        extracted = dest_dir / "extracted"
        extracted.mkdir(exist_ok=True)
        with zipfile.ZipFile(archives[0]) as zf:
            zf.extractall(extracted)
        return extracted


class LocalBackend(Backend):
    """Fixture backend: reads documents from a local folder (dev/testing only).

    Fixture layout (one subfolder per document)::

        <fixture_dir>/<anything>/meta.json     required
        <fixture_dir>/<anything>/text.md       optional (typed text body)
        <fixture_dir>/<anything>/annotated.pdf optional (handwritten export)

    ``meta.json`` keys: ``id``, ``name``, ``folder`` (reMarkable folder path,
    "" for root), optional ``version`` and ``last_modified``. If ``version`` is
    omitted it is derived from a content hash, so editing a fixture is detected
    as a change on the next run.
    """

    def __init__(self, fixture_dir: Optional[Path]):
        if fixture_dir is None:
            raise ValueError(
                "source is 'local' but local.fixture_dir is not set in config."
            )
        self.fixture_dir = fixture_dir

    def list_documents(self) -> list[RemarkableDoc]:
        if not self.fixture_dir.exists():
            raise FileNotFoundError(f"fixture_dir does not exist: {self.fixture_dir}")
        docs: list[RemarkableDoc] = []
        for meta_path in sorted(self.fixture_dir.rglob("meta.json")):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            folder = str(meta.get("folder", "")).strip().strip("/")
            version = str(meta.get("version") or "").strip()
            if not version:
                version = _hash_dir(meta_path.parent)
            docs.append(
                RemarkableDoc(
                    doc_id=str(meta.get("id") or meta_path.parent.name),
                    name=str(meta.get("name") or meta_path.parent.name),
                    folder=folder,
                    version=version,
                    last_modified=str(meta.get("last_modified") or ""),
                )
            )
        return docs

    def download(self, doc: RemarkableDoc, dest_dir: Path) -> Path:
        # Find the fixture folder whose meta.json matches this doc.
        for meta_path in self.fixture_dir.rglob("meta.json"):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if str(meta.get("id") or meta_path.parent.name) == doc.doc_id:
                dest = dest_dir / "extracted"
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.copytree(meta_path.parent, dest)
                return dest
        raise RuntimeError(f"fixture for document {doc.doc_id!r} not found")


def make_backend(cfg: Config) -> Backend:
    if cfg.source == "rmapi":
        return RmapiBackend(cfg.rmapi_binary)
    return LocalBackend(cfg.fixture_dir)


def _hash_dir(path: Path) -> str:
    """Stable hash of a directory's file contents (sorted), for change detection."""
    h = hashlib.sha256()
    for f in sorted(p for p in path.rglob("*") if p.is_file()):
        h.update(f.relative_to(path).as_posix().encode("utf-8"))
        h.update(f.read_bytes())
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------
@dataclass
class ConversionResult:
    markdown_text: Optional[str] = None
    pdf_path: Optional[Path] = None
    warnings: list[str] = field(default_factory=list)


def convert(extracted: Path) -> ConversionResult:
    """Turn an extracted document into Markdown text and/or a PDF.

    Handles both fixture folders (text.md / annotated.pdf) and real rmapi zip
    extractions (.rm pages via rmscene, rendered PDF via rmc). Missing optional
    converters degrade to a warning rather than crashing.
    """
    result = ConversionResult()

    # --- Fixture passthrough -------------------------------------------------
    text_md = extracted / "text.md"
    if text_md.exists():
        result.markdown_text = text_md.read_text(encoding="utf-8")
    annotated = extracted / "annotated.pdf"
    if annotated.exists():
        result.pdf_path = annotated

    if result.markdown_text is not None or result.pdf_path is not None:
        return result

    # --- Real rmapi extraction ----------------------------------------------
    rm_files = sorted(extracted.rglob("*.rm"))
    base_pdfs = sorted(extracted.glob("*.pdf"))

    typed_text = _extract_typed_text(rm_files, result.warnings)
    if typed_text and typed_text.strip():
        result.markdown_text = typed_text

    has_handwriting = bool(rm_files) and not (typed_text and typed_text.strip())
    if base_pdfs or has_handwriting:
        pdf = _render_pdf(extracted, rm_files, base_pdfs, result.warnings)
        if pdf is not None:
            result.pdf_path = pdf

    if result.markdown_text is None and result.pdf_path is None:
        result.warnings.append(
            "no convertible content found (no typed text, handwriting, or PDF)"
        )
    return result


def _extract_typed_text(rm_files: list[Path], warnings: list[str]) -> Optional[str]:
    if not rm_files:
        return None
    try:
        from rmscene import read_blocks
        from rmscene.scene_items import Text  # type: ignore
    except ImportError:
        warnings.append("rmscene not installed; cannot extract typed text")
        return None

    chunks: list[str] = []
    for rm_file in rm_files:
        try:
            with rm_file.open("rb") as fh:
                for block in read_blocks(fh):
                    text_obj = getattr(block, "value", None)
                    if isinstance(text_obj, Text) and getattr(text_obj, "items", None):
                        for item in text_obj.items:
                            value = getattr(item, "value", None)
                            if isinstance(value, str):
                                chunks.append(value)
        except Exception as exc:  # noqa: BLE001 - best-effort, never crash sync
            warnings.append(f"rmscene failed on {rm_file.name}: {exc}")
    text = "".join(chunks).strip()
    return text or None


def _render_pdf(
    extracted: Path,
    rm_files: list[Path],
    base_pdfs: list[Path],
    warnings: list[str],
) -> Optional[Path]:
    # Annotated PDF document: export the embedded PDF directly.
    if base_pdfs:
        return base_pdfs[0]
    if not rm_files:
        return None
    if shutil.which("rmc") is None:
        warnings.append("rmc not installed; cannot render handwriting to PDF")
        return None
    out_pdf = extracted / "_rendered.pdf"
    page_pdfs: list[Path] = []
    for i, rm_file in enumerate(rm_files):
        page_pdf = extracted / f"_page_{i}.pdf"
        proc = subprocess.run(
            ["rmc", "-t", "pdf", "-o", str(page_pdf), str(rm_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and page_pdf.exists():
            page_pdfs.append(page_pdf)
        else:
            warnings.append(f"rmc failed on {rm_file.name}: {proc.stderr.strip()}")
    if not page_pdfs:
        return None
    if len(page_pdfs) == 1:
        return page_pdfs[0]
    try:
        from pypdf import PdfWriter

        writer = PdfWriter()
        for p in page_pdfs:
            writer.append(str(p))
        with out_pdf.open("wb") as fh:
            writer.write(fh)
        return out_pdf
    except ImportError:
        warnings.append("pypdf not installed; returning first rendered page only")
        return page_pdfs[0]


# ---------------------------------------------------------------------------
# Output writing
# ---------------------------------------------------------------------------
def _yaml_quote(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_frontmatter(doc: RemarkableDoc, synced_at: str) -> str:
    lines = [
        "---",
        f"title: {_yaml_quote(doc.name)}",
        "source: remarkable",
        f"synced_at: {_yaml_quote(synced_at)}",
        f"remarkable_path: {_yaml_quote(doc.remarkable_path)}",
        f"document_id: {_yaml_quote(doc.doc_id)}",
        "---",
        "",
    ]
    return "\n".join(lines)


def _safe_component(name: str) -> str:
    """Make a single path component safe across Windows and Linux filesystems."""
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if c in bad else c for c in name).strip().strip(".")
    return cleaned or "untitled"


def target_dir(cfg: Config, doc: RemarkableDoc) -> Path:
    out = cfg.vault_raw_path
    if doc.folder:
        for part in doc.folder.split("/"):
            if part:
                out = out / _safe_component(part)
    return out


def write_outputs(cfg: Config, doc: RemarkableDoc, conv: ConversionResult, synced_at: str) -> list[Path]:
    out_dir = target_dir(cfg, doc)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = _safe_component(doc.name)
    written: list[Path] = []

    if conv.markdown_text is not None:
        md_path = out_dir / f"{base}.md"
        content = build_frontmatter(doc, synced_at) + conv.markdown_text
        if not content.endswith("\n"):
            content += "\n"
        md_path.write_text(content, encoding="utf-8", newline="\n")
        written.append(md_path)

    if conv.pdf_path is not None:
        pdf_path = out_dir / f"{base}.pdf"
        shutil.copyfile(conv.pdf_path, pdf_path)
        written.append(pdf_path)

    return written


# ---------------------------------------------------------------------------
# State cache
# ---------------------------------------------------------------------------
def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("State file corrupt, starting fresh: %s", path)
    return {"documents": {}}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Sync orchestration
# ---------------------------------------------------------------------------
@dataclass
class Summary:
    synced: int = 0
    skipped: int = 0
    failed: int = 0

    def line(self) -> str:
        return f"{self.synced} synced, {self.skipped} skipped, {self.failed} failed"


def sync(cfg: Config, dry_run: bool, force: bool) -> Summary:
    backend = make_backend(cfg)
    state = load_state(cfg.state_path)
    documents_state = state.setdefault("documents", {})
    summary = Summary()

    log.info("Listing documents from source=%s", cfg.source)
    docs = backend.list_documents()
    log.info("Found %d document(s)", len(docs))

    for doc in docs:
        prev = documents_state.get(doc.doc_id)
        unchanged = prev is not None and prev.get("version") == doc.version
        if unchanged and not force:
            log.info("SKIP  %s (unchanged)", doc.remarkable_path)
            summary.skipped += 1
            continue

        action = "WOULD SYNC" if dry_run else "SYNC"
        reason = "forced" if force and unchanged else ("changed" if prev else "new")
        log.info("%s %s (%s)", action, doc.remarkable_path, reason)

        if dry_run:
            summary.synced += 1
            continue

        try:
            with tempfile.TemporaryDirectory(dir=_ensure_dir(cfg.work_dir)) as tmp:
                extracted = backend.download(doc, Path(tmp))
                conv = convert(extracted)
                for w in conv.warnings:
                    log.warning("  %s: %s", doc.remarkable_path, w)
                synced_at = datetime.now(timezone.utc).isoformat()
                written = write_outputs(cfg, doc, conv, synced_at)
                if not written:
                    log.warning("  %s: nothing written (no convertible content)", doc.remarkable_path)
                    summary.failed += 1
                    continue
                ocr_status = _run_ocr(cfg, written)
                documents_state[doc.doc_id] = {
                    "version": doc.version,
                    "name": doc.name,
                    "remarkable_path": doc.remarkable_path,
                    "synced_at": synced_at,
                    "outputs": [str(p) for p in written],
                    "ocr": ocr_status,
                }
                log.info("  wrote: %s", ", ".join(p.name for p in written))
                summary.synced += 1
        except Exception as exc:  # noqa: BLE001 - one bad doc shouldn't abort the run
            log.error("FAILED %s: %s", doc.remarkable_path, exc)
            summary.failed += 1

    if not dry_run:
        save_state(cfg.state_path, state)
    else:
        log.info("Dry run: state not modified")

    return summary


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run_ocr(cfg: Config, written: list[Path]) -> Optional[dict]:
    """Run optional OCR on any written PDFs. Returns the last OCR result, if any.

    OCR is best-effort: missing ocrmypdf/Tesseract (or GCV) is logged and
    skipped - it never fails the sync.
    """
    last: Optional[dict] = None
    for out in written:
        if out.suffix.lower() != ".pdf":
            continue
        result = ocr.ocr_pdf(out, language=cfg.ocr_language, engine=cfg.ocr_engine)
        last = result
        level = logging.WARNING if result["status"] == "failed" else logging.INFO
        log.log(level, "  OCR %s: %s (%s) [%s]",
                out.name, result["status"], result["detail"], result["engine"])
    return last


# ---------------------------------------------------------------------------
# Logging & CLI
# ---------------------------------------------------------------------------
def setup_logging(log_path: Path, verbose: bool) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.DEBUG)
    log.handlers.clear()

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(message)s")
    )
    log.addHandler(file_handler)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(console)


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync reMarkable Cloud documents into an Obsidian vault."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parent / "config.yaml",
        help="Path to config.yaml (default: alongside this script).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be synced without writing files or updating the cache.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore the cache and re-sync every document.",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Verbose (debug) logging."
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        sys.stderr.write(f"Config error: {exc}\n")
        return 2

    setup_logging(cfg.log_path, args.verbose)
    log.info("=== remarkable_sync run %s ===", datetime.now(timezone.utc).isoformat())
    log.info("source=%s vault_raw_path=%s", cfg.source, cfg.vault_raw_path)
    log.info("cache_dir=%s log_path=%s", cfg.cache_dir, cfg.log_path)
    if args.dry_run:
        log.info("DRY RUN - no files will be written")
    if args.force:
        log.info("FORCE - cache ignored")

    ping_healthcheck("/start")
    try:
        summary = sync(cfg, dry_run=args.dry_run, force=args.force)
    except Exception as exc:  # noqa: BLE001 - top-level guard
        log.error("Sync aborted: %s", exc)
        ping_healthcheck("/fail", body=f"Sync aborted: {exc}")
        return 1

    log.info("Summary: %s", summary.line())
    print(f"\n{summary.line()}")
    if summary.failed == 0:
        ping_healthcheck(body=summary.line())
        return 0
    ping_healthcheck("/fail", body=summary.line())
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
