# Copyright (C) 2026 Plassys — GPL-3.0-or-later
"""
chart_manager.py — Matplotlib chart manager
════════════════════════════════════════════════════════════════════════
Responsibility:
    Matplotlib canvas, lazy data cache, curve plotting, and all the
    interactivity logic (hover, annotations, wheel zoom, scale, density).

Lazy data loading (see data_loader.py)
--------------------------------------
    The Controller no longer provides a complete DataFrame: it only provides
    a DalekLogHeader (metadata, see set_header()).
    Each selected column is loaded on demand (ensure_loaded) at the resolution
    of the current SAMPLING (View toggle):
        • 1st load of a curve → PARTIAL read: ≈ 2 points per pixel of plot
          width (`_max_canvas_width` × 2) and per curve, step frozen when the
          file is opened (`_initial_stride`). The matching percentage of the
          file is exposed to the View (get_initial_sampling_percent).
        • Toggle at 100 %  → a single FULL reload of the curves, cached,
          PERMANENT (toggle greyed out on the View side).
        • An unchecked curve stays cached: re-checking it triggers no re-read.

    Dynamic DISPLAY (LOD): at each zoom/pan/resize, each curve is re-decimated
    over the VISIBLE X portion to ≈ 2 points per pixel (see _update_view_lod /
    _pick_view_positions): the number of drawn points stays constant while
    zooming, and precision increases. Capped by what is in cache. No disk read.

Interactivity
    • Hover  (motion_notify_event)
        → vertical line following the cursor.
        → dynamic tooltip (always right-aligned) listing the values of all
          visible curves, looked up by bisection (np.searchsorted) in each
          curve's cache — fast even on very large files.
    • Wheel (scroll_event)
        → zoom centred on the cursor (X and Y).
    • Left click, drag (button_press_event then motion_notify_event)
        → same effect as the toolbar's "Pan" button, WITHOUT having to
          activate it explicitly: a left click followed by a movement beyond a
          small threshold pans the view (see Axes.start_pan/drag_pan/end_pan).
    • Left click, no drag (button_press_event then button_release_event)
        → permanent annotation (X, Y) of the nearest point.
        → clicking again on an already annotated point removes its annotation
          WITHOUT disturbing the position of the other annotations (each
          annotation keeps a fixed offset once chosen).
        → annotations can be moved with the mouse (the arrow follows).
        → annotations SURVIVE selection changes.

Fixed plot area:
    The figure layout is FIXED (subplots_adjust, no constrained_layout nor
    tight_layout): annotations and the tooltip can therefore no longer resize
    the plot area, even if they visually overflow the axes.

Custom Matplotlib toolbar (_ChartToolbar):
    → The "Configure subplots" button is removed (irrelevant here).
    → The Home button emits `home_requested`, caught by the Controller.
    → Zoom rectangle / Pan / Back / Forward emit `view_changed` after their
      native behaviour: the native Matplotlib "xlim_changed" callback is not
      always triggered reliably by these actions (internal view restoration of
      NavigationToolbar2), hence this explicit signal to guarantee the refresh
      of the statistics and of the tick format in all cases.

Communication:
    ← Controller calls set_headers([header, …]) (1 or several files; set_header(header) = 1 file)          after reading the header.
    ← Controller calls update_plot(selected)        after a selection.
    ← Controller calls set_full_sampling(bool)      after the sampling toggle.
    ← Controller calls set_log_scale(bool, ...)     after a switch.
    ← Controller calls clear_annotations()          on request.
    ← Controller calls has_exportable_data()        before offering the
                                                      export.
    ← Controller calls export_visible_csv(filepath) to write the CSV of the
                                                      visible area.
    ← Controller calls export_visible_xlsx(filepath) to write the XLSX of the
                                                      visible area (same
                                                      rows/columns as the CSV).
    → stats_updated(str)        HTML text of the deltas/window statistics box,
                                  to be displayed by the View.
    → auto_scale_changed(bool)  scale changed automatically (to be silently
                                  synchronised in the View).
    → get_canvas_widget() / get_toolbar_widget()     injected into the View.
    → toolbar.home_requested (Qt signal)              listened to by the Controller.
════════════════════════════════════════════════════════════════════════
"""

from __future__ import annotations

import csv
import math
import os
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import numpy as np

# matplotlib.use() MUST be called before any backend import
import matplotlib
matplotlib.use("QtAgg")

import matplotlib.dates as mdates                          # noqa: E402
import matplotlib.ticker as mticker                        # noqa: E402
from matplotlib.backends.backend_qtagg import (           # noqa: E402
    FigureCanvasQTAgg,
    NavigationToolbar2QT,
)
from matplotlib.figure import Figure                       # noqa: E402
from matplotlib.lines  import Line2D                      # noqa: E402

from PyQt6.QtCore import pyqtSignal, QEvent, QObject, QTimer                # noqa: E402

from i18n import tr, tr_n, tr_noop                          # noqa: E402
from data_loader import (                                   # noqa: E402
    DalekLogHeader,
    SCI_NOTATION_BELOW,
    SignalInfo,
    load_dalek_columns,
    sample_indices_for_stride,
)

# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  USER SETTING — NUMBER OF PLOTTED POINTS                                 ║
# ╚══════════════════════════════════════════════════════════════════════════╝
# The MINIMUM number of points per curve is determined by the width (in pixels)
# of the plot area, updated at each window resize. The target number of points is:
#
#       points per curve = plot area width (px) × INITIAL_POINTS_FACTOR
#
# ► To get more (or fewer) points, change ONLY this value
#   (e.g. 1 = one point per pixel; 2 = two points per pixel; 3, 4, 0.5…).
#
# This value is used both for:
#   • the number of points read from disk at partial sampling (step frozen when
#     the file is opened, see set_header);
#   • the number of points drawn for the VISIBLE portion of each curve
#     (re-decimated at each released zoom/pan, see _update_view_lod).
INITIAL_POINTS_FACTOR: float = 1.0

# Palette of distinct colours (cycled over the curves)
_PALETTE: list[str] = [
    "#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd",
    "#8c564b", "#e377c2", "#7f7f7f", "#bcbd22", "#17becf",
    "#393b79"
]

# Candidate offsets (in points) tried in turn to place a NEW annotation
# without it covering an already fixed annotation.
_ANNOTATION_OFFSETS: list[tuple[int, int]] = [
    (18, 18), (18, -32), (-95, 18), (-95, -32),
    (18, 55), (-95, 55), (55, -55), (-95, -70),
]

# Zoom factor applied at each mouse wheel notch.
_SCROLL_ZOOM_FACTOR: float = 1.15

# ── Wheel zoom-out: cap and ratio progression ───────────────────────────────
# Zoom-out cap: the visible window can never exceed this multiple of the
# "Home" view (automatic framing), on X as on each Y axis (measured in decades
# for a logarithmic axis). Without a cap, dozens of wheel notches blew up the
# limits (10 ** x in log space → OverflowError; dates outside the interval
# supported by Matplotlib).
_MAX_ZOOM_OUT_FACTOR: float = 20.0
# Absolute bounds of the X axis (Matplotlib days, i.e. years 1 to 9999).
_X_ABS_MIN: float = -7.0e5
_X_ABS_MAX: float = 2.9e6
# Progressive return to the initial ΔX/ΔY ratio (see _zoom_out_y_scales):
# minimum number of wheel notches over which the transition is spread (even if
# the curve already fits in the X axis, to avoid an abrupt jump of the Y axis)
# and maximum number (cursor stuck to the window edge). 1 = strict behaviour.
_RATIO_MIN_STEPS: int = 3
_RATIO_MAX_STEPS: int = 60

# Distance (in screen pixels) beyond which a held left click is interpreted as
# a drag (pan, or move of an existing annotation) rather than a simple click
# (annotation placement, or mark toggle). Below it, we consider that there was
# no deliberate mouse movement.
_PAN_DRAG_THRESHOLD_PX: float = 4.0

# Maximum number of curves listed individually in the legend and in the hover
# tooltip before grouping them behind a summary "+ N more curves" entry —
# beyond that, the box would become too large to remain readable/useful.
# EXPLICIT EXCEPTION: if the TOTAL number of plotted curves is exactly
# _MAX_LIST_ENTRIES + 1, replacing the SINGLE extra curve with a summary line
# would not save any useful space — in that case all of them are displayed
# normally (see _split_for_display).
_MAX_LIST_ENTRIES: int = 20

# Number of statistics table "rows" visible without scrolling in the box below
# the chart. One row = one complete block (curve title line + Min/Max/Mean/
# Median). The box height is calibrated on this number (see
# get_stats_reference_html); beyond it, additional blocks remain reachable by
# vertical scrolling.
_STATS_VISIBLE_BLOCKS: int = 1

# ── Test tools (environment variables, no code change) ─────────────────────
#   LOGVIEWER_PATH_SIMPLIFY=0|1      disables/enables rcParams["path.simplify"]
#   LOGVIEWER_SIMPLIFY_THRESHOLD=x   simplification threshold (Matplotlib default)
#   LOGVIEWER_TIMING=1               prints rendering / LOD times to the console
_PATH_SIMPLIFY: bool = os.environ.get("LOGVIEWER_PATH_SIMPLIFY", "1") != "0"
_TIMING: bool = os.environ.get("LOGVIEWER_TIMING", "0") == "1"
matplotlib.rcParams["path.simplify"] = _PATH_SIMPLIFY


# ── Fonts: per-glyph fallback to a CJK font (Chinese, Japanese, Korean) ─────
# Matplotlib's default font (DejaVu) has no ideograms: without fallback, the
# translated chart texts would be displayed as squares. Only fonts ACTUALLY
# installed are listed (a missing name would cost a lookup at each plot). Latin
# text stays in DejaVu: unchanged rendering in English.
_CJK_FONT_CANDIDATES: tuple[str, ...] = (
    "Microsoft YaHei", "Microsoft JhengHei", "SimHei", "PingFang SC", "PingFang TC",
    "Noto Sans CJK SC", "Noto Sans CJK TC", "Noto Sans CJK JP", "Source Han Sans SC",
    "WenQuanYi Micro Hei", "Yu Gothic", "Meiryo", "Malgun Gothic", "Arial Unicode MS",
)


def _font_families(base: str) -> list[str]:
    from matplotlib import font_manager
    installed = {f.name for f in font_manager.fontManager.ttflist}
    return [base] + [f for f in _CJK_FONT_CANDIDATES if f in installed]


_SANS_FAMILY: list[str] = _font_families("DejaVu Sans")
_MONO_FAMILY: list[str] = _font_families("DejaVu Sans Mono")
matplotlib.rcParams["font.family"] = _SANS_FAMILY

# Texts of the Matplotlib toolbar (provided in English by Matplotlib): declared
# HERE to be extracted to Crowdin; applied by _ChartToolbar.retranslate().
# NOTE: the two literal contexts (button label / tooltip) must match the ones used
# in _ChartToolbar.retranslate() (the extractor only reads literal arguments).
_TOOLBAR_STRINGS: tuple[str, ...] = (
    tr_noop("Home", "Matplotlib toolbar button label"), tr_noop("Reset original view", "Matplotlib toolbar button tooltip"),
    tr_noop("Back", "Matplotlib toolbar button label"), tr_noop("Back to previous view", "Matplotlib toolbar button tooltip"),
    tr_noop("Forward", "Matplotlib toolbar button label"), tr_noop("Forward to next view", "Matplotlib toolbar button tooltip"),
    tr_noop("Pan", "Matplotlib toolbar button label"),
    tr_noop("Left button pans, Right button zooms\nx/y fixes axis, CTRL fixes aspect", "Matplotlib toolbar button tooltip"),
    tr_noop("Zoom", "Matplotlib toolbar button label"), tr_noop("Zoom to rectangle\nx/y fixes axis", "Matplotlib toolbar button tooltip"),
    tr_noop("Customize", "Matplotlib toolbar button label"), tr_noop("Edit axis, curve and image parameters", "Matplotlib toolbar button tooltip"),
    tr_noop("Save", "Matplotlib toolbar button label"), tr_noop("Save the figure", "Matplotlib toolbar button tooltip"),
)
try:
    matplotlib.rcParams["path.simplify_threshold"] = float(
        os.environ.get("LOGVIEWER_SIMPLIFY_THRESHOLD",
                       matplotlib.rcParams["path.simplify_threshold"]))
except ValueError:
    pass


def _split_for_display(names: list[str]) -> tuple[list[str], int]:
    """
    Split a list of curve names (already sorted) according to the rule shared
    by the legend and the hover tooltip: at most `_MAX_LIST_ENTRIES` displayed
    individually, the rest summarised by a counter — EXCEPT if the total
    exceeds the limit by exactly 1 element, in which case everything is
    displayed normally (replacing a single curve with a summary would save
    no space).

    Returns (names_to_display_individually, remaining_count) — `remaining_count`
    is 0 if no summary is needed.
    """
    total = len(names)
    if total <= _MAX_LIST_ENTRIES + 1:
        return names, 0
    return names[:_MAX_LIST_ENTRIES], total - _MAX_LIST_ENTRIES


# ── SELECTIVE bold of one line in the hover tooltip ─────────────────────────
# Matplotlib does not allow mixed font weights inside a single Text artist: the
# only way to bold ONE line among others, without rewriting the whole tooltip
# rendering with several manually positioned artists, is the mathtext engine
# (delimited by "$...$", with the \mathbf{...} command).
#
# WARNING: this engine has its own grammar, where many ORDINARY characters have
# a special meaning (braces, dollar, ampersand, backslash, quotes in some
# contexts…) and where an exhaustive escaping attempt proved FRAGILE in
# practice (e.g. "\&" raises a ParseFatalException instead of producing a
# literal "&", while "\_" or "\$" work fine) — an unforeseen case would crash
# the tooltip rendering AT EVERY mouse move, which is unacceptable for a mere
# visual nicety.
#
# Deliberate choice: rather than a BLACKLIST of characters to escape
# (vulnerable to the slightest unanticipated case), we use a WHITELIST of
# characters whose mathtext rendering was explicitly verified as safe. Any line
# containing a character outside this list is simply NOT bolded (silent
# fallback to normal text) rather than risk a crash — a deliberate compromise:
# bold in the vast majority of real cases (industrial channel names =
# alphanumeric/underscore/space/common punctuation), never a crash.
_BOLD_SAFE_CHARS: frozenset[str] = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    " _.,:()+-/°µΩ●%"
)
# Among the whitelisted characters above, only these actually need a mathtext
# escape (the others are already literal as is); the space is escaped with "\ "
# (protected space), the underscore with "\_" (otherwise interpreted as a
# subscript) and the percent sign with "\%" (a raw "%" is a COMMENT character in
# mathtext: it truncates the rest of the string, hence the absence of bold on
# curves whose unit is "%" as long as it was not in this whitelist).
_BOLD_ESCAPE_MAP: dict[str, str] = {"_": r"\_", " ": r"\ ", "%": r"\%"}


def _can_bold_safely(text: str) -> bool:
    """
    Tell whether `text` contains ONLY characters whose bold rendering through
    mathtext was verified safe (see _BOLD_SAFE_CHARS) — necessary condition
    before calling _bold_mathtext, to never risk a parsing error on an
    unexpected curve name or unit.
    """
    return all(ch in _BOLD_SAFE_CHARS for ch in text)


def _bold_mathtext(text: str) -> str:
    """
    Return `text` in bold through Matplotlib's mathtext engine
    (``$\\mathbf{...}$``). MUST only be called after checking
    `_can_bold_safely(text)` — no robustness guarantee otherwise.
    """
    escaped = "".join(_BOLD_ESCAPE_MAP.get(ch, ch) for ch in text)
    return f"${{\\mathbf{{{escaped}}}}}$"



# ══════════════════════════════════════════════════════════════════════════
# Time axis — two modes ("Date display" checkbox of the View)
#   • unchecked (default): ELAPSED time, zero = date of the log's 1st
#                          measurement, format DD:HH:MM:SS / HH:MM:SS / MM:SS /
#                          SS depending on the TOTAL duration of the log (even
#                          outside the visible window);
#   • checked            : dates "DD/MM HH:MM" (with seconds if the visible
#                          window is under 5 min).
# Data is ALWAYS stored as a "Matplotlib date" (days): only the ticks and the
# displayed texts change mode.
# ══════════════════════════════════════════════════════════════════════════

