# Google Drive Bulk Downloader

A clean, open-source Python desktop app for **Windows, macOS, and Linux** that downloads **publicly shared Google Drive folders and files** one by one — no bulk zip splitting, smart crash-safe pause/resume, SHA-256 verification, monochrome Black & White dynamic UI (`Auto` / `Light` / `Dark`), portable-ready config, and built-in GitHub repo-sync updates.

## Requirements

For a source checkout, you need:

- **Python 3.10 or newer** (CPython)
- **Tkinter** — included with the official Windows/macOS Python installers; commonly installed as `python3-tk` on Debian/Ubuntu, `python3-tkinter` on Fedora, or `tk` on Arch
- **Project packages** from `requirements.txt`: `requests>=2.31.0` and `beautifulsoup4>=4.12.0`
- Internet access for first-run setup if the required runtime or packages are not already available

**Automatic environment setup:** Run `Run_Windows.bat`, `Run_Linux.sh`, or `Run_macOS.command`; each checks for Python/Tk, installs missing OS-level runtime pieces where supported, and uses the shared bootstrap to verify pip/venv and prepare an isolated `.venv` for the app packages (network access and administrator approval may be needed).

## Latest UI Screenshots

### Active Download — Light Theme
![Current Google Drive Downloader UI in the light theme during an active download](assets/screenshots/main_light.png)

### Preview Ready — Dark Theme
![Current Google Drive Downloader UI in the dark theme with a folder preview ready](assets/screenshots/main_dark.png)

### Private & Missing Link Reminder
![Current UI reminder for private and missing Google Drive links](assets/screenshots/link_warning.png)

## Run From Source (Windows, Linux, macOS)

The source launchers validate Python, Tkinter, pip/venv support, and the project packages. They reuse a working local runtime when one is present, repair the app-managed `.venv`, and keep third-party packages isolated from other projects. For a manual setup, run:

```bash
python -m pip install -r requirements.txt
python main.py
```

| Platform | Automatic source setup | Portable release |
| --- | --- | --- |
| **Windows** | `Run_Windows.bat` checks local/system Python and Tkinter. If unavailable, it offers official Python 3.12 installation through `winget`, then prepares `.venv`. | Extract the Windows portable ZIP and run `GdriveDownloader.exe`. |
| **Linux** (Ubuntu, Debian, Mint, Fedora, Arch, openSUSE) | `./Run_Linux.sh` checks Python 3.10+ and Tkinter, then uses `apt`, `dnf`, `pacman`, or `zypper` with root/`sudo` to install distro Python/Tk/pip/venv packages as needed. It then prepares `.venv`. | Extract the Linux portable archive and run `GdriveDownloader`. |
| **macOS** (Apple Silicon & Intel) | `Run_macOS.command` checks local/system Python and Tkinter. If unavailable, it uses Homebrew or asks before installing official Homebrew; then it installs matching Python 3.12/Tk formulas and prepares `.venv`. | Extract the macOS portable ZIP and open `GdriveDownloader.app`. |

