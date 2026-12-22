# Google Drive Bulk Downloader

A clean, open-source Python desktop app for **Windows, macOS, and Linux** that downloads **publicly shared Google Drive folders and files** one by one — no bulk zip splitting, smart crash-safe pause/resume, SHA-256 verification, monochrome Black & White dynamic UI (`Auto` / `Light` / `Dark`), portable-ready config, and built-in GitHub repo-sync updates.

## Screenshots

### Active Download (Light Theme)
![Google Drive Bulk Downloader — Light theme active download](assets/screenshots/main_light.png)

### Preview Ready & Item Count (Dark Theme)
![Google Drive Bulk Downloader — Dark theme preview ready with file count](assets/screenshots/main_dark.png)

### Private & Missing Link Reminder
![Private and missing link reminder banner](assets/screenshots/link_warning.png)

## Run From Source (Windows, Linux, macOS)

Requires **Python 3.10+** (with `tkinter`).

| Platform | Quick Launcher | Shortcut & App Icon |
| --- | --- | --- |
| **Windows** | Double-click **`Run_Windows.bat`** | Built into the app (`assets\app_icon.ico`) |
| **Linux** (Ubuntu, Debian, Mint, Fedora, Arch, openSUSE) | Run **`./Run_Linux.sh`** (auto-creates local `.venv` safely if needed) | Built into the app (`assets/app_icon.png`) |
| **macOS** (Apple Silicon & Intel) | Double-click **`Run_macOS.command`** (auto-creates local `.venv` safely if needed) | Built into the app (`assets/app_icon.icns`) |

> **Optional app shortcuts:** The app never interrupts first launch with a shortcut prompt. Add or remove Desktop / Start Menu / App List and project-folder shortcuts manually in **Settings → Shortcuts**. If you move the project folder, existing shortcuts can be updated automatically (or refreshed manually); no shortcut is created unless you choose to add one.
>
> **Note for macOS / Linux after cloning from GitHub:** Run `chmod +x Run_Linux.sh Run_macOS.command` once (or commit with `git update-index --chmod=+x`). On macOS, the first time you double-click `Run_macOS.command`, right-click → **Open**.

## How to Use

1. **Paste your Google Drive link(s)** — one per line for multiple folders/files (use **Paste**, `Ctrl+V`, or **Import .txt**). Links must be shared as **"Anyone with the link"**.
2. **Choose where to save** your files. If the folder (or a remembered folder) has saved or interrupted progress, the app detects it automatically and offers **Resume Now** / **Switch & Resume**.
3. Click **Download Files**:
   - While running, the button turns into **Pause** (saves exact byte progress and `.gdrive_part` temp file so **Resume** continues right where it stopped).
   - **Cancel** stops, clears the queue, and removes unfinished `.gdrive_part` temp files — **already saved files are never deleted**.
   - Toggle **◑ Auto / ○ Light / ● Dark** in the header for the monochrome Black & White theme, or **Hide Files** for a compact view.
   - Click **Preview First** to scan a folder before downloading. Preview indexes files in the selected destination without creating empty download folders; clicking **Download Files** reuses that exact preview, then writes only the real Drive folder/file structure. Recovery databases and run locks are stored in the app's data folder—not beside your downloads—so they do not clutter the destination.
   - Existing in-folder recovery databases are migrated automatically the next time that destination is opened. Incomplete `.gdrive_part` transfer files remain beside their target only while a transfer is paused or needs retry, so they can resume safely; completed/cancelled partials are removed automatically. The Drive root folder is the intended output; repeat scans reuse it, and a collision suffix is added only when the destination already contains that name.
   - Existing files are handled automatically: verified files are kept, partial downloads resume, and missing or damaged files are repaired/re-downloaded. There are no skip/overwrite choices to risk replacing good files. Failed files retry on resume or reconnect; when the app opens, it shows saved progress and waits for you to choose **Resume Now**. Summary reports auto-save to `data/last_report.csv`; repo updates are checked in the background, and existing shortcut maintenance is configurable in **Settings**.
   - Open **Settings → Updates** to review live repo changes (`+` added / `~` changed / `-` removed) and confirm before syncing.