_SECONDS_PER_DAY: float = 86400.0
# In "date" mode: below this visible window width, seconds are displayed.
_DATE_SECONDS_BELOW_S: float = 300.0
# Maximum number of time ticks aimed for.
_TIME_TICKS_MAX: int = 8

# "Round" steps (in seconds) of the ticks in elapsed-time mode.
_ELAPSED_STEPS_S: tuple[float, ...] = tuple(
    [m * 10.0 ** e for e in range(-6, 0) for m in (1, 2, 5)]            # 1 µs … 0.5 s
    + [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800,               # s, min
       3600, 7200, 10800, 21600, 43200, 86400]                           # h, day
)


def _elapsed_layout_for_duration(total_seconds: float) -> str:
    """Elapsed-time format chosen from the TOTAL duration of the log."""
    if total_seconds >= 86400:
        return "DD:HH:MM:SS"
    if total_seconds >= 3600:
        return "HH:MM:SS"
    if total_seconds >= 60:
        return "MM:SS"
    return "SS"


def _format_elapsed(seconds: float, layout: str, decimals: int = 0) -> str:
    """
    Format a duration according to `layout` ("DD:HH:MM:SS", "HH:MM:SS",
    "MM:SS" or "SS"), with `decimals` decimals on the seconds. The most
    significant field is cumulative (e.g. "HH" may exceed 23 when zooming out
    beyond the log duration); a negative duration is prefixed with "-".
    """
    if not math.isfinite(seconds):
        return "?"
    scale = 10 ** decimals
    total = int(round(abs(seconds) * scale))
    sign = "-" if (seconds < 0 and total > 0) else ""
    whole, frac = divmod(total, scale)
    suffix = f".{frac:0{decimals}d}" if decimals > 0 else ""
    if layout == "DD:HH:MM:SS":
        d, rem = divmod(whole, 86400)
        h, rem = divmod(rem, 3600)
        m, sec = divmod(rem, 60)
        body = f"{d:02d}:{h:02d}:{m:02d}:{sec:02d}"
    elif layout == "HH:MM:SS":
        h, rem = divmod(whole, 3600)
        m, sec = divmod(rem, 60)
        body = f"{h:02d}:{m:02d}:{sec:02d}"
    elif layout == "MM:SS":
        m, sec = divmod(whole, 60)
        body = f"{m:02d}:{sec:02d}"
    else:
        body = f"{whole:02d}"
    return sign + body + suffix


def _decimals_for_step(step_seconds: float) -> int:
    """Number of second decimals needed to distinguish ticks spaced by `step_seconds`."""
    if not math.isfinite(step_seconds) or step_seconds <= 0 or step_seconds >= 1:
        return 0
    return int(min(6, max(0, math.ceil(-math.log10(step_seconds) - 1e-3))))


def _median_step_seconds(values) -> float:
    """Median gap (in seconds) between consecutive ticks expressed in days."""
    arr = np.sort(np.asarray(values, dtype=np.float64))
    if arr.size < 2:
        return float("inf")
    d = np.diff(arr) * _SECONDS_PER_DAY
    d = d[d > 0]
    return float(np.median(d)) if d.size else float("inf")


def _nice_elapsed_step(raw_seconds: float) -> float:
    """Smallest "round" step ≥ `raw_seconds` (beyond one day: 1-2-5 × 10^k days)."""
    for step in _ELAPSED_STEPS_S:
        if step >= raw_seconds:
            return step
    days = raw_seconds / _SECONDS_PER_DAY
    mag = 10.0 ** math.floor(math.log10(days))
    for m in (1, 2, 5, 10):
        if m * mag >= days:
            return m * mag * _SECONDS_PER_DAY
    return 10 * mag * _SECONDS_PER_DAY


class _ElapsedTimeLocator(mticker.Locator):
    """
    "Round" ticks in ELAPSED time (zero = `t0_num`, in Matplotlib days). Ticks
    fall on round multiples since the 1st measurement (0, 10 s, 20 s… or 0,
    1 h, 2 h…), not on clock hours as AutoDateLocator would do.
    """

    def __init__(self, t0_num: float) -> None:
        self._t0 = float(t0_num)

    def __call__(self):
        vmin, vmax = self.axis.get_view_interval()
        return self.tick_values(vmin, vmax)

    def _max_ticks(self) -> int:
        try:
            return max(2, min(_TIME_TICKS_MAX, int(self.axis.get_tick_space())))
        except Exception:
            return _TIME_TICKS_MAX

    def tick_values(self, vmin, vmax):
        if vmin > vmax:
            vmin, vmax = vmax, vmin
        span = (vmax - vmin) * _SECONDS_PER_DAY
        if not math.isfinite(span) or span <= 0:
            return np.array([vmin])
        step = _nice_elapsed_step(span / self._max_ticks())
        s0 = (vmin - self._t0) * _SECONDS_PER_DAY
        s1 = (vmax - self._t0) * _SECONDS_PER_DAY
        k0 = math.ceil(s0 / step - 1e-9)
        k1 = math.floor(s1 / step + 1e-9)
        ks = np.arange(k0, k1 + 1, dtype=np.float64)
        return self._t0 + ks * step / _SECONDS_PER_DAY


class _TimeTickFormatter(mticker.Formatter):
    """
    Formatter of the time axis ticks. Delegates the text to
    `label_func(x_num, decimals)` (ChartManager method, which knows the current
    mode); the number of second decimals is deduced from the REAL gap between
    ticks (no duplicate label when zooming deeply).
    """

    def __init__(self, label_func) -> None:
        self._label_func = label_func

    def __call__(self, x, pos=None):
        return self._label_func(x, 0)

    def format_ticks(self, values):
        self.set_locs(values)
        decimals = _decimals_for_step(_median_step_seconds(values))
        return [self._label_func(v, decimals) for v in values]


def _format_pointer_number(value: float) -> str:
    """
    Y value displayed in the pointer coordinates: scientific notation as soon
    as 0 < |value| < SCI_NOTATION_BELOW, otherwise decimal (useless zeros
    removed).
    """
    if value != value:
        return "nan"
    if value == 0:
        return "0"
    if abs(value) < SCI_NOTATION_BELOW:
        return f"{value:.3e}"
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _pick_view_positions(time_num: np.ndarray, step_days: float,
                         x_lo: float, x_hi: float, target: int) -> np.ndarray:
    """
    Positions (in the cache) of the points to DRAW for the X window
    [x_lo, x_hi]: about `target` points for the portion of curve between the
    bounds, or all the points of the window if there are fewer (limit due to
    the log size / the sampling). One margin point on each side guarantees that
    the line reaches the axis edges.

    The decimation step is computed from the visible duration (not from the
    number of points in the window) and the positions are anchored on an
    absolute grid: when panning at constant zoom, the SAME samples are
    therefore always drawn (no signal flicker).
    """
    n = len(time_num)
    if n == 0:
        return np.empty(0, dtype=np.int64)
    if x_lo > x_hi:
        x_lo, x_hi = x_hi, x_lo
    lo = max(0, int(np.searchsorted(time_num, x_lo, side="left")) - 1)
    hi = min(n, int(np.searchsorted(time_num, x_hi, side="right")) + 1)
    if hi <= lo or hi - lo <= target:
        return np.arange(lo, max(hi, lo), dtype=np.int64)
    vis_lo = max(x_lo, float(time_num[0]))
    vis_hi = min(x_hi, float(time_num[-1]))
    span_pts = (vis_hi - vis_lo) / step_days if step_days > 0 else float(hi - lo)
    step = span_pts / target
    if not step > 1.0:
        return np.arange(lo, hi, dtype=np.int64)
    k0 = math.ceil(lo / step)
    k1 = math.floor((hi - 1) / step)
    pos = np.rint(np.arange(k0, k1 + 1, dtype=np.float64) * step).astype(np.int64)
    return np.clip(pos, lo, hi - 1)


class _TimedCanvas(FigureCanvasQTAgg):
    """Canvas that prints the Agg rendering time (only if LOGVIEWER_TIMING=1)."""

    def draw(self):
        t0 = time.perf_counter()
        super().draw()
        print(f"[timing] draw {1000 * (time.perf_counter() - t0):.1f} ms "
              f"(path.simplify={matplotlib.rcParams['path.simplify']})")


@dataclass
class _ColumnCache:
    """Data cached for ONE column (survives redraws)."""

    name:      str
    values:    np.ndarray   # float64 — signal values
    indices:   np.ndarray   # int64   — original sample indices (sorted)
    time_num:  np.ndarray   # float64 — Matplotlib time position (mdates), see _base_num()
    is_full:   bool         # True if ALL the file's data is in cache
    step_days: float        # time gap (days) between two cache points
    log_floor: float        # floor for values ≤ 0 in log scale (computed once)
    file_idx:  int = 0      # index of the source file (multi-file mode)
    # Time since the start of the file (days): time_num = base(file) + t_rel, where
    # base(file) depends on the mode (real date, or common zero + user offset).
    t_rel:     np.ndarray = field(default_factory=lambda: np.empty(0))


@dataclass
class _CurveSource:
    """Origin of ONE curve: the file it comes from and its signal in that file."""

    key:      str           # unique curve name used everywhere in the app (prefixed if several files)
    file_idx: int
    signal:   SignalInfo


def short_file_label(stem: str) -> str:
    """
    Short label of a file (name WITHOUT extension): its 3 first characters, "...",
    then its 2 last characters — e.g. "Datalog_12" → "Dat...12". A name of 5
    characters or fewer is kept as is (abbreviating it would make it longer).
    """
    return stem if len(stem) <= 5 else f"{stem[:6]}...{stem[-2:]}"


class _ChartToolbar(NavigationToolbar2QT):
    """
    Custom Matplotlib toolbar.

    Differences with the standard NavigationToolbar2QT:
      • The "Configure subplots" button (settings icon) is removed.
      • The Home button no longer restores Matplotlib's native view: it emits
        `home_requested`, and it is up to the Controller to reproduce the
        zoom-out behaviour.
      • Zoom rectangle, Pan, Back and Forward keep their native behaviour, but
        ADDITIONALLY emit `view_changed` once it is finished: the native
        Matplotlib "xlim_changed" callback is not always triggered reliably for
        these actions (the internal view restoration of NavigationToolbar2 may
        bypass it), which until now prevented the statistics box from
        refreshing after a magnifier zoom (while it worked fine with the wheel
        zoom, which calls set_xlim/set_ylim directly). `view_changed`
        guarantees this refresh in all cases.
    """

    toolitems = tuple(
        item for item in NavigationToolbar2QT.toolitems
        if item[0] != "Subplots"
    )

    home_requested = pyqtSignal()
    view_changed    = pyqtSignal()

    def __init__(self, canvas, parent=None) -> None:
        super().__init__(canvas, parent)
        self.retranslate()

    def retranslate(self) -> None:
        """Re-translate the buttons (text + tooltip); original English texts = keys."""
        # The literal contexts below are the same as in _TOOLBAR_STRINGS.
        for text, tooltip, _icon, callback in self.toolitems:
            action = getattr(self, "_actions", {}).get(callback)
            if text is None or action is None:
                continue
            action.setText(tr(text, "Matplotlib toolbar button label"))        # i18n: ok
            action.setToolTip(tr(tooltip, "Matplotlib toolbar button tooltip"))  # i18n: ok

    # True between the press and the release of a drag with the "Pan" tool or
    # the magnifier. CLASS attribute (default value) so that it exists before
    # the Qt initialisation of the instance.
    _drag_active: bool = False

    @property
    def is_dragging(self) -> bool:
        """Is a toolbar drag (pan / magnifier) in progress?"""
        return self._drag_active

    def press_pan(self, event) -> None:
        """Start of a move with the "Pan" tool: the ChartManager will defer any recomputation."""
        self._drag_active = True
        super().press_pan(event)

    def press_zoom(self, event) -> None:
        """Start of a magnifier rectangle: same."""
        self._drag_active = True
        super().press_zoom(event)

    def home(self, *args) -> None:
        """Hijack the Home button: only signals the request."""
        self.home_requested.emit()

    def _views_snapshot(self) -> list:
        """Limits (X, Y) of all the figure's axes, to detect a real zoom."""
        return [(a.get_xlim(), a.get_ylim()) for a in self.canvas.figure.get_axes()]

    def _zoom_is_active(self) -> bool:
        """True if the "magnifier" tool is currently pressed in the toolbar."""
        action = getattr(self, "_actions", {}).get("zoom")
        if action is not None:
            return bool(action.isChecked())
        return str(self.mode) == "zoom rect"

    def release_zoom(self, event) -> None:
        """
        Zoom rectangle (the "magnifier"): native behaviour + guaranteed refresh.
        As soon as a zoom has ACTUALLY happened (the limits changed), the tool
        is deactivated and the button released: the left click immediately
        regains its normal role (annotation / drag) without having to uncheck
        the magnifier by hand. A cancelled simple click (rectangle < 5 px, no
        view change) leaves the magnifier active.
        """
        self._drag_active = False       # BEFORE super(): the callbacks must recompute
        before = self._views_snapshot()
        super().release_zoom(event)
        if self._views_snapshot() != before and self._zoom_is_active():
            self.zoom()          # toggle: deactivates the tool and unchecks the button
        self.view_changed.emit()

    def release_pan(self, event) -> None:
        """End of a pan with the native "Pan" button: same."""
        self._drag_active = False
        super().release_pan(event)
        self.view_changed.emit()

    def back(self, *args) -> None:
        """"Back" button (navigation history): same."""
        super().back(*args)
        self.view_changed.emit()

    def forward(self, *args) -> None:
        """"Forward" button (navigation history): same."""
        super().forward(*args)
        self.view_changed.emit()


