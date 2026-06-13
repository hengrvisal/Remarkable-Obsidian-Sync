# Deployment & hosting on Linux (Fedora)

This is the step-by-step guide for hosting `remarkable_sync.py` on a Linux box
(Jethro's Fedora ThinkPad) so it runs unattended on a schedule. The Windows
machine is only for development/testing — this document is the real deployment.

There is **no web server to host** — this is a scheduled CLI job. "Hosting" here
means: install it once, authenticate, and let a scheduler run it every N minutes.
You have two scheduling options; pick one:

- **Option A — cron** (simplest, matches the bundled `install_cron.py`).
- **Option B — systemd timer** (recommended for a hosted box: better logging via
  `journalctl`, automatic restart semantics, easy enable/disable).

---

## 1. Prerequisites

```bash
# Fedora packages
sudo dnf install -y python3 python3-pip git

# rmapi (reMarkable Cloud client) — Go binary, NOT a pip package.
# Download the latest Linux build and put it on PATH:
mkdir -p ~/.local/bin
curl -L -o ~/.local/bin/rmapi \
  https://github.com/juruen/rmapi/releases/latest/download/rmapi-linuxx86-64
chmod +x ~/.local/bin/rmapi
# ensure ~/.local/bin is on PATH (add to ~/.bashrc if needed):
export PATH="$HOME/.local/bin:$PATH"

# Optional, for handwriting OCR (Phase 3) — safe to skip:
sudo dnf install -y tesseract            # OCR engine
# sudo dnf install -y tesseract-langpack-fra   # extra languages if needed
```

---

## 2. Clone and install

```bash
cd ~                          # or wherever you keep projects
git clone <YOUR_REPO_URL> remarkable-obsidian-sync
cd remarkable-obsidian-sync

# Use a virtualenv so the cron/systemd job has a stable interpreter:
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Optional OCR extras (only if you installed tesseract above):
# pip install -r requirements-ocr.txt
```

> The `.venv/` folder is gitignored. Note its python path —
> `~/remarkable-obsidian-sync/.venv/bin/python3` — you'll point the scheduler at it.

---

## 3. Authenticate rmapi (one time, this device)

```bash
rmapi
```

It prompts for a one-time code. Get one at
<https://my.remarkable.com/device/desktop/connect> and paste it in. This
registers the Fedora machine as its **own device** on the reMarkable account
(separate from the Windows dev install — expected and fine). The token is stored
in rmapi's default location (`~/.config/rmapi/`); don't relocate it.

Verify: `rmapi ls /` lists your reMarkable folders.

---

## 4. Configure for the real vault

```bash
cp config.example.yaml config.yaml
```

Edit `config.yaml`:

```yaml
source: rmapi
vault_raw_path: "/home/notvisal/Desktop/jethro's meridian/Raw/ReMarkable"
cache_dir: ""        # blank -> ~/.cache/remarkable-obsidian-sync
log_path: ""         # blank -> OS-appropriate default
rmapi:
  binary: "rmapi"
ocr:
  engine: auto       # uses Tesseract if installed, else skips
  language: eng
```

`config.yaml` is gitignored — it never gets committed. The tool only ever writes
inside `vault_raw_path`.

---

## 5. First manual run

```bash
source .venv/bin/activate
python3 remarkable_sync.py --dry-run    # preview, writes nothing
python3 remarkable_sync.py              # real sync
python3 verify_deploy.py                # PASS/FAIL/SKIP report of the whole setup
```

You should see `.md`/`.pdf` files appear under `vault_raw_path`, mirroring your
reMarkable folder structure.

---

## 6A. Schedule with cron

The bundled helper reads your existing crontab, **appends** one managed entry
(never editing or removing existing jobs), and is idempotent.

```bash
# Preview the line first (writes nothing):
python3 install_cron.py --print \
  --python ~/remarkable-obsidian-sync/.venv/bin/python3

# Install it (default every 30 min; --interval 60 for hourly):
python3 install_cron.py \
  --python ~/remarkable-obsidian-sync/.venv/bin/python3

crontab -l        # verify: prior entries intact + one new managed line
```

To enable healthcheck pings for the cron job, add the env var at the top of the
crontab (cron runs with a minimal environment) via `crontab -e`:

```cron
REMARKABLE_SYNC_HEALTHCHECK_URL=https://hc-ping.com/<your-uuid>
```

cron output is appended to `~/remarkable-obsidian-sync/cron.out` (the app also
writes its own structured log to `log_path`).

---

## 6B. Schedule with a systemd timer (recommended for hosting)

Ready-made unit templates live in `deploy/`. They run the sync as a `oneshot`
service on a timer, with logs captured by journald.

```bash
# 1. Copy the templates into your user systemd dir:
mkdir -p ~/.config/systemd/user
cp deploy/remarkable-sync.service ~/.config/systemd/user/
cp deploy/remarkable-sync.timer   ~/.config/systemd/user/

# 2. Edit the .service file — set the absolute paths for YOUR machine:
#    WorkingDirectory, ExecStart (the venv python + script), and optionally
#    the Environment= line for the healthcheck URL.
nano ~/.config/systemd/user/remarkable-sync.service

# 3. Reload, enable, and start the timer:
systemctl --user daemon-reload
systemctl --user enable --now remarkable-sync.timer

# 4. Let it keep running after you log out (so it fires while you're away):
sudo loginctl enable-linger "$USER"
```

Useful commands:

```bash
systemctl --user list-timers                 # next/last run times
systemctl --user start remarkable-sync.service   # run once now
journalctl --user -u remarkable-sync.service -n 50 --no-pager   # recent logs
```

> Don't enable **both** cron and the systemd timer — pick one, or they'll both
> run the sync.

---

## 7. Logs, updates, and monitoring

- **App log:** `log_path` from config (default
  `~/.cache/remarkable-obsidian-sync/.../remarkable_sync.log` or the OS log dir).
  Human-readable, one line per document.
- **Scheduler log:** `cron.out` (cron) or `journalctl --user -u remarkable-sync`
  (systemd).
- **Health monitoring:** set `REMARKABLE_SYNC_HEALTHCHECK_URL` (e.g. a free
  [healthchecks.io](https://healthchecks.io) check). The script pings `/start`,
  then the base URL on success or `/fail` on failure. Unset = skipped silently.
- **Updating to a new version:**
  ```bash
  cd ~/remarkable-obsidian-sync
  git pull
  source .venv/bin/activate
  pip install -r requirements.txt
  ```
  The state cache and config are untouched by `git pull` (both gitignored).

---

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| `rmapi binary not found` | Ensure `~/.local/bin` is on the PATH the scheduler uses; or set `rmapi.binary` to the absolute path in `config.yaml`. |
| Cron job does nothing | cron has a minimal PATH/env. Use absolute paths (the venv python + full script path) — `install_cron.py` already does this. Check `cron.out`. |
| `vault_raw_path does not exist` | Create the folder, or fix the path. The tool never creates anything outside it. |
| OCR not happening | Optional. Install `tesseract` + `pip install -r requirements-ocr.txt`, or leave it — sync still works. |
| Nothing re-syncs | That's the cache working. Use `--force` to re-sync everything. |

Run `python3 verify_deploy.py` any time for a full PASS/FAIL/SKIP health report.
