# Google Drive Bulk Downloader

A clean, open-source Python desktop app for **Windows, macOS, and Linux** that downloads **publicly shared Google Drive folders and files** one by one — no bulk zip splitting, smart crash-safe pause/resume, SHA-256 verification, monochrome Black & White dynamic UI (`Auto` / `Light` / `Dark`), portable same-folder config, and built-in GitHub repo-sync and release updates.

## Screenshots

### Active Download (Light Theme)
![Google Drive Bulk Downloader — Light theme active download](assets/screenshots/main_light.png)

### Smart Resume & Interruption Detection (Dark Theme)
![Google Drive Bulk Downloader — Dark theme smart resume banner](assets/screenshots/main_dark.png)

| Private & Missing Link Reminder | Integrity, Auto-Repair & Hardware Settings |
| :---: | :---: |
| ![Private and missing link reminder banner](assets/screenshots/link_warning.png) | ![Settings Advanced tab with integrity and hardware engine](assets/screenshots/settings_advanced.png) |

## Run From Source (Windows, Linux, macOS)

Requires **Python 3.10+** (with `tkinter`).

| Platform | Quick Launcher | Shortcut & App Icon |
| --- | --- | --- |
| **Windows** | Double-click **`Run_Windows.bat`** | Built into the app (`assets\app_icon.ico`) |
| **Linux** (Ubuntu, Debian, Mint, Fedora, Arch, openSUSE) | Run **`./Run_Linux.sh`** (auto-creates local `.venv` safely if needed) | Built into the app (`assets/app_icon.png`) |
| **macOS** (Apple Silicon & Intel) | Double-click **`Run_macOS.command`** (auto-creates local `.venv` safely if needed) | Built into the app (`assets/app_icon.icns`) |

> **Built-in automatic shortcuts (no extra scripts needed):** After launching, the app runs a tiny background check. If no Desktop / Start Menu / App List shortcut exists yet, it pops up a one-time prompt offering to add them (plus an icon-bearing shortcut right inside this project folder). If you move the folder later, launching it once from the new location automatically detects and repairs existing shortcuts. Manage them anytime in **Settings → Shortcuts** and configure updates in **Settings → Updates**.
>
> **Note for macOS / Linux after cloning from GitHub:** Run `chmod +x Run_Linux.sh Run_macOS.command` once (or commit with `git update-index --chmod=+x`). On macOS, the first time you double-click `Run_macOS.command`, right-click → **Open**.

## Optional Portable Multi-Platform Builds (GitHub Releases)

There is no installer app — when a version tag (e.g. `v1.0.0`) is pushed to GitHub, `.github/workflows/release.yml` builds plain portable archives directly from source:

| Platform | Archive |
| --- | --- |
| **Windows (64-bit)** | `GdriveDownloader-v*-Windows-x64-Portable.zip` |
| **macOS (Apple Silicon M1–M4)** | `GdriveDownloader-v*-macOS-arm64-Portable.zip` |
| **macOS (Intel)** | `GdriveDownloader-v*-macOS-x64-Portable.zip` |
| **Linux (64-bit)** | `GdriveDownloader-v*-Linux-x64-Portable.tar.gz` |

Portable builds include `portable.flag` (keeping settings in `./data/settings.json`) and `.app_manifest.json` so **Check for Updates** can safely add new files, overwrite changed files, and remove obsolete app files without touching `data/`, `downloads/`, or personal files.

## How to Use

1. **Paste your Google Drive link(s)** — one per line for multiple folders/files, or click **Import .txt**. Links must be shared as **"Anyone with the link"**.
2. **Choose where to save** your files. If the folder (or a remembered folder) has saved or interrupted progress, the app detects it automatically and offers **Resume Now** / **Switch & Resume**.
3. Click **Download Files**:
   - While running, the button turns into **Pause** (saves exact byte progress and `.gdrive_part` temp file so **Resume** continues right where it stopped).
   - **Cancel** stops, clears the queue, and removes unfinished `.gdrive_part` temp files — **already saved files are never deleted**.
   - Toggle **◑ Auto / ○ Light / ● Dark** in the header for the monochrome Black & White theme, or **Hide Files** for a compact view.
   - Use **More ▾** to preview a folder first, **Verify & Repair Downloaded Files**, retry failed/daily-limited files, clear the queue, open a previous folder, export a CSV/JSON report, check for updates, or create shortcuts.
   - Open **Settings → Updates** to review live repo changes (`+` added / `~` changed / `-` removed) and confirm before syncing.