## Key Capabilities

- **Private & missing link reminders**: Checks pasted links in the background (without false warnings when offline) and reminds you to set sharing to **"Anyone with the link"**. When multiple links are pasted, the exact locked or missing URLs are listed individually.
- **Any file type & extensionless files**: Downloads all shared files verbatim (archives, videos, models, code, Colab notebooks, `.html`, dotfiles, and files with no extension at all). Google web apps that cannot be exported as regular files (Forms, Sites, Maps, Apps Script, Jamboard) always get clickable `.url` link files, so those shared items are never silently omitted.
- **Smart Resume & interruption recovery**: Automatically detects power-cut/crash interruptions, saved progress per URL, remembered progress in other folders (`Switch & Resume`), and orphan `.gdrive_part` files. It automatically resumes after internet reconnects; at startup it reports saved progress and waits for your confirmation before using the network.
- **Live GitHub repo-sync updater**: Checks [`vinaykumardoredla/GdriveDownloader`](https://github.com/vinaykumardoredla/GdriveDownloader) on launch and periodically (configurable interval in **Settings → Updates**), shows IDE-style green/amber/red `+ / ~ / -` diffs on rescan, verifies Git blob SHA-1 checksums, preserves dotfiles accurately (`.gitignore`, `.gitattributes`, `.github/`), and asks for confirmation before syncing added, overwritten, and removed files (keeping `data/`, `downloads/`, `.venv/`, `.git/`, shortcuts, and personal files safe).
- **No API key & no app file-count cap**: Uses public `embeddedfolderview` with `_DRIVE_ivd` metadata enrichment/fallback — zero setup required and no limit on total files, subfolders, or URLs. *(Google itself caps a single folder's unauthenticated embedded view around ~500 direct items; split huge single folders into subfolders or paste individual file links for any remaining items.)*
- **Google Drive edge cases**: Virus-scan confirmation bypass (`drive.usercontent.google.com`), 24h download quota detection, private-link/404 detection, HTTP 429 exponential backoff, CAPTCHA pause (never bypassed), automatic standard-format export for Google Docs/Sheets/Slides/Drawings (no format controls needed), shortcut cycle guard, and local duplicate-ID copy.
- **Failsafe integrity & auto-repair**: Verifies storage health (free space, write/read roundtrip probe, FAT32 4 GB limit), computes single-pass MD5 + SHA-256 + 4 MiB block hashes while downloading, repairs corrupted partial blocks in place via HTTP `Range` (or trims and resumes cleanly), and automatically verifies/re-downloads missing or silently corrupted files when resuming after an interruption or detected disk issue.
- **Crash-safe & cross-platform**: HTTP `Range` byte-level resume validates exact range boundaries, full-object size, and identity encoding before appending; malformed or compressed responses are rejected rather than risking mixed/corrupt files. Atomic `.gdrive_part` → final rename, per-destination SQLite WAL manifest in app data (with automatic legacy migration) + disk reconciliation, an exclusive PID lock in app data, filename sanitization, deterministic collision suffixes, and Windows long-path (`\\?\`) support. Native OpenSSL C hashing uses hardware SHA acceleration automatically on x86_64, ARM64, and Apple Silicon.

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
- `tools/` — Icon generator (`generate_icon.py`) and build script (`build_release.py`)
- `tests/` — Unit and end-to-end integration tests (local mock HTTP & GitHub repo/Releases servers)

## Support

If this tool helped you, please consider supporting me on YouTube by subscribing, liking, and sharing:

- **YouTube (VKD):** [https://www.youtube.com/@vinaykumardoredla](https://www.youtube.com/@vinaykumardoredla)
- **Support via Razorpay:** [https://razorpay.me/@vinaykumardoredla](https://razorpay.me/@vinaykumardoredla)

Every bit of support means a lot — thank you!

## License

[MIT License](LICENSE)
