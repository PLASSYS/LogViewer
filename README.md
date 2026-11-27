# Plassys Log Viewer

A fast and easy-to-use desktop viewer for **DaLEK `.log` files**.
Open one or several log files, choose the curves you want to see, zoom in on the details, annotate points of interest, read statistics on what is on screen, and export it all to CSV or Excel.

> License: [GPL-3.0-or-later](LICENSE) — © 2026 Plassys

---

## Table of contents

- [Features](#features)
- [Installation](#installation)
- [Using the viewer](#using-the-viewer)
- [Language](#language)
- [Settings](#settings)
- [For developers](#for-developers)
- [License](#license)

---

## Features

### Open and compare log files

- Open a single `.log` file, or **select several files at once** to display them on the same chart.
- Even very large files open instantly and stay smooth to navigate.
- When several files are loaded, each curve is prefixed with a short file label so you always know where it comes from.
- **Time offset per file**: shift a file in time to align it with the others. Type a value in seconds (`90`, `1.5`), with units (`9m`, `1h30m15s`, `2h30`) or as a clock (`1:30`, `02:30:00`). Use the mouse wheel on the box for quick adjustments.

### Choose your curves

- Searchable curve list: type a few letters to filter.
- **Check all / Uncheck all** buttons apply to the curves currently shown by the filter, and display how many they concern.
- Click anywhere on a curve's row to show or hide it.

### Browse your data

- **Zoom with the mouse wheel**, centred on the cursor.
- **Pan by dragging** with the left mouse button — no tool to activate.
- Rectangle zoom, back/forward history, reset view and image saving through the toolbar.
- **Live tooltip** following the cursor, showing the value of every displayed curve with its own number format and unit. The curve closest to the cursor is highlighted.
- Choose between two sampling levels:
  - **Fast sampling** (default): quick to load, ideal for browsing; the percentage of the file read and the time between two points are shown.
  - **100 %**: loads every sample for full detail when zooming in deeply.

### Time axis

- **Elapsed time** (default): starts at zero at the first measurement, with a readable format adapted to the log duration.
- **Date display**: shows real calendar dates and times. The start time is read from the file name (e.g. `Recipe_Mon_03_06_2024_14_35_00.log`).

### Vertical scales

- **1 axis**: a single Y axis, with a *Logarithmic scale* checkbox. The best scale (linear or logarithmic) is chosen automatically until you decide yourself.
- **2 axes**: a **linear axis on the left** and a **logarithmic axis on the right**. Pick the axis of each curve directly in the curve list — handy for plotting pressures next to temperatures or voltages.
- Pressure-type curves (pirani, penning, baratron, torr…) are automatically proposed on the logarithmic axis. Right-click a curve to change its default axis; your choice is remembered.

### Annotations and measurements

- **Click** on a curve to place an annotation showing the curve name, time and value of the nearest point.
- **Drag** an annotation to move it, **right-click** it to remove it, or use **Clear annotations** to remove them all.
- **Click an annotation** to mark it (thicker border). The two marked annotations give you the **time difference (Δt)** and the **value difference (ΔY)** between them.
- A **statistics panel** under the chart shows the **Min, Max, Mean and Median** of each curve over exactly what is visible on screen. It updates as you zoom and pan.

### Export

- **Export (CSV / XLSX)** the selected curves for the **area currently visible** on the chart.
- Includes the file name, the timestamp and the elapsed time, followed by one column per curve.
- CSV: choose `;` with decimal comma (Excel in French and many European languages) or `,` with decimal point.
- XLSX: one sheet per file, with real numbers and real Excel dates.
- The export folder is remembered for next time.

### Comfort

- Interface available in several languages, switchable instantly.
- Your preferences (language, last folders, axis choices) are saved between sessions.

---

## Installation

1. Go to the **[Releases](../../releases)** page of this repository.
2. Download the latest release archive.
3. Extract the downloaded folder anywhere you like.
4. Run **`Plassys LogViewer.exe`** inside it.

No installation or administrator rights are required. To uninstall, simply delete the folder.

---

## Using the viewer

| Action                                  | Result                                              |
|-----------------------------------------|-----------------------------------------------------|
| **Load a log file**                     | Open one or several `.log` files                    |
| Mouse wheel on the chart                | Zoom in / out around the cursor                     |
| Left click + drag on the chart          | Pan                                                 |
| Left click on the chart                 | Add or remove an annotation on the nearest point    |
| Left click on an annotation             | Mark / unmark it for the Δ line                     |
| Left click + drag on an annotation      | Move the annotation                                 |
| Right click on an annotation            | Remove it                                           |
| Right click on a curve in the list      | Set its default axis (2-axis mode)                  |
| Toolbar **Home**                        | Return to the default view                          |
| Toolbar **Zoom**                        | Zoom on a rectangle                                 |

**Tip:** keep the fast sampling for browsing large files, and switch to **100 %** when you need the finest detail or a full-resolution export.

---

## Language

The interface language follows your system language when a translation is available, and can be changed at any time from the selector at the top right.

Translations are plain CSV files stored in the `locales` folder next to `LogViewer.exe`. You can edit or add a language there without rebuilding anything.

Translations can also be edited on Crowdin here : https://crowdin.com/project/plassys-log-viewer (free account needed). New languages can be requested through the "Contact" link or by reaching out to Plassys by mail. A new release adding the language can be made on demand.

## Settings

Your preferences are saved per user, outside of the application folder:

| OS      | Location                                               |
|---------|--------------------------------------------------------|
| Windows | `%APPDATA%\Plassys\Plassys Log Viewer.ini`             |
| Linux   | `~/.config/Plassys/Plassys Log Viewer.ini`             |
| macOS   | `~/Library/Preferences/Plassys/Plassys Log Viewer.ini` |

---

## For developers

Requirements: Python 3.10+ and the packages listed in `requirements.txt` (PyQt6, matplotlib, numpy, openpyxl).

```bash
pip install -r requirements.txt
python main.py
```

> ⚠ Do not install PyQt6 and PySide6 in the same environment.

To build the executable with [PyInstaller](https://pyinstaller.org):

```bash
pip install pyinstaller
pyinstaller --noconfirm --clean LogViewer.spec
```

The spec expects `icon.ico` and a `locales/` folder at the repository root.

| File               | Role                                                         |
|--------------------|--------------------------------------------------------------|
| `main.py`          | Controller and entry point                                   |
| `view.py`          | Main window (PyQt6)                                          |
| `chart_manager.py` | Chart, interactions, statistics and export                   |
| `data_loader.py`   | DaLEK `.log` file reading                                    |
| `user_settings.py` | Persistent user settings                                     |
| `i18n.py`          | Translations                                                 |
| `LogViewer.spec`   | PyInstaller build configuration                              |

---

## License

This program is free software, distributed under the terms of the **GNU General Public License v3.0 or later**. See [LICENSE](LICENSE) for details.
