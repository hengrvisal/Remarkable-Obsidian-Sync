# reMarkable → Obsidian sync

Syncs documents from the reMarkable Cloud into an Obsidian vault. Typed-text
pages become Markdown (`.md`) with YAML frontmatter; handwritten/annotated
notebooks are exported as PDF (`.pdf`). The reMarkable folder structure is
mirrored as subfolders under your vault's `Raw/ReMarkable` folder.

- **Development/testing** happens on Windows.
- **Deployment** runs on Fedora Linux on a cron schedule.

Every machine-specific path lives in `config.yaml` (gitignored). Nothing is
hardcoded, so the same code runs unchanged on both machines.

---

## How it works

1. **List** all documents from the source (`rmapi` cloud, or a `local` fixture
   folder for testing).
2. **Skip** documents whose version is unchanged since the last run (tracked in
   a state cache).
3. **Download & convert** new/changed documents:
   - typed text → `.md` with frontmatter,
   - handwritten/annotated → `.pdf`,
   - both → a `.md` *and* a `.pdf`.
4. **Write** into `<vault_raw_path>/<reMarkable folder path>/<Document Name>.{md,pdf}`.
5. **Log** to the configured log file and print a one-line summary
   (`N synced, N skipped, N failed`).

The tool only ever writes inside `vault_raw_path`. All operations are
idempotent — safe to re-run.

### Frontmatter

Each `.md` gets:

```yaml
---
title: "Document Name"
source: remarkable
synced_at: "2026-06-13T13:49:43+00:00"
remarkable_path: "Folder/Document Name"
document_id: "<uuid>"
---
```

### CLI flags

| Flag        | Effect                                                        |
|-------------|---------------------------------------------------------------|
| `--config`  | Path to config (default: `config.yaml` next to the script).   |
| `--dry-run` | Report what would be synced; write nothing, don't touch cache.|
| `--force`   | Ignore the cache and re-sync everything.                      |
| `-v`        | Verbose (debug) logging.                                       |

---

## Configuration

Copy the template and edit it for the current machine:

```bash
cp config.example.yaml config.yaml
```

| Key              | Meaning                                                                 |
|------------------|-------------------------------------------------------------------------|
| `source`         | `rmapi` (real cloud) or `local` (fixture folder, dev/test only).        |
| `vault_raw_path` | Path to `Raw/ReMarkable` in the Obsidian vault. **Required.**           |
| `cache_dir`      | State cache + working files. Blank = OS-appropriate user cache dir.     |
| `log_path`       | Log file. Blank = OS-appropriate default.                              |
| `rmapi.binary`   | Path to the `rmapi` binary (default `rmapi`, i.e. on `PATH`).           |
| `local.fixture_dir` | Folder of fixture documents (only used when `source: local`).        |

`config.yaml` is gitignored — it never gets committed.

---

## Setup — Development machine (Windows)

### 1. Install Python deps

```powershell
python -m pip install -r requirements.txt
```

`rmscene`/`rmc`/`pypdf` are only needed for the real `rmapi` source; the
`local` fixture source needs just `pyyaml` and `platformdirs`.

### 2a. Test the pipeline with no reMarkable account (recommended first step)

Point at the bundled fixtures — this exercises listing, caching, folder
mirroring, frontmatter, dry-run and force without touching the cloud:

```yaml
# config.yaml
source: local
vault_raw_path: "C:/Users/you/Desktop/test-vault/Raw/ReMarkable"
cache_dir: ""
log_path: ""
local:
  fixture_dir: "C:/Users/you/Desktop/remarkable-obsidian-sync/fixtures"
```

```powershell
python remarkable_sync.py            # first run: writes .md/.pdf into the test vault
python remarkable_sync.py            # second run: "0 synced, 3 skipped"
python remarkable_sync.py --dry-run  # reports a plan, writes nothing
python remarkable_sync.py --force    # re-syncs everything
```

Inspect the test vault — you should see mirrored folders, `.md` files with
frontmatter, and `.pdf` files for handwritten notes.

### 2b. Test against the real reMarkable Cloud (optional on Windows)

1. Install **rmapi** (the Go binary): download a Windows build from
   <https://github.com/juruen/rmapi/releases> and put it on your `PATH`
   (or set `rmapi.binary` to its full path in `config.yaml`).
2. Authenticate once — rmapi will prompt for a one-time code:

   ```powershell
   rmapi
   ```

   Get the code from <https://my.remarkable.com/device/desktop/connect>.
   rmapi stores its device token in its default location — **don't relocate it.**
   > Each rmapi install registers as its own *device* on your reMarkable
   > account. Authenticating separately on Windows and on Fedora against the
   > same account is expected and fine.
3. Set `source: rmapi` and a real `vault_raw_path` in `config.yaml`, then run
   `python remarkable_sync.py`.

---

## Setup — Deployment (Jethro's Fedora machine)