class ChartManager(QObject):
    """
    Encapsulates the Matplotlib figure, the lazy data cache, and all the
    visualisation logic.

    Typical life cycle
    ------------------
    cm = ChartManager(parent_widget)
    cm.set_header(header)                 # after reading the log header
    cm.update_plot(selected_cols)         # at each selection change
    cm.set_full_sampling(True)            # permanent switch of the sampling toggle (100 %)
    cm.set_log_scale(True / False)        # manual scale switch
    cm.clear_annotations()               # on user request
    """

    # HTML text ready to be displayed in the box below the chart.
    stats_updated = pyqtSignal(str)
    # Emitted when the AUTOMATIC logic changes the scale (not the user).
    auto_scale_changed = pyqtSignal(bool)
    # TOTAL number of points currently drawn (all curves combined), emitted at
    # each change: plot, zoom, drag release, resize. To be displayed by the View.
    points_count_changed = pyqtSignal(int)

    def __init__(self, parent_widget=None) -> None:
        super().__init__(parent_widget)

        # ── Figure & Axes — FIXED layout (never constrained_layout nor
        #    tight_layout: the plot area must NEVER move, even if
        #    annotations/the tooltip overflow) ─────────────────────────────
        self._figure = Figure()
        self._ax     = self._figure.add_subplot(111)
        # RIGHT Y axis (logarithmic), created once and for all then simply
        # shown/hidden depending on the "2 axes" mode (see _configure_right_axis).
        # It shares the X axis with _ax; drawn AFTER _ax, it is the one that
        # receives mouse events when visible (see _in_plot).
        self._ax_r   = self._ax.twinx()
        self._figure.subplots_adjust(left=0.075, right=0.985, top=0.93, bottom=0.20)

        # ── Qt widgets (injected into the View by the Controller) ──────────
        self._canvas  = (_TimedCanvas if _TIMING else FigureCanvasQTAgg)(self._figure)
        self._toolbar = _ChartToolbar(self._canvas, parent_widget)

        # ── Header & lazy data cache ────────────────────────────────────────
        self._header:          DalekLogHeader | None   = None
        self._signal_by_name:  dict[str, SignalInfo]    = {}
        self._cache:           dict[str, _ColumnCache]  = {}

        # ── Plot state ────────────────────────────────────────────────────
        self._plotted_lines: dict[str, Line2D] = {}
        self._log_scale:          bool  = True
        self._log_scale_user_set: bool  = False   # manual switch already done?
        self._selected_cols:      list[str] = []
        # SAMPLING (View toggle): False = PARTIAL read from disk (≈ 2 points per
        # pixel of plot width and per curve, step frozen when the file is
        # opened: _initial_stride); True = file entirely read (permanent). See
        # ensure_loaded().
        # The display itself is always dynamically decimated to ≈ 2 points per
        # pixel for the VISIBLE portion of each curve (see _update_view_lod).
        self._full_sampling:  bool  = False
        self._initial_strides: list[int] = []     # partial-read step, one per file
        # ── Multi-file state (a single file = lists of length 1) ────────────
        self._headers:      list[DalekLogHeader] = []
        self._file_labels:  list[str]   = []     # short label of each file ("Dat...12")
        self._sources:      dict[str, _CurveSource] = {}   # curve key → origin
        self._file_t0_num:  list[float] = []     # real start date of each file (Matplotlib days)
        self._file_offsets: list[float] = []     # time offset of each file (s), elapsed-time mode
        # Lock: no dynamic re-decimation during a rebuild.
        self._lod_lock:       bool  = False

        # ── Wheel zoom-out: "Home" view and ratio progression ───────────────
        # Reference view = automatic framing of the last plot (X, and Y of each
        # active axis). The ΔX/ΔY ratio of this view is the INITIAL ratio to
        # which wheel zoom-outs progressively bring the view back.
        self._home_xlim: tuple[float, float] | None = None
        self._home_ylims: dict = {}
        # Ongoing transition of a series of zoom-out notches (created at the 1st
        # notch, reset to None as soon as the view changes other than by the
        # wheel): {"steps": int, "done": int, "r_start": {axis: starting ratio}}.
        self._zoom_out_anchor: dict | None = None
        # True while the wheel itself modifies the limits (so that the
        # xlim_changed callback does not take it for an external change).
        self._wheel_zooming:  bool  = False
        # Number of points currently drawn (see points_count_changed).
        self._points_count:   int   = 0

        # ── Time axis: date or elapsed time ─────────────────────────────────
        self._date_display:   bool  = False   # "Date display" checkbox (default: unchecked)
        self._t0_num:         float = 0.0     # time zero = log's 1st measurement (Matplotlib days)
        self._elapsed_layout: str   = "HH:MM:SS"

        # ── "2 axes" mode: LINEAR left Y, LOG right Y ────────────────────────
        # _curve_axis: curve → "lin" | "log" (choice of the View's radio
        # buttons, "lin" by default; ignored while _two_axes is False).
        self._two_axes:   bool = False
        self._curve_axis: dict[str, str] = {}

        # ── Persistent annotations ─────────────────────────────────────────
        # Each entry: {'idx': int, 'col': str, 'offset': (dx,dy)|None}
        # offset=None ⇒ not placed yet (new annotation, looks for a free
        # location); otherwise the position is FIXED and no longer moves unless
        # the user moves it with the mouse.
        self._annotation_data: list[dict] = []
        # Artists currently drawn, indexed by (idx, col).
        self._annotation_artists: dict[tuple[int, str], object] = {}
        # Bounding boxes already occupied during the current drawing (anti-collision).
        self._annotation_bboxes: list = []

        # ── Annotations MARKED for the Δt/ΔY stats line ─────────────────────
        # At most 2 keys (idx, col), in marking order (the oldest first —
        # evicted if a 3rd is marked). A NEW annotation is marked automatically
        # at creation (reproduces the historical behaviour: the 2 last created
        # feed the delta). The user can then unmark/re-mark any existing
        # annotation with a SIMPLE CLICK (no drag) on it, without ever deleting
        # it (see _toggle_annotation_mark).
        self._marked_keys: list[tuple[int, str]] = []
        # Annotation currently pressed (left button), waiting to know whether
        # the release will happen without notable drag (simple click ⇒ toggles
        # the mark) or with (native Matplotlib drag, does not touch the mark) —
        # see _on_click / _on_button_release.
        self._marking_click_candidate: tuple[int, str] | None = None
        self._marking_click_pixel: tuple[float, float] | None = None

        # ── Hover artists (recreated after each ax.cla()) ───────────────────
        self._hover_vline:   object | None = None
        self._hover_textbox: object | None = None

        # ── Pan by drag-and-drop (left click, see _on_click /
        #    _on_hover / _on_button_release): same effect as the native
        #    "Pan" toolbar button, without having to activate it explicitly ──
        self._press_event: object | None = None   # pending left-click MouseEvent
        self._press_pixel: tuple[float, float] | None = None
        self._is_panning:  bool = False

        # ── Initialisation ──────────────────────────────────────────────────
        self._configure_right_axis()
        self._apply_initial_style()
        self._reset_hover_artists()
        self._ax.callbacks.connect("xlim_changed", self._on_xlim_changed)
        # Pointer coordinates (toolbar): custom format.
        self._ax.format_coord   = self._format_coord
        self._ax_r.format_coord = self._format_coord
        self._max_canvas_width = 10 # may be updated at each resize
        self._empty_title_src: str = "No curve selected"

        # ── Matplotlib event connections ────────────────────────────────────
        self._canvas.mpl_connect("motion_notify_event", self._on_hover)
        self._canvas.mpl_connect("button_press_event",  self._on_click)
        self._canvas.mpl_connect("scroll_event",        self._on_scroll)
        self._canvas.mpl_connect("button_release_event", self._on_button_release)
        self._canvas.mpl_connect('resize_event', self.on_resize)
        # Qt-level safety net: the matplotlib "resize_event" can be swallowed
        # (PyQt6 anti-recursion guard of FigureCanvasQT when switching to
        # full screen/maximised). The Qt event filter, on the other hand, sees
        # ALL the canvas resizes and shows.
        self._canvas.installEventFilter(self)
        # Deferred re-plot (anti-burst) after a canvas enlargement.
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(150)
        self._resize_timer.timeout.connect(self._replot_after_resize)

        # Guaranteed refresh after a navigation through the toolbar (zoom
        # rectangle, pan, back/forward) — see _ChartToolbar.view_changed and
        # _on_toolbar_view_changed.
        self._toolbar.view_changed.connect(self._on_toolbar_view_changed)

    # ══════════════════════════════════════════════════════════════════════
    # Public API
    # ══════════════════════════════════════════════════════════════════════

    def get_canvas_widget(self) -> FigureCanvasQTAgg:
        """Return the Qt widget to insert into the View's right panel."""
        return self._canvas

    def get_toolbar_widget(self) -> NavigationToolbar2QT:
        """Return the Matplotlib toolbar to insert into the View."""
        return self._toolbar

    def set_header(self, header: DalekLogHeader) -> None:
        """Single-file shortcut of set_headers()."""
        self.set_headers([header])

    def set_headers(self, headers: list[DalekLogHeader]) -> None:
        """
        Define the header(s) of the data source(s) (NO data is loaded yet: only
        the metadata is known at this stage). Fully resets the state: cache,
        curves, annotations, display density, time offsets.

        With ONE file the curves keep their plain names. With SEVERAL files each
        curve is named "<short file label> <signal name>" (see short_file_label),
        e.g. "Dat...12 AI LL Piba", so that curves of different files never clash.
        Called by the Controller after each successful header read.
        """
        self._headers = list(headers)
        self._header  = self._headers[0] if self._headers else None
        multi = len(self._headers) > 1
        self._file_labels = self._make_file_labels(self._headers)
        self._sources = {}
        self._signal_by_name = {}
        for file_idx, (hdr, label) in enumerate(zip(self._headers, self._file_labels)):
            for sig in hdr.signals:
                key = f"{label} {sig.name}" if multi else sig.name
                self._sources[key] = _CurveSource(key=key, file_idx=file_idx, signal=sig)
                self._signal_by_name[key] = sig
        self._cache.clear()
        self._annotation_data.clear()
        self._annotation_artists.clear()
        self._marked_keys.clear()
        self._marking_click_candidate = None
        self._marking_click_pixel = None
        self._plotted_lines.clear()
        self._selected_cols  = []
        self._full_sampling  = False
        self._curve_axis = {}
        self._home_xlim = None
        self._home_ylims = {}
        self._zoom_out_anchor = None

        # Real start date of each file; the elapsed-time zero (common to all the
        # files) is the start of the 1st one. Offsets all at 0: every file starts at t=0.
        self._file_t0_num = [
            float(mdates.date2num(h.time_at_indices(np.zeros(1, dtype=np.int64)))[0])
            for h in self._headers
        ]
        self._t0_num = self._file_t0_num[0] if self._file_t0_num else 0.0
        self._file_offsets = [0.0] * len(self._headers)
        self._update_elapsed_layout()

        # Partial sampling step frozen for each file: a variable step (depending
        # on the window size) would make already annotated points disappear on
        # a reload at another step.
        target = self._sampling_target_points()
        self._initial_strides = [
            self.compute_initial_stride(h.n_samples, target) for h in self._headers
        ]

        self._clear_axes()
        self._set_empty_x_view()
        self._show_empty_title(tr_noop(
            "Select curves in the left panel",
            "Grey title of the empty chart (no curve plotted)"))
        self._canvas.draw_idle()
        self._refresh_stats_box()
        self._publish_points_count(0)

    @staticmethod
    def _make_file_labels(headers: list[DalekLogHeader]) -> list[str]:
        """Short, UNIQUE label of each file (a "(2)", "(3)"… suffix if two labels clash)."""
        labels: list[str] = []
        used: set[str] = set()
        for hdr in headers:
            base = short_file_label(Path(hdr.filepath).stem)
            label, n = base, 2
            while label in used:
                label = f"{base}({n})"
                n += 1
            used.add(label)
            labels.append(label)
        return labels

    def get_curve_entries(self) -> list[tuple[str, str]]:
        """[(curve name, plain signal name)] — all the files' curves, file after file."""
        return [(key, src.signal.name) for key, src in self._sources.items()]

    def get_file_labels(self) -> list[str]:
        """Short label of each loaded file (prefix of its curves)."""
        return list(self._file_labels)

    def get_file_names(self) -> list[str]:
        """Name (with extension) of each loaded file."""
        return [Path(h.filepath).name for h in self._headers]

    def _update_elapsed_layout(self) -> None:
        """
        Elapsed-time format, chosen from the TOTAL duration (first start to last end,
        offsets included), not from the visible window.
        """
        if not self._headers:
            return
        ends = [off + max(0, h.n_samples - 1) * h.sample_period
                for off, h in zip(self._file_offsets, self._headers)]
        duration = max(ends) - min(self._file_offsets)
        self._elapsed_layout = _elapsed_layout_for_duration(max(0.0, duration))

    def _base_num(self, file_idx: int) -> float:
        """
        X position (Matplotlib days) of the 1st sample of a file:
          • "date" mode      → its real start date;
          • elapsed-time mode → common zero + the user offset of that file.
        """
        if self._date_display:
            return self._file_t0_num[file_idx]
        return self._t0_num + self._file_offsets[file_idx] / _SECONDS_PER_DAY

    def _refresh_time_positions(self) -> None:
        """Recompute the X positions of all the cached curves (mode or offset change)."""
        for cache in self._cache.values():
            cache.time_num = self._base_num(cache.file_idx) + cache.t_rel

    def set_time_offsets(self, offsets_s: list[float]) -> None:
        """
        Time offset (seconds, may be negative) of each file in ELAPSED-time mode:
        the file is shifted by that amount relative to the common zero. Without
        effect in "date" mode (real dates are respected), but remembered. The
        current zoom/pan is kept.
        """
        if len(offsets_s) != len(self._headers):
            return
        new = [float(o) for o in offsets_s]
        if new == self._file_offsets:
            return
        self._file_offsets = new
        self._update_elapsed_layout()
        if self._date_display:
            return
        self._refresh_time_positions()
        if self._plotted_lines:
            self._redraw_preserving_zoom()
        else:
            self.update_plot(self._selected_cols)

    def _show_empty_title(self, source_text: str) -> None:
        """Grey title of an empty chart; the SOURCE text is stored so it can be re-translated."""
        self._empty_title_src = source_text
        # The context literal must stay identical to the tr_noop() calls that provide `source_text`.
        self._ax.set_title(tr(source_text, "Grey title of the empty chart (no curve plotted)"),  # i18n: ok
                           fontsize=10, color="#999")

    def retranslate(self) -> None:
        """
        On-the-fly language change: re-translates toolbar, titles, axes, legend,
        annotations and statistics, while KEEPING the zoom/pan.
        """
        self._toolbar.retranslate()
        if self._header is not None and self._selected_cols and self._plotted_lines:
            self._redraw_preserving_zoom()
            return
        if self._header is not None:
            self._show_empty_title(self._empty_title_src)
            self._canvas.draw_idle()
        self._refresh_stats_box()

    def _sampling_target_points(self) -> int:
        """
        Target number of points per curve: plot area width (px) ×
        INITIAL_POINTS_FACTOR (setting at the top of the file).
        """
        return max(2, round(self._max_canvas_width * INITIAL_POINTS_FACTOR))

    def _publish_points_count(self, total: int) -> None:
        """Store the number of points currently drawn and signal it to the View (if changed)."""
        total = int(total)
        if total != self._points_count:
            self._points_count = total
            self.points_count_changed.emit(total)

    def _drag_in_progress(self) -> bool:
        """
        True during a mouse drag that moves the view: left-click pan, or the
        toolbar's "Pan" / magnifier tool. Meanwhile nothing is recomputed (see
        _on_xlim_changed, _on_hover): the full re-plot only happens when the
        button is released.
        """
        return self._is_panning or self._toolbar.is_dragging

    @staticmethod
    def compute_initial_stride(n_samples: int, target_points: int) -> int:
        """
        Step (stride) of the PARTIAL load of a column to obtain at least
        `target_points` samples per curve (1 = the whole file if it contains
        fewer). Depends only on these two numbers.
        """
        if n_samples <= 0:
            return 1
        target = max(2, min(n_samples, int(target_points)))
        return max(1, n_samples // target)

    def ensure_loaded(self, col_names: list[str]) -> None:
        """
        Guarantee that the listed columns are in cache at the resolution of the
        current SAMPLING:
        • never seen → read at the step frozen for ITS file (`_initial_strides`),
          or entirely if the sampling is at 100 % or if the file is small;
        • already cached but partial while 100 % is requested → ONE full
          re-read, kept permanently;
        • otherwise no disk read.
        `col_names` are curve names (see set_headers).
        """
        if self._header is None:
            return
        for col in col_names:
            src = self._sources.get(col)
            if src is None:
                continue
            hdr = self._headers[src.file_idx]
            sig_name = src.signal.name
            n_samples = hdr.n_samples
            cache = self._cache.get(col)
            if cache is None:
                stride = 1 if self._full_sampling else self._initial_strides[src.file_idx]
                values = load_dalek_columns(hdr, [sig_name], stride=stride)[sig_name]
                indices = sample_indices_for_stride(n_samples, stride)[: len(values)]
                self._cache[col] = self._build_cache(col, values, indices, is_full=(stride == 1))
            elif self._full_sampling and not cache.is_full:
                values = load_dalek_columns(hdr, [sig_name], stride=1)[sig_name]
                indices = np.arange(n_samples, dtype=np.int64)
                self._cache[col] = self._build_cache(col, values, indices, is_full=True)

    def update_plot(self, selected_cols: list[str]) -> int:
        """Rebuild the chart (see _build_plot); return the number of points drawn."""
        self._lod_lock = True       # no re-decimation during the rebuild
        try:
            return self._build_plot(selected_cols)
        finally:
            self._lod_lock = False

    def _build_plot(self, selected_cols: list[str]) -> int:
        """
        Redraw the chart with the selected columns, first making sure their
        data is loaded (ensure_loaded). Automatically re-displays the
        persistent annotations for the curves still selected, without changing
        the position of those already fixed.

        In "2 axes" mode (see set_two_axes), each curve is drawn on the Y axis
        assigned to it (see set_curve_axes): left = linear, right = log.

        Returns
        -------
        int : total number of points actually drawn.
        """
        self._selected_cols = list(selected_cols)

        if self._header is None:
            return 0

        # New plot: the old reference view and any ongoing ratio transition no
        # longer apply (recaptured after the autoscale).
        self._zoom_out_anchor = None
        self._home_xlim = None
        self._home_ylims = {}

        self.ensure_loaded(selected_cols)

        self._clear_axes()
        self._plotted_lines.clear()
        self._annotation_artists.clear()

        if not selected_cols:
            self._show_empty_title(tr_noop(
                "No curve selected",
                "Grey title of the empty chart (no curve plotted)"))
            self._set_empty_x_view()
            self._canvas.draw_idle()
            self._refresh_stats_box()
            self._publish_points_count(0)
            return 0

        # ── Actually plottable columns (valid, non-empty cache) ─────────────
        plottable_cols = [
            col for col in selected_cols
            if self._cache.get(col) is not None and len(self._cache[col].values) > 0
        ]

        # ── Automatic scale (only if the user has NEVER manually toggled the
        #    checkbox) — decided BEFORE plotting so as to know, as soon as the
        #    curves are drawn, whether values ≤ 0 must be replaced by a floor
        #    close to zero (see plotting loop below). Irrelevant in "2 axes"
        #    mode (left = linear, right = log, "log" checkbox greyed out): when
        #    leaving this mode, the rule applies again here. ───────────────
        if not self._two_axes and not self._log_scale_user_set:
            new_scale = self._decide_auto_scale(plottable_cols)
            if new_scale != self._log_scale:
                self._log_scale = new_scale
                self.auto_scale_changed.emit(new_scale)

        total_points = 0
        for i, col in enumerate(selected_cols):
            cache = self._cache.get(col)
            if cache is None or len(cache.values) == 0:
                continue
            color = _PALETTE[i % len(_PALETTE)]
            # Initial plot: the whole curve, decimated to the target; the
            # following zoom/pan will re-decimate the visible portion
            # (_update_view_lod).
            disp_idx = _pick_view_positions(
                cache.time_num, cache.step_days,
                float(cache.time_num[0]), float(cache.time_num[-1]),
                self._sampling_target_points(),
            )

            y_values = cache.values[disp_idx]
            if self._is_log_curve(col):
                # VISUAL substitution only: values ≤ 0 are replaced by a
                # strictly positive floor close to zero to stay compatible with
                # the logarithmic scale. The original cache (cache.values) is
                # NEVER modified: annotations and tooltip keep reading the real
                # value, and unchecking the log scale immediately restores the
                # correct linear representation.
                y_values = self._log_safe_values(y_values, cache.log_floor)

            (line,) = self._axes_for(col).plot(
                cache.time_num[disp_idx],
                y_values,
                label=col,
                color=color,
                linewidth=1.2,
                picker=True,
                pickradius=5,
            )
            self._plotted_lines[col] = line
            total_points += len(disp_idx)

        # ── Y axis label(s): common unit if all the curves of the axis share
        #    the same unit (one rule PER axis in 2-axis mode) ────────────────
        if self._two_axes:
            left_cols  = [c for c in self._plotted_lines if not self._is_log_curve(c)]
            right_cols = [c for c in self._plotted_lines if self._is_log_curve(c)]
            self._ax.set_ylabel(self._common_unit(left_cols), fontsize=9)
            self._ax_r.set_ylabel(self._common_unit(right_cols), fontsize=9)
        else:
            self._ax.set_ylabel(self._common_unit(list(self._plotted_lines)), fontsize=9)

        # ── Scale(s) then framing BEFORE placing the annotations: their free
        #    location search measures screen positions, which must therefore
        #    reflect the final scale (log/lin) and limits of EACH axis ───────
        self._apply_scale()
        for ax in self._active_axes():
            ax.relim()
            ax.autoscale_view(scalex=True, scaley=True)
        self._capture_home_view()

        # ── Redraw the persistent annotations (in 2 passes: already fixed
        #    positions first, then the new ones) ────────────────────────────
        fixed_entries = [
            e for e in self._annotation_data
            if e.get("offset") is not None and e["col"] in self._plotted_lines
        ]
        new_entries = [
            e for e in self._annotation_data
            if e.get("offset") is None and e["col"] in self._plotted_lines
        ]
        for entry in fixed_entries:
            self._draw_one_annotation(entry)
        for entry in new_entries:
            self._draw_one_annotation(entry)

        # ── Legend (sorted alphabetically, limited height) ──────────────────
        # Beyond _MAX_LIST_ENTRIES curves, the following ones are summarised by
        # a "+ N more curves" entry (dummy entry without a visible artist)
        # rather than letting the legend grow indefinitely — see
        # _split_for_display for the special case of exactly
        # _MAX_LIST_ENTRIES + 1 curves (everything is then displayed normally).
        # Placed on the TOP axis (the one drawn last) so it is never covered by
        # the curves of the right axis.
        n = len(self._plotted_lines)
        if n > 0:
            sorted_labels  = sorted(self._plotted_lines, key=str.lower)
            sorted_handles = [self._plotted_lines[c] for c in sorted_labels]

            shown_labels, remaining = _split_for_display(sorted_labels)
            shown_handles = sorted_handles[: len(shown_labels)]
            if remaining > 0:
                more_label = tr_n(
                    "… +{count} more curve", "… +{count} more curves", remaining,
                    "Last legend entry when too many curves are plotted; {count} is the number of curves not listed individually",
                    count=remaining)
                shown_handles = shown_handles + [Line2D([], [], linestyle="None", marker="None")]
                shown_labels  = shown_labels + [more_label]

            self._top_ax().legend(
                shown_handles,
                shown_labels,
                loc="upper right",
                fontsize=7,
                framealpha=0.75,
                ncol=max(1, len(shown_labels) // 18),
            )

        # ── Finalisation ────────────────────────────────────────────────────
        self._ax.set_xlabel(self._time_axis_title(), fontsize=9)
        self._ax.grid(True, linestyle="--", alpha=0.35, which="both")
        for tick_label in self._ax.get_xticklabels():
            tick_label.set_rotation(20)
            tick_label.set_ha("right")

        self._canvas.draw_idle()
        self._refresh_stats_box()
        self._publish_points_count(total_points)
        return total_points

    def set_full_sampling(self, full: bool) -> None:
        """
        Switch the SAMPLING (View toggle): True = full read of the file (single
        and PERMANENT reload of the selected curves, see ensure_loaded), False =
        partial read. The chart is redrawn while KEEPING the zoom: the visible
        portion immediately gains precision.
        """
        self._full_sampling = bool(full)
        if self._header is not None and self._plotted_lines:
            self._redraw_preserving_zoom()

    def get_initial_sampling_percent(self) -> float:
        """
        Share (in %) of the data read at PARTIAL sampling, over all the loaded
        files; 100 if everything is small enough to be read entirely.
        """
        if not self._headers:
            return 100.0
        total = sum(h.n_samples for h in self._headers)
        read = sum(-(-h.n_samples // s) for h, s in zip(self._headers, self._initial_strides))
        return 100.0 if read >= total else 100.0 * read / total

    def get_sampling_step_range(self) -> tuple[float, float] | None:
        """
        (smallest, largest) time step (s) between two points read at the current
        sampling, over the loaded files — equal with one file (None without a file).
        """
        if not self._headers:
            return None
        steps = [
            float(h.sample_period) * (1 if self._full_sampling else s)
            for h, s in zip(self._headers, self._initial_strides)
        ]
        return min(steps), max(steps)

    def set_log_scale(self, enabled: bool, user_initiated: bool = True) -> None:
        """
        Switch between logarithmic (True) and linear (False) scale.

        Parameters
        ----------
        user_initiated : bool
            True (default) if this call comes from a real user action
            (checkbox): in that case, NO automatic scale adaptation will
            happen afterwards. False for a simple internal synchronisation
            (does not count as a user choice).
        """
        self._log_scale = enabled
        if user_initiated:
            self._log_scale_user_set = True

        # "2 axes" mode: the state is stored (it will apply when leaving this
        # mode) but has no visible effect while it is active.
        if self._two_axes:
            return

        # Curves are already plotted: they must be REDRAWN, not just have their
        # axes' scale changed. The visual substitution of values ≤ 0 (log
        # floor, see _log_safe_values) and the anchoring of the annotations
        # indeed depend on the scale active at plot time. Only X is kept (the Y
        # limits of one scale make no sense in the other).
        if self._plotted_lines:
            self._redraw_keep_x()
            return

        self._apply_scale()
        self._canvas.draw_idle()

    # ── Time axis display ────────────────────────────────────────────────

    def set_date_display(self, enabled: bool) -> None:
        """
        "Date display" checkbox of the View.
          • True  : axis in dates ("Time (date)", DD/MM HH:MM ticks, with
                    seconds under 5 min of visible window). Each file keeps its
                    REAL dates (several files: curves are placed accordingly).
          • False : time elapsed since the log's 1st measurement ("Time
                    (DD:HH:MM:SS)", etc., depending on the total log duration);
                    several files: each one starts at its own offset (default 0).
        Also concerns the tooltip, the annotations and the pointer
        coordinates. One file: the current zoom/pan is kept (same X coordinates
        in both modes); several files: X coordinates change, so the chart is
        redrawn with its default framing.
        """
        enabled = bool(enabled)
        changed = enabled != self._date_display
        self._date_display = enabled
        if changed:
            self._refresh_time_positions()
        if self._header is not None and self._plotted_lines:
            if changed and len(self._headers) > 1:
                self.update_plot(self._selected_cols)
            else:
                self._redraw_preserving_zoom()      # also reinstalls the ticks
        elif self._header is not None:
            self.update_plot(self._selected_cols)
        else:
            self._install_time_axis()
            self._canvas.draw_idle()

    # ── 1 axis / 2 axes mode
    # ── 1 axis / 2 axes mode ─────────────────────────────────────────────

    def set_two_axes(self, enabled: bool, axis_map: dict[str, str] | None = None) -> int:
        """
        Switch between 1 Y axis (historical behaviour, "log" checkbox active)
        and 2 axes: LINEAR left Y, LOGARITHMIC right Y, each curve being
        assigned to one of the two (`axis_map`: name → "lin" | "log").
        When going back to 1 axis, all the curves return to the single axis,
        applying the "log" checkbox rule again (manual choice if there was one,
        automatic rule otherwise).

        Returns the number of points drawn after the redraw.
        """
        self._two_axes = bool(enabled)
        if axis_map is not None:
            self._curve_axis = dict(axis_map)
        if self._header is None:
            self._configure_right_axis()
            self._canvas.draw_idle()
            return 0
        return self._redraw_keep_x()

    def set_curve_axes(self, axis_map: dict[str, str], redraw: bool = False) -> int | None:
        """
        Store the axis ("lin" | "log") of each curve (see set_two_axes).
        With `redraw=True` and in 2-axis mode, redraws (X kept) and returns the
        number of points drawn; otherwise returns None.
        """
        self._curve_axis = dict(axis_map)
        if redraw and self._two_axes and self._header is not None:
            return self._redraw_keep_x()
        return None

    def clear_annotations(self) -> int:
        """
        Remove all permanent annotations, KEEPING the current zoom/pan (like
        the removal of a single annotation).
        Returns the total number of points drawn after the redraw.
        """
        self._annotation_data.clear()
        self._annotation_artists.clear()
        self._marked_keys.clear()
        return self._redraw_preserving_zoom()

    # ══════════════════════════════════════════════════════════════════════
    # Export (CSV / XLSX) — visible area (xlim × ylim), FULL cache data for
    # the current sampling (partial or 100 %)
    # ══════════════════════════════════════════════════════════════════════

    def has_exportable_data(self) -> bool:
        """
        Tell whether at least one curve is currently plotted (hence potentially
        exportable). Used by the Controller to avoid needlessly opening the
        save dialog if nothing is selected/displayed.
        """
        return bool(self._plotted_lines)

    def get_visible_export_tables(self) -> list[dict]:
        """
        Build the tables of the points to export in "wide" format, ONE TABLE PER
        FILE (files that have at least one point in the visible area): one row
        per timestamp, one column per selected curve of that file — all the
        curves of a file share the same disk sampling step (see
        compute_initial_stride, which ONLY depends on the partial / 100 %
        sampling, never on the display density) so the same set of timestamps;
        rows are aligned by the original SAMPLE INDEX.

        Important — display vs sampling:
            Here we read `cache.values` / `cache.time_num` / `cache.indices`,
            i.e. ALL the data loaded FROM DISK for the current sampling —
            never the version decimated for display (_update_view_lod). Without
            zoom, the number of exported rows is exactly the cache size.

        Each returned dict holds:
            "file_name"  : name of the file (with extension);
            "labels"     : exported column labels (plain signal name + unit, WITHOUT
                           the file prefix), selection order;
            "timestamps" : numpy datetime64[ns] array (REAL dates), one entry per row;
            "elapsed"    : float64 array, seconds since the FIRST date of the file
                           (sample index 0); in elapsed-time mode the file's time
                           offset is added, so as to match what is on screen;
            "table"      : list of lists, one row per timestamp, one value (float,
                           or None if absent) per label.
        """
        if self._header is None or not self._plotted_lines:
            return []

        xlim = self._ax.get_xlim()
        x_lo, x_hi = min(xlim), max(xlim)

        # Order = current selection order (that of the curve list), restricted
        # to the curves actually plotted with data.
        plotted = [c for c in self._selected_cols if c in self._plotted_lines]

        tables: list[dict] = []
        for file_idx, hdr in enumerate(self._headers):
            col_names = [c for c in plotted if self._sources[c].file_idx == file_idx]
            if not col_names:
                continue

            per_col_values: dict[str, dict[int, float]] = {}
            all_indices: set[int] = set()

            for col in col_names:
                cache = self._cache.get(col)
                if cache is None or len(cache.time_num) == 0:
                    per_col_values[col] = {}
                    continue

                # X restriction by bisection (cache.time_num is sorted).
                lo = int(np.searchsorted(cache.time_num, x_lo, side="left"))
                hi = int(np.searchsorted(cache.time_num, x_hi, side="right"))
                idxs = cache.indices[lo:hi]
                vals = cache.values[lo:hi]

                # Y restriction by boolean mask (unsorted values), according to the
                # limits of the axis on which the curve is DISPLAYED (a single axis
                # in 1-axis mode; left or right in 2-axis mode: what is exported is
                # what is visible on screen for this curve). Same visibility rule as
                # the stats box (see _visible_y_mask).
                y_mask = self._visible_y_mask(col, vals, cache)
                idxs = idxs[y_mask]
                vals = vals[y_mask]

                mapping = dict(zip(idxs.tolist(), vals.tolist()))
                per_col_values[col] = mapping
                all_indices.update(mapping.keys())

            if not all_indices:
                continue

            idx_arr = np.asarray(sorted(all_indices), dtype=np.int64)
            timestamps = hdr.time_at_indices(idx_arr)
            elapsed = idx_arr.astype(np.float64) * hdr.sample_period
            if not self._date_display:
                elapsed = elapsed + self._file_offsets[file_idx]
            # Rounded to the ns to avoid floating-point artefacts (0.30000000000000004).
            elapsed = np.round(elapsed, 9)
            table: list[list[float | None]] = [
                [per_col_values[col].get(int(idx)) for col in col_names]
                for idx in idx_arr
            ]
            tables.append({
                "file_name":  Path(hdr.filepath).name,
                "labels":     [self._export_column_label(c) for c in col_names],
                "timestamps": timestamps,
                "elapsed":    elapsed,
                "table":      table,
            })

        return tables

    def _export_column_label(self, col: str) -> str:
        """Column label for the export: plain signal name (no file prefix) + unit."""
        sig = self._signal_by_name.get(col)
        if sig is None:
            return col
        return f"{sig.name} ({sig.unit})" if sig.unit else sig.name

    @staticmethod
    def _format_export_timestamp(dt64: np.datetime64) -> str:
        """Readable timestamp, millisecond precision, for the CSV export."""
        py_dt = dt64.astype("datetime64[us]").astype(object)
        return py_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    @staticmethod
    def _format_csv_number(value: float | None, decimal: str = ",") -> str:
        """
        Format a numeric value for the CSV with the COMMA as decimal separator
        (French / Excel FR convention) — the field itself stays separated by
        semicolons (see export_visible_csv), so no ambiguity with the decimal
        comma. Empty string if the value is absent for this curve at this
        timestamp.
        """
        if value is None:
            return ""
        return str(float(value)).replace(".", decimal)

    @staticmethod
    def _sheet_title(file_name: str, used: set[str]) -> str:
        """Excel sheet name from a file name: no extension, forbidden characters replaced,
        31 characters max, unique (case-insensitive) among `used`."""
        stem = Path(file_name).stem or "Sheet"
        base = "".join("_" if ch in "[]:*?/\\" else ch for ch in stem).strip("'") or "Sheet"
        base = base[:31]
        title, n = base, 2
        while title.lower() in used:
            suffix = f" ({n})"
            title = base[: 31 - len(suffix)] + suffix
            n += 1
        used.add(title.lower())
        return title

    def export_visible_csv(self, filepath: str, delimiter: str = ";") -> int:
        """
        Write the table of the visible points as CSV (see
        get_visible_export_tables). The delimiter (`delimiter`) also determines
        the decimal separator, to avoid any ambiguity:
          • ";" (default) → decimal "," (French convention, Excel FR
                            compatible);
          • ","           → decimal "." (English-speaking convention).

        A leading "File" column (ALWAYS, even with a single file) gives the file
        name of each row, then one row per timestamp and one column per selected
        curve. Curve columns are the plain signal names (the same signal of two
        files shares its column), left empty on the rows of a file that does not
        have it.

        Raises ValueError if no point is available in the current visible area
        (the Controller must then inform the user without writing a file).

        Returns
        -------
        int : number of data rows written (header excluded).
        """
        tables = self.get_visible_export_tables()
        if not tables:
            raise ValueError(
                tr("No points to export in the currently visible area.",
                   "Message shown when the export is requested but no data point lies in the visible zoom window")
            )

        if delimiter not in (";", ","):
            raise ValueError(
                f"Unsupported CSV delimiter: {delimiter!r} (expected ';' or ',')."
            )
        # The decimal separator is the "complement" of the delimiter, so that a
        # number is never confused with a field separator.
        decimal = "," if delimiter == ";" else "."

        labels: list[str] = []
        for table in tables:
            for label in table["labels"]:
                if label not in labels:
                    labels.append(label)
        column_of = {label: i for i, label in enumerate(labels)}

        total = 0
        with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f, delimiter=delimiter)
            writer.writerow(["File", "Timestamp", "Elapsed time (s)"] + labels)
            for table in tables:
                prefix = [table["file_name"]]
                columns = [column_of[label] for label in table["labels"]]
                for t_num, el, row_vals in zip(table["timestamps"], table["elapsed"], table["table"]):
                    cells = [""] * len(labels)
                    for column, value in zip(columns, row_vals):
                        cells[column] = self._format_csv_number(value, decimal)
                    writer.writerow(
                        prefix
                        + [self._format_export_timestamp(t_num),
                           self._format_csv_number(el, decimal)]
                        + cells
                    )
                    total += 1

        return total

    def export_visible_xlsx(self, filepath: str) -> int:
        """
        Write an Excel workbook (.xlsx) containing EXACTLY the same data as
        export_visible_csv (same rows, same columns, same visible window, same
        independence from the display density), except that there is no "File"
        column: each file has its own sheet, named after the file (also with a
        single file).
        Values are written as native numbers (no comma string: the binary XLSX
        format has no CSV decimal ambiguity, Excel displays each number
        according to the user's regional settings) and the timestamp as a real
        Excel date/time.

        Requires the third-party package `openpyxl` (pip install openpyxl);
        raises ImportError if absent, ValueError if there is nothing to export.

        Returns
        -------
        int : number of data rows written (header excluded), all sheets together.
        """
        try:
            from openpyxl import Workbook
            from openpyxl.utils import get_column_letter
        except ImportError as exc:
            raise ImportError(tr(
                "The 'openpyxl' package is required for XLSX export "
                "(pip install openpyxl).",
                "Error message when the openpyxl library is not installed. 'openpyxl' and the pip command must stay untranslated"
            )) from exc

        tables = self.get_visible_export_tables()
        if not tables:
            raise ValueError(
                tr("No points to export in the currently visible area.",
                   "Message shown when the export is requested but no data point lies in the visible zoom window")
            )

        date_fmt = "yyyy-mm-dd hh:mm:ss.000"
        wb = Workbook()
        used_titles: set[str] = set()
        total = 0

        for k, table in enumerate(tables):
            ws = wb.active if k == 0 else wb.create_sheet()
            ws.title = self._sheet_title(table["file_name"], used_titles)
            ws.append(["Timestamp", "Elapsed time (s)"] + table["labels"])

            py_timestamps = table["timestamps"].astype("datetime64[us]").astype(object)
            for py_dt, el, row_vals in zip(py_timestamps, table["elapsed"], table["table"]):
                ws.append(
                    [py_dt, float(el)]
                    + [float(v) if v is not None else None for v in row_vals]
                )

            for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=1):
                row[0].number_format = date_fmt

            ws.column_dimensions["A"].width = 22
            ws.column_dimensions["B"].width = 16
            for i in range(len(table["labels"])):
                ws.column_dimensions[get_column_letter(i + 3)].width = 16
            total += len(table["table"])

        wb.save(filepath)
        return total

    # ══════════════════════════════════════════════════════════════════════
    # Cache — construction & access
    # ══════════════════════════════════════════════════════════════════════

    def _build_cache(self, name: str, values: np.ndarray, indices: np.ndarray,
                      is_full: bool) -> _ColumnCache:
        src = self._sources[name]
        hdr = self._headers[src.file_idx]
        t_rel = indices.astype(np.float64) * hdr.sample_period / _SECONDS_PER_DAY
        time_num = self._base_num(src.file_idx) + t_rel
        stride = int(indices[1] - indices[0]) if len(indices) > 1 else 1
        step_days = stride * hdr.sample_period / _SECONDS_PER_DAY
        return _ColumnCache(name=name, values=values, indices=indices,
                             time_num=time_num, is_full=is_full,
                             step_days=step_days, log_floor=self._log_floor(values),
                             file_idx=src.file_idx, t_rel=t_rel)

    def _nearest_in_cache(self, cache: _ColumnCache, x_num: float):
        """
        Bisection search (O(log n)) of the point nearest to `x_num` in the given
        cache. Returns (sample_index, x_num, y) or None if the cache is empty.
        """
        tn = cache.time_num
        n = len(tn)
        if n == 0:
            return None
        pos = int(np.searchsorted(tn, x_num))
        if pos <= 0:
            best = 0
        elif pos >= n:
            best = n - 1
        else:
            before = pos - 1
            best = pos if (tn[pos] - x_num) < (x_num - tn[before]) else before
        return int(cache.indices[best]), float(tn[best]), float(cache.values[best])

    def _distance_safe_value(self, col: str, raw_value: float, cache: _ColumnCache) -> float:
        """
        Value to use for a SCREEN DISTANCE comparison (pixels, via transData),
        consistent with what the user actually sees.

        On a logarithmic axis (single log scale, OR the right axis of "2 axes"
        mode for the curves assigned to it), a value ≤ 0 has no finite
        position: Matplotlib projects it off-screen, very far in any direction,
        and a point whose RAW value is occasionally ≤ 0 (noise around zero on a
        very low-amplitude signal) would be wrongly discarded in favour of a
        curve much further away visually. We therefore apply EXACTLY the same
        floor as for plotting (see _log_safe_values). On a linear axis, a value
        ≤ 0 has a normal position: no guard. Never modifies the original cache.
        """
        if not self._is_log_curve(col) or raw_value > 0:
            return raw_value
        return cache.log_floor

    def _nearest_plotted_curve(self, x_data: float, cursor_px: tuple[float, float]) -> tuple[str, int] | None:
        """
        Determine, among the curves currently PLOTTED, the one whose point
        nearest IN TIME to the cursor (see _nearest_in_cache, independent search
        per curve in its own cache) is visually nearest to the cursor, in
        SCREEN distance (pixels). `cursor_px` = (event.x, event.y). The
        position of each point is projected with the transform of ITS axis
        (left/right in 2-axis mode), so the result is consistent with what the
        user sees whatever the scale of each axis.

        Used both by annotation placement/removal on click
        (_handle_annotation_click) and by the highlighting of the nearest curve
        in the hover tooltip (_on_hover).

        Returns (curve_name, original_sample_index) or None if no usable curve
        is currently plotted.
        """
        best_col: str | None = None
        best_idx: int | None = None
        best_dist: float = np.inf

        for col in self._plotted_lines:
            cache = self._cache.get(col)
            if cache is None:
                continue
            result = self._nearest_in_cache(cache, x_data)
            if result is None:
                continue
            idx, x_num, y_val = result
            if np.isnan(y_val):
                continue
            y_for_dist = self._distance_safe_value(col, y_val, cache)
            pt_px = self._axes_for(col).transData.transform((x_num, y_for_dist))
            dist = float(np.hypot(pt_px[0] - cursor_px[0], pt_px[1] - cursor_px[1]))
            if dist < best_dist:
                best_dist, best_col, best_idx = dist, col, idx

        if best_col is None or best_idx is None:
            return None
        return best_col, best_idx

    # ══════════════════════════════════════════════════════════════════════
    # Automatic scale
    # ══════════════════════════════════════════════════════════════════════

    def _decide_auto_scale(self, cols: list[str]) -> bool:
        """
        Determine whether the Y scale should be logarithmic (True) or linear
        (False) for the given curves, based on the header metadata (declared
        GLOBAL min/max, not just the current window):
          • All digital                    → linear.
          • global min/max of the same
            order of magnitude (ratio < 10) → linear.
          • Otherwise                        → logarithmic.
        """
        keys = [c for c in cols if c in self._signal_by_name]
        sigs = [self._signal_by_name[c] for c in keys]
        if not sigs:
            return self._log_scale

        if all(not s.is_float for s in sigs):  # DI and DO only
            return False

        maxi = []
        mini = []
        for key in keys:
            cache = self._cache.get(key)
            maxi.append(float(np.max(cache.values)))
            mini.append(float(np.min(cache.values)))
        g_max = max(maxi)
        g_min = min(mini)

        if g_max <= 0:
            return False

        ratio = abs(g_max / g_min) if g_min != 0 else float("inf")
        same_order_of_magnitude = ratio < 10
        return not same_order_of_magnitude

    # ══════════════════════════════════════════════════════════════════════
    # Matplotlib events (private)
    # ══════════════════════════════════════════════════════════════════════

    def _on_hover(self, event) -> None:
        """
        Mouse hover: vertical line + tooltip listing the values of all visible
        curves at the point nearest to the cursor FOR EACH curve (independent
        bisection search in its own cache — fast even on large files). Beyond
        `_MAX_LIST_ENTRIES` curves, the following ones are summarised by a
        "+ N more curves" line (see _split_for_display). The curve nearest to
        the cursor (same metric as the click annotation placement, see
        _nearest_plotted_curve) is shown in BOLD.
        The text content of the tooltip is ALWAYS right-aligned, whatever the
        position (left/right) of the box.

        ALSO handles the pan by left-button drag-and-drop (see _on_click): as
        soon as the drag exceeds a small threshold, the view is translated
        exactly as the native "Pan" toolbar button would do (Axes.start_pan /
        drag_pan), without having to activate it explicitly.
        """
        # ── Toolbar drag (Pan / magnifier): no tooltip ────────────────────────
        if self._toolbar.is_dragging:
            if self._hover_vline.get_visible():
                self._hover_vline.set_visible(False)
                self._hover_textbox.set_visible(False)
            return

        # ── Pan in progress or about to start (left click held) ─────────────
        if self._press_event is not None and event.button == 1:
            if not self._is_panning:
                dx = event.x - self._press_pixel[0]
                dy = event.y - self._press_pixel[1]
                if (dx * dx + dy * dy) ** 0.5 > _PAN_DRAG_THRESHOLD_PX:
                    self._is_panning = True
                    for _ax in self._active_axes():
                        _ax.start_pan(self._press_event.x, self._press_event.y, 1)
            if self._is_panning:
                if self._hover_vline.get_visible():
                    self._hover_vline.set_visible(False)
                    self._hover_textbox.set_visible(False)
                for _ax in self._active_axes():
                    _ax.drag_pan(1, event.key, event.x, event.y)
                self._canvas.draw_idle()
                return

        if not self._in_plot(event) or not self._plotted_lines:
            if self._hover_vline.get_visible():
                self._hover_vline.set_visible(False)
                self._hover_textbox.set_visible(False)
                self._canvas.draw_idle()
            return

        x_cursor = event.xdata
        if x_cursor is None:
            return

        self._hover_vline.set_xdata([x_cursor, x_cursor])
        self._hover_vline.set_visible(True)

        x_label = self._format_time_full(x_cursor, self._decimals_for_view())
        separator = "─" * max(len(x_label) + 4, 20)
        lines = [f"X = {x_label}", separator]

        # Curve nearest to the cursor (same screen distance as the click
        # annotation placement): highlighted in bold below. None if the cursor
        # has no valid Y position (should not happen while event.inaxes is true).
        nearest = self._nearest_plotted_curve(x_cursor, (event.x, event.y))
        nearest_col = nearest[0] if nearest is not None else None

        sorted_cols = sorted(self._plotted_lines.keys(), key=str.lower)
        display_cols, remaining = _split_for_display(sorted_cols)

        for col in display_cols:
            cache = self._cache.get(col)
            result = self._nearest_in_cache(cache, x_cursor) if cache else None
            if result is None:
                line_text = f"● {col}: " + tr(
                    "N/A",
                    "Hover tooltip: value shown for a curve that has no data point at the cursor position. Keep it short")
            else:
                _, _, y_val = result
                sig = self._signal_by_name.get(col)
                text = sig.format_value(y_val) if sig else f"{y_val:.5g}"
                line_text = f"● {col}: {text}"
            lines.append(
                _bold_mathtext(line_text)
                if col == nearest_col and _can_bold_safely(line_text)
                else line_text
            )

        if remaining > 0:
            lines.append(tr_n(
                "… +{count} more curve", "… +{count} more curves", remaining,
                "Last line of the hover tooltip when too many curves are plotted; {count} is the number of curves not listed individually",
                count=remaining))

        self._hover_textbox.set_text("\n".join(lines))

        # ── Dynamic box positioning (only the ANCHOR changes; the text
        #    alignment always stays right, see _reset_hover_artists) ─────────
        xlim  = self._ax.get_xlim()
        x_rng = xlim[1] - xlim[0]
        rel_x = (float(x_cursor) - xlim[0]) / x_rng if x_rng != 0 else 0.5

        if rel_x < 0.55:
            pos_x, ha = 0.97, "right"
        else:
            pos_x, ha = 0.03, "left"
        pos_y, va = 0.97, "top"

        self._hover_textbox.set_position((pos_x, pos_y))
        self._hover_textbox.set_ha(ha)
        self._hover_textbox.set_va(va)
        self._hover_textbox.set_visible(True)

        # ── Anti-collision with the legend ──────────────────────────────────
        legend = self._top_ax().get_legend()
        if legend is not None:
            renderer = self._get_renderer()
            if renderer is not None:
                try:
                    legend_bbox = legend.get_window_extent(renderer) \
                        .transformed(self._top_ax().transAxes.inverted())
                    box_bbox = self._hover_textbox.get_window_extent(renderer) \
                        .transformed(self._top_ax().transAxes.inverted())
                    if box_bbox.overlaps(legend_bbox):
                        self._hover_textbox.set_position((pos_x, 0.03))
                        self._hover_textbox.set_va("bottom")
                except Exception:
                    pass

        self._canvas.draw_idle()

    def _on_scroll(self, event) -> None:
        """
        Mouse wheel: zoom in/out centred on the cursor position (X and Y),
        independently of the toolbar's zoom/pan mode.

        • Zoom in: same factor on X and on each Y axis (in the axis space:
          decades for a log axis) → the current ΔX/ΔY ratio is PRESERVED.
        • Zoom out: same factor on X; the Y axis follows a progression that
          brings the ratio back to the initial ratio (see _zoom_out_y_scales),
          then preserves it. A cap (_MAX_ZOOM_OUT_FACTOR) and absolute bounds
          prevent any numerical overflow (see _exceeds_zoom_out_cap).
        """
        if not self._in_plot(event) or event.xdata is None:
            return
        if event.x is None or event.y is None:
            return

        zoom_in = (event.button == "up")
        factor = (1.0 / _SCROLL_ZOOM_FACTOR) if zoom_in else _SCROLL_ZOOM_FACTOR
        axes = self._active_axes()
        x_cursor = float(event.xdata)
        xlim = self._ax.get_xlim()

        # COMPLETE computation of the new limits before touching the axes: if
        # anything overflows (OverflowError, inf, nan), the notch is ignored.
        try:
            if zoom_in:
                self._zoom_out_anchor = None       # end of a series of zoom-outs
                y_scales = {ax: factor for ax in axes}
            else:
                y_scales = self._zoom_out_y_scales(x_cursor, factor, xlim, axes)

            # X (shared by both axes): linear zoom around the cursor.
            new_xlim = self._zoom_interval(xlim, x_cursor, factor, log=False)
            # Y: each axis is zoomed around the value under the cursor IN ITS
            # OWN frame (the cursor stays fixed on screen). A logarithmic axis
            # is zoomed in log space.
            new_ylims = {}
            for ax in axes:
                y_cursor = float(ax.transData.inverted().transform((event.x, event.y))[1])
                new_ylims[ax] = self._zoom_interval(
                    ax.get_ylim(), y_cursor, y_scales[ax], log=(ax.get_yscale() == "log")
                )
        except (OverflowError, ValueError, ZeroDivisionError):
            return

        if not self._limits_are_valid(new_xlim, new_ylims):
            return
        if not zoom_in and self._exceeds_zoom_out_cap(new_xlim, new_ylims):
            return

        # Y before X: the "xlim_changed" callback (LOD re-decimation + stats)
        # must see Y limits that are already up to date. `_wheel_zooming`
        # prevents it from taking this change for an external modification
        # (which would reset the ratio progression).
        self._wheel_zooming = True
        try:
            for ax, lim in new_ylims.items():
                ax.set_ylim(lim)
            self._ax.set_xlim(new_xlim)
        finally:
            self._wheel_zooming = False
        if not zoom_in and self._zoom_out_anchor is not None:
            self._zoom_out_anchor["done"] += 1
        self._canvas.draw_idle()

    @staticmethod
    def _zoom_interval(lim, center: float, scale: float, log: bool) -> tuple[float, float]:
        """Zoom an interval around `center` (in log space if `log`)."""
        lo, hi = float(lim[0]), float(lim[1])
        if log and lo > 0 and hi > 0 and center > 0:
            llo, lhi, lc = math.log10(lo), math.log10(hi), math.log10(center)
            return (10 ** (lc - (lc - llo) * scale), 10 ** (lc + (lhi - lc) * scale))
        return (center - (center - lo) * scale, center + (hi - center) * scale)

    # ── "Home" view, ΔX/ΔY ratio and progressive zoom-out ───────────────────

    def _capture_home_view(self) -> None:
        """Store the current automatic framing (X and Y of each active axis)."""
        self._home_xlim = tuple(self._ax.get_xlim())
        self._home_ylims = {ax: tuple(ax.get_ylim()) for ax in self._active_axes()}

    def _data_x_extent(self) -> tuple[float, float] | None:
        """X extent (Matplotlib days) of all the plotted curves."""
        lo, hi = np.inf, -np.inf
        for col in self._plotted_lines:
            cache = self._cache.get(col)
            if cache is None or len(cache.time_num) == 0:
                continue
            lo = min(lo, float(cache.time_num[0]))
            hi = max(hi, float(cache.time_num[-1]))
        return (lo, hi) if lo < hi else None

    @staticmethod
    def _view_span(ax, lim) -> float | None:
        """
        Width of a Y interval IN THE AXIS SPACE: simple difference for a linear
        axis, number of decades for a logarithmic axis. None if the interval is
        invalid (not finite, zero, or ≤ 0 in log scale).
        """
        lo, hi = sorted((float(lim[0]), float(lim[1])))
        if not (math.isfinite(lo) and math.isfinite(hi)):
            return None
        if ax.get_yscale() == "log":
            if lo <= 0:
                return None
            span = math.log10(hi / lo)
        else:
            span = hi - lo
        return span if span > 0 else None

    def _view_ratio(self, ax, xlim, ylim) -> float | None:
        """ΔX / ΔY ratio (ΔY in the axis space) of a view; None if invalid."""
        if xlim is None or ylim is None:
            return None
        sx = abs(float(xlim[1]) - float(xlim[0]))
        sy = self._view_span(ax, ylim)
        if sy is None or not sx > 0:
            return None
        return sx / sy

    def _notches_to_cover_x(self, x_cursor: float, factor: float, xlim) -> int:
        """
        Number of zoom-out notches (factor `factor`, centred on `x_cursor`) for
        the X window to encompass the whole curve; 0 if it already does.
        """
        extent = self._data_x_extent()
        if extent is None:
            return 0
        a, b = extent
        lo, hi = sorted((float(xlim[0]), float(xlim[1])))
        span = hi - lo
        if not span > 0:
            return 0
        eps = 1e-9 * span
        need = max(
            1.0,
            (x_cursor - a) / max(x_cursor - lo, eps),   # left side
            (b - x_cursor) / max(hi - x_cursor, eps),   # right side
        )
        if need <= 1.0:
            return 0
        return min(_RATIO_MAX_STEPS, math.ceil(math.log(need) / math.log(factor) - 1e-9))

    def _zoom_out_y_scales(self, x_cursor: float, factor: float, xlim, axes: list) -> dict:
        """
        Factor to apply to each Y axis (in its space) for THIS zoom-out notch.

        If the current ΔX/ΔY ratio differs from the ratio of the "Home" view
        (typically after a magnifier zoom on a frame), it is progressively
        brought back to this initial ratio: at the 1st notch of the series we
        compute the number N of notches needed for the curve to fit in the X
        axis (see _notches_to_cover_x, at least _RATIO_MIN_STEPS), then the
        ratio evolves geometrically from one notch to the next
        (ratio_k = start^(1-k/N) · initial^(k/N)). Once reached (k ≥ N) it is
        simply MAINTAINED: a larger zoom-out enlarges X and Y proportionally,
        without modifying the ratio any more.

        Each Y axis has its own initial ratio (2 axes). Falls back to the
        uniform factor if the reference view is unknown or invalid.
        """
        uniform = {ax: factor for ax in axes}
        sx = abs(xlim[1] - xlim[0])
        if self._home_xlim is None or not sx > 0:
            return uniform

        anchor = self._zoom_out_anchor
        if anchor is None:
            anchor = {
                "steps": max(_RATIO_MIN_STEPS, self._notches_to_cover_x(x_cursor, factor, xlim)),
                "done": 0,
                "r_start": {ax: self._view_ratio(ax, xlim, ax.get_ylim()) for ax in axes},
            }
            self._zoom_out_anchor = anchor

        progress = min(1.0, (anchor["done"] + 1) / anchor["steps"])
        new_sx = sx * factor
        scales = {}
        for ax in axes:
            r_start = anchor["r_start"].get(ax)
            r_home = self._view_ratio(ax, self._home_xlim, self._home_ylims.get(ax))
            cur_sy = self._view_span(ax, ax.get_ylim())
            if not (r_start and r_home and cur_sy):
                scales[ax] = factor
                continue
            r_target = math.exp((1.0 - progress) * math.log(r_start)
                                + progress * math.log(r_home))
            scales[ax] = (new_sx / r_target) / cur_sy
        return scales

    @staticmethod
    def _limits_are_valid(new_xlim, new_ylims: dict) -> bool:
        """Are all the limits finite (and > 0 on a logarithmic axis)?"""
        if not all(math.isfinite(v) for v in new_xlim):
            return False
        for ax, lim in new_ylims.items():
            if not all(math.isfinite(v) for v in lim):
                return False
            if ax.get_yscale() == "log" and min(lim) <= 0:
                return False
        return True

    def _exceeds_zoom_out_cap(self, new_xlim, new_ylims: dict) -> bool:
        """
        True if the new limits would exceed the zoom-out bounds: outside the
        supported date interval, or wider than _MAX_ZOOM_OUT_FACTOR times the
        "Home" view (on X or on a Y axis, in decades if log).
        """
        lo, hi = sorted(new_xlim)
        if lo < _X_ABS_MIN or hi > _X_ABS_MAX:
            return True
        if self._home_xlim is not None:
            home_sx = abs(self._home_xlim[1] - self._home_xlim[0])
            if home_sx > 0 and (hi - lo) > _MAX_ZOOM_OUT_FACTOR * home_sx:
                return True
        for ax, lim in new_ylims.items():
            home = self._home_ylims.get(ax)
            if home is None:
                continue
            new_sy = self._view_span(ax, lim)
            home_sy = self._view_span(ax, home)
            if new_sy is not None and home_sy is not None \
                    and new_sy > _MAX_ZOOM_OUT_FACTOR * home_sy:
                return True
        return False

    def _on_click(self, event) -> None:
        """
        Left button: DEFERRED decision between two behaviours, settled by
        _on_hover / _on_button_release:
          • a SIMPLE CLICK (no notable drag) places or removes a permanent
            annotation on the curve nearest to the pointer (pixel distance),
            searched independently by bisection in each curve's cache — see
            _handle_annotation_click.
          • a DRAG (movement beyond a small threshold) pans the view, exactly
            like the native toolbar "Pan" button (see _on_hover), without
            having to activate it.

        A simple left click (no drag) on an already existing annotation does
        not place a new annotation: it toggles its mark for the Δt/ΔY stats
        line (see _toggle_annotation_mark, decided at release by
        _on_button_release). A drag on this same annotation moves it normally
        (native Matplotlib drag-and-drop, see _draw_one_annotation), without
        touching the mark.

        Right click on the box of an existing annotation: removes it directly
        (shortcut, without having to click precisely on the original data
        point) — handled immediately, without deferral.

        In all cases, adding/removing an annotation only redraws the chart WITH
        the current zoom/pan preserved (see _redraw_preserving_zoom): it must
        never bring the view back to its default framing.
        """
        if not self._in_plot(event):
            return
        if not self._plotted_lines:
            return
        if self._toolbar.mode:                  # toolbar zoom or pan active → let it do its job
            return

        # ── Right click: direct removal of the targeted annotation ───────────
        if event.button == 3:
            for (idx, col), ann in list(self._annotation_artists.items()):
                try:
                    contains, _ = ann.contains(event)
                except Exception:
                    contains = False
                if contains:
                    entry = next(
                        (e for e in self._annotation_data
                         if e["idx"] == idx and e["col"] == col),
                        None,
                    )
                    if entry is not None:
                        self._annotation_data.remove(entry)
                    if (idx, col) in self._marked_keys:
                        self._marked_keys.remove((idx, col))
                    self._redraw_preserving_zoom()
                    return
            return

        if event.button != 1:                   # only L (place/drag) and R (remove) are handled
            return

        # Left click landing on an EXISTING annotation: we do not place a new
        # annotation here — Matplotlib's native drag-and-drop (see
        # ann.draggable(True)) takes over if the user moves the mouse. We
        # nevertheless remember THIS annotation and the press position: if the
        # release (_on_button_release) finds NO notable drag, it is interpreted
        # as a simple click that toggles its mark for the Δt/ΔY stats line (see
        # _toggle_annotation_mark), without ever deleting it.
        for (idx, col), ann in self._annotation_artists.items():
            try:
                contains, _ = ann.contains(event)
            except Exception:
                contains = False
            if contains:
                self._marking_click_candidate = (idx, col)
                self._marking_click_pixel = (event.x, event.y)
                return

        # Decision deferred to _on_hover (pan start if dragging) and
        # _on_button_release (handled as a simple click otherwise).
        self._press_event = event
        self._press_pixel = (event.x, event.y)
        self._is_panning   = False

    def _handle_annotation_click(self, event) -> None:
        """
        Place or remove a permanent annotation on the point nearest to the click
        (all curves combined), searched by bisection in each curve's cache. A
        second click on an already annotated point removes ONLY this
        annotation, without disturbing the position of the others. Called ONLY
        for a simple left click, without drag (see _on_click /
        _on_button_release).
        """
        x_cursor = event.xdata
        if x_cursor is None or event.x is None or event.y is None:
            return

        # Search for the curve nearest to the click (SCREEN distance, consistent
        # with what the user sees, see _nearest_plotted_curve — fixes a bug
        # where, in log scale, a raw value ≤ 0 along a very low-amplitude curve
        # was projected off-screen and systematically discarded that curve in
        # favour of another one much further away visually).
        result = self._nearest_plotted_curve(x_cursor, (event.x, event.y))
        if result is None:
            return
        best_col, best_idx = result

        existing = next(
            (a for a in self._annotation_data
             if a["idx"] == best_idx and a["col"] == best_col),
            None,
        )
        if existing is not None:
            self._annotation_data.remove(existing)
            if (best_idx, best_col) in self._marked_keys:
                self._marked_keys.remove((best_idx, best_col))
            self._redraw_preserving_zoom()
            return

        self._annotation_data.append({"idx": best_idx, "col": best_col, "offset": None})
        # New annotation ⇒ marked automatically for the Δt/ΔY stats line
        # (reproduces the historical behaviour: the 2 last created feed the
        # delta), evicting the oldest mark beyond 2 (see
        # _toggle_annotation_mark for the same principle).
        self._marked_keys.append((best_idx, best_col))
        if len(self._marked_keys) > 2:
            self._marked_keys.pop(0)
        self._redraw_preserving_zoom()

    def _toggle_annotation_mark(self, idx: int, col: str) -> None:
        """
        Toggle the mark of an EXISTING annotation for the Δt/ΔY stats line,
        WITHOUT ever deleting it:
          • already marked → unmarked (the difference stats line is disabled
                              if fewer than 2 annotations remain marked, see
                              _refresh_stats_box).
          • not marked     → marked (evicts the oldest mark if 2 were already
                              set, to keep at most 2).
        Called ONLY for a simple left click on an already existing annotation,
        without notable drag (see _on_click / _on_button_release — a drag is
        left to the native Matplotlib move).
        """
        key = (idx, col)
        if key in self._marked_keys:
            self._marked_keys.remove(key)
        else:
            self._marked_keys.append(key)
            if len(self._marked_keys) > 2:
                self._marked_keys.pop(0)
        self._redraw_preserving_zoom()

    def _redraw_preserving_zoom(self) -> int:
        """
        Redraw the chart (update_plot) while keeping the zoom/pan currently
        displayed.

        update_plot() performs an `ax.cla()` followed by an `autoscale_view()`
        that systematically brings the view back to its default framing: this
        is wanted for a curve selection or a density change, but NOT for a
        simple annotation add/removal through a click, which must never make
        the user lose the current zoom.
        """
        view = self._get_view_state()
        count = self.update_plot(self._selected_cols)
        # Restore Y before X (see _set_view_state).
        self._set_view_state(view)
        self._canvas.draw_idle()
        return count

    def _redraw_keep_x(self) -> int:
        """
        Redraw (update_plot) keeping only the X zoom: used on a scale/axes
        change, where the Y limits of one configuration make no sense in the
        other. Returns the number of points drawn.
        """
        had_lines = bool(self._plotted_lines)
        xlim = self._ax.get_xlim()
        count = self.update_plot(self._selected_cols)
        if had_lines and self._plotted_lines:
            self._ax.set_xlim(xlim)
        self._canvas.draw_idle()
        return count

    def _get_view_state(self):
        """Current zoom/pan: (xlim, [(axis, ylim), …]) for all active axes."""
        return self._ax.get_xlim(), [(a, a.get_ylim()) for a in self._active_axes()]

    def _set_view_state(self, state) -> None:
        """
        Restore a state from _get_view_state. Y BEFORE X: restoring X triggers
        the "xlim_changed" callback (_on_xlim_changed), which recomputes the
        statistics box — better to do it once Y is at its final value.
        """
        xlim, ylims = state
        for ax, lim in ylims:
            ax.set_ylim(lim)
        self._ax.set_xlim(xlim)

    def eventFilter(self, obj, event) -> bool:
        """Catch the Qt resizes/shows of the canvas (see __init__)."""
        if obj is self._canvas and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self._update_canvas_width()
        return False

    def on_resize(self, event):
        """Matplotlib "resize_event" callback (doubled by eventFilter)."""
        self._update_canvas_width()

    def _update_canvas_width(self) -> None:
        """
        Update `_max_canvas_width` (width in pixels of the plot area, which sets
        the minimum number of points drawn per curve, see update_plot).
        Computed from the size of the Qt WIDGET (already up to date in the event
        filter, unlike the figure bbox) and the width fraction occupied by the
        axes. It only grows: if it increases while curves are plotted, a
        deferred redraw is scheduled so that the decimation takes it into
        account.
        """
        dpr = getattr(self._canvas, "device_pixel_ratio", 1) or 1
        width = int(self._canvas.width() * dpr * self._ax.get_position().width)
        if width > self._max_canvas_width:
            self._max_canvas_width = width
            if self._plotted_lines:
                self._resize_timer.start()          # (re)arm the anti-burst delay

    def _replot_after_resize(self) -> None:
        """After an enlargement: re-decimate the curves (the point target has increased)."""
        if self._header is None or not self._plotted_lines:
            return
        self._update_view_lod()
        self._canvas.draw_idle()

    def _update_view_lod(self) -> None:
        """
        Re-decimate EACH plotted curve over the visible X window: ≈ 2 points per
        pixel for the visible portion, whatever the zoom (beyond the bounds, the
        curve is only drawn by its margin point). Simple `set_data`: no `cla()`,
        so light enough to be called at each zoom/pan. Capped by what is in
        cache (partial sampling or log size).
        """
        if self._header is None or not self._plotted_lines:
            return
        t0 = time.perf_counter()
        x_lo, x_hi = self._ax.get_xlim()
        target = self._sampling_target_points()
        total = 0
        for col, line in self._plotted_lines.items():
            cache = self._cache.get(col)
            if cache is None or len(cache.values) == 0:
                continue
            pos = _pick_view_positions(cache.time_num, cache.step_days, x_lo, x_hi, target)
            y = cache.values[pos]
            if self._is_log_curve(col):
                y = self._log_safe_values(y, cache.log_floor)
            line.set_data(cache.time_num[pos], y)
            total += len(pos)
        self._publish_points_count(total)
        if _TIMING:
            print(f"[timing] LOD {1000 * (time.perf_counter() - t0):.2f} ms, {total} pts")

    def _on_button_release(self, event) -> None:
        """
        Terminate, depending on the case initiated by _on_click / _on_hover:
          • a pan in progress (left-button drag-and-drop) → Axes.end_pan(),
            then refresh of the tick format and of the statistics box (the view
            changed);
          • otherwise, if a left click was pending without having triggered a
            pan → handled as a simple click (annotation placement/removal, see
            _handle_annotation_click).

        THEN, in all cases, synchronise the position (offset in points) of the
        annotations the user has just moved with the mouse (native Matplotlib
        drag-and-drop), so that it survives the next redraw (update_plot()).

        ALSO handles the case of a click started on an EXISTING annotation (see
        _on_click): if the release happens without notable drag, it is a simple
        click that toggles the mark of this annotation for the Δt/ΔY stats line
        (see _toggle_annotation_mark), without deleting or moving it. In case
        of a real drag, Matplotlib's native move is left to take its normal
        course (the offset synchronisation below takes care of it).
        """
        if self._marking_click_candidate is not None:
            idx, col = self._marking_click_candidate
            press_px = self._marking_click_pixel
            dx = event.x - press_px[0]
            dy = event.y - press_px[1]
            moved = (dx * dx + dy * dy) ** 0.5 > _PAN_DRAG_THRESHOLD_PX
            self._marking_click_candidate = None
            self._marking_click_pixel = None
            if not moved:
                self._toggle_annotation_mark(idx, col)
                return
            # Otherwise: real drag already applied by Matplotlib (native
            # draggable) — we continue below to synchronise the new offset,
            # exactly as for any other moved annotation.

        if self._is_panning:
            for _ax in self._active_axes():
                try:
                    _ax.end_pan()
                except Exception:
                    pass
            self._is_panning  = False
            self._press_event = None
            self._press_pixel = None
            self._zoom_out_anchor = None
            # Only recomputation of the drag: re-decimation of the curves over
            # the new window + statistics (deferred during the movement).
            self._update_view_lod()
            self._refresh_stats_box()
            self._canvas.draw_idle()
        elif self._press_event is not None:
            self._handle_annotation_click(self._press_event)
            self._press_event = None
            self._press_pixel = None

        changed = False
        for (idx, col), ann in list(self._annotation_artists.items()):
            entry = next(
                (e for e in self._annotation_data if e["idx"] == idx and e["col"] == col),
                None,
            )
            if entry is None:
                continue
            try:
                new_offset = (float(ann.xyann[0]), float(ann.xyann[1]))
            except Exception:
                continue
            if entry.get("offset") != new_offset:
                entry["offset"] = new_offset
                changed = True
        if changed:
            self._refresh_stats_box()

    def _on_xlim_changed(self, ax) -> None:
        """
        Triggered at each change of the X limits (wheel zoom, drag pan,
        autoscale…): adapts the format of the time ticks and recomputes the
        statistics box (which depends on the visible window). See also
        _on_toolbar_view_changed, which covers the cases where this native
        Matplotlib callback is not triggered reliably (toolbar zoom rectangle
        and pan, back/forward).
        """
        if not self._wheel_zooming:
            self._zoom_out_anchor = None    # view modified other than by the wheel
        if self._drag_in_progress():
            # Drag in progress: the view translates (already redrawn by the
            # movement itself), but neither re-decimation nor statistics here.
            # Everything is recomputed ONCE on release (_on_button_release,
            # _on_toolbar_view_changed).
            return
        if not self._lod_lock:
            self._update_view_lod()
        self._refresh_stats_box()
        self._canvas.draw_idle()

    def _on_toolbar_view_changed(self) -> None:
        """
        Triggered by _ChartToolbar.view_changed, emitted after a zoom rectangle
        ("magnifier"), a pan, or a back/forward navigation through the
        Matplotlib toolbar. These actions do not always reliably trigger the
        native "xlim_changed" callback (see _on_xlim_changed) — which until now
        prevented the statistics box from refreshing after a magnifier zoom,
        while it worked fine with the wheel zoom. This handler guarantees the
        same refresh in all cases.
        """
        self._zoom_out_anchor = None
        self._update_view_lod()
        self._refresh_stats_box()
        self._canvas.draw_idle()

    # ══════════════════════════════════════════════════════════════════════
    # Annotations
    # ══════════════════════════════════════════════════════════════════════

    def _draw_one_annotation(self, entry: dict) -> None:
        """
        Draw a permanent annotation for the given entry.

        If `entry['offset']` is already defined (annotation already placed,
        automatically or moved by hand), it is redrawn EXACTLY at this position:
        never renegotiated. Otherwise (new annotation), a free location is
        searched among `_ANNOTATION_OFFSETS`, avoiding the bounding boxes
        already occupied by the annotations processed earlier during this
        redraw — then this location is stored PERMANENTLY in `entry['offset']`.
        """
        idx, col = entry["idx"], entry["col"]
        cache = self._cache.get(col)
        if cache is None or col not in self._plotted_lines:
            return

        pos = int(np.searchsorted(cache.indices, idx))
        if pos >= len(cache.indices) or cache.indices[pos] != idx:
            return

        y_val = float(cache.values[pos])
        x_num = float(cache.time_num[pos])
        sig   = self._signal_by_name.get(col)
        # Scientific notation as soon as |value| < SCI_NOTATION_BELOW (see data_loader).
        y_label = sig.format_value(y_val, sci_small=True) if sig else f"{y_val:.5g}"

        # Y position where the annotation is ANCHORED (arrow tip). In log scale,
        # a value ≤ 0 has no valid display position: y=0 is projected tens of
        # thousands of pixels off-screen, and the annotation
        # (annotation_clip=False) is then drawn but invisible. We therefore
        # anchor it to the SAME floor as the one used to draw the curve (see
        # _log_floor), hence right on the displayed point. Purely visual: the
        # text (y_label) keeps the REAL value, and the cache is never modified.
        if self._is_log_curve(col) and y_val <= 0:
            y_anchor = cache.log_floor
        else:
            y_anchor = y_val
        x_label = self._format_time_annotation(x_num)
        color = self._plotted_lines[col].get_color()

        label_text = f"{col}\nX: {x_label}\nY: {y_label}"
        # Thicker border for MARKED annotations (those feeding the Δt/ΔY stats
        # line, see _marked_keys): lets one spot them immediately among the
        # others, without any extra marker.
        is_marked = (idx, col) in self._marked_keys
        bbox_style = dict(
            boxstyle="round,pad=0.35", facecolor=color, alpha=0.55,
            edgecolor="black", linewidth=2.4 if is_marked else 0.6,
        )
        arrow_style = dict(
            arrowstyle="->", color="black", linewidth=0.8,
            connectionstyle="arc3,rad=0.1",
        )
        renderer = self._get_renderer()

        fixed_offset = entry.get("offset")

        if fixed_offset is not None:
            ann = self._make_annotation(
                col, x_num, y_anchor, label_text, fixed_offset, bbox_style, arrow_style,
            )
            if renderer is not None:
                try:
                    self._annotation_bboxes.append(ann.get_window_extent(renderer))
                except Exception:
                    pass
        else:
            chosen_ann  = None
            chosen_bbox = None
            chosen_offset = _ANNOTATION_OFFSETS[-1]

            for offset in _ANNOTATION_OFFSETS:
                ann = self._make_annotation(
                    col, x_num, y_anchor, label_text, offset, bbox_style, arrow_style,
                )
                if renderer is None:
                    chosen_ann, chosen_offset = ann, offset
                    break

                bbox = ann.get_window_extent(renderer)
                if not any(bbox.overlaps(b) for b in self._annotation_bboxes):
                    chosen_ann, chosen_bbox, chosen_offset = ann, bbox, offset
                    break
                ann.remove()

            if chosen_ann is None:
                chosen_ann = self._make_annotation(
                    col, x_num, y_anchor, label_text, chosen_offset, bbox_style, arrow_style,
                )
                if renderer is not None:
                    try:
                        chosen_bbox = chosen_ann.get_window_extent(renderer)
                    except Exception:
                        chosen_bbox = None

            entry["offset"] = chosen_offset   # fixed permanently
            ann = chosen_ann
            if chosen_bbox is not None:
                self._annotation_bboxes.append(chosen_bbox)

        # Native Matplotlib drag-and-drop: the arrow (arrowprops) automatically
        # follows the text because it is recomputed at each draw between `xy`
        # (fixed, the data point) and the text position.
        try:
            ann.draggable(True)
        except Exception:
            pass

        self._annotation_artists[(idx, col)] = ann

    def _make_annotation(self, col: str, x_num: float, y_anchor: float, label_text: str,
                         offset, bbox_style: dict, arrow_style: dict):
        """
        Create ONE annotation anchored on the point (x_num, y_anchor) expressed
        in the frame of the axis of curve `col` (left/right in 2-axis mode),
        but carried by the TOP axis (drawn last) so that it never passes under
        the curves of the other axis.

        The annotation (text, box AND arrow) is CLIPPED to the axes area: it
        never appears on the ticks, the axis titles or in the figure margin,
        even if its anchor point is outside the view.
        """
        top = self._top_ax()
        ann = top.annotate(
            label_text, xy=(x_num, y_anchor), xycoords=self._axes_for(col).transData,
            xytext=offset, textcoords="offset points", fontsize=7.5,
            bbox=bbox_style, arrowprops=arrow_style, zorder=12,
            annotation_clip=False,
        )
        ann.set_clip_box(top.bbox)       # also propagates to the box (bbox_patch)
        ann.set_clip_on(True)
        if ann.arrow_patch is not None:
            ann.arrow_patch.set_clip_box(top.bbox)
            ann.arrow_patch.set_clip_on(True)
        return ann

    # ══════════════════════════════════════════════════════════════════════
    # Statistics box (below the chart, managed by the View —
    # see view.py: the View decides its position in the layout, ChartManager
    # just emits the HTML through stats_updated)
    # ══════════════════════════════════════════════════════════════════════

    def _refresh_stats_box(self) -> None:
        """
        Rebuild the HTML text of the statistics box and emit it through the
        `stats_updated` signal, for the View to display it.

        Content:
          • Δ between the two currently MARKED annotations (see _marked_keys —
            not necessarily the last two created: the user can mark/unmark any
            existing annotation with a simple click, see
            _toggle_annotation_mark), time and value if both concern the same
            curve (or two curves with the same unit).
          • min / max / mean / median of each curve currently displayed,
            computed ONLY on the points actually VISIBLE ON SCREEN (current X
            limits AND current Y limits → takes into account the zoom/pan on
            both axes, not just the time zoom).
        """
        if self._header is None or not self._plotted_lines:
            self.stats_updated.emit(
                "<i style='color:#999;'>"
                + tr("Load a file and select curves to see the statistics.",
                     "Placeholder in the statistics box under the chart, shown until a file is loaded and curves are selected")
                + "</i>"
            )
            return

        # ── Delta between the two MARKED annotations ────────────────────────
        delta_html = (
            "<span style='color:#999;'>" + tr(
                "Mark two annotations (click one to "
                "mark/unmark it — created annotations are marked automatically) "
                "to display a difference (Δ).",
                "Hint shown in the statistics box while fewer than two annotations are marked. Δ is the difference symbol") + "</span>"
        )
        if len(self._marked_keys) == 2:
            (idx_a, col_a), (idx_b, col_b) = self._marked_keys
            cache_a = self._cache.get(col_a)
            cache_b = self._cache.get(col_b)
            if cache_a is not None and cache_b is not None:
                pos_a = int(np.searchsorted(cache_a.indices, idx_a))
                pos_b = int(np.searchsorted(cache_b.indices, idx_b))
                valid_a = pos_a < len(cache_a.indices) and cache_a.indices[pos_a] == idx_a
                valid_b = pos_b < len(cache_b.indices) and cache_b.indices[pos_b] == idx_b
                if valid_a and valid_b:
                    t_a, t_b = cache_a.time_num[pos_a], cache_b.time_num[pos_b]
                    dt_seconds = abs(t_b - t_a) * 86400.0
                    delta_html = f"<b>Δt</b> = {self._format_duration(dt_seconds)}"
                    y_a, y_b = cache_a.values[pos_a], cache_b.values[pos_b]
                    if col_a == col_b:
                        sig = self._signal_by_name.get(col_a)
                        dy_text = sig.format_value_only(abs(y_b - y_a)) if sig else f"{abs(y_b - y_a):.5g}"
                        unit = f" {sig.unit}" if sig and sig.unit else ""
                        delta_html += (
                            f" &nbsp;&nbsp; <b>ΔY</b> ({col_a}) = {dy_text}{unit}"
                        )
                    else:
                        # Two different curves: the parenthesis naming the two
                        # curves is ALWAYS displayed. ΔY is only computed (and
                        # displayed) if both curves share the same unit —
                        # otherwise the difference would have no physical
                        # meaning, hence the "n/a".
                        sig_a = self._signal_by_name.get(col_a)
                        sig_b = self._signal_by_name.get(col_b)
                        unit_a = sig_a.unit if sig_a else ""
                        unit_b = sig_b.unit if sig_b else ""
                        note = " " + tr(
                            "(different curves: {a} → {b})",
                            "Note appended to the Δ line when the two marked annotations belong to different curves; {a} and {b} are the curve names",
                            a=col_a, b=col_b)
                        if unit_a == unit_b:
                            dy = abs(y_b - y_a)
                            fmt_sig = sig_b or sig_a
                            dy_text = fmt_sig.format_value_only(dy) if fmt_sig else f"{dy:.5g}"
                            unit_suffix = f" {unit_b}" if unit_b else ""
                            delta_html += (
                                f" &nbsp;&nbsp; <b>ΔY</b> = {dy_text}{unit_suffix}{note}"
                            )
                        else:
                            delta_html += (
                                f" &nbsp;&nbsp; ΔY: "
                                + tr("n/a",
                                     "Shown in place of the ΔY value when the two marked annotations have different units, so no difference can be computed. Keep it short")
                                + note
                            )

        # ── Per-curve statistics over the VISIBLE window (current zoom) ──────
        # We first restrict on X by bisection (cache.time_num is sorted), THEN
        # on Y by boolean mask (values are not sorted): only the points
        # actually displayed on screen (inside the current xlim × ylim
        # rectangle) enter the computation.
        xlim = self._ax.get_xlim()

        cols = list(self._plotted_lines.keys())
        stats_per_col: dict[str, dict[str, str] | None] = {}
        for col in cols:
            cache = self._cache.get(col)
            sig   = self._signal_by_name.get(col)
            if cache is None or sig is None or len(cache.time_num) == 0:
                stats_per_col[col] = None
                continue
            lo = int(np.searchsorted(cache.time_num, xlim[0], side="left"))
            hi = int(np.searchsorted(cache.time_num, xlim[1], side="right"))
            window_vals_x = cache.values[lo:hi]
            if window_vals_x.size == 0:
                stats_per_col[col] = None
                continue
            # Y limits of the axis on which THIS curve is displayed.
            # Visibility judged on the DISPLAYED position (log floor for values
            # ≤ 0), see _visible_y_mask.
            y_mask = self._visible_y_mask(col, window_vals_x, cache)
            window_vals = window_vals_x[y_mask]
            if window_vals.size == 0:
                stats_per_col[col] = None
                continue
            stats_per_col[col] = {
                "min":    sig.format_value(float(np.min(window_vals))),
                "max":    sig.format_value(float(np.max(window_vals))),
                "mean":   sig.format_value(float(np.mean(window_vals))),
                "median": sig.format_value(float(np.median(window_vals))),
            }

        # ── Split into column blocks according to the available width: as long
        #    as the curves fit on one table "row", a single block is enough;
        #    beyond that, we start a new block (same Min/Max/Mean/Median rows)
        #    that continues BELOW the previous one, with the next curves as
        #    columns.
        max_cols = self._max_stats_columns_per_block()
        blocks_html = [
            self._build_stats_table_html(cols[start:start + max_cols], stats_per_col)
            for start in range(0, len(cols), max_cols)
        ]
        self.stats_updated.emit(self._assemble_stats_html(delta_html, blocks_html))

    def _max_stats_columns_per_block(self) -> int:
        """
        Compute how many curves (columns) fit on the same "row" of the
        statistics table, depending on the width currently available for the
        chart — the canvas and the statistics box share the same width in the
        View, so `self._canvas.width()` is a reliable estimate of it. Beyond
        this number, a new table block is created, continuing vertically below
        the previous one (see _refresh_stats_box).
        """
        avail_width = self._canvas.width()
        if avail_width <= 0:
            avail_width = 900  # fallback before the very first real display
        label_col_px = 70   # approx. width of the labels column (Min/Max/…)
        col_px       = 95   # approx. width of a curve column
        return max(1, (avail_width - label_col_px) // col_px)

    @staticmethod
    def _assemble_stats_html(delta_html: str, blocks_html: list[str]) -> str:
        """
        Assemble the final HTML of the box: delta line, then the table blocks
        one BELOW the other. Single source of this structure, shared by
        _refresh_stats_box (real content) and get_stats_reference_html (height
        calibration content), so that the calibrated height can never diverge
        from the real rendering.
        """
        return f"{delta_html}<br>" + "<br>".join(blocks_html)

    def get_stats_reference_html(self, n_blocks: int = _STATS_VISIBLE_BLOCKS) -> str:
        """
        Return SAMPLE HTML having exactly the structure of a real "full" box:
        one delta line (the tallest case: two different curves, hence with its
        parenthesis) followed by `n_blocks` table blocks (titles +
        Min/Max/Mean/Median).

        Only used to MEASURE the height the box must have to display
        `n_blocks` complete rows (see the Controller, which passes it to the
        View through set_stats_area_height_from_sample). Displays nothing
        itself.
        """
        dummy = {"min": "0.000", "max": "0.000", "mean": "0.000", "median": "0.000"}
        block = self._build_stats_table_html(["Curve"], {"Curve": dummy})
        delta = "<b>Δt</b> = 0.000 s &nbsp;&nbsp; <b>ΔY</b> = 0.000 V (different curves: A → B)"
        return self._assemble_stats_html(delta, [block] * max(1, n_blocks))

    @staticmethod
    def _build_stats_table_html(
        cols: list[str], stats_per_col: dict[str, dict[str, str] | None]
    ) -> str:
        """
        Build the HTML of ONE statistics table block for a subset of curves:
        one COLUMN per curve, one ROW per statistic (Min, Max, Mean, Median). A
        curve without data in the visible window displays "n/a" in each of its
        cells rather than making the whole row disappear.
        """
        header_cells = "".join(f"<th align='left'>{col}</th>" for col in cols)
        row_defs = (
            (tr("Min", "Row label of the statistics table: minimum value of each curve in the visible window. Keep it short"), "min"),
            (tr("Max", "Row label of the statistics table: maximum value of each curve in the visible window. Keep it short"), "max"),
            (tr("Mean", "Row label of the statistics table: arithmetic mean of each curve in the visible window. Keep it short"), "mean"),
            (tr("Median", "Row label of the statistics table: median value of each curve in the visible window. Keep it short"), "median"),
        )
        na_text = tr(
            "n/a",
            "Cell of the statistics table when a curve has no point in the visible window. Keep it short")

        body_rows = []
        for label, key in row_defs:
            cells = []
            for col in cols:
                stats = stats_per_col.get(col)
                value = stats[key] if stats is not None else f"<span style='color:#999;'>{na_text}</span>"
                cells.append(f"<td>{value}</td>")
            body_rows.append(f"<tr><td style='color:#666;'><b>{label}</b></td>{''.join(cells)}</tr>")

        return (
            "<table cellspacing='6' cellpadding='0' style='font-size:8pt;'>"
            f"<tr style='color:#666;'><th></th>{header_cells}</tr>"
            + "".join(body_rows) +
            "</table>"
        )

    # ══════════════════════════════════════════════════════════════════════
    # Private utility methods
    # ══════════════════════════════════════════════════════════════════════

    def _visible_y_mask(self, col: str, values: np.ndarray, cache: _ColumnCache) -> np.ndarray:
        """
        Boolean mask of the `values` located within the VISIBLE Y window of the
        axis of curve `col`, judged on their DISPLAYED position.

        In logarithmic scale, values ≤ 0 are drawn at the floor (see
        _log_safe_values): comparing the RAW value with the axis limits (always
        > 0) wrongly excluded them, hence "n/a" stats for a curve that is zero
        over its whole plot although clearly visible. We therefore compare the
        displayed value; the stats themselves stay computed on the REAL values
        (0 stays 0). Cache never modified.
        """
        y_lo, y_hi = sorted(self._axes_for(col).get_ylim())
        shown = self._log_safe_values(values, cache.log_floor) if self._is_log_curve(col) else values
        return (shown >= y_lo) & (shown <= y_hi)

    @staticmethod
    def _log_safe_values(display_values: np.ndarray, floor: float) -> np.ndarray:
        """
        COPY of `display_values` where values ≤ 0 are replaced by `floor`
        (strictly positive floor, see _log_floor, stored in the curve's cache).
        Purely visual substitution: the cache is never modified.
        """
        return np.where(display_values <= 0, floor, display_values)

    @staticmethod
    def _log_floor(reference_values: np.ndarray) -> float:
        """
        Strictly positive floor used in LOGARITHMIC scale in place of a value
        ≤ 0: one tenth of the smallest strictly positive value of
        `reference_values` (the whole cache of the curve, hence stable whatever
        the display decimation), or 1e-9 if the curve has no positive value.

        SINGLE SOURCE of this floor: it must remain strictly identical for the
        plotting of the curves (_log_safe_values), the screen distance
        (_distance_safe_value) and the anchoring of the annotations
        (_draw_one_annotation), otherwise an annotation would no longer land
        exactly on the displayed point of its curve.
        """
        smallest = np.min(reference_values, where=(reference_values > 0), initial=np.inf)
        if np.isfinite(smallest):
            return float(smallest) / 10.0
        return 1e-9

    def _get_renderer(self):
        """
        Return the current Matplotlib renderer, forcing a synchronous draw if
        needed. Returns None if unavailable (must never crash the UI).
        """
        try:
            return self._canvas.get_renderer()
        except Exception:
            try:
                self._canvas.draw()
                return self._canvas.get_renderer()
            except Exception:
                return None

    def _clear_axes(self) -> None:
        """
        Erase all matplotlib artists (curves, legend, annotations). Preserves
        _annotation_data: the redraw will be done in update_plot().
        ax.cla() also resets Matplotlib's callback registry: we therefore
        reconnect `xlim_changed` right after.
        """
        self._ax.cla()
        self._ax_r.cla()
        self._annotation_bboxes.clear()
        self._configure_right_axis()     # cla() resets ticks/visibility
        self._reset_hover_artists()
        self._apply_initial_style()
        self._ax.callbacks.connect("xlim_changed", self._on_xlim_changed)

    def _reset_hover_artists(self) -> None:
        """
        Create (or recreate after ax.cla()) the permanent hover artists.
        MUST be called after any ax.cla().
        """
        top = self._top_ax()
        self._hover_vline = top.axvline(
            x=np.nan, color="dimgray", linewidth=0.9, linestyle="--",
            alpha=0.65, visible=False, zorder=9,
        )

        self._hover_textbox = top.text(
            0.97, 0.97, "",
            transform=top.transAxes,
            verticalalignment="top",
            horizontalalignment="right",
            fontsize=7.5,
            family=_MONO_FAMILY,
            bbox=dict(
                boxstyle="round,pad=0.45", facecolor="#fffde7", alpha=0.90,
                edgecolor="#ccc099", linewidth=0.8,
            ),
            visible=False,
            zorder=11,
        )
        # The text content ALWAYS stays right-aligned, independently of the
        # anchor (ha) dynamically chosen according to the cursor position in
        # _on_hover().
        self._hover_textbox.set_multialignment("right")

    def _apply_initial_style(self) -> None:
        """Chart background style (colours, grid, ticks, time axis)."""
        self._ax.set_facecolor("#fdfdfd")
        self._figure.patch.set_facecolor("#f5f5f5")
        self._ax.grid(True, linestyle="--", alpha=0.35)
        self._ax.tick_params(labelsize=8)
        self._install_time_axis()

    def _set_empty_x_view(self) -> None:
        """
        X framing of a chart WITHOUT curves: from the 1st measurement to the end
        of the loaded log(s) (offsets / real dates included). Without this,
        Matplotlib keeps its default limits (0 → 1 Matplotlib day, i.e. year
        1970) and the elapsed-time axis displayed absurd values (≈ -20 633
        days); this way the zero is at the intersection of the axes.
        """
        if not self._headers:
            return
        starts = [self._base_num(i) for i in range(len(self._headers))]
        ends = [
            s + max(0, h.n_samples - 1) * h.sample_period / _SECONDS_PER_DAY
            for s, h in zip(starts, self._headers)
        ]
        lo, hi = min(starts), max(ends)
        hi = max(hi, lo + self._headers[0].sample_period / _SECONDS_PER_DAY)
        self._ax.set_xlim(lo, hi)

    def _configure_right_axis(self) -> None:
        """
        (Re)configure the right Y axis: ticks and label on the right,
        transparent background, X axis hidden, visible ONLY in "2 axes" mode.
        To be called again after each cla() (which resets these settings). Also
        adjusts the FIXED right margin of the figure (room for the right ticks
        in 2-axis mode).
        """
        r = self._ax_r
        r.yaxis.tick_right()
        r.yaxis.set_label_position("right")
        r.yaxis.set_offset_position("right")
        r.xaxis.set_visible(False)
        r.patch.set_visible(False)
        r.tick_params(labelsize=8)
        r.grid(False)
        r.set_visible(self._two_axes)
        self._figure.subplots_adjust(right=0.925 if self._two_axes else 0.985)

    def _install_time_axis(self) -> None:
        """Install the ticks (locator + formatter) of the current time mode."""
        if self._date_display:
            self._ax.xaxis.set_major_locator(mdates.AutoDateLocator())
        else:
            self._ax.xaxis.set_major_locator(_ElapsedTimeLocator(self._t0_num))
        self._ax.xaxis.set_major_formatter(_TimeTickFormatter(self._format_axis_time))

    def _apply_scale(self) -> None:
        """
        Apply the chosen Y scale. Automatically falls back to linear if the
        data contains values ≤ 0 incompatible with the logarithmic scale.
        """
        if self._two_axes:
            # Left = LINEAR, right = LOG (the "log" checkbox is irrelevant).
            self._ax.set_yscale("linear")
            self._ax_r.set_yscale("log")
            return
        try:
            self._ax.set_yscale("log" if self._log_scale else "linear")
        except ValueError:
            self._ax.set_yscale("linear")

    # ── Time axis: mode tests, formats ───────────────────────────────────

    def _top_ax(self):
        """Axis drawn LAST (right one in 2-axis mode): carries legend, tooltip, annotations."""
        return self._ax_r if self._two_axes else self._ax

    def _active_axes(self) -> list:
        """Y axes currently used (a single one, or left + right in 2-axis mode)."""
        return [self._ax, self._ax_r] if self._two_axes else [self._ax]

    def _in_plot(self, event) -> bool:
        """True if the mouse event falls in the plot area (any active axis)."""
        ia = event.inaxes
        return ia is not None and (ia is self._ax or (self._two_axes and ia is self._ax_r))

    def _is_log_curve(self, col: str) -> bool:
        """Is the curve drawn on a LOGARITHMIC Y axis?"""
        if self._two_axes:
            return self._curve_axis.get(col, "lin") == "log"
        return self._log_scale

    def _axes_for(self, col: str):
        """Matplotlib axis on which the curve is (or would be) drawn."""
        if self._two_axes and self._curve_axis.get(col, "lin") == "log":
            return self._ax_r
        return self._ax

    def _common_unit(self, cols: list[str]) -> str:
        """Common unit of the given curves, or "" if they differ / have none."""
        units = {
            self._signal_by_name[c].unit
            for c in cols
            if c in self._signal_by_name and self._signal_by_name[c].unit
        }
        return next(iter(units)) if len(units) == 1 else ""

    def _time_axis_title(self) -> str:
        """Title of the time axis depending on the mode."""
        if self._date_display:
            return tr("Time (date)",
                      "X axis title of the chart when the time axis shows calendar dates")
        return tr("Time ({layout})",
                  "X axis title of the chart when the time axis shows elapsed time; {layout} is the display format such as HH:MM:SS (keep it untranslated)",
                  layout=self._elapsed_layout)

    def _visible_span_seconds(self) -> float:
        xlim = self._ax.get_xlim()
        return abs(xlim[1] - xlim[0]) * _SECONDS_PER_DAY

    def _decimals_for_view(self) -> int:
        """Second decimals useful to read a position at the current zoom scale."""
        return _decimals_for_step(self._visible_span_seconds() / _TIME_TICKS_MAX)

    def _format_date(self, x_num: float, with_seconds: bool, decimals: int = 0) -> str:
        """Date "DD/MM HH:MM" (+ ":SS" and optional decimals)."""
        try:
            dt = mdates.num2date(x_num)
        except (ValueError, OverflowError):
            return f"{x_num:.6g}"
        if not with_seconds:
            return dt.strftime("%d/%m %H:%M")
        if decimals > 0:
            unit = 10 ** (6 - decimals)
            us = int(round(dt.microsecond / unit)) * unit
            dt = dt.replace(microsecond=0)
            if us >= 1_000_000:
                dt += timedelta(seconds=1)
                us = 0
            return dt.strftime("%d/%m %H:%M:%S") + f".{us // unit:0{decimals}d}"
        return dt.strftime("%d/%m %H:%M:%S")

    def _format_axis_time(self, x_num: float, decimals: int = 0) -> str:
        """Label of a TICK of the time axis (current mode)."""
        if self._date_display:
            short = self._visible_span_seconds() < _DATE_SECONDS_BELOW_S
            return self._format_date(x_num, with_seconds=short, decimals=decimals if short else 0)
        return _format_elapsed((x_num - self._t0_num) * _SECONDS_PER_DAY, self._elapsed_layout, decimals)

    def _format_time_readout(self, x_num: float, decimals: int = 0) -> str:
        """
        Time position read by the user (tooltip, annotations, pointer
        coordinates): date "DD/MM HH:MM:SS" in date mode, elapsed time (same
        format as the axis) otherwise.
        """
        if self._date_display:
            return self._format_date(x_num, with_seconds=True, decimals=decimals)
        return _format_elapsed((x_num - self._t0_num) * _SECONDS_PER_DAY, self._elapsed_layout, decimals)

    def _format_coord(self, x, y) -> str:
        """
        Text of the pointer coordinates (toolbar). X follows the date/elapsed
        mode; Y switches to scientific notation as soon as |y| <
        SCI_NOTATION_BELOW. In 2-axis mode, (x, y) is expressed in the frame of
        the right (log) axis (the one receiving the events): the value on the
        left (linear) axis is deduced from it through the pixels.
        """
        if x is None or y is None:
            return ""
        x_txt = self._format_time_readout(x, self._decimals_for_view())
        if self._two_axes:
            try:
                _, y_left = self._ax.transData.inverted().transform(
                    self._ax_r.transData.transform((x, y))
                )
            except Exception:
                y_left = float("nan")
            return (f"x = {x_txt}   y (lin) = {_format_pointer_number(float(y_left))}"
                    f"   y (log) = {_format_pointer_number(float(y))}")
        return f"x = {x_txt}   y = {_format_pointer_number(float(y))}"

    @staticmethod
    def _format_duration(seconds: float) -> str:
        """Format a time gap as readable text (s, m/s or h/m/s)."""
        sign = "-" if seconds < 0 else ""
        seconds = abs(seconds)
        if seconds < 60:
            return f"{sign}{seconds:.3f} s"
        total = int(round(seconds))
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        if h > 0:
            return f"{sign}{h}h {m:02d}m {s:02d}s"
        return f"{sign}{m}m {s:02d}s"

    def _format_time_full(self, x_num: float, decimals: int = 0) -> str:
        """Format a complete time position (hover tooltip)."""
        return self._format_time_readout(x_num, decimals)

    def _format_time_annotation(self, x_num: float) -> str:
        """Format a time position for the permanent annotations."""
        return self._format_time_readout(x_num, 0)
