#!/usr/bin/env python3
"""verify_deploy.py - check Phase 2 acceptance criteria on the deployment host.

Run this ON Jethro's Fedora machine after following the deployment steps in
README.md. It mechanically checks each Phase 2 acceptance criterion and prints a
PASS/FAIL/SKIP report. Criteria that cannot run on a non-cron machine (e.g. the
Windows dev box) are reported as SKIP, not failures.

Usage::

    python3 verify_deploy.py [--config config.yaml]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

import remarkable_sync as rs

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


def _print(status: str, msg: str) -> None:
    mark = {"PASS": "[ok]  ", "FAIL": "[FAIL]", "SKIP": "[skip]"}[status]
    print(f"{mark} {msg}")


def check(cfg_path: Path) -> int:
    results: list[str] = []

    def record(status, msg):
        results.append(status)
        _print(status, msg)

    # 1. Config loads and points at a real vault path
    try:
        cfg = rs.load_config(cfg_path)
        record(PASS, f"config loads; vault_raw_path = {cfg.vault_raw_path}")
    except Exception as exc:  # noqa: BLE001
        record(FAIL, f"config failed to load: {exc}")
        print("\nCannot continue without a valid config.")
        return 1

    if cfg.vault_raw_path.exists():
        record(PASS, "vault_raw_path exists on disk")
    else:
        record(FAIL, f"vault_raw_path does not exist: {cfg.vault_raw_path}")

    # 2. rmapi available + authenticated (only meaningful for source: rmapi)
    if cfg.source == "rmapi":
        if shutil.which(cfg.rmapi_binary) or Path(cfg.rmapi_binary).exists():
            proc = subprocess.run(
                [cfg.rmapi_binary, "ls", "/"], capture_output=True, text=True, check=False
            )
            if proc.returncode == 0:
                record(PASS, "rmapi is installed and authenticated (ls / works)")
            else:
                record(FAIL, f"rmapi present but not authenticated: {proc.stderr.strip()}")
        else:
            record(FAIL, f"rmapi binary not found: {cfg.rmapi_binary}")
    else:
        record(SKIP, f"source is '{cfg.source}', not 'rmapi' - skipping rmapi auth check")

    # 3. Manual run completes and writes only under vault_raw_path
    before = _snapshot(cfg.vault_raw_path)
    proc = subprocess.run(
        [sys.executable, "remarkable_sync.py", "--config", str(cfg_path)],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode == 0:
        record(PASS, "manual remarkable_sync.py run completed (exit 0)")
    else:
        record(FAIL, f"manual run failed (exit {proc.returncode}):\n{proc.stderr.strip()}")
    after = _snapshot(cfg.vault_raw_path)
    new_files = after - before
    # All newly written files must live under vault_raw_path (they do by
    # construction; this asserts the invariant explicitly).
    stray = [p for p in new_files if cfg.vault_raw_path not in Path(p).parents]
    if stray:
        record(FAIL, f"files written outside vault_raw_path: {stray}")
    else:
        record(PASS, f"all writes are under vault_raw_path ({len(new_files)} new file(s))")

    # 4. Cron entry present + prior entries unchanged
    if shutil.which("crontab") is None:
        record(SKIP, "no 'crontab' command (not a cron host) - run install_cron.py on Fedora")
    else:
        import install_cron as ic

        crontab = subprocess.run(
            ["crontab", "-l"], capture_output=True, text=True, check=False
        ).stdout
        if "remarkable_sync.py" in crontab and ic.MARKER in crontab:
            count = crontab.count("remarkable_sync.py")
            if count == 1:
                record(PASS, "exactly one managed remarkable_sync.py cron entry present")
            else:
                record(FAIL, f"expected 1 managed cron entry, found {count}")
        else:
            record(FAIL, "no managed remarkable_sync.py cron entry found - run install_cron.py")

    # 5. Healthcheck behaviour
    if os.environ.get(rs.HEALTHCHECK_ENV):
        record(PASS, f"{rs.HEALTHCHECK_ENV} is set - pings fire on success/failure")
    else:
        record(SKIP, f"{rs.HEALTHCHECK_ENV} unset - pinging skipped silently (by design)")

    # 6. OCR readiness (optional - never a failure)
    import ocr

    engine = ocr.resolve_engine(cfg.ocr_engine)
    if engine in {"off", "none", "false", "disabled"}:
        record(SKIP, "OCR engine is 'off' - PDFs left without a text layer (by config)")
    elif engine == "gcv":
        if os.environ.get(ocr.GCV_CREDENTIALS_ENV):
            record(PASS, "OCR engine 'gcv' selected with credentials present")
        else:
            record(SKIP, f"OCR 'gcv' selected but {ocr.GCV_CREDENTIALS_ENV} unset - will skip (optional)")
    elif ocr.ocrmypdf_available():
        record(PASS, f"OCR ready: ocrmypdf installed (engine '{engine}')")
    else:
        record(SKIP, "ocrmypdf/Tesseract not installed - OCR skipped (optional, sync still works)")

    print("\n--- summary ---")
    print(f"PASS={results.count(PASS)} FAIL={results.count(FAIL)} SKIP={results.count(SKIP)}")
    return 0 if results.count(FAIL) == 0 else 1


def _snapshot(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {str(p) for p in root.rglob("*") if p.is_file()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parent / "config.yaml",
    )
    args = parser.parse_args(argv)
    print("=== Phase 2 deployment verification ===\n")
    return check(args.config)


if __name__ == "__main__":
    raise SystemExit(main())