> **Hosting on Linux?** See **[DEPLOYMENT.md](DEPLOYMENT.md)** for the full
> step-by-step hosting guide, including a systemd-timer option (recommended for
> an always-on box), logs, monitoring, and updates. The quick version follows.

### 1. Clone and install

```bash
git clone <your-repo-url> remarkable-obsidian-sync
cd remarkable-obsidian-sync
python3 -m pip install -r requirements.txt
```

### 2. Install and authenticate rmapi (separate device registration)

```bash
# Download the Linux build of rmapi from
#   https://github.com/juruen/rmapi/releases
# place it on PATH, e.g. ~/.local/bin/rmapi, then:
rmapi
```

Enter a fresh one-time code from
<https://my.remarkable.com/device/desktop/connect>. This registers Jethro's
machine as its own device (separate from the Windows dev install) — expected.

### 3. Configure for the real vault

```bash
cp config.example.yaml config.yaml
```

```yaml
# config.yaml on Fedora
source: rmapi
vault_raw_path: "/home/notvisal/Desktop/jethro's meridian/Raw/ReMarkable"
cache_dir: ""     # defaults to ~/.cache/remarkable-obsidian-sync
log_path: ""      # OS-appropriate default
rmapi:
  binary: "rmapi"
```

Convention: only ever write into the vault's `/Raw/` subfolder — which is
exactly what `vault_raw_path` points at.

### 4. First run

```bash
python3 remarkable_sync.py --dry-run   # sanity-check the plan
python3 remarkable_sync.py             # real sync
```

### 5. Schedule with cron (Phase 2)

Cron integration is **Phase 2** and only applies on the Fedora machine. Use the
bundled helper, `install_cron.py`, which reads the existing crontab, **appends**
exactly one managed entry (never removing or editing existing jobs), and is
idempotent — re-running updates the managed line in place instead of adding a
duplicate.

**Preview the line first** (writes nothing):

```bash
python3 install_cron.py --print
# */30 * * * * cd /home/notvisal/remarkable-obsidian-sync && \
#   /usr/bin/python3 .../remarkable_sync.py >> .../cron.out 2>&1  # remarkable-obsidian-sync (managed)
```

**See the resulting crontab without installing:**

```bash
python3 install_cron.py --dry-run
```

**Install it** (default every 30 minutes; `--interval 60` for hourly):

```bash
python3 install_cron.py
crontab -l        # verify: prior entries unchanged + one new managed line
```

The managed line is tagged `# remarkable-obsidian-sync (managed)` so the helper
can find and update only its own entry. Existing entries are always preserved.
The helper picks a `*/N * * * *` cadence; if Jethro's existing jobs use a
different style, review the `--print` output and adjust `--interval`, or paste
the line into `crontab -e` manually.

> On the Windows dev box there is no cron, so `install_cron.py` (without
> `--print`) exits with a message instead — use `--print` to preview only.

### 6. Health monitoring (optional)