## Key Capabilities

- **Private & missing link reminders**: Checks pasted links in the background (without false warnings when offline) and reminds you to set sharing to **"Anyone with the link"**. When multiple links are pasted, the exact locked or missing URLs are listed individually.
- **Any file type & extensionless files**: Downloads all shared files verbatim (archives, videos, models, code, Colab notebooks, `.html`, dotfiles, and files with no extension at all) and saves clickable `.url` links for web-only Google apps (Forms/Sites/Maps).
- **Smart Resume & interruption recovery**: Automatically detects power-cut/crash interruptions, saved progress per URL, remembered progress in other folders (`Switch & Resume`), and orphan `.gdrive_part` files — and auto-resumes when internet reconnects after a drop.
- **Live GitHub repo-sync updater**: Checks [`vinaykumardoredla/GdriveDownloader`](https://github.com/vinaykumardoredla/GdriveDownloader) on launch and periodically (configurable interval in **Settings → Updates**), shows IDE-style green/amber/red `+ / ~ / -` diffs on rescan, verifies Git blob SHA-1 checksums, and asks for confirmation before syncing added, overwritten, and removed files (keeping `data/`, `downloads/`, `.venv/`, `.git/`, shortcuts, and personal files safe). Frozen portable builds check GitHub Releases automatically.
- **>50-file folders**: Uses public `embeddedfolderview` (up to ~500 items per folder) with `_DRIVE_ivd` metadata enrichment/fallback. Optional free Google Drive API v3 key in **Settings → Advanced** supports unlimited pagination (500+ items/folder) and MD5 verification.
- **Google Drive edge cases**: Virus-scan confirmation bypass (`drive.usercontent.google.com`), 24h download quota detection, private-link/404 detection, HTTP 429 exponential backoff, CAPTCHA pause (never bypassed), Google Docs/Sheets/Slides/Drawings export, shortcut cycle guard, and local duplicate-ID copy.
- **Failsafe integrity & auto-repair**: Verifies storage health (free space, write/read roundtrip probe, FAT32 4 GB limit), computes single-pass MD5 + SHA-256 + 4 MiB block hashes while downloading, repairs corrupted partial blocks in place via HTTP `Range` (or trims and resumes cleanly), and adds **More ▾ → Verify & Repair Downloaded Files** to detect and re-download missing or silently corrupted files.
- **Crash-safe & cross-platform**: HTTP `Range` byte-level resume, atomic `.gdrive_part` → final rename, SQLite WAL manifest (v2 with automatic v1 migration) + disk reconciliation, destination PID lock file, filename sanitization, deterministic collision suffixes, and Windows long-path (`\\?\`) support. Native OpenSSL C hashing uses hardware SHA acceleration automatically on x86_64, ARM64, and Apple Silicon.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Project Layout

- `Run_Windows.bat` / `Run_Linux.sh` / `Run_macOS.command` — Cross-platform source launchers (shortcut & icon creation is built into the app)
- `main.py` — Entry point (`--create-shortcuts` supported)
- `gdrive_dl/` — Core engine (`app_info.py`, `models.py`, `url_parser.py`, `path_utils.py`, `state_store.py`, `integrity.py`, `drive_client.py`, `downloader.py`, `engine.py`, `shortcuts.py`, `updater.py`)
- `gui/` — Dynamic monochrome Black & White Tkinter/ttk UI (`app.py`, `theme.py`, `widgets.py`)
- `assets/` — App icons (`.ico`, `.png`, `.icns`) and UI screenshots (`screenshots/`)
- `tools/` — Icon generator (`generate_icon.py`) and optional portable archive script (`build_release.py`)
- `tests/` — Unit and end-to-end integration tests (local mock HTTP & GitHub repo/Releases servers)

## Support

If this tool helped you, please consider supporting me on YouTube by subscribing, liking, and sharing:

- **YouTube (VKD):** [https://www.youtube.com/@vinaykumardoredla](https://www.youtube.com/@vinaykumardoredla)
- **Support via Razorpay:** [https://razorpay.me/@vinaykumardoredla](https://razorpay.me/@vinaykumardoredla)

Every bit of support means a lot — thank you!

## License

[MIT License](LICENSE)
