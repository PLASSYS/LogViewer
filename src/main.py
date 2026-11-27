# Copyright (C) 2026 Plassys — GPL-3.0-or-later
"""
main.py — Controller & application entry point
════════════════════════════════════════════════════════════════════════
Responsibility:
    Orchestration of the three modules and business logic of the application.
    This is the only file to run: `python main.py`

Communication diagram
─────────────────────
    MainWindow (View)
        │
        │  files_load_requested(paths)      ──→  _on_files_load()
        │  curve_selection_changed(cols)      ──→  _on_curve_selection_changed()
        │  log_scale_toggled(enabled)         ──→  _on_log_scale_toggled()
        │  clear_annotations_requested()      ──→  _on_clear_annotations()
        │  sampling_toggle_changed(full)      ──→  _on_sampling_toggle_changed()
        │  export_data_requested()            ──→  _on_export_data_requested()
        │  date_display_toggled(bool)         ──→  _on_date_display_toggled()
        │  axes_mode_changed(two_axes)        ──→  _on_axes_mode_changed()
        │  curve_axis_changed()               ──→  _on_curve_axis_changed()
        │  axis_preferences_changed(kw, dict) ──→  _on_axis_preferences_changed()
        │                                          (persisted in user_settings)
        ▼
    AppController (Controller — this file)
        │
        │  data_loader.load_dalek_header()  →  header
        │  chart_manager.set_header(header)
        │  window.populate_curve_list(y_cols)
        │  chart_manager.update_plot(selected)              → number of plotted points
        │  chart_manager.set_full_sampling(bool)
        │  chart_manager.set_log_scale(bool)
        │  chart_manager.clear_annotations()                → number of plotted points
        │  window.get_csv_delimiter()                       → ";" or ","
        │  chart_manager.has_exportable_data() / export_visible_csv(path, delim)
        │                                       / export_visible_xlsx(path)
        │  chart_manager.points_count_changed(int)  →  window.set_points_count_label
        │  chart_manager.set_date_display(bool)
        │  chart_manager.set_two_axes(bool, window.get_curve_axes())  → number of points
        │  chart_manager.set_curve_axes(window.get_curve_axes(), redraw)
        ▼
    ChartManager (Chart)
        │
        │  toolbar.home_requested  ──→  _on_home_clicked()
        │      (default zoom)
        ▼
    AppController

Sampling and display
────────────────────
      • sampling_toggle_changed (partial / 100 % toggle) drives the fraction of
        the file actually READ FROM DISK (ChartManager.set_full_sampling).
        Partial = ≈ 2 points per pixel of plot width and per curve, whose
        percentage is shown on the toggle; 100 % is permanent.
      • The DISPLAY is automatically re-decimated by the ChartManager at each
        zoom/pan (≈ 2 points per pixel for the visible portion): no control
        or counter on the View side.

Golden rule:
    The View does not know ChartManager.
    ChartManager does not know the View.
    Only the Controller knows both.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

from PyQt6.QtCore    import QLocale
from PyQt6.QtGui     import QIcon
from PyQt6.QtWidgets import QApplication

import i18n
import user_settings
from i18n          import tr

from view          import MainWindow
from chart_manager import ChartManager
from data_loader   import load_dalek_header, DataLoadError


class AppController:
    """
    Main controller.

    Creates the View (MainWindow) and the chart manager (ChartManager),
    injects the Matplotlib canvas into the View, then connects the Qt signals
    to the business handlers.

    No direct knowledge of the internal details of the View or of the
    ChartManager: communication exclusively through their public APIs.
    """

    def __init__(self) -> None:
        # ── 1. Component instantiation ────────────────────────────────────
        self._headers      = []               # header of the loaded file (re-translatable labels)
        self.window        = MainWindow()
        self.chart_manager = ChartManager(self.window)  # Qt parent = window

        # ── 2. Canvas injection into the View ─────────────────────────────
        # The View only hosts the widgets; it does not know what they do.
        self.window.set_chart_widgets(
            self.chart_manager.get_toolbar_widget(),
            self.chart_manager.get_canvas_widget(),
        )

        # Height of the statistics box: 2 complete table rows (titles +
        # Min/Max/Mean/Median), measured by the View on sample content provided
        # by the ChartManager (the only one to know the HTML format) — beyond
        # that, vertical scrolling.
        self.window.set_stats_area_height_from_sample(
            self.chart_manager.get_stats_reference_html()
        )

        # ── 3. Connection of the View signals to the handlers ─────────────
        self.window.files_load_requested.connect(
            self._on_files_load
        )
        self.window.time_offsets_changed.connect(
            self._on_time_offsets_changed
        )
        self.window.curve_selection_changed.connect(
            self._on_curve_selection_changed
        )
        self.window.log_scale_toggled.connect(
            self._on_log_scale_toggled
        )
        self.window.clear_annotations_requested.connect(
            self._on_clear_annotations
        )
        self.window.sampling_toggle_changed.connect(
            self._on_sampling_toggle_changed
        )
        self.window.export_data_requested.connect(
            self._on_export_data_requested
        )
        self.window.date_display_toggled.connect(
            self._on_date_display_toggled
        )
        self.window.axes_mode_changed.connect(
            self._on_axes_mode_changed
        )
        self.window.curve_axis_changed.connect(
            self._on_curve_axis_changed
        )
        self.window.language_changed.connect(
            self._on_language_changed
        )
        self.window.set_available_languages(
            i18n.available_languages(), i18n.current_language()
        )

        # User preferences restored BEFORE any file is loaded: folder proposed by
        # the "Load a log file" dialog, and the Lin/Log axis preferences of the curves.
        self.window.set_open_directory(user_settings.get_last_open_dir())
        self.window.set_export_directory(user_settings.get_last_export_dir())
        self.window.set_axis_preferences(
            user_settings.get_log_keywords(), user_settings.get_curve_axes()
        )
        self.window.axis_preferences_changed.connect(
            self._on_axis_preferences_changed
        )

        # Home button of the Matplotlib toolbar (hijacked by _ChartToolbar in
        # chart_manager.py).
        self.chart_manager.get_toolbar_widget().home_requested.connect(
            self._on_home_clicked
        )

        # ── 4. Additional connections (stats & automatic scale) ───────────
        # Statistics box (delta between annotations + min/max/mean/median of
        # the visible window), displayed below the chart.
        self.chart_manager.stats_updated.connect(
            self.window.set_stats_text
        )
        # Number of points currently drawn (updated at each plot, zoom, drag
        # release, resize).
        self.chart_manager.points_count_changed.connect(
            self.window.set_points_count_label
        )
        # SILENT synchronisation of the "Log scale" checkbox when the
        # ChartManager itself decides the scale (based on the file metadata):
        # must never be interpreted as a user choice, otherwise the automatic
        # scale would be disabled.
        self.chart_manager.auto_scale_changed.connect(
            self._on_auto_scale_changed
        )

        # ── 5. Consistent initial state ────────────────────────────────────
        # The "Log scale" checkbox is checked by default in the View (True).
        # We sync the ChartManager WITHOUT it counting as a user choice
        # (user_initiated=False): the automatic scale stays active until the
        # user checks/unchecks the box themselves.
        self.chart_manager.set_log_scale(True, user_initiated=False)

    def show(self) -> None:
        """Show the main window."""
        self.window.show()

    # ══════════════════════════════════════════════════════════════════════
    # Qt signal handlers (business logic)
    # ══════════════════════════════════════════════════════════════════════

    def _on_files_load(self, filepaths: list[str]) -> None:
        """
        Triggered by MainWindow.files_load_requested (one or several files).

        Sequence:
        1. Reads ONLY the header of each file through data_loader (may raise
           DataLoadError) — no sample data is loaded yet. If one file is
           invalid, nothing is loaded (the previous state is kept).
        2. Passes the headers to the ChartManager (lazy per-curve loading, see
           ChartManager.set_headers / ensure_loaded).
        3. Updates the label, the curve list (all the curves of file 1, then
           those of file 2, etc. — prefixed with the file when several files)
           and the time-offset boxes in the View.
        4. Starts an empty plot (no curve checked at first).

        The folder of the chosen files is remembered (user settings) for the next
        opening, even if a file turns out to be invalid.
        """
        if not filepaths:
            return
        self._remember_open_dir(filepaths[0])
        multi = len(filepaths) > 1

        # ── Header reading (fast, no data) ──────────────────────────────────
        headers = []
        for filepath in filepaths:
            prefix = f"{Path(filepath).name}\n\n" if multi else ""
            try:
                headers.append(load_dalek_header(filepath))
            except DataLoadError as exc:
                self.window.show_error(
                    tr("Loading error",
                       "Title of the error dialog shown when a log file cannot be loaded"),
                    prefix + str(exc))
                return
            except Exception as exc:
                self.window.show_error(
                    tr("Unexpected error",
                       "Title of the error dialog shown when an unexpected failure occurs while reading a file"),
                    prefix + tr("An unexpected error occurred while reading the file:\n\n{error}",
                                "Body of the unexpected-error dialog; {error} is the technical error message (not translatable)",
                                error=exc),
                )
                return

        # ── ChartManager update ───────────────────────────────────────────
        self.chart_manager.set_headers(headers)

        # ── View update ───────────────────────────────────────────────────
        self._headers = headers
        self._update_file_label()
        entries = self.chart_manager.get_curve_entries()
        self.window.populate_curve_list(
            [key for key, _base in entries],
            {key: base for key, base in entries},
        )
        # One time-offset box per file (all at 0 → every file starts at t = 0 s).
        self.window.set_file_offset_rows(
            self.chart_manager.get_file_labels(),
            self.chart_manager.get_file_names(),
        )
        # New files → sampling toggle back in the partial position; percentage
        # read and time step displayed (toggle locked if the files are small
        # enough to be already fully read).
        self.window.reset_sampling_controls()
        self._update_sampling_labels()
        # Axis (Lin/Log) of each curve: everything starts on "Lin" (2-axis mode).
        self.chart_manager.set_curve_axes(self.window.get_curve_axes())

        # Initial empty plot: no curve checked, clean chart, no data read yet.
        self.chart_manager.update_plot([])

    def _on_time_offsets_changed(self, offsets: list) -> None:
        """
        Triggered by MainWindow.time_offsets_changed: the time offset (seconds) of
        one or more files was modified (elapsed-time mode). The zoom is kept.
        """
        self.chart_manager.set_time_offsets(offsets)

    def _remember_open_dir(self, filepath: str) -> None:
        """Store the folder of `filepath` as the starting folder of the next open dialog."""
        folder = Path(filepath).parent      # no resolve(): keeps mapped drives as the user sees them
        if folder.is_dir():
            user_settings.set_last_open_dir(str(folder))
            self.window.set_open_directory(str(folder))

    def _remember_export_dir(self, filepath: str) -> None:
        """Store the folder of the exported file as the starting folder of the next export dialog."""
        folder = Path(filepath).parent
        if folder.is_dir():
            user_settings.set_last_export_dir(str(folder))
            self.window.set_export_directory(str(folder))

    def _on_axis_preferences_changed(self, log_keywords, curve_axes) -> None:
        """
        Triggered by MainWindow.axis_preferences_changed: persists the (possibly
        modified) default log-keyword list (None = unchanged from the code's
        default) and the curves whose Lin/Log axis was chosen explicitly.
        """
        user_settings.set_log_keywords(log_keywords)
        user_settings.set_curve_axes(curve_axes)

    def _update_file_label(self) -> None:
        """"file · rows · curves" label (also recomputed when the language changes)."""
        if not self._headers:
            return
        n_rows = sum(h.n_samples for h in self._headers)
        n_curves = sum(len(h.signals) for h in self._headers)
        n_samples_fmt = f"{n_rows:,}".replace(",", " ")
        if len(self._headers) == 1:
            self.window.set_filename_label(tr(
                "{name}   ({rows} rows · {curves} curves · X axis: “Time”)",
                "Top-bar label after a file is loaded; {name} = file name, {rows} = number of samples (rows) in the file, {curves} = number of curves (signals). “Time” is the name of the X axis",
                name=Path(self._headers[0].filepath).name,
                rows=n_samples_fmt,
                curves=n_curves,
            ))
            return
        self.window.set_filename_label(
            tr("{count} files   ({rows} rows in total · {curves} curves · X axis: “Time”)",
               "Top-bar label after SEVERAL files are loaded; {count} = number of files, {rows} = total number of samples (rows) over all the files, {curves} = total number of curves (signals) over all the files. “Time” is the name of the X axis",
               count=len(self._headers), rows=n_samples_fmt, curves=n_curves),
            "\n".join(Path(h.filepath).name for h in self._headers),
        )

    def _on_language_changed(self, code: str) -> None:
        """
        Triggered by MainWindow.language_changed: applies the language ON THE FLY
        (View texts, chart and dynamic labels) and stores it in the user
        settings for the next start-up.
        """
        code = i18n.set_language(code)
        user_settings.set_language(code)
        self.window.retranslate_ui()
        self._update_file_label()
        self.chart_manager.retranslate()

    def _on_curve_selection_changed(self, selected: list[str]) -> None:
        """
        Triggered by MainWindow.curve_selection_changed.
        Immediately passes the new selection to the ChartManager.
        """
        # The (Log/Lin) axis of each curve only has an effect in 2-axis mode.
        self.chart_manager.set_curve_axes(self.window.get_curve_axes())
        self.chart_manager.update_plot(selected)

    def _on_date_display_toggled(self, enabled: bool) -> None:
        """
        Triggered by MainWindow.date_display_toggled ("Date display" checkbox).
        Switches the time axis between dates and elapsed time (zoom kept).
        """
        self.chart_manager.set_date_display(enabled)

    def _on_axes_mode_changed(self, two_axes: bool) -> None:
        """
        Triggered by MainWindow.axes_mode_changed (1 Axis / 2 Axis radio
        buttons). 2 axes: linear left Y + log right Y, curve by curve; back to
        1 axis: the "log" checkbox rule applies again.
        """
        self.chart_manager.set_two_axes(two_axes, self.window.get_curve_axes())

    def _on_curve_axis_changed(self) -> None:
        """
        Triggered by MainWindow.curve_axis_changed: the axis of a checked curve
        was modified (Lin / Log columns). Redraws (X zoom kept).
        """
        self.chart_manager.set_curve_axes(self.window.get_curve_axes(), redraw=True)

    def _on_log_scale_toggled(self, enabled: bool) -> None:
        """
        Triggered by MainWindow.log_scale_toggled.
        Switches the Y scale of the chart.
        """
        self.chart_manager.set_log_scale(enabled)

    def _on_clear_annotations(self) -> None:
        """
        Triggered by MainWindow.clear_annotations_requested.
        Removes all permanent annotations from the chart, without changing the
        current zoom/pan.
        """
        self.chart_manager.clear_annotations()

    def _on_sampling_toggle_changed(self, full: bool) -> None:
        """
        Triggered by MainWindow.sampling_toggle_changed. The switch to 100 % is
        permanent (toggle greyed out on the View side): full reload of the
        selected curves, with the current zoom kept.
        """
        self.chart_manager.set_full_sampling(full)
        self._update_sampling_step_label()

    def _on_export_data_requested(self) -> None:
        """
        Triggered by MainWindow.export_data_requested ("Export (CSV / XLSX)"
        button).

        Exports, for the currently selected curves, all the points ACTUALLY
        READ from disk at the current sampling (partial or 100 %, see toggle)
        that fall in the current visible window (xlim × ylim, i.e. the current
        zoom/pan) — independently of how the DISPLAY is decimated on screen.
        The output format (CSV or XLSX) is determined by the extension of the
        path chosen in the save dialog.

        Only opens the save dialog if there is actually something to export.
        """
        if not self.chart_manager.has_exportable_data():
            self.window.show_info(
                tr("Export",
                   "Title of the information/error dialogs related to the data export"),
                tr("No curve selected to export.",
                   "Message shown when the user clicks the export button while no curve is plotted"),
            )
            return

        path = self.window.prompt_save_export_path()
        if not path:
            return
        self._remember_export_dir(path)

        is_xlsx = Path(path).suffix.lower() == ".xlsx"
        try:
            if is_xlsx:
                n_rows = self.chart_manager.export_visible_xlsx(path)
            else:
                # Delimiter chosen in the View (";" → decimal ","; "," → decimal ".").
                delimiter = self.window.get_csv_delimiter()
                n_rows = self.chart_manager.export_visible_csv(path, delimiter)
        except ValueError as exc:
            self.window.show_info(
                tr("Export",
                   "Title of the information/error dialogs related to the data export"),
                str(exc))
            return
        except ImportError as exc:
            self.window.show_error(
                tr("XLSX export unavailable",
                   "Title of the error dialog shown when the library needed for XLSX export is not installed"),
                f"{exc}",
            )
            return
        except OSError as exc:
            self.window.show_error(
                tr("Export error",
                   "Title of the error dialog shown when the export file cannot be written"),
                tr("Unable to write the file:\n\n{error}",
                   "Body of the export error dialog; {error} is the technical error message (not translatable)",
                   error=exc),
            )
            return

        fmt = "XLSX" if is_xlsx else "CSV"
        self.window.show_info(
            tr("Export",
               "Title of the information/error dialogs related to the data export"),
            tr("{rows} row(s) ({format}) successfully exported to:\n{path}",
               "Confirmation dialog after a successful export; {rows} = number of data rows written, {format} = CSV or XLSX (keep as is), {path} = destination file path",
               rows=n_rows, format=fmt, path=path),
        )

    def _update_sampling_labels(self) -> None:
        """
        After a file is opened: shows the percentage of the file read at
        partial sampling and the time step; if the file is small enough to be
        already fully read (100 %), locks the toggle.
        """
        percent = self.chart_manager.get_initial_sampling_percent()
        self.window.set_sampling_percent_label(self._format_percent(percent))
        if percent >= 100:
            self.window.lock_full_sampling()
        self._update_sampling_step_label()

    @staticmethod
    def _format_percent(percent: float) -> str:
        """Percentage with 2 significant digits, no exponent (e.g. "0.042%", "2.4%", "20%")."""
        if percent >= 100:
            return "100%"
        digits = max(0, 1 - math.floor(math.log10(percent)))
        text = f"{percent:.{digits}f}"
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return f"{text}%"

    def _update_sampling_step_label(self) -> None:
        """
        Show the time step between two points of the current sampling. With several
        files whose steps differ, shows the range ("30ms – 2s").
        """
        step_range = self.chart_manager.get_sampling_step_range()
        if step_range is None:
            self.window.set_sampling_step_label("—")
            return
        low, high = step_range
        text = self._format_step_duration(low)
        if not math.isclose(low, high, rel_tol=1e-9):
            text = f"{text} – {self._format_step_duration(high)}"
        self.window.set_sampling_step_label(text)

    @staticmethod
    def _format_step_duration(seconds: float) -> str:
        """
        Format a time step in a short, readable way: milliseconds below one
        second (e.g. "30ms"), otherwise hours/minutes/seconds (e.g. "10min 3s").
        """
        if seconds < 1.0:
            return f"{seconds * 1000:.0f}ms"
        total = int(round(seconds))
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        parts = []
        if h:
            parts.append(f"{h}h")
        if m:
            parts.append(f"{m}min")
        if s or not parts:
            parts.append(f"{s}s")
        return " ".join(parts)

    def _on_auto_scale_changed(self, enabled: bool) -> None:
        """
        Triggered by ChartManager.auto_scale_changed: the Y scale was changed
        AUTOMATICALLY (file metadata, see rule: all digital → linear; global
        min/max of the same order of magnitude → linear; otherwise →
        logarithmic), without user intervention. We silently sync the View's
        checkbox to reflect this new state, without re-triggering
        _on_log_scale_toggled (which would wrongly mark a manual choice and
        permanently disable the automatic scale).
        """
        self.window.set_log_scale_state(enabled)

    def _on_home_clicked(self) -> None:
        """
        Triggered by the Home button of the Matplotlib toolbar (home_requested
        signal of _ChartToolbar, see chart_manager.py).

        Brings the view back to the default zoom.
        """
        self.chart_manager.update_plot(self.chart_manager._selected_cols)


# ════════════════════════════════════════════════════════════════════════
# Entry point
# ════════════════════════════════════════════════════════════════════════

def resource_path(relative_path: str) -> str:
    """
    Absolute path of a resource (e.g. the icon), valid both in development
    (`python main.py`) and in the PyInstaller --onefile executable, which
    unpacks the files into a temporary folder exposed through sys._MEIPASS.
    """
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return str(base / relative_path)


def main() -> None:
    """Initialise and run the Qt application."""
    # Windows: application-specific identifier, so that the taskbar shows the
    # app icon (not python.exe's) and does not group it with other Python programs.
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "MyCompany.DalekLogViewer.1"
        )

    app = QApplication(sys.argv)
    app.setApplicationName("Plassys Log Viewer")
    app.setWindowIcon(QIcon(resource_path("icon.ico")))  # title bar + taskbar
    app.setOrganizationName("Plassys")
    app.setStyle("Fusion")          # Consistent look on Windows / Linux / macOS

    # Language: stored choice > system language > English. Loaded BEFORE the
    # window is created so that all texts are born already translated.
    available = i18n.load_catalogs(user_settings.user_data_dir())
    wanted = user_settings.get_language() or QLocale.system().name()
    i18n.set_language(i18n.match_language(wanted) or i18n.SOURCE_LANGUAGE)

    controller = AppController()
    controller.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