> **Core setup:** The required pieces are CPython 3.10+, Tkinter, pip/venv support, and the packages above. No compiler, Node.js, Java, CUDA, or extra SDKs are needed. The launchers use the platform's trusted installer/package manager for Python and OS-level Tk support. A system install may need internet access and administrator approval. The macOS launcher asks before installing Homebrew; no system package manager is installed silently, and OS permissions are never bypassed.
>
> **Source checkout vs. portable app:** `.venv` isolates this project's Python packages, but it is not a copy of Python and does not replace OS Tk libraries. A source checkout therefore still needs usable system Python (or an explicitly bundled runtime under `runtime/` / `.runtime/`, such as `runtime/python.exe` on Windows or `runtime/bin/python3` on macOS/Linux). The bootstrap validates Python version, Tkinter, pip, and packages before using it. For one extracted folder and no Python/pip setup, use the **Portable** archive when a versioned [GitHub Release](https://github.com/vinaykumardoredla/GdriveDownloader/releases) is published; the release workflow builds it from a version tag. The PyInstaller build includes the app's Python runtime, Tk, and Python packages in its platform-specific bundle; no global Python installation is required. Normal OS windowing/system libraries are still supplied by Windows, Linux, or macOS.
>
> **When automatic setup cannot proceed:** A read-only/managed machine, missing admin rights, unavailable package repositories, or an unsupported/old Linux distribution can block system installation. The launcher reports the next step instead of claiming setup succeeded. Install Python 3.10+ with Tkinter and rerun it, or use the matching portable release. The bootstrap uses a user-cache environment if the project directory cannot be written.
>
> **Optional app shortcuts:** If no Desktop or App List shortcut exists, the app offers to create selected shortcuts on first launch. You can also add or remove Desktop / Start Menu / App List and project-folder shortcuts manually in **Settings → Shortcuts**. If you move the project folder, existing shortcuts can be updated automatically (or refreshed manually).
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
- **Live GitHub repo-sync updater**: Checks [`vinaykumardoredla/GdriveDownloader`](https://github.com/vinaykumardoredla/GdriveDownloader) on launch and periodically (configurable interval in **Settings → Updates**), shows IDE-style green/amber/red `+ / ~ / -` diffs on rescan, verifies Git blob SHA-1 checksums, preserves dotfiles accurately (`.gitignore`, `.gitattributes`, `.github/`), and asks for confirmation before syncing added, overwritten, and removed files (keeping `data/`, `downloads/`, Python runtime folders (`runtime/`, `.runtime/`, `venv/`, `.env/`), `.venv/`, `.git/`, shortcuts, and personal files safe).
- **No API key & no app file-count cap**: Uses public `embeddedfolderview` with `_DRIVE_ivd` metadata enrichment/fallback — zero setup required and no limit on total files, subfolders, or URLs. *(Google itself caps a single folder's unauthenticated embedded view around ~500 direct items; split huge single folders into subfolders or paste individual file links for any remaining items.)*
- **Google Drive edge cases**: Virus-scan confirmation bypass (`drive.usercontent.google.com`), 24h download quota detection, private-link/404 detection, HTTP 429 exponential backoff, CAPTCHA pause (never bypassed), automatic standard-format export for Google Docs/Sheets/Slides/Drawings (no format controls needed), shortcut cycle guard, and local duplicate-ID copy.
- **Failsafe integrity & auto-repair**: Verifies storage health (free space, write/read roundtrip probe, FAT32 4 GB limit), computes single-pass MD5 + SHA-256 + 4 MiB block hashes while downloading, repairs corrupted partial blocks in place via HTTP `Range` (or trims and resumes cleanly), and automatically verifies/re-downloads missing or silently corrupted files when resuming after an interruption or detected disk issue.
- **Crash-safe & cross-platform**: HTTP `Range` byte-level resume validates exact range boundaries, full-object size, and identity encoding before appending; malformed or compressed responses are rejected rather than risking mixed/corrupt files. Atomic `.gdrive_part` → final rename, per-destination SQLite WAL manifest in app data (with automatic legacy migration) + disk reconciliation, an exclusive PID lock in app data, filename sanitization, deterministic collision suffixes, and Windows long-path (`\\?\`) support. Native OpenSSL C hashing uses hardware SHA acceleration automatically on x86_64, ARM64, and Apple Silicon.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Project Layout

- `Run_Windows.bat` / `Run_Linux.sh` / `Run_macOS.command` — Cross-platform source launchers (check Python/Tk, invoke the shared environment bootstrap, and use a local runtime when bundled)
- `main.py` — Entry point (`--create-shortcuts` supported)
- `gdrive_dl/` — Core engine (`app_info.py`, `models.py`, `url_parser.py`, `path_utils.py`, `state_store.py`, `integrity.py`, `drive_client.py`, `downloader.py`, `engine.py`, `shortcuts.py`, `updater.py`)
- `gui/` — Dynamic monochrome Black & White Tkinter/ttk UI (`app.py`, `theme.py`, `widgets.py`)
- `assets/` — App icons (`.ico`, `.png`, `.icns`) and UI screenshots (`screenshots/`)
- `tools/` — Runtime bootstrap (`bootstrap_runtime.py`), icon generator (`generate_icon.py`), and build script (`build_release.py`)
- `tests/` — Unit and end-to-end integration tests (local mock HTTP & GitHub repo/Releases servers)

## Support

If this tool helped you, please consider supporting me on YouTube by subscribing, liking, and sharing:

- **YouTube (VKD):** [https://www.youtube.com/@vinaykumardoredla](https://www.youtube.com/@vinaykumardoredla)
- **Support via Razorpay:** [https://razorpay.me/@vinaykumardoredla](https://razorpay.me/@vinaykumardoredla)

Every bit of support means a lot — thank you!

## License

[MIT License](LICENSE)
