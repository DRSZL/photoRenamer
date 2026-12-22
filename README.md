# photoRenamer 📸

A **fully offline** desktop tool that renames photos based on their capture
date – scheme `YYYY_MM_DD_HHMMSS.ext` (e.g. `2021_07_15_093000.jpg`). There
is **no network connection**: all images, EXIF data and logs stay solely on
your machine.

Technically: a Python backend using
[pywebview](https://pywebview.flowlib.org/) (native window frame) + a single
`ui.html` as the interface.

---

## What the tool does

- **Recursive folder scan** – tree with checkboxes. Subfolders are selected
  individually; a deselected subfolder is left alone even if its parent is
  selected.
- **Live preview** – thumbnail, new name and old name of every photo, updated
  as you tick folders. **Not a single file is touched until you click
  "Rename".**
- **Date detection** with an EXIF metadata fallback chain:
  `DateTimeOriginal` → `DateTimeDigitized` → `DateTime`. For photos without a
  capture date you choose in the preview: keep the name (default) or use the
  file's modified date, which is often just the download time.
- **Existing files are never overwritten** – if a target name is taken by the
  time of renaming, the photo is skipped and listed with the reason.
- **Undo per run** – the start screen lists the most recent runs. A
  `.photo_renamer_undo.json` is written per folder *before* the first file is
  renamed, so undo also works after restarting or after an aborted run.
- **Stop** a run at any time; finished photos stay renamed and can be undone.
- **Log** – a `rename_log.txt` is written per folder in the UI language
  (DE / EN / FR / ES / PL).
- **HEIC support** when `pillow-heif` is installed (without the library
  `.heic` files are skipped).
- **Light and dark** appearance, following the system setting.
- Runs on a background thread; the UI stays responsive with thousands of
  images.
- Keyboard: `Ctrl/Cmd+K` = add folder, `Ctrl/Cmd+Enter` = rename.

Settings and the list of folders with undo data are stored in
`PhotoRenamer/state.json` in the user profile (`%APPDATA%` on Windows).

Supported formats: `.jpg .jpeg .png .tiff .tif .webp` (+ `.heic` with
pillow-heif). Video/RAW are intentionally **not** supported.

---

## Requirements

- **Python 3.8 or newer** (the tool uses f-strings and `Image.Exif` –
  Python 2 will not work).
- OS: Windows, macOS or Linux (Windows, of course, for the `.exe`).
- Dependencies in `requirements.txt`:
  - `pywebview` – native window
  - `pillow` – image/EXIF access
  - `pillow-heif` – optional, for `.heic`

---

## Option A: Run as Python code

1. Get the repository (clone, or download and unzip the ZIP).
2. (Recommended) create a virtual environment:

   **Windows (PowerShell):**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
   **macOS / Linux:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

4. Run:
   ```bash
   python photo_organizer.py
   ```

The window opens; choose a folder, review the preview, rename. Done.

> Note: `ui.html` must sit next to `photo_organizer.py` – the interface is
> loaded from there.

---

## Option B: Build your own Windows `.exe`

This uses [PyInstaller](https://pyinstaller.org/). The key point is that
`ui.html` must be **bundled into the EXE** – the code finds it at runtime via
`resource_path()` (which handles PyInstaller's `sys._MEIPASS` automatically).

1. On a **Windows machine**, install the dependencies + PyInstaller:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt pyinstaller
   ```

2. Build (a single EXE, no console window):
   ```powershell
   pyinstaller --onefile --windowed `
     --name photoRenamer `
     --add-data "ui.html;." `
     --collect-all pillow_heif `
     photo_organizer.py
   ```

   What the options mean:
   - `--onefile` – everything in **one** `photoRenamer.exe`.
   - `--windowed` – no black console window (pure GUI app).
   - `--name photoRenamer` – name of the output file.
   - `--add-data "ui.html;."` – bundles `ui.html` into the EXE.
     **Caution:** on Windows the separator is a **semicolon** (`;`), on
     macOS/Linux a **colon** (`ui.html:.`).
   - `--collect-all pillow_heif` – ensures the HEIC library is fully
     included. Omit it if you don't need HEIC / `pillow-heif` isn't installed.

3. The result is at `dist\photoRenamer.exe`. That file is standalone and can
   be shared without a Python installation.

Optional custom icon:
```powershell
pyinstaller --onefile --windowed --name photoRenamer `
  --add-data "ui.html;." --collect-all pillow_heif `
  --icon myicon.ico photo_organizer.py
```

### If the EXE won't start

- **Blank / white window:** `ui.html` was not embedded – check the
  `--add-data` argument and the semicolon on Windows.
- **HEIC files missing:** add `--collect-all pillow_heif`.
- **pywebview error on startup:** on Windows pywebview uses the Microsoft
  Edge WebView2 runtime. It is usually present on current Windows 10/11
  systems; otherwise run Microsoft's "Evergreen WebView2 Runtime" installer
  once.
- For debugging, drop `--windowed` so error messages appear in a console
  window.

---

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The suite stubs `webview`, so it runs headless without pywebview. Covered:
EXIF parsing and the fallback chain, image counting, folder selection, the
preview collision logic, repeated runs, overwrite protection, the re-entrancy
guard, paging and thumbnails, stopping a run, and rename + undo (multiple
runs, aborted runs, conflicts, "restart").

---

## Project structure

```
photo_organizer.py        Backend: scan, EXIF, rename, undo, logging
ui.html                   Complete UI (HTML/CSS/JS, 5 languages)
requirements.txt          Runtime dependencies
requirements-dev.txt      + pytest for the tests
tests/                    pytest suite (headless, webview stubbed)
```

Everything offline, no telemetry, no external calls.