If the environment variable `REMARKABLE_SYNC_HEALTHCHECK_URL` is set (e.g. a
[healthchecks.io](https://healthchecks.io) check URL), each run pings:

| When        | URL pinged        |
|-------------|-------------------|
| run starts  | `<URL>/start`     |
| success     | `<URL>` (with the summary line as body) |
| failure     | `<URL>/fail` (with the error/summary as body) |

If the variable is **unset, this is skipped silently** — no error, no output.
A failed ping never aborts the sync. To enable it for the cron job, export the
variable in the crontab (cron runs with a minimal environment), e.g. prepend
`REMARKABLE_SYNC_HEALTHCHECK_URL=https://hc-ping.com/<uuid>` to the cron line or
set it in the crontab header.

> **Telegram/Discord notifications:** Phase 2 also allows reusing an existing
> notification helper if Jethro already has one. None was found in this repo, so
> nothing was wired up — the healthcheck ping above is the notification path.

### 7. Verify the deployment

After the steps above, confirm Phase 2 is correctly set up on the Fedora host:

```bash
python3 verify_deploy.py
```

It checks each acceptance criterion and prints a PASS/FAIL/SKIP report: config
+ vault path, rmapi authentication, a manual sync that writes only under
`vault_raw_path`, exactly one managed cron entry, and healthcheck wiring.
Criteria that don't apply on a given host (e.g. cron on the Windows dev box) are
reported as SKIP rather than failures.

---

## Tests

Offline unit tests cover the deterministic logic (cron composition,
frontmatter, path safety, healthcheck skip behaviour) — no reMarkable account,
rmapi, or cron required:

```bash
python -m unittest tests -v
```

---

## Fixture format (for `source: local`)

One subfolder per document under `fixture_dir`:

```
fixtures/<anything>/meta.json        required: {"id","name","folder","last_modified"}
fixtures/<anything>/text.md          optional: typed-text body → produces .md
fixtures/<anything>/annotated.pdf    optional: handwritten export → produces .pdf
```

`folder` is the reMarkable folder path (`""` for root, e.g. `"Work/Meetings"`).
If `meta.json` omits `version`, it's derived from a content hash, so editing a
fixture is correctly detected as a change on the next run.

The bundled `fixtures/` contains a typed note, a handwritten note (in a
subfolder), and a mixed note (both `.md` and `.pdf`).

---

## Conversion details

- **Typed text** is extracted from reMarkable v6 `.rm` pages with
  [`rmscene`](https://github.com/ricklupton/rmscene).
- **Handwriting** is rendered to PDF with [`rmc`](https://github.com/ricklupton/rmc);
  multi-page documents are merged with `pypdf`.
- **Annotated PDFs** (documents that wrap an imported PDF) are exported directly.

If `rmscene`/`rmc` aren't installed, the affected document is logged as a
warning and the run continues — the tool never crashes on one bad document.

---

## OCR for handwritten PDFs (Phase 3, optional)

Handwritten/annotated notebooks are exported as PDF. OCR can add a **searchable
text layer** so the handwriting is findable. **OCR is entirely optional** — if
nothing is installed, the sync still completes end-to-end and simply skips OCR.

Configured under `ocr:` in `config.yaml` (or the `REMARKABLE_SYNC_OCR_ENGINE`
env var, which overrides it):

| `engine`    | Behaviour                                                              |
|-------------|------------------------------------------------------------------------|
| `auto`      | **Default.** Use Tesseract (via `ocrmypdf`) if installed, else skip.    |
| `tesseract` | Require Tesseract; warn and skip if not installed.                     |
| `gcv`       | Google Cloud Vision (see below). Writes a `.ocr.txt` sidecar.           |
| `off`       | Never run OCR.                                                          |

Re-runs are idempotent: `ocrmypdf --skip-text` leaves pages that already have a
text layer untouched.

### Install the default engine (Tesseract + ocrmypdf)

```bash
pip install -r requirements-ocr.txt        # ocrmypdf + google-cloud-vision
```

`ocrmypdf` also needs the **Tesseract** engine as a *system* package (not pip):

- **Fedora (deployment):**
  ```bash
  sudo dnf install tesseract
  # extra languages, e.g. French: sudo dnf install tesseract-langpack-fra
  ```
- **Windows (dev/test):** install via Chocolatey
  ```powershell
  choco install tesseract
  ```
  or the [UB-Mannheim installer](https://github.com/UB-Mannheim/tesseract/wiki).
  Make sure `tesseract.exe` is on your `PATH`. `ocrmypdf` additionally needs
  Ghostscript (`choco install ghostscript`).

Verify: `ocrmypdf --version` and `tesseract --version` both succeed.

### Optional: Google Cloud Vision (higher handwriting accuracy)

Behind an env var and **never required**. Enable with:

```bash
export REMARKABLE_SYNC_OCR_ENGINE=gcv
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
pip install google-cloud-vision        # (already in requirements-ocr.txt)
```

It OCRs each PDF with Cloud Vision's `DOCUMENT_TEXT_DETECTION` and writes a
`<name>.ocr.txt` sidecar next to the PDF. If credentials or the library are
missing it skips cleanly — the sync never depends on it.

### Accuracy tradeoff: Tesseract vs Google Cloud Vision

| | **Tesseract** (`ocrmypdf`) | **Google Cloud Vision** (`gcv`) |
|---|---|---|
| Cost | Free, fully **offline** | Paid API, needs network + a GCP account |
| Privacy | Notes never leave the machine | PDFs are sent to Google |
| Printed/typed text | Very good | Excellent |
| **Handwriting** | Weak — often unreliable on cursive/messy notes | **Much better** — purpose-built for handwriting |
| Output | Embedded PDF text layer | `.ocr.txt` sidecar |
| Setup | Tesseract system package | Service-account credentials |

**Recommendation:** Tesseract is the sensible default (offline, free, private)
and is good enough for mostly-typed or neat notes. If a notebook is heavily
handwritten and searchability matters, switch that environment to `gcv` for
noticeably better recognition — at the cost of sending the PDF to Google and a
per-page API charge.

---

## Roadmap

- **Phase 1** — core sync script + Windows dev / Fedora deploy workflow. ✅
- **Phase 2** — cron integration on Fedora via `install_cron.py` (append-only,
  idempotent) + optional `REMARKABLE_SYNC_HEALTHCHECK_URL` healthcheck ping. ✅
  *(The cron entry itself is installed on Jethro's Fedora machine — see step 5
  above.)*
- **Phase 3** — optional handwriting OCR: offline `ocrmypdf`/Tesseract by
  default (skipped gracefully if absent), optional Google Cloud Vision behind
  an env var. See "OCR for handwritten PDFs" above. ✅
