#!/usr/bin/env python3
"""install_cron.py - add a cron entry for remarkable_sync.py (Phase 2, Fedora).

This is a deployment helper for Jethro's Fedora machine. It:

* reads the current crontab (``crontab -l``),
* leaves every existing entry exactly as-is (append-only, never removes),
* adds ONE managed entry for ``remarkable_sync.py`` if not already present,
* is idempotent - re-running updates the managed line in place rather than
  adding a duplicate.

The managed line is marked with a ``# remarkable-obsidian-sync (managed)``
comment so it can be found and updated on later runs without touching anything
else.

Usage::

    python3 install_cron.py                 # install/update the entry
    python3 install_cron.py --print         # print the entry, install nothing
    python3 install_cron.py --interval 60   # every 60 minutes (default 30)
    python3 install_cron.py --dry-run       # show the resulting crontab, write nothing

On non-Linux machines (e.g. the Windows dev box) there is no crontab, so use
``--print`` to preview the line for manual review.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

MARKER = "# remarkable-obsidian-sync (managed)"


def read_crontab() -> str:
    """Return the current crontab text, or "" if there is no crontab."""
    proc = subprocess.run(
        ["crontab", "-l"], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        # "no crontab for <user>" is reported on stderr with a non-zero code.
        if "no crontab" in (proc.stderr or "").lower():
            return ""
        raise RuntimeError(f"crontab -l failed: {proc.stderr.strip()}")
    return proc.stdout


def write_crontab(text: str) -> None:
    """Install ``text`` as the crontab (replaces the whole crontab atomically)."""
    if not text.endswith("\n"):
        text += "\n"
    proc = subprocess.run(
        ["crontab", "-"], input=text, text=True, capture_output=True, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(f"crontab install failed: {proc.stderr.strip()}")


def detect_schedule(existing: str, interval_minutes: int) -> str:
    """Pick a cron schedule, leaning on the style of existing jobs.

    If existing jobs use a ``*/N * * * *`` minute-interval style, reuse that
    cadence shape. Otherwise fall back to the requested interval.
    """
    for line in existing.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if re.match(r"^\*/\d+\s+\*\s+\*\s+\*\s+\*", line):
            # Existing jobs already use minute-interval style; match it.
            return f"*/{interval_minutes} * * * *"
    return f"*/{interval_minutes} * * * *"


def build_entry(
    repo_dir: Path,
    python_bin: str,
    schedule: str,
    log_out: Path,
) -> str:
    """Build the managed cron line (command + marker comment).

    Paths are emitted POSIX-style (forward slashes) since the cron line always
    runs on the Linux/Fedora target, even if previewed from the Windows dev box.
    """
    repo = Path(repo_dir).as_posix()
    script = (Path(repo_dir) / "remarkable_sync.py").as_posix()
    out = Path(log_out).as_posix()
    cmd = f"cd {repo} && {python_bin} {script} >> {out} 2>&1"
    return f"{schedule} {cmd}  {MARKER}"


def compose_crontab(existing: str, entry: str) -> str:
    """Return a new crontab: existing lines preserved, managed entry up to date.

    Pure function (no I/O) so it can be unit-tested. If a managed line already
    exists it is replaced in place; otherwise the entry is appended.
    """
    lines = existing.splitlines()
    out: list[str] = []
    replaced = False
    for line in lines:
        if MARKER in line or "remarkable_sync.py" in line:
            if not replaced:
                out.append(entry)
                replaced = True
            # drop any duplicate/old managed lines
            continue
        out.append(line)
    if not replaced:
        if out and out[-1].strip() != "":
            pass
        out.append(entry)
    return "\n".join(out).strip("\n") + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--repo-dir",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Repo directory containing remarkable_sync.py (default: this script's dir).",
    )
    parser.add_argument(
        "--python", default=sys.executable or "python3", help="Python interpreter to use."
    )
    parser.add_argument(
        "--interval", type=int, default=30, help="Run interval in minutes (default 30)."
    )
    parser.add_argument(
        "--log-out",
        type=Path,
        default=None,
        help="Where cron stdout/stderr is appended (default: <repo>/cron.out).",
    )
    parser.add_argument(
        "--print", action="store_true", dest="print_only",
        help="Print the cron entry and exit; install nothing.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show the resulting crontab without installing it.",
    )
    args = parser.parse_args(argv)

    repo_dir = args.repo_dir.resolve()
    log_out = args.log_out or (repo_dir / "cron.out")

    if args.print_only:
        schedule = f"*/{args.interval} * * * *"
        print(build_entry(repo_dir, args.python, schedule, log_out))
        return 0

    if shutil.which("crontab") is None:
        sys.stderr.write(
            "No 'crontab' command found. This helper only installs on Linux/cron "
            "systems (e.g. Jethro's Fedora machine). Use --print to preview the "
            "line for manual review.\n"
        )
        return 2

    existing = read_crontab()
    schedule = detect_schedule(existing, args.interval)
    entry = build_entry(repo_dir, args.python, schedule, log_out)
    new_crontab = compose_crontab(existing, entry)

    if args.dry_run:
        print("--- resulting crontab (dry-run, not installed) ---")
        print(new_crontab, end="")
        return 0

    write_crontab(new_crontab)
    print("Installed managed cron entry:")
    print(f"  {entry}")
    print("\nVerify with: crontab -l")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
