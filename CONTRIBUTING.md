# Contributing & Publishing Releases

## Local Development

Source checkouts require Python 3.10+ with Tkinter. The platform launchers can install/validate the OS runtime where supported, then use `tools/bootstrap_runtime.py` to prepare an isolated `.venv`. A `.venv` isolates Python packages; it does not bundle Python or OS Tk libraries.

```bash
python -m pip install -r requirements.txt
python main.py
```

For users who should not install Python, publish/download the platform-specific **Portable** release built by PyInstaller. Those archives bundle the app runtime and dependencies in one extracted folder.

## Running Automated Tests

```bash
python -m unittest discover -s tests -v
```

## Building Portable Packages Locally

```bash
python -m pip install pyinstaller pillow
python tools/build_release.py --version 1.0.0 --repo yourname/GdriveDownloader
```

## Publishing a Multi-Platform GitHub Release

1. Update `APP_VERSION` in `gdrive_dl/app_info.py` (optional — tag version is also stamped automatically during CI).
2. Commit and push your changes to `main`.
3. Create and push a version tag:

```bash
git tag v1.0.0
git push origin v1.0.0
```

GitHub Actions (`.github/workflows/release.yml`) will automatically:
- Run the test suite.
- Build zero-Python portable executables for **Windows x64**, **macOS Apple Silicon (arm64)**, **macOS Intel (x64)**, and **Linux x64**.
- Stamp each build with your GitHub `owner/repo` and tag version so built-in **Check for Updates** works automatically.
- Generate `.app_manifest.json` (for safe add/overwrite/remove folder updates without touching user data) and `SHA256SUMS.txt`.
- Publish all portable archives directly to your GitHub Releases page!
