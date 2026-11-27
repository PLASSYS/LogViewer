# Copyright (C) 2026 Plassys — GPL-3.0-or-later
"""
data_loader.py
===============
LAZY decoder for DaLEK binary files (.log).

Binary format
-------------
[Int32]   File ID  → must equal 0x000C6C57 (814 167)
[Int16]   Number of signals
[Int16]   Description length (n bytes)  →  [n ASCII bytes]
[float]   Sampling period in seconds
-- for each signal --
[Int16]   Type  (0 = Analog/float32 ; 1 = Digital/int16)
[Int16]   Name length  →  [n ASCII bytes]   (prefix: AI/AO/DI/DO)
[Int16]   C-printf format length  →  [n ASCII bytes]
[float or int16]  Min value   (float if Analog, int16 if Digital)
[float or int16]  Max value   (float if Analog, int16 if Digital)
-- data section (interleaved, one complete sample per period) --
  per signal: [float32] (Analog) or [int16] (Digital)

All multi-byte values are little-endian (native BinaryReader/.NET and x86
format).

Lazy loading
------------
Unlike a previous version that loaded the whole file at once, this module
strictly separates two steps:

    1. load_dalek_header(filepath)
           Reads ONLY the header (metadata of each signal) and computes the
           total number of samples from the file size — NO sample data is read
           or loaded into memory at this stage.

    2. load_dalek_columns(header, col_names, stride=1)
           Loads, on demand, ONLY the requested columns (signals), with a given
           sampling step (stride): stride=1 → all points; stride=N → 1 point
           out of N. The file is memory-mapped (np.memmap, read-only) so that
           only the data actually needed is read from disk.

This separation allows the application (see chart_manager.py) to:
    • open the file only once to read its header;
    • load a curve only if the user selects it;
    • initially load a curve at low resolution, then, only if a finer
      resolution is needed, reload it ONCE in full (and keep it cached
      indefinitely).
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import ctypes

import numpy as np

from i18n import tr


# ── Constants ───────────────────────────────────────────────────────────────

_DALEK_FILE_ID: int = 0x000C6C57  # 814 167 decimal

# Regex identical to the C# one: _Sun_03_06_2024_14_35_00
_FILENAME_REGEX = re.compile(
    r"_(?:Sun|Mon|Tue|Wed|Thu|Fri|Sat)"
    r"_(?P<day>[0-9]+)"
    r"_(?P<month>[0-9]+)"
    r"_(?P<year>[0-9]+)"
    r"_(?P<hours>[0-9]+)"
    r"_(?P<minutes>[0-9]+)"
    r"_(?P<seconds>[0-9]+)"
)

# Parsing of a C-printf format string, e.g. "%1.3f Torr" or "%1.2e Torr":
#   group 1 → the specifier itself ("%1.3f"), directly reusable with Python's
#             % operator (same syntax as C).
#   group 2 → the unit text that follows ("Torr").
_CFORMAT_REGEX = re.compile(r"(%[-+ 0#]*[\d.]*[a-zA-Z])\s*(.*)")

# Threshold for switching to SCIENTIFIC NOTATION when displaying annotations
# and pointer coordinates: any non-zero value whose absolute value is STRICTLY
# below this threshold is written as "x.xxxe-NN" (so from exponent -1:
# 0.5 → 5.000e-01). This is the only setting to change to alter this behaviour
# (e.g. 1e-1 to switch only from exponent -2). Before: the switch only happened
# from exponent -5 (native behaviour of "%g").
SCI_NOTATION_BELOW: float = 1.0

# Fixed-point ("%1.3f") or "general" ("%.4g") specifier: only these two types
# are converted to scientific notation (an already scientific "%e" or integer
# "%d" format is left untouched).
_FIXED_OR_GENERAL_SPEC = re.compile(r"^%([-+ 0#]*)(\d*)(?:\.(\d+))?([fFgG])$")


def to_scientific_spec(py_fmt: str) -> str:
    """
    Convert a fixed-point (``"%1.3f"``) or general (``"%1.4g"``) printf
    specifier into its SCIENTIFIC equivalent, keeping the number of digits
    after the decimal point (``"%1.3e"``) or, for ``g``, the number of
    significant digits (``"%1.4g"`` → ``"%1.3e"``).
    Any other specifier (already ``e``, integer ``d``, exotic format…) is
    returned unchanged.
    """
    m = _FIXED_OR_GENERAL_SPEC.match(py_fmt)
    if not m:
        return py_fmt
    flags, width, prec, kind = m.groups()
    if kind in "gG":
        digits = max(0, (int(prec) if prec else 6) - 1)
        return f"%{flags}{width}.{digits}e"
    return f"%{flags}{width}" + (f".{prec}" if prec is not None else "") + "e"


# ── Exception ───────────────────────────────────────────────────────────────

class DataLoadError(Exception):
    """Raised when a log file cannot be loaded."""


# ── Internal helpers ──────────────────────────────────────────────────────────

def _parse_date_from_filename(path: Path) -> datetime:
    """
    Extract the timestamp from a DaLEK file name, for example:
        ``Recipe_Mon_03_06_2024_14_35_00.log``
    Falls back to the file creation date if the pattern is absent.
    """
    match = _FILENAME_REGEX.search(path.name)
    if match:
        try:
            return datetime(
                year=int(match.group("year")),
                month=int(match.group("month")),
                day=int(match.group("day")),
                hour=int(match.group("hours")),
                minute=int(match.group("minutes")),
                second=int(match.group("seconds")),
            )
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_ctime)


def _read_len_prefixed(f) -> bytes:
    """Read an [Int16 length][n bytes] block and return the raw bytes."""
    (length,) = struct.unpack("<h", f.read(2))
    return f.read(length)


def _parse_format_string(fmt_str: str) -> tuple[str, str]:
    """
    Parse a C-printf format string (e.g. ``"%1.3f Torr"``) and return
    ``(unit, python_format)``.

    The C format provided by the log file is directly compatible with Python's
    ``%`` operator (same sprintf syntax), so no conversion is needed beyond
    splitting specifier / unit.

    Falls back to ``("", "%.5g")`` if the string is empty or not recognised.
    """
    if not fmt_str:
        return "", "%.5g"
    match = _CFORMAT_REGEX.match(fmt_str.strip())
    if not match:
        return "", "%.5g"
    py_fmt, unit = match.group(1), match.group(2).strip()
    return unit, py_fmt


# ── Signal metadata ────────────────────────────────────────────────────────

@dataclass
class SignalInfo:
    """
    Metadata of ONE signal, from the .log file header, plus the formatting
    utilities derived from its C format string (fmt_str), e.g. ``"%1.3f Torr"``.
    """

    id:          int
    name:        str      # name already suffixed "_i" (original AI/AO/DI/DO prefix)
    is_float:    bool      # True = Analog (float32); False = Digital (int16)
    format:      str       # raw format string read from the file
    min:         float     # declared minimum value — GLOBAL (not the window)
    max:         float     # declared maximum value — GLOBAL (not the window)
    byte_offset: int       # offset in bytes WITHIN a complete sample
    byte_size:   int       # 4 (float32) or 2 (int16)

    unit:    str = field(init=False, default="")
    _py_fmt: str = field(init=False, default="%.5g", repr=False)

    def __post_init__(self) -> None:
        self.unit, self._py_fmt = _parse_format_string(self.format)

    def format_value(self, value: float, sci_small: bool = False) -> str:
        """
        Format `value` according to fmt_str AND append the unit ("1.234 Torr").
        If `sci_small` is True, non-zero values with absolute value
        < SCI_NOTATION_BELOW switch to scientific notation (see
        format_value_only).
        """
        text = self.format_value_only(value, sci_small)
        return f"{text} {self.unit}".strip() if self.unit else text

    def format_value_only(self, value: float, sci_small: bool = False) -> str:
        """
        Format `value` according to fmt_str WITHOUT the unit ("1.234").

        If `sci_small` is True and 0 < |value| < SCI_NOTATION_BELOW, the file's
        format is converted to its scientific equivalent with the same number
        of decimals ("%1.3f" → "%1.3e": 5e-5 is written "5.000e-05" instead
        of "0.000"). Used for annotations; the default behaviour
        (sci_small=False) remains the file's.
        """
        spec = self._py_fmt
        if sci_small and value != 0 and abs(value) < SCI_NOTATION_BELOW:
            spec = to_scientific_spec(spec)
        try:
            return spec % value
        except (TypeError, ValueError):
            return f"{value:.5g}"


# ── Complete file header ───────────────────────────────────────────────────

@dataclass
class DalekLogHeader:
    """
    Complete header of a DaLEK .log file: all the metadata, but NO sample data
    (lazy loading, see load_dalek_columns below).
    """

    filepath:      str
    description:   str
    sample_period: float               # seconds
    signals:       list[SignalInfo]
    n_samples:     int
    data_offset:   int                 # start byte of the data section
    sample_size:   int                 # bytes per complete sample (all signals)
    created:       datetime

    def time_at_indices(self, indices) -> np.ndarray:
        """
        Convert sample indices (0-based) into a numpy ``datetime64[ns]`` array,
        from the file creation date and the sampling period.
        """
        idx = np.asarray(indices, dtype=np.float64)
        offsets_ns = (idx * self.sample_period * 1e9).astype(np.int64)
        base = np.datetime64(self.created, "ns")
        return base + offsets_ns.astype("timedelta64[ns]")


# ── Public API: header reading ─────────────────────────────────────────────

def load_dalek_header(filepath: str) -> DalekLogHeader:
    """
    Read ONLY the header of a DaLEK .log file (metadata of each signal) and
    compute the total number of samples from the file size. No sample data is
    loaded.

    Parameters
    ----------
    filepath : str
        Absolute path to the ``.log`` file.

    Returns
    -------
    DalekLogHeader

    Raises
    ------
    DataLoadError
        File not found, invalid ID, or truncated/empty file.
    """
    path = Path(filepath)

    if not path.exists():
        raise DataLoadError(tr(
            "File not found:\n{path}",
            "Error message when the selected log file does not exist; {path} is the file path",
            path=filepath))
    if path.suffix.lower() != ".log":
        raise DataLoadError(tr(
            "Unsupported format: “{suffix}”.\nOnly DaLEK .log files are accepted.",
            "Error message when the selected file is not a .log file; {suffix} is the file extension (e.g. .txt). DaLEK is a product name",
            suffix=path.suffix,
        ))

    with open(filepath, "rb") as f:

        # ── ID ────────────────────────────────────────────────────────
        raw = f.read(4)
        if len(raw) < 4:
            raise DataLoadError(tr(
                "File too short to be a valid DaLEK log.",
                "Error message when the file has fewer bytes than the minimal header. DaLEK is a product name"))
        (file_id,) = struct.unpack("<i", raw)
        if file_id != _DALEK_FILE_ID:
            raise DataLoadError(tr(
                "Incorrect header ID ({found}).\n"
                "Expected value: {expected} (814 167).\n"
                "This file is not a valid DaLEK log.",
                "Error message when the magic number at the start of the file is wrong; {found} and {expected} are hexadecimal numbers (keep as is). DaLEK is a product name",
                found=f"{file_id:#010x}", expected=f"{_DALEK_FILE_ID:#010x}",
            ))

        # ── Global header ─────────────────────────────────────────────
        (trace_count,) = struct.unpack("<h", f.read(2))
        raw_description = _read_len_prefixed(f)
        try:
            description: str = raw_description.decode("utf-8")
        except UnicodeDecodeError:
            description: str = raw_description.decode("cp1252", errors="replace")

        (sample_period,) = struct.unpack("<f", f.read(4))

        if sample_period <= 0:
            raise DataLoadError(
                tr("Invalid sampling period ({period} s).",
                   "Error message when the sampling period stored in the file is zero or negative; {period} is the value in seconds",
                   period=sample_period)
            )

        # ── Per-signal metadata ───────────────────────────────────────
        signals: list[SignalInfo] = []
        cursor = 0
        for i in range(trace_count):
            (type_raw,) = struct.unpack("<h", f.read(2))
            is_float: bool = (type_raw == 0)   # 0 = Analog; 1 = Digital
            raw_name = _read_len_prefixed(f)
            try:
                name: str = raw_name.decode("utf-8")
            except UnicodeDecodeError:
                name: str = raw_name.decode("cp1252", errors="replace")
            signal_name = f"{name}_{i}"          # C# mirror: $"{name}_{i}"

            raw_fmt = _read_len_prefixed(f)
            try:
                fmt_str: str = raw_fmt.decode("utf-8")
            except UnicodeDecodeError:
                fmt_str: str = raw_fmt.decode("cp1252", errors="replace")

            if is_float:
                sig_min, sig_max = struct.unpack("<ff", f.read(8))
                byte_size = 4
            else:
                sig_min, sig_max = struct.unpack("<hh", f.read(4))
                byte_size = 2

            signals.append(
                SignalInfo(
                    id=i,
                    name=signal_name[:signal_name.rfind("_")],
                    is_float=is_float,
                    format=fmt_str,
                    min=float(sig_min),
                    max=float(sig_max),
                    byte_offset=cursor,
                    byte_size=byte_size,
                )
            )
            cursor += byte_size

        data_offset = f.tell()

    if not signals:
        raise DataLoadError(tr(
            "No signal defined in the file.",
            "Error message when the log file header declares zero signals (curves)"))

    sample_size = cursor
    if sample_size <= 0:
        raise DataLoadError(tr(
            "Zero sample size: invalid header.",
            "Error message when the computed size of one sample is zero, meaning the header is corrupt"))

    file_size = path.stat().st_size
    data_bytes = max(0, file_size - data_offset)
    n_samples = data_bytes // sample_size

    if n_samples <= 0:
        raise DataLoadError(tr(
            "The file contains no data after the header.",
            "Error message when the log file has a valid header but no measurement samples"))

    created = _parse_date_from_filename(path)

    return DalekLogHeader(
        filepath=str(path),
        description=description,
        # The period is stored as float32: 0.01 would be read as 0.0099999998
        # and skew the times (0.999999978 s instead of 1 s at index 100).
        # We go back to the decimal value with 7 significant digits.
        sample_period=float(f"{sample_period:.7g}"),
        signals=signals,
        n_samples=int(n_samples),
        data_offset=data_offset,
        sample_size=sample_size,
        created=created,
    )


# ── Public API: lazy column loading ────────────────────────────────────────

def load_dalek_columns(
    header: DalekLogHeader, col_names: list[str], stride: int = 1
) -> dict[str, np.ndarray]:
    """
    Load ONLY the requested columns (signals), with a given sampling step
    (stride), directly from disk.

    stride = 1  → all samples (full column load).
    stride = N  → 1 sample out of N (partial load, see initial display
                  density).

    The file is memory-mapped (np.memmap, read-only): only the columns and
    samples actually requested are materialised in memory; the rest of the
    file is never loaded.

    Parameters
    ----------
    header : DalekLogHeader
        Header previously read via load_dalek_header().
    col_names : list[str]
        Names of the columns to load (see SignalInfo.name).
    stride : int
        Sampling step (1 = load everything).

    Returns
    -------
    dict[str, np.ndarray]
        One float64 array per requested column, in the order of the retained
        samples.
    """
    stride = max(1, int(stride))
    wanted = [s for s in header.signals if s.name in col_names]

    if not wanted or header.n_samples <= 0:
        return {name: np.empty(0, dtype=np.float64) for name in col_names}

    # Structured dtype describing ONLY the requested columns, with their real
    # offsets in the sample and the itemsize of the COMPLETE sample
    # (essential for numpy to skip correctly from one sample to the next
    # despite the unwanted columns in between).
    full_dtype = np.dtype(
        {
            "names":    [s.name for s in wanted],
            "formats":  [np.float32 if s.is_float else np.int16 for s in wanted],
            "offsets":  [s.byte_offset for s in wanted],
            "itemsize": header.sample_size,
        }
    )

    mm = np.memmap(
        header.filepath,
        dtype=np.uint8,
        mode="r",
        offset=header.data_offset,
        shape=(header.n_samples * header.sample_size,),
    )
    records = np.frombuffer(mm, dtype=full_dtype, count=header.n_samples)
    strided = records[::stride]

    return {s.name: np.asarray(strided[s.name], dtype=np.float64) for s in wanted}


def sample_indices_for_stride(n_samples: int, stride: int) -> np.ndarray:
    """Sample indices (0-based) corresponding to a given step."""
    stride = max(1, int(stride))
    return np.arange(0, n_samples, stride, dtype=np.int64)


def pick_n_indices(length: int, target_points: int) -> np.ndarray:
    """
    Pick `target_points` evenly spaced indices among `length` elements already
    in cache (purely VISUAL decimation, no disk read). Used for the density
    slider once the data is already in memory.
    """
    if length <= 0:
        return np.empty(0, dtype=np.int64)
    target_points = max(2, min(length, int(target_points)))
    if target_points >= length:
        return np.arange(length, dtype=np.int64)
    return np.unique(np.linspace(0, length - 1, num=target_points).round().astype(np.int64))


# ── Usage example ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python data_loader.py <path/to/file.log>")
        sys.exit(1)

    header = load_dalek_header(sys.argv[1])
    print(f"File                : {header.filepath}")
    print(f"Samples             : {header.n_samples}")
    print(f"Sampling period     : {header.sample_period} s")
    print(f"Signals ({len(header.signals)}):")
    for s in header.signals:
        kind = "Analog" if s.is_float else "Digital"
        print(f"  - {s.name}  [{kind}]  unit={s.unit!r}  raw format={s.format!r}")
