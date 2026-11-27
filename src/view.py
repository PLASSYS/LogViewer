# Copyright (C) 2026 Plassys — GPL-3.0-or-later
"""
view.py — Vue principale (PyQt6)
════════════════════════════════════════════════════════════════════════
Responsabilité :
    Construction de l'interface graphique UNIQUEMENT.
    Aucune logique métier, aucun import Matplotlib ici.

Communication :
    → Signaux émis (capturés par main.py — Contrôleur) :
        files_load_requested(list)       paths of the selected file(s).
        time_offsets_changed(list)       time offset (s) of each file
                                          (multi-file mode, elapsed time).
        curve_selection_changed(list)    noms des courbes cochées.
        log_scale_toggled(bool)          état de la case "Échelle log".
        clear_annotations_requested()   demande d'effacement.
        sampling_toggle_changed(bool)    bascule du toggle d'échantillonnage
                                          (False = lecture partielle ≈ 2 points
                                          par pixel et par courbe, True = 100 %,
                                          définitif).
        export_data_requested()          demande d'export (CSV ou XLSX,
                                          selon l'extension choisie dans le
                                          dialogue) des points actuellement
                                          VISIBLES (xlim/ylim courants) des
                                          courbes sélectionnées.

    ← Méthodes appelées par le Contrôleur :
        set_chart_widgets(toolbar, canvas)   injecte les widgets Matplotlib.
        populate_curve_list(y_cols)          remplit la liste des courbes.
        set_filename_label(text)             met à jour le libellé du fichier.
        reset_sampling_controls()            remet le toggle d'échantillonnage
                                              en position partielle (réactivé)
                                              pour un nouveau fichier.
        set_sampling_percent_label(text)     affiche le pourcentage du fichier
                                              lu à l'échantillonnage partiel.
        lock_full_sampling()                 bloque le toggle sur 100 % (fichier
                                              déjà entièrement lu).
        set_sampling_step_label(text)        affiche le pas de temps (durée
                                              entre deux points) correspondant
                                              à l'échantillonnage courant.
        check_all_curves()                   coche toutes les courbes visibles
                                              (alias public de "Tout cocher").
        set_points_count_label(count)        affiche le nombre total de
                                              points actuellement tracés.
        set_stats_text(html)                 met à jour l'encart de
                                              statistiques (delta entre
                                              annotations, min/max/moyenne/
                                              médiane) au-dessus du graphique.
        set_log_scale_state(enabled)         synchronise la case "Échelle
                                              log" SANS émettre de signal
                                              (utilisé pour l'échelle
                                              automatique décidée par le
                                              ChartManager).
        prompt_save_export_path(default_name) ouvre le dialogue natif de
                                              sauvegarde (CSV ou XLSX au
                                              choix) et retourne le chemin
                                              choisi, ou None si annulé.
        get_csv_delimiter()                  retourne le délimiteur CSV choisi
                                              (";" ou ",") via les boutons radio.
        show_error(title, msg)               boîte d'erreur modale.
        show_info(title, msg)                boîte d'info modale.
        set_open_directory(path)             dossier proposé par le dialogue
                                              « Charger Log » (si encore existant).
        set_axis_preferences(keywords, overrides)
                                              restaure les préférences d'axe des
                                              courbes (mots-clés log + courbes
                                              choisies par l'utilisateur).
    → Signal supplémentaire :
        axis_preferences_changed(object, dict)
                                              (mots-clés | None si défaut,
                                              {courbe: "lin"|"log"}) à persister.
════════════════════════════════════════════════════════════════════════
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from PyQt6.QtCore    import QEvent, QLocale, QRect, Qt, pyqtSignal
from PyQt6.QtGui     import (
    QFont, QCursor, QPainter, QColor, QPen, QFontMetrics, QTextDocument,
)
from PyQt6.QtWidgets import (
    QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
    QPushButton, QSizePolicy, QSplitter, QVBoxLayout, QWidget,
    QCheckBox, QRadioButton, QButtonGroup, QScrollArea,
    QApplication, QComboBox, QGridLayout, QHeaderView, QStyle, QStyledItemDelegate,
    QStyleOptionButton, QTreeWidget, QTreeWidgetItem, QMenu,
)

from i18n import tr, tr_noop

_LANGUAGE_NAMES = {"en": "English", "zh-cn": "简体中文", "zh-tw": "繁體中文"}


def language_display_name(code: str) -> str:
    """Nom d'une langue dans SA propre langue (« Français », « Português (Brasil) »…), via QLocale."""
    if code.lower() in _LANGUAGE_NAMES:
        return _LANGUAGE_NAMES[code.lower()]
    loc = QLocale(code.replace("-", "_"))
    name = loc.nativeLanguageName()
    if not name or loc.language() == QLocale.Language.C:
        return code
    name = name[:1].upper() + name[1:]
    territory = loc.nativeTerritoryName() if "-" in code else ""
    return f"{name} ({territory})" if territory else name


_UNIT_SECONDS = {"d": 86400.0, "h": 3600.0, "m": 60.0, "min": 60.0, "mn": 60.0,
                 "s": 1.0, "sec": 1.0}
_NEXT_LOWER_UNIT = {"d": "h", "h": "m", "m": "s", "min": "s", "mn": "s"}
_DURATION_TOKEN = re.compile(r"\s*(\d+(?:\.\d*)?|\.\d+)\s*(min|mn|sec|d|h|m|s)?")


def parse_duration(text: str) -> float | None:
    """
    Parse a duration typed by the user into seconds (None if invalid). Accepted:
      • empty                       → 0
      • a plain number              → seconds             "90", "1.5", "1,5"
      • colon form dd:hh:mm:ss      → read from the RIGHT "1:30" = 1 min 30 s,
                                      "02:30:00" = 2 h 30 min, "1:00:00:00" = 1 day
      • units d / h / m (min, mn) / s (sec), combinable: "9m", "60s", "1h30m15s", "1d2h"
      • a last number WITHOUT unit is read in the unit below the previous one:
        "2h30" = 2 h 30 min, "1m30" = 1 min 30 s
    A leading "-" (or "+") gives the sign.
    """
    s = text.strip().lower().replace(",", ".")
    sign = 1.0
    if s[:1] in "+-" and s:
        sign = -1.0 if s[0] == "-" else 1.0
        s = s[1:].strip()
    if not s:
        return 0.0
    try:
        if ":" in s:
            parts = s.split(":")
            if len(parts) > 4 or any(not p.strip() for p in parts):
                return None
            mult = (1.0, 60.0, 3600.0, 86400.0)
            total = sum(float(p) * mult[i] for i, p in enumerate(reversed(parts)))
        else:
            total, pos, last_unit, first = 0.0, 0, None, True
            while pos < len(s):
                m = _DURATION_TOKEN.match(s, pos)
                if m is None or m.end() == pos:
                    return None
                pos = m.end()
                unit = m.group(2)
                if unit is None:
                    if first:
                        unit = "s"                      # lone number = seconds
                    elif pos >= len(s) and last_unit in _NEXT_LOWER_UNIT:
                        unit = _NEXT_LOWER_UNIT[last_unit]
                    else:
                        return None
                total += float(m.group(1)) * _UNIT_SECONDS[unit]
                last_unit, first = unit, False
    except ValueError:
        return None
    return sign * total if math.isfinite(total) else None


def format_duration(seconds: float) -> str:
    """Inverse of parse_duration: "0", "45", "09:00", "02:30:00", "1:02:30:00" (sign kept, ≤ 6 decimals)."""
    total_us = round(abs(seconds) * 1_000_000)
    if total_us == 0:
        return "0"
    whole, us = divmod(total_us, 1_000_000)
    frac = f".{us:06d}".rstrip("0") if us else ""
    d, rem = divmod(whole, 86400)
    h, rem = divmod(rem, 3600)
    m, sec = divmod(rem, 60)
    if whole < 60:
        body = f"{sec}"
    elif whole < 3600:
        body = f"{m:02d}:{sec:02d}"
    elif whole < 86400:
        body = f"{h:02d}:{m:02d}:{sec:02d}"
    else:
        body = f"{d:02d}:{h:02d}:{m:02d}:{sec:02d}"
    return ("-" if seconds < 0 else "") + body + frac


class ToggleSwitch(QCheckBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(42, 22)
        # Correction de l'énumération du curseur
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def hitButton(self, pos):
        # Force toute la zone du rectangle (42x22) à être cliquable
        return self.rect().contains(pos)

    def paintEvent(self, event):
        painter = QPainter(self)
        # Correction de l'énumération pour l'anti-aliasing
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Couleurs de base
        bg_color = QColor("#4B70C6")
        border_color = QColor("#aaaaaa")
        circle_color = QColor("#ffffff")

        is_disabled = not self.isEnabled()
        is_checked = self.isChecked()

        if is_disabled:
            bg_color = QColor("#e3e3e3")
            border_color = QColor("#cccccc")
            is_right = True
        else:
            is_right = is_checked

        # 1. Dessiner le fond
        painter.setPen(QPen(border_color, 1))
        painter.setBrush(bg_color)
        painter.drawRoundedRect(0, 0, self.width() - 1, self.height() + 1, 11, 11)

        # 2. Dessiner le cercle
        # Correction de l'énumération pour désactiver la bordure du cercle
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(circle_color)
        
        circle_radius = 8
        margin = 3
        cy = (self.height() - circle_radius * 2) // 2 
        
        if is_right:
            cx = self.width() - (circle_radius * 2) - margin
        else:
            cx = margin
            
        painter.drawEllipse(cx, cy, circle_radius * 2, circle_radius * 2)
        
        painter.end()

# Colonnes de la liste des courbes
# Ordre = côté de l'axe en mode 2 axes : « Lin » (axe GAUCHE) puis « Log » (axe DROIT)
_COL_CHECK, _COL_LIN, _COL_LOG, _COL_NAME = 0, 1, 2, 3
# Rôle (sur la colonne « case ») portant l'axe EFFECTIF de la courbe : "lin" | "log".
# Axe EFFECTIF = préférence de l'utilisateur pour cette courbe (self._axis_overrides,
# persistée) si elle existe, sinon l'axe PAR DÉFAUT (cf. DEFAULT_LOG_KEYWORDS) :
# "log" si le nom contient un mot-clé de la liste, "lin" sinon.
_ROLE_AXIS = Qt.ItemDataRole.UserRole
# Role (on the "name" column) holding the BASE name of the curve (without the
# file prefix of multi-file mode): it is the one used for the axis preferences.
_ROLE_BASE = Qt.ItemDataRole.UserRole

# Per-file time-offset boxes: row height (px) and number of
# visible rows before the scrollbar appears.
_OFFSET_ROW_H = 22
_OFFSET_MAX_VISIBLE_ROWS = 6

# Mouse wheel on a focused offset box: relative step applied to the current
# value (0.05 = +/-5 % per notch), and the absolute step (seconds) used when the
# current value is 0 (a percentage of 0 would otherwise never move).
_OFFSET_WHEEL_RATIO: float = 0.05
_OFFSET_WHEEL_ZERO_STEP_S: float = 1.0

# Mots-clés (minuscules, comparaison « contenu dans le nom », insensible à la
# casse) qui placent une courbe sur l'axe LOG par défaut en mode 2 axes.
# ► Liste de DÉPART : modifiable ici, et enrichie / réduite à l'exécution par
#   le clic droit sur une courbe de la liste (« Set log scale by default » /
#   « Set lin by default »). Toute modification faite par l'utilisateur est
#   PERSISTÉE dans ses préférences (tant qu'elle reste identique à cette liste,
#   rien n'est stocké : une évolution de la liste ci-dessous lui est alors appliquée).
DEFAULT_LOG_KEYWORDS: tuple[str, ...] = (
    "pressure", "pirani", "penning", "baratron", "torr", "piba","pi/ba"," pi gauge","bayard", "pipe","pi/pe","membrane"," pe gauge"
)


class _AxisRadioDelegate(QStyledItemDelegate):
    """
    Dessine un bouton radio centré dans une cellule des colonnes « Log » /
    « Lin » de la liste des courbes (aucun widget par ligne : reste fluide
    avec des centaines de courbes). L'état est lu sur la colonne « case » de
    la même ligne :
      • courbe décochée → radio grisé et vide (inactif) ;
      • courbe cochée   → radio actif, rempli si c'est l'axe choisi.
    Un clic dans la cellule émet `axis_chosen(ligne, "log" | "lin")` ; c'est
    la Vue qui décide quoi en faire.
    """

    axis_chosen = pyqtSignal(int, str)

    def __init__(self, axis_key: str, parent=None) -> None:
        super().__init__(parent)
        self._axis_key = axis_key

    @staticmethod
    def _is_checked(value) -> bool:
        return value == Qt.CheckState.Checked or value == 2

    def paint(self, painter, option, index) -> None:
        widget = option.widget
        style = widget.style() if widget is not None else QApplication.style()
        first = index.sibling(index.row(), _COL_CHECK)
        row_checked = self._is_checked(first.data(Qt.ItemDataRole.CheckStateRole))
        selected = row_checked and first.data(_ROLE_AXIS) == self._axis_key

        opt = QStyleOptionButton()
        w = style.pixelMetric(QStyle.PixelMetric.PM_ExclusiveIndicatorWidth, opt, widget)
        h = style.pixelMetric(QStyle.PixelMetric.PM_ExclusiveIndicatorHeight, opt, widget)
        r = option.rect
        opt.rect = QRect(r.x() + (r.width() - w) // 2, r.y() + (r.height() - h) // 2, w, h)
        state = QStyle.StateFlag.State_On if selected else QStyle.StateFlag.State_Off
        if row_checked:
            state |= QStyle.StateFlag.State_Enabled
        opt.state = state
        style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorRadioButton, opt, painter, widget)

    def editorEvent(self, event, model, option, index) -> bool:
        if (event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton
                and option.rect.contains(event.position().toPoint())):
            self.axis_chosen.emit(index.row(), self._axis_key)
            return True
        return False


class _CheckCellDelegate(QStyledItemDelegate):
    """
    Délégué de la colonne « case à cocher » : un clic N'IMPORTE OÙ dans la
    cellule (pas seulement sur le carré de 16 px) coche/décoche la courbe,
    comme un clic sur son nom. Émet `toggle_requested(ligne)` ; la Vue
    bascule l'état. Le clic est consommé (pas de double bascule native).
    """

    toggle_requested = pyqtSignal(int)

    def editorEvent(self, event, model, option, index) -> bool:
        t = event.type()
        if (t in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                  QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.LeftButton
                and option.rect.contains(event.position().toPoint())):
            if t == QEvent.Type.MouseButtonRelease:
                self.toggle_requested.emit(index.row())
            return True
        return super().editorEvent(event, model, option, index)


class _OffsetLineEdit(QLineEdit):
    """
    Time-offset input box that reacts to the mouse wheel ONLY while it has the
    keyboard focus. `wheel_step(+1 | -1)` is emitted (up / down); the owner
    decides what to do with it. Without focus, the event is ignored so that it
    propagates to the parent scroll area (the list of offsets keeps scrolling).
    """

    wheel_step = pyqtSignal(int)

    def wheelEvent(self, event) -> None:
        if not self.hasFocus():
            event.ignore()                  # let the scroll area handle it
            return
        delta = event.angleDelta().y()
        if delta != 0:
            self.wheel_step.emit(1 if delta > 0 else -1)
        event.accept()


_SAMPLING_TOOLTIP = tr_noop(
    "Left value: share of the file read from disk (about 2 points per pixel "
    "of chart width, per curve) — fast.\n"
    "100%: loads the entire file into memory — a single, PERMANENT reload, "
    "potentially slow on a large file. Zooming then shows full detail."
)


class MainWindow(QMainWindow):
    """
    Fenêtre principale de l'application.

    Signaux Qt
    ----------
    files_load_requested(list[str])
        Emitted when the user validates the selection of one or more log files.
        → list[str] : chemins absolus des fichiers.

    time_offsets_changed(list[float])
        Emitted when the time offset (seconds) of a file is modified.
        → list[float] : offset of each file, in loading order.

    curve_selection_changed(list[str])
        Émis à chaque cochage / décochage d'une courbe.
        → list[str] : noms de toutes les courbes actuellement cochées.

    log_scale_toggled(bool)
        Émis quand la case « Échelle logarithmique » change d'état.
        → bool : True = log, False = linéaire.

    clear_annotations_requested()
        Émis quand l'utilisateur clique sur « Effacer les annotations ».

    sampling_toggle_changed(bool)
        Émis quand le toggle d'échantillonnage bascule.
        → bool : False = lecture partielle (≈ 2 points par pixel de largeur
                 de tracé et par courbe, par défaut),
                 True = 100 % (chargement complet et définitif).

    export_data_requested()
        Émis quand l'utilisateur clique sur « Exporter ». Demande l'export
        (CSV ou XLSX, selon l'extension choisie dans le dialogue natif de
        sauvegarde) des points actuellement VISIBLES (xlim/ylim courants)
        des courbes sélectionnées.
    """

    # date_display_toggled(bool)  : case « Date display » (True = dates,
    #                               False = temps écoulé depuis la 1re mesure).
    # axes_mode_changed(bool)     : boutons radio « 1 Axis » / « 2 Axis »
    #                               (True = 2 axes : Y gauche lin, Y droit log).
    # curve_axis_changed()        : l'axe (Lin/Log) d'une courbe COCHÉE a été
    #                               modifié ; lire get_curve_axes().

    # ── Déclaration des signaux ────────────────────────────────────────────
    files_load_requested        = pyqtSignal(list)   # chemins des fichiers choisis
    curve_selection_changed     = pyqtSignal(list)
    log_scale_toggled           = pyqtSignal(bool)
    clear_annotations_requested = pyqtSignal()
    sampling_toggle_changed     = pyqtSignal(bool)
    export_data_requested        = pyqtSignal()
    date_display_toggled         = pyqtSignal(bool)
    axes_mode_changed            = pyqtSignal(bool)
    curve_axis_changed           = pyqtSignal()
    language_changed             = pyqtSignal(str)   # code de langue choisi
    time_offsets_changed         = pyqtSignal(list)  # offset (s) of each file
    # (mots-clés log | None si identiques au défaut du code, {courbe: "lin"|"log"})
    axis_preferences_changed     = pyqtSignal(object, object)

    def __init__(self) -> None:
        super().__init__()
        # Dictionnaire nom_colonne → QListWidgetItem pour accès O(1)
        self._all_items: dict[str, QTreeWidgetItem] = {}
        # Verrou anti-rebond : empêche l'émission de curve_selection_changed
        # quand on modifie les cases à cocher de façon programmatique
        # (populate_curve_list, _check_all_visible, _uncheck_all_visible).
        self._block_signals: bool = False
        # Mots-clés (minuscules) des courbes placées sur l'axe LOG par défaut
        # (copie modifiable de DEFAULT_LOG_KEYWORDS, cf. clic droit sur la liste).
        self._log_keywords: list[str] = [k.lower() for k in DEFAULT_LOG_KEYWORDS]
        # Axe choisi EXPLICITEMENT par l'utilisateur, courbe par courbe (persisté,
        # valable pour tous les fichiers) : {nom: "lin" | "log"}. Prioritaire sur
        # le défaut par mots-clés.
        self._axis_overrides: dict[str, str] = {}
        # Dossier proposé par le dialogue d'ouverture (fourni par le Contrôleur).
        self._open_dir: str = ""
        # Dernier HTML de l'encart de statistiques (None = jamais fourni :
        # le texte d'attente est alors reposé à chaque changement de langue).
        self._stats_html: str | None = None
        # État des libellés DYNAMIQUES, conservé pour pouvoir les retraduire à chaud.
        self._file_label_text: str | None = None     # None → « No file loaded. »
        self._step_text: str = "—"
        self._points_count: int = 0
        self._sampling_locked: bool = False
        # BASE name of each curve: {displayed name: signal name} (identical with
        # one file; with several, the displayed name carries the file prefix).
        self._base_names: dict[str, str] = {}
        self._file_label_tooltip: str = ""
        # Folder proposed by the export dialog (provided by the Controller).
        self._export_dir: str = ""
        # Per-file time offsets (input boxes under the curve list).
        self._n_files: int = 0
        self._offset_edits: list[QLineEdit] = []
        self._offset_values: list[float] = []
        self._build_ui()

    # ══════════════════════════════════════════════════════════════════════
    # Construction de l'interface
    # ══════════════════════════════════════════════════════════════════════

    def _build_ui(self) -> None:
        self.setWindowTitle("Plassys Log Viewer")
        self.setMinimumSize(1100, 650)
        self.resize(1450, 820)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        root.addLayout(self._build_top_bar())

        # Séparateur Panneau gauche | Graphique
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(5)
        root.addWidget(self._splitter, stretch=1)

        self._splitter.addWidget(self._build_left_panel())
        self._splitter.addWidget(self._build_chart_area())
        self._splitter.setSizes([275, 950])

        self.retranslate_ui()          # tous les textes traduisibles sont posés ICI

    # ── Barre de chargement ────────────────────────────────────────────────

    def _build_top_bar(self) -> QHBoxLayout:
        """Bouton « Charger Log » + libellé du fichier en cours."""
        layout = QHBoxLayout()

        self._btn_load = QPushButton()
        self._btn_load.setFixedHeight(38)
        self._btn_load.setFont(QFont("Segoe UI", 10))
        self._btn_load.clicked.connect(self._on_load_clicked)

        self._lbl_filename = QLabel()
        self._lbl_filename.setFont(QFont("Segoe UI", 9))
        self._lbl_filename.setStyleSheet("color: #666;")

        layout.addWidget(self._btn_load)
        layout.addWidget(self._lbl_filename, stretch=1)

        self._lbl_language = QLabel()
        self._lbl_language.setFont(QFont("Segoe UI", 9))
        self._cmb_language = QComboBox()
        self._cmb_language.setMinimumWidth(130)
        self._cmb_language.currentIndexChanged.connect(self._on_language_combo_changed)
        layout.addWidget(self._lbl_language)
        layout.addWidget(self._cmb_language)
        return layout

    # ── Panneau gauche : contrôles ─────────────────────────────────────────

    def _build_left_panel(self) -> QWidget:
        """
        Panneau gauche contenant :
          • Barre de recherche (filtre la liste)
          • Boutons Tout cocher / Tout décocher (sur les items visibles)
          • QListWidget scrollable avec cases à cocher
          • Case Échelle logarithmique
          • Bouton Effacer les annotations
          • Aide contextuelle
        """
        panel = QWidget()
        panel.setMinimumWidth(195)
        panel.setMaximumWidth(360)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(4, 4, 6, 4)
        layout.setSpacing(6)

        self._lbl_title = QLabel()
        self._lbl_title.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        layout.addWidget(self._lbl_title)

        # ── Barre de recherche ─────────────────────────────────────────────
        # Filtre les items par nom ; les items cachés gardent leur état de coche.
        self._search_bar = QLineEdit()
        self._search_bar.setClearButtonEnabled(True)
        self._search_bar.setFixedHeight(30)
        self._search_bar.textChanged.connect(self._on_search_changed)
        layout.addWidget(self._search_bar)

        # ── Boutons de sélection groupée ───────────────────────────────────
        # Le libellé affiche toujours le nombre de courbes CONCERNÉES (celles
        # actuellement visibles compte tenu du filtre de recherche, ou la
        # totalité en l'absence de filtre) — tenu à jour par
        # _update_check_buttons_label(), appelé après populate_curve_list()
        # et à chaque changement du filtre (cf. _on_search_changed).
        btn_row = QHBoxLayout()
        self._btn_check_all   = QPushButton()
        self._btn_uncheck_all = QPushButton()
        for btn in (self._btn_check_all, self._btn_uncheck_all):
            btn.setFixedHeight(26)
            btn.setFont(QFont("Segoe UI", 8))
        self._btn_check_all.clicked.connect(self._check_all_visible)
        self._btn_uncheck_all.clicked.connect(self._uncheck_all_visible)
        btn_row.addWidget(self._btn_check_all)
        btn_row.addWidget(self._btn_uncheck_all)
        layout.addLayout(btn_row)

        # ── Liste des courbes (scrollable) ─────────────────────────────────
        # Colonnes : [case à cocher] [Log] [Lin] [nom]. Les colonnes Log/Lin
        # et l'en-tête ne sont visibles qu'en mode « 2 Axis » ; en mode « 1
        # Axis » l'aspect est celui d'une simple liste à cases à cocher.
        self._curve_list = QTreeWidget()
        self._curve_list.setColumnCount(4)
        self._curve_list.setHeaderLabels(["", "", "", ""])   # textes : retranslate_ui()
        self._curve_list.setRootIsDecorated(False)
        self._curve_list.setIndentation(0)
        self._curve_list.setUniformRowHeights(True)
        self._curve_list.setSelectionMode(QTreeWidget.SelectionMode.NoSelection)
        self._curve_list.setEditTriggers(QTreeWidget.EditTrigger.NoEditTriggers)
        # Défilement fluide pixel par pixel (meilleure expérience molette)
        self._curve_list.setVerticalScrollMode(
            QTreeWidget.ScrollMode.ScrollPerPixel
        )
        self._curve_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        header = self._curve_list.header()
        header.setStretchLastSection(True)
        header.setSectionsMovable(False)
        header.setSectionsClickable(False)
        for col, width in ((_COL_CHECK, 28), (_COL_LIN, 40), (_COL_LOG, 40)):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(col, width)
        for col in (_COL_LIN, _COL_LOG):
            self._curve_list.headerItem().setTextAlignment(col, Qt.AlignmentFlag.AlignCenter)
        # Aucun focus clavier : sinon la cellule cliquée garde un surlignage
        # bleu (cadre de focus) impossible à retirer.
        self._curve_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._curve_list.setAllColumnsShowFocus(False)
        self._check_delegate = _CheckCellDelegate(self._curve_list)
        self._check_delegate.toggle_requested.connect(self._on_toggle_requested)
        self._curve_list.setItemDelegateForColumn(_COL_CHECK, self._check_delegate)
        self._radio_delegates = {}
        for col, key in ((_COL_LIN, "lin"), (_COL_LOG, "log")):
            delegate = _AxisRadioDelegate(key, self._curve_list)
            delegate.axis_chosen.connect(self._on_axis_radio_chosen)
            self._curve_list.setItemDelegateForColumn(col, delegate)
            self._radio_delegates[key] = delegate
        self._set_axis_columns_visible(False)       # mode « 1 Axis » par défaut
        # Clic droit sur la case / le nom d'une courbe : axe par défaut (2 axes).
        self._curve_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._curve_list.customContextMenuRequested.connect(self._on_curve_context_menu)
        # Connecté après populate pour éviter les déclenchements parasites
        self._curve_list.itemChanged.connect(self._on_item_changed)
        self._curve_list.itemClicked.connect(self._on_item_clicked)
        layout.addWidget(self._curve_list, stretch=1)

        # ── Time offset of each file (several files, "elapsed time" mode) ──
        # One row (short file name + input box) per file;
        # scrollbar beyond _OFFSET_MAX_VISIBLE_ROWS rows. Visible only with
        # at least 2 files AND "Date display" unchecked (see _update_offsets_visibility).
        self._offsets_box = QWidget()
        offsets_layout = QVBoxLayout(self._offsets_box)
        offsets_layout.setContentsMargins(0, 0, 0, 0)
        offsets_layout.setSpacing(2)
        self._lbl_offsets_title = QLabel()
        self._lbl_offsets_title.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        offsets_layout.addWidget(self._lbl_offsets_title)
        self._offsets_inner = QWidget()
        self._offsets_form = QGridLayout(self._offsets_inner)
        self._offsets_form.setContentsMargins(4, 2, 4, 2)
        self._offsets_form.setHorizontalSpacing(4)
        self._offsets_form.setVerticalSpacing(2)
        self._offsets_form.setColumnStretch(1, 1)
        self._offsets_scroll = QScrollArea()
        self._offsets_scroll.setWidget(self._offsets_inner)
        self._offsets_scroll.setWidgetResizable(True)
        self._offsets_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._offsets_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        offsets_layout.addWidget(self._offsets_scroll)
        self._offsets_box.setVisible(False)
        layout.addWidget(self._offsets_box)

        layout.addWidget(_make_hseparator())

        # ── Échantillonnage (toggle partiel / 100 %) ─────────────────────────
        # Détermine la fraction du fichier RÉELLEMENT LUE DEPUIS LE DISQUE
        # (cf. ChartManager.ensure_loaded) : par défaut ≈ 2 points par pixel de
        # largeur de tracé et par courbe, dont le pourcentage est affiché à
        # gauche du toggle (texte fourni par le Contrôleur). Passer à 100 %
        # déclenche un chargement complet et DÉFINITIF : le toggle est alors
        # grisé. L'AFFICHAGE, lui, est re-décimé automatiquement à chaque zoom.
        self._lbl_sampling_title = QLabel()
        self._lbl_sampling_title.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        layout.addWidget(self._lbl_sampling_title)

        sampling_row = QHBoxLayout()
        self.lbl_sampling_low = QLabel("—")
        self.lbl_sampling_high = QLabel()
        self._set_sampling_label_fonts(full=False)

        self._chk_full_sampling = ToggleSwitch()
        self._chk_full_sampling.toggled.connect(self._on_sampling_toggled)

        sampling_row.addWidget(self.lbl_sampling_low)
        sampling_row.addWidget(self._chk_full_sampling)
        sampling_row.addWidget(self.lbl_sampling_high)
        sampling_row.addStretch(1)
        layout.addLayout(sampling_row)

        self._lbl_sampling_step = QLabel()
        self._lbl_sampling_step.setFont(QFont("Segoe UI", 8))
        self._lbl_sampling_step.setStyleSheet("color: #777;")
        layout.addWidget(self._lbl_sampling_step)

        # Nombre total de points actuellement TRACÉS (toutes courbes
        # confondues), tenu à jour par le Contrôleur à chaque tracé, zoom,
        # relâchement d'un déplacement ou redimensionnement.
        self._lbl_points_count = QLabel()
        self._lbl_points_count.setFont(QFont("Segoe UI", 8))
        self._lbl_points_count.setStyleSheet("color: #777;")
        layout.addWidget(self._lbl_points_count)

        layout.addWidget(_make_hseparator())

        # ── Affichage de l'axe temps ───────────────────────────────────────
        # Décochée (défaut) : temps écoulé depuis la 1re mesure du log.
        # Cochée : dates (DD/MM HH:MM).
        self._chk_date = QCheckBox()
        self._chk_date.setChecked(False)
        self._chk_date.setFont(QFont("Segoe UI", 9))
        self._chk_date.toggled.connect(self.date_display_toggled)
        self._chk_date.toggled.connect(self._update_offsets_visibility)
        layout.addWidget(self._chk_date)

        # ── Nombre d'axes Y : 1 Axis (défaut) / 2 Axis ─────────────────────
        # 2 Axis : Y gauche LINÉAIRE + Y droit LOG, courbe par courbe (colonnes
        # Lin/Log de la liste) ; la case « Logarithmic scale » est alors grisée.
        axes_row = QHBoxLayout()
        self._rb_axes_1 = QRadioButton()
        self._rb_axes_2 = QRadioButton()
        for rb in (self._rb_axes_1, self._rb_axes_2):
            rb.setFont(QFont("Segoe UI", 9))
        self._rb_axes_1.setChecked(True)
        self._axes_group = QButtonGroup(self)
        self._axes_group.setExclusive(True)
        self._axes_group.addButton(self._rb_axes_1)
        self._axes_group.addButton(self._rb_axes_2)
        self._rb_axes_2.toggled.connect(self._on_axes_mode_toggled)
        axes_row.addWidget(self._rb_axes_1)
        axes_row.addWidget(self._rb_axes_2)
        axes_row.addStretch(1)
        layout.addLayout(axes_row)

        # ── Échelle logarithmique ──────────────────────────────────────────
        self._chk_log = QCheckBox()
        self._chk_log.setChecked(True)          # Log activé par défaut
        self._chk_log.setFont(QFont("Segoe UI", 9))
        self._chk_log.toggled.connect(self.log_scale_toggled)
        layout.addWidget(self._chk_log)

        # ── Bouton : effacer annotations ───────────────────────────────────
        self._btn_clear_ann = QPushButton()
        self._btn_clear_ann.setFixedHeight(28)
        self._btn_clear_ann.setFont(QFont("Segoe UI", 8))
        self._btn_clear_ann.clicked.connect(self.clear_annotations_requested)
        layout.addWidget(self._btn_clear_ann)

        # ── Bouton : export (CSV / XLSX) de la zone visible ─────────────────
        self._btn_export_data = QPushButton()
        self._btn_export_data.setFixedHeight(28)
        self._btn_export_data.setFont(QFont("Segoe UI", 8))
        self._btn_export_data.clicked.connect(self.export_data_requested)
        layout.addWidget(self._btn_export_data)

        # ── Choix du délimiteur CSV (boutons radio mutuellement exclusifs) ──
        # « ; » → champs séparés par des points-virgules, décimales à la virgule
        #         (convention française / Excel FR) — coché par défaut.
        # « , » → champs séparés par des virgules, décimales au point
        #         (convention anglo-saxonne).
        # Sans effet sur l'export XLSX (nombres natifs).
        delim_row = QHBoxLayout()
        self._rb_delim_semicolon = QRadioButton()
        self._rb_delim_comma     = QRadioButton()
        for rb in (self._rb_delim_semicolon, self._rb_delim_comma):
            rb.setFont(QFont("Segoe UI", 8))
        self._rb_delim_semicolon.setChecked(True)
        # QButtonGroup garantit l'exclusivité mutuelle (cocher l'un décoche l'autre).
        self._delim_group = QButtonGroup(self)
        self._delim_group.setExclusive(True)
        self._delim_group.addButton(self._rb_delim_semicolon)
        self._delim_group.addButton(self._rb_delim_comma)
        delim_row.addWidget(self._rb_delim_semicolon)
        delim_row.addWidget(self._rb_delim_comma)
        delim_row.addStretch(1)
        layout.addLayout(delim_row)

        layout.addWidget(_make_hseparator())

        # ── Aide contextuelle ──────────────────────────────────────────────
        self._lbl_help = QLabel()
        self._lbl_help.setFont(QFont("Segoe UI", 8))
        self._lbl_help.setStyleSheet("color: #999;")
        self._lbl_help.setWordWrap(True)
        layout.addWidget(self._lbl_help)

        return panel

    # ── Panneau droit : zone graphique ─────────────────────────────────────

    def _build_chart_area(self) -> QWidget:
        """
        Conteneur dans lequel le Contrôleur injectera le toolbar et le
        canvas Matplotlib via set_chart_widgets() (entre le placeholder et
        l'encart de statistiques), celui-ci restant toujours affiché en
        DERNIÈRE position, SOUS le graphique (delta entre les deux
        annotations actuellement MARQUÉES + min/max/moyenne/médiane de la
        fenêtre visible), mis à jour par le Contrôleur via
        set_stats_text(). Hauteur limitée à 2 rangées de tableau avec
        défilement vertical (cf. _stats_scroll) : le contenu peut être
        plus long.
        """
        self._chart_container = QWidget()
        self._chart_layout = QVBoxLayout(self._chart_container)
        self._chart_layout.setContentsMargins(0, 0, 0, 0)
        self._chart_layout.setSpacing(4)

        # Placeholder affiché avant le premier chargement. Ajouté EN
        # PREMIER : set_chart_widgets() insère ensuite le toolbar et le
        # canvas à sa suite, mais toujours AVANT l'encart de statistiques
        # (cf. plus bas), qui doit rester la dernière ligne du panneau.
        self._placeholder = QLabel()
        self._placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._placeholder.setFont(QFont("Segoe UI", 12))
        self._placeholder.setStyleSheet("color: #bbb;")
        self._chart_layout.addWidget(self._placeholder, stretch=1)

        # ── Encart de statistiques (toujours visible, SOUS le graphique,
        #    quelle que soit la position du zoom/pan) ───────────────────────
        # Hauteur volontairement LIMITÉE à 2 RANGÉES de tableau (cf.
        # _stats_scroll ci-dessous) : le contenu (delta + tableau Min/Max/
        # Moyenne/Médiane, sur autant de blocs que nécessaire si beaucoup de
        # courbes) peut dépasser cette hauteur, d'où le défilement vertical
        # — l'encart, lui, ne grandit jamais.
        self._lbl_stats = QLabel()
        self._lbl_stats.setTextFormat(Qt.TextFormat.RichText)
        self._lbl_stats.setWordWrap(True)
        self._lbl_stats.setFont(QFont("Segoe UI", 8))
        self._lbl_stats.setStyleSheet("background-color: #fafafa; padding: 6px;")
        # Texte d'attente posé par retranslate_ui() (retraduit à chaud).

        self._stats_scroll = QScrollArea()
        self._stats_scroll.setWidget(self._lbl_stats)
        self._stats_scroll.setWidgetResizable(True)
        self._stats_scroll.setFrameShape(QFrame.Shape.Box)
        self._stats_scroll.setStyleSheet(
            "QScrollArea { background-color: #fafafa; border: 1px solid #ddd; "
            "border-radius: 4px; }"
        )
        self._stats_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._stats_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        # Hauteur fixe ≈ ligne de delta + 2 RANGÉES de tableau (une rangée =
        # un bloc : titres des courbes + Min/Max/Mean/Median, soit 5 lignes
        # + espacements de cellules). Valeur de REPLI approximative : le
        # Contrôleur la remplace dès le démarrage par une hauteur MESURÉE
        # sur un contenu d'exemple, cf. set_stats_area_height_from_sample.
        line_height = QFontMetrics(self._lbl_stats.font()).lineSpacing()
        self._stats_scroll.setFixedHeight(line_height * 12 + 90)
        self._chart_layout.addWidget(self._stats_scroll)

        return self._chart_container

    # ══════════════════════════════════════════════════════════════════════
    # API publique — appelée par le Contrôleur (main.py)
    # ══════════════════════════════════════════════════════════════════════

    def set_chart_widgets(self, toolbar, canvas) -> None:
        """
        Injecte la barre d'outils et le canvas Matplotlib dans le panneau
        droit, INSÉRÉS avant l'encart de statistiques (celui-ci doit
        rester la dernière ligne du panneau, sous le graphique, à
        l'intérieur de sa zone de défilement à hauteur limitée).
        Appelé UNE SEULE FOIS par le Contrôleur au démarrage de l'application.

        Parameters
        ----------
        toolbar : NavigationToolbar2QT  (opaque pour la Vue)
        canvas  : FigureCanvasQTAgg     (opaque pour la Vue)
        """
        self._placeholder.hide()
        stats_index = self._chart_layout.indexOf(self._stats_scroll)
        self._chart_layout.insertWidget(stats_index, toolbar)
        self._chart_layout.insertWidget(stats_index + 1, canvas, 1)
        # S'assure que le canvas remplit tout l'espace disponible
        canvas.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )

    def populate_curve_list(self, y_cols: list[str],
                            base_names: dict[str, str] | None = None) -> None:
        """
        Fill the list with the Y columns available after a log load.
        Réinitialise les coches (et l'axe de chaque courbe : préférence utilisateur, sinon défaut par mots-clés) et efface
        le filtre de recherche. Appelé par le Contrôleur après un chargement réussi.

        Parameters
        ----------
        y_cols     : list[str]  noms (affichés) des courbes, dans l'ordre d'affichage
                                (several files: all of file 1, then file 2…).
        base_names : {displayed name: signal name without file prefix}; used for the
                     axis preferences (shared by all the files). Absent = identical.
        """
        self._block_signals = True
        self._curve_list.clear()
        self._all_items.clear()
        self._base_names = dict(base_names) if base_names else {}

        for name in y_cols:
            base = self._base_names.get(name, name)
            item = QTreeWidgetItem(self._curve_list)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(_COL_CHECK, Qt.CheckState.Unchecked)
            item.setData(_COL_CHECK, _ROLE_AXIS, self._effective_axis(base))
            item.setData(_COL_NAME, _ROLE_BASE, base)
            item.setText(_COL_NAME, name)
            item.setToolTip(_COL_NAME, name)    # utile si le nom est tronqué
            self._all_items[name] = item

        self._block_signals = False
        self._search_bar.clear()            # réinitialise aussi le filtre
        self._update_check_buttons_label()  # .clear() n'émet pas toujours textChanged

    def get_selected_curves(self) -> list[str]:
        """
        Retourne la liste ordonnée des noms de courbes actuellement cochées.
        Peut être appelé à tout moment par le Contrôleur.
        """
        return [
            name
            for name, item in self._all_items.items()
            if item.checkState(_COL_CHECK) == Qt.CheckState.Checked
        ]

    def get_curve_axes(self) -> dict[str, str]:
        """
        Retourne l'axe choisi pour chaque courbe : {nom: "lin" | "log"}
        (colonnes Lin / Log ; défaut = « log » si le nom contient un mot-clé de la
        liste, « lin » sinon). Significatif en mode 2 axes.
        """
        return {
            name: (item.data(_COL_CHECK, _ROLE_AXIS) or "lin")
            for name, item in self._all_items.items()
        }

    def set_filename_label(self, text: str, tooltip: str = "") -> None:
        """Update the file label of the top bar (+ tooltip: list of the files)."""
        self._file_label_text = text
        self._file_label_tooltip = tooltip
        self._lbl_filename.setText(text)
        self._lbl_filename.setToolTip(tooltip)

    def set_open_directory(self, path: str | None) -> None:
        """Dossier proposé par le dialogue « Load a log file » (ignoré s'il n'existe plus)."""
        self._open_dir = path or ""

    def set_export_directory(self, path: str | None) -> None:
        """Folder proposed by the export dialog (ignored if it no longer exists)."""
        self._export_dir = path or ""

    def _export_start_path(self, default_name: str) -> str:
        """Initial path of the export dialog: last export folder + default name."""
        if self._export_dir and Path(self._export_dir).is_dir():
            return str(Path(self._export_dir) / default_name)
        return default_name

    # ── Per-file time offsets ───────────────────────────────────────────────

    def set_file_offset_rows(self, labels: list[str], tooltips: list[str]) -> None:
        """
        (Re)create the time-offset boxes: one per loaded file, all at 0.
        `labels` = short names shown, `tooltips` = full file names.
        Le bloc n'est visible qu'avec au moins 2 fichiers et « Date display » décoché.
        Does NOT emit time_offsets_changed (the Controller restarts from zero offsets).
        """
        while self._offsets_form.count():
            widget = self._offsets_form.takeAt(0).widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._offset_edits = []
        self._offset_values = [0.0] * len(labels)
        self._n_files = len(labels)

        for row, (label, tip) in enumerate(zip(labels, tooltips)):
            name = QLabel(label)
            name.setFont(QFont("Segoe UI", 8))
            name.setToolTip(tip)
            edit = _OffsetLineEdit("0")
            edit.setFixedHeight(_OFFSET_ROW_H)
            edit.setFont(QFont("Segoe UI", 8))
            edit.setAlignment(Qt.AlignmentFlag.AlignRight)
            edit.editingFinished.connect(lambda row=row: self._on_offset_edited(row))
            edit.wheel_step.connect(
                lambda direction, row=row: self._on_offset_wheel(row, direction))
            unit = QLabel("s")
            unit.setFont(QFont("Segoe UI", 8))
            self._offsets_form.addWidget(name, row, 0)
            self._offsets_form.addWidget(edit, row, 1)
            self._offsets_form.addWidget(unit, row, 2)
            self._offset_edits.append(edit)

        visible_rows = min(len(labels), _OFFSET_MAX_VISIBLE_ROWS)
        margins = self._offsets_form.contentsMargins()
        height = (visible_rows * _OFFSET_ROW_H
                  + max(0, visible_rows - 1) * self._offsets_form.verticalSpacing()
                  + margins.top() + margins.bottom()
                  + 2 * self._offsets_scroll.frameWidth() + 2)
        self._offsets_scroll.setFixedHeight(height)
        self._retranslate_offsets()
        self._update_offsets_visibility()

    def _update_offsets_visibility(self, *_args) -> None:
        """Show the offsets block: at least 2 files AND elapsed-time mode (not dates)."""
        self._offsets_box.setVisible(self._n_files >= 2 and not self._chk_date.isChecked())

    def _retranslate_offsets(self) -> None:
        self._lbl_offsets_title.setText(tr(
            "Time offset per file",
            "Title of the block under the curve list, shown when several files are loaded: one input box per file to shift it in time"))
        tip = tr(
            "Time shift of this file on the elapsed-time axis (negative = earlier). "
            "Press Enter to apply.\n"
            "Accepted: seconds (90, 1.5), units (9m, 60s, 1h30m, 2h30, 1d2h) or "
            "dd:hh:mm:ss (1:30, 02:30:00).\n"
            "With all offsets at 0, every file starts at t = 0 s.",
            "Tooltip of the time-offset input box of one file; d, h, m, s = day, hour, minute, second; keep the examples as is")
        tip += "\n" + tr(
            "Mouse wheel while the box has the focus: ±5 % of the current value "
            "(±1 s when the value is 0).",
            "Second paragraph of the tooltip of the time-offset input box; describes the mouse-wheel shortcut")
        for edit in self._offset_edits:
            edit.setToolTip(tip)

    @staticmethod
    def _format_offset(value: float) -> str:
        """Text of an offset (seconds): plain seconds below 1 min, else MM:SS, HH:MM:SS or DD:HH:MM:SS."""
        return format_duration(value)

    def _on_offset_edited(self, row: int) -> None:
        """
        End of input (Enter / focus lost) of an offset: see parse_duration for the accepted
        formats; an invalid input is reverted. Only emits if the value really changed.
        """
        if not 0 <= row < len(self._offset_edits):
            return
        edit = self._offset_edits[row]
        value = parse_duration(edit.text())
        if value is None or abs(value) > 1e9:
            edit.setText(self._format_offset(self._offset_values[row]))
            return
        edit.setText(self._format_offset(value))
        if value != self._offset_values[row]:
            self._offset_values[row] = value
            self.time_offsets_changed.emit(list(self._offset_values))

    def _on_offset_wheel(self, row: int, direction: int) -> None:
        """
        Mouse wheel on the focused offset box of `row`: adds (direction = +1) or
        subtracts (direction = -1) _OFFSET_WHEEL_RATIO of the current value.
        The current value is the text being typed if it is valid (so an
        unvalidated edit is taken into account), otherwise the last applied one.
        A value of 0 moves by _OFFSET_WHEEL_ZERO_STEP_S instead (5 % of 0 = 0).
        The change is applied immediately, exactly as if Enter had been pressed.
        """
        if not 0 <= row < len(self._offset_edits):
            return
        edit = self._offset_edits[row]
        current = parse_duration(edit.text())
        if current is None:
            current = self._offset_values[row]
        step = abs(current) * _OFFSET_WHEEL_RATIO or _OFFSET_WHEEL_ZERO_STEP_S
        # Rounded to the microsecond (the precision of format_duration) to avoid
        # floating-point artefacts such as 10.500000000000002.
        new_value = round(current + direction * step, 6)
        if abs(new_value) > 1e9:            # same bound as _on_offset_edited
            return
        edit.setText(format_duration(new_value))
        self._on_offset_edited(row)         # validates, stores and emits if changed

    @staticmethod
    def _item_base(item: QTreeWidgetItem) -> str:
        """BASE name (without file prefix) of the curve of a list row."""
        return item.data(_COL_NAME, _ROLE_BASE) or item.text(_COL_NAME)

    def set_axis_preferences(self, log_keywords: list[str] | None,
                             overrides: dict[str, str] | None) -> None:
        """
        Restaure les préférences d'axe (mode 2 axes) enregistrées par l'utilisateur :
          • log_keywords : liste de mots-clés « log » (None = liste par défaut du code) ;
          • overrides    : {courbe: "lin" | "log"} choisis explicitement.
        Appelé par le Contrôleur au démarrage ; ne réémet PAS axis_preferences_changed.
        """
        if log_keywords is not None:
            self._log_keywords = [k.lower() for k in log_keywords if k]
        self._axis_overrides = {
            str(n): a for n, a in (overrides or {}).items() if a in ("lin", "log")
        }
        self._refresh_default_axes()        # sans effet si la liste est encore vide

    def _emit_axis_preferences(self) -> None:
        """Signale au Contrôleur l'état à persister (None si les mots-clés = défaut du code)."""
        defaults = {k.lower() for k in DEFAULT_LOG_KEYWORDS}
        keywords = None if set(self._log_keywords) == defaults else list(self._log_keywords)
        self.axis_preferences_changed.emit(keywords, dict(self._axis_overrides))

    def set_available_languages(self, codes: list[str], current: str) -> None:
        """Remplit le sélecteur de langue (SANS émettre language_changed)."""
        self._cmb_language.blockSignals(True)
        self._cmb_language.clear()
        for code in codes:
            self._cmb_language.addItem(language_display_name(code), code)
        idx = self._cmb_language.findData(current)
        self._cmb_language.setCurrentIndex(max(0, idx))
        self._cmb_language.blockSignals(False)

    def _on_language_combo_changed(self, index: int) -> None:
        code = self._cmb_language.itemData(index)
        if code:
            self.language_changed.emit(code)

    def retranslate_ui(self) -> None:
        """
        Pose (ou repose, après un changement de langue) TOUS les textes
        traduisibles de la fenêtre. Seul endroit où les textes de la Vue
        sont définis — la construction des widgets n'en contient aucun.
        """
        self._btn_load.setText(tr("Load a log file"))
        self._btn_load.setToolTip(tr(
            "Open one or more log data files (.log). Select several files to "
            "compare them on the same chart.",
            "Tooltip of the button that opens the file dialog; several files can be selected at once"))
        self._lbl_filename.setText(
            self._file_label_text if self._file_label_text is not None else tr("No file loaded."))
        self._lbl_language.setText(tr("Language:"))
        self._cmb_language.setToolTip(tr("Language of the interface."))
        self._lbl_title.setText(tr("Available curves"))
        self._search_bar.setPlaceholderText(tr("Search for a curve…"))
        for btn in (self._btn_check_all, self._btn_uncheck_all):
            btn.setToolTip(tr("Only affects the visible curves (filter result)"))
        self._update_check_buttons_label()
        header_item = self._curve_list.headerItem()
        header_item.setText(_COL_LIN, tr("Lin", "column header"))
        header_item.setText(_COL_LOG, tr("Log", "column header"))
        header_item.setText(_COL_NAME, tr("Curve", "column header"))
        self._curve_list.setToolTip(tr(
            "Check the curves to display.\n"
            "Use the search bar to filter the list.\n"
            "In 2-axis mode, pick the Lin (left) or Log (right) axis of each "
            "checked curve.\n"
            "Right-click a curve to change its default axis in 2-axis mode."
        ))
        self._lbl_sampling_title.setText(tr("Data sampling"))
        self._refresh_sampling_texts()
        self._lbl_sampling_step.setToolTip(
            tr("Time between two consecutive points at the current sampling."))
        self._refresh_points_label()
        self._lbl_points_count.setToolTip(tr(
            "Total number of points currently drawn, all curves combined.\n"
            "Updated at each plot, zoom, resize, and when a drag is released."
        ))
        self._chk_date.setText(tr("Date display"))
        self._chk_date.setToolTip(tr(
            "Unchecked: elapsed time since the first measurement of the log.\n"
            "Checked: dates (DD/MM HH:MM)."
        ))
        self._rb_axes_1.setText(tr("1 Axis"))
        self._rb_axes_2.setText(tr("2 Axis"))
        self._rb_axes_1.setToolTip(tr("Single Y axis (use the logarithmic scale checkbox)."))
        self._rb_axes_2.setToolTip(tr(
            "Two Y axes: left = linear, right = logarithmic.\n"
            "Choose the axis of each checked curve in the Lin / Log columns."
        ))
        self._chk_log.setText(tr("Logarithmic scale (Y)"))
        self._btn_clear_ann.setText(tr("Clear annotations"))
        self._btn_clear_ann.setToolTip(
            tr("Removes all labels placed by left-clicking on the chart."))
        self._btn_export_data.setText(tr("Export (CSV / XLSX)"))
        self._btn_export_data.setToolTip(tr(
            "Exports the selected curves, as CSV or XLSX (your choice), "
            "restricted to the currently visible area "
            "(zoom/pan in X and Y): one row per timestamp, one "
            "column per curve.\n"
            "A \"File\" column (name of the log file) comes first, then the "
            "Timestamp column, followed by an extra \"Elapsed time (s)\" "
            "column (zero = first date of the log).\n"
            "Includes ALL points actually read from disk at the "
            "current sampling (partial or 100%, see toggle), not just the "
            "points drawn on screen."
        ))
        self._rb_delim_semicolon.setText(tr("Delimiter: ;"))
        self._rb_delim_comma.setText(tr("Delimiter: ,"))
        self._rb_delim_semicolon.setToolTip(tr(
            "CSV fields separated by semicolons (;), "
            "decimal separator: comma (,).\n"
            "Ignored for XLSX export."
        ))
        self._rb_delim_comma.setToolTip(tr(
            "CSV fields separated by commas (,), "
            "decimal separator: period (.).\n"
            "Ignored for XLSX export."
        ))
        self._lbl_help.setText(tr(
            "Left click → permanent annotation with the point "
            "coordinates\n"
            "Left click an annotation → mark/unmark this annotation for the "
            "Δ stats line (thicker border = marked)\n"
            "Left click and drag an annotation → move the annotation\n"
            "Right click → remove the annotation\n"
            "Right click a curve in the list → set its default axis (2-axis mode)"
        ))
        self._retranslate_offsets()
        self._placeholder.setText(tr("Load a log file to view the curves."))
        if self._stats_html is None:        # encart jamais alimenté : texte d'attente traduit
            self._lbl_stats.setText(
                "<i style='color:#999;'>"
                # Même texte ET même contexte que dans chart_manager.py : une seule chaîne Crowdin.
                + tr("Load a file and select curves to see the statistics.",
                     "Placeholder in the statistics box under the chart, shown until a file is loaded and curves are selected")
                + "</i>"
            )

    def _refresh_sampling_texts(self) -> None:
        """Textes du bloc « Data sampling » qui dépendent de l'état (verrouillé, pas de temps)."""
        self.lbl_sampling_high.setText(tr("100% (Allow dynamic zoom)"))
        self._chk_full_sampling.setToolTip(
            tr("The whole file is already loaded.") if self._sampling_locked
            else tr(_SAMPLING_TOOLTIP))   # i18n: ok (valeur issue de tr_noop)
        self._lbl_sampling_step.setText(tr("Step: {value}", value=self._step_text))

    def _refresh_points_label(self) -> None:
        self._lbl_points_count.setText(tr(
            "Points displayed: {count}",
            count=f"{self._points_count:,}".replace(",", " ")))

    def reset_sampling_controls(self) -> None:
        """
        Réinitialise l'échantillonnage pour un nouveau fichier : toggle en
        position partielle et RÉACTIVÉ (le fichier précédent, éventuellement lu
        intégralement, n'a plus cours), libellés vides jusqu'à ce que le
        Contrôleur les renseigne. Appelé lors du chargement d'un fichier.
        """
        self._chk_full_sampling.blockSignals(True)
        self._chk_full_sampling.setChecked(False)
        self._chk_full_sampling.setEnabled(True)
        self._chk_full_sampling.blockSignals(False)
        self._sampling_locked = False
        self._step_text = "—"
        self._refresh_sampling_texts()
        self._set_sampling_label_fonts(full=False)
        self.lbl_sampling_low.setText("—")

    def set_sampling_percent_label(self, text: str) -> None:
        """Pourcentage du fichier lu à l'échantillonnage partiel (texte préformaté par le Contrôleur)."""
        self.lbl_sampling_low.setText(text)

    def lock_full_sampling(self) -> None:
        """
        Place le toggle sur 100 % et le grise, SANS émettre de signal : utilisé
        quand le fichier est assez petit pour être déjà lu intégralement (le
        passage à 100 % n'apporterait rien).
        """
        self._chk_full_sampling.blockSignals(True)
        self._chk_full_sampling.setChecked(True)
        self._chk_full_sampling.setEnabled(False)
        self._chk_full_sampling.blockSignals(False)
        self._sampling_locked = True
        self._refresh_sampling_texts()
        self._set_sampling_label_fonts(full=True)

    def _set_sampling_label_fonts(self, full: bool) -> None:
        """Met en gras le libellé correspondant à l'échantillonnage actif."""
        bold, normal = QFont("Segoe UI", 8, QFont.Weight.Bold), QFont("Segoe UI", 8)
        self.lbl_sampling_high.setFont(bold if full else normal)
        self.lbl_sampling_low.setFont(normal if full else bold)

    def set_sampling_step_label(self, text: str) -> None:
        """
        Affiche le pas de temps (durée formatée entre deux points consécutifs,
        ex. « 30ms » ou « 10mn 3s ») de l'échantillonnage courant. Le texte est
        entièrement préformaté par le Contrôleur.
        """
        self._step_text = text
        self._refresh_sampling_texts()

    def set_points_count_label(self, count: int) -> None:
        """
        Affiche le nombre total de points actuellement tracés (toutes courbes
        confondues). Relié directement par le Contrôleur au signal
        ChartManager.points_count_changed.
        """
        self._points_count = int(count)
        self._refresh_points_label()

    def set_stats_text(self, html: str) -> None:
        """
        Met à jour l'encart de statistiques affiché au-dessus du graphique
        (delta entre les deux dernières annotations + min/max/moyenne/
        médiane de chaque courbe sur la fenêtre visible).
        Appelé par le Contrôleur (relié au signal ChartManager.stats_updated).

        Parameters
        ----------
        html : str  contenu HTML prêt à afficher (généré par ChartManager).
        """
        self._stats_html = html
        self._lbl_stats.setText(html)

    def set_stats_area_height_from_sample(self, sample_html: str) -> None:
        """
        Fixe la hauteur de l'encart de statistiques en MESURANT le rendu
        réel de `sample_html` (un contenu d'exemple fourni par le
        Contrôleur, ayant la structure d'un encart « plein » : delta + N
        rangées de tableau). La Vue ne connaît donc ni le format du HTML
        ni le nombre de rangées : elle se contente de mesurer ce qu'on lui
        donne, avec la même police que l'encart.

        Au-delà de cette hauteur, le contenu reste accessible par
        défilement vertical (cf. _stats_scroll) ; l'encart lui-même ne
        grandit jamais. Appelé UNE SEULE FOIS par le Contrôleur au
        démarrage (la hauteur ne dépend pas du nombre de courbes réel).
        """
        doc = QTextDocument()
        doc.setDefaultFont(self._lbl_stats.font())
        doc.setDocumentMargin(0)        # comme QLabel (padding géré par le CSS)
        doc.setTextWidth(-1)            # pas de retour à la ligne : hauteur « idéale »
        doc.setHtml(sample_html)
        content_height = int(doc.size().height()) + 1

        css_padding = 12                # « padding: 6px » haut + bas (cf. _lbl_stats)
        frame = self._stats_scroll.frameWidth() * 2
        slack = 4                       # marge de sécurité (arrondis, bordure CSS)
        self._stats_scroll.setFixedHeight(content_height + css_padding + frame + slack)

    def set_log_scale_state(self, enabled: bool) -> None:
        """
        Met à jour la case « Échelle logarithmique » SANS émettre le signal
        log_scale_toggled. Utilisé pour une synchronisation AUTOMATIQUE
        provenant du ChartManager (cf. ChartManager.auto_scale_changed),
        qui ne doit surtout pas être interprétée comme un choix utilisateur
        (cela désactiverait définitivement l'échelle automatique).
        """
        self._chk_log.blockSignals(True)
        self._chk_log.setChecked(enabled)
        self._chk_log.blockSignals(False)

    def check_all_curves(self) -> None:
        """
        Coche toutes les courbes actuellement visibles (résultat du filtre).
        Alias public de _check_all_visible().
        """
        self._check_all_visible()

    def prompt_save_export_path(self, default_name: str = "export.csv") -> str | None:
        """
        Ouvre le dialogue natif de sauvegarde de fichier (choix entre CSV
        et XLSX via le sélecteur de filtre) et retourne le chemin choisi
        par l'utilisateur, ou None si le dialogue a été annulé.

        Garantit une extension cohérente avec le filtre sélectionné même
        si l'utilisateur n'en a tapé aucune lui-même (le comportement
        natif d'ajout automatique de l'extension varie selon l'OS).

        Appelé DIRECTEMENT (appel synchrone, pas un signal) par le
        Contrôleur juste avant de lancer l'export, une fois qu'il a
        vérifié auprès du ChartManager qu'il existe des données à
        exporter — évite d'ouvrir inutilement le dialogue si rien n'est
        actuellement tracé. Le Contrôleur détermine ensuite le format
        (CSV ou XLSX) à partir de l'extension du chemin retourné.
        """
        filepath, selected_filter = QFileDialog.getSaveFileName(
            self,
            tr("Export visible data"),
            self._export_start_path(default_name),
            f"{tr('CSV files')} (*.csv);;{tr('Excel files')} (*.xlsx);;{tr('All files')} (*.*)",
        )
        if not filepath:
            return None

        path = Path(filepath)
        if path.suffix.lower() not in (".csv", ".xlsx"):
            ext = ".xlsx" if "xlsx" in selected_filter.lower() else ".csv"
            filepath = str(path.with_suffix(ext))
        return filepath

    def get_csv_delimiter(self) -> str:
        """
        Retourne le délimiteur CSV choisi via les boutons radio :
          • « ; » (défaut) → décimales à la virgule ;
          • « , »          → décimales au point.
        Appelé (appel synchrone) par le Contrôleur au moment de l'export ;
        le choix n'a aucune incidence sur l'export XLSX.
        """
        return "," if self._rb_delim_comma.isChecked() else ";"

    def show_error(self, title: str, message: str) -> None:
        """Affiche une boîte de dialogue d'erreur modale."""
        QMessageBox.critical(self, title, message)

    def show_info(self, title: str, message: str) -> None:
        """Affiche une boîte de dialogue d'information modale."""
        QMessageBox.information(self, title, message)

    # ══════════════════════════════════════════════════════════════════════
    # Slots privés — réactions internes de l'UI
    # ══════════════════════════════════════════════════════════════════════

    def _on_load_clicked(self) -> None:
        """Open the native dialog to select one or more files."""
        # Dernier dossier utilisé, s'il existe encore ; sinon comportement par défaut du système.
        start_dir = self._open_dir if self._open_dir and Path(self._open_dir).is_dir() else ""
        filepaths, _ = QFileDialog.getOpenFileNames(
            self,
            tr("Open one or more log data files",
               "Title of the file-open dialog; several log files can be selected at once"),
            start_dir,
            f"{tr('Log files')} (*.log);;{tr('All files')} (*.*)",
        )
        if filepaths:
            self.files_load_requested.emit(list(filepaths))

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        """Émis à chaque cochage/décochage — propagé au Contrôleur."""
        if column == _COL_CHECK:
            # Les radios Log/Lin (colonnes 1-2) dépendent de l'état de la case
            # (colonne 0) : Qt ne repeint que la cellule modifiée, il faut
            # donc demander explicitement le repaint de toute la zone.
            self._curve_list.viewport().update()
            if not self._block_signals:
                self.curve_selection_changed.emit(self.get_selected_curves())

    def _on_item_clicked(self, item: QTreeWidgetItem, column: int) -> None:
        """
        Un clic sur le NOM d'une courbe coche/décoche sa case (un clic
        directement sur la case est géré nativement par Qt ; les colonnes
        Log/Lin sont gérées par _AxisRadioDelegate).
        """
        if column == _COL_NAME:
            self._toggle_item(item)

    def _on_toggle_requested(self, row: int) -> None:
        """Clic dans la cellule « case » : coche/décoche la courbe de la ligne."""
        item = self._curve_list.topLevelItem(row)
        if item is not None:
            self._toggle_item(item)

    @staticmethod
    def _toggle_item(item: QTreeWidgetItem) -> None:
        item.setCheckState(
            _COL_CHECK,
            Qt.CheckState.Unchecked
            if item.checkState(_COL_CHECK) == Qt.CheckState.Checked
            else Qt.CheckState.Checked,
        )

    def _on_axis_radio_chosen(self, row: int, axis_key: str) -> None:
        """
        Clic sur un bouton radio Lin/Log :
          • courbe DÉCOCHÉE → mémorise l'axe PUIS coche la courbe (un seul
            redessin, directement sur l'axe cliqué) ;
          • courbe cochée, autre axe → mémorise l'axe, prévient le Contrôleur.
        Préférence utilisateur (persistée) : un axe DIFFÉRENT du défaut par
        mots-clés est enregistré pour cette courbe ; un retour à l'axe par
        défaut retire l'enregistrement.
        """
        item = self._curve_list.topLevelItem(row)
        if item is None:
            return
        name = self._item_base(item)
        was_checked = item.checkState(_COL_CHECK) == Qt.CheckState.Checked
        previous = item.data(_COL_CHECK, _ROLE_AXIS)

        prefs_changed = False
        if axis_key != self._default_axis_for(name):
            if self._axis_overrides.get(name) != axis_key:
                self._axis_overrides[name] = axis_key
                prefs_changed = True
        elif self._axis_overrides.pop(name, None) is not None:
            prefs_changed = True

        self._block_signals = True                  # setData émettrait itemChanged
        item.setData(_COL_CHECK, _ROLE_AXIS, axis_key)
        self._block_signals = False
        if not was_checked:
            item.setCheckState(_COL_CHECK, Qt.CheckState.Checked)   # → curve_selection_changed
        elif previous != axis_key:
            self.curve_axis_changed.emit()
        self._curve_list.viewport().update()
        if prefs_changed:
            self._emit_axis_preferences()

    # ── Axe par défaut (mots-clés) ──────────────────────────────────────────

    def _default_axis_for(self, name: str) -> str:
        """« log » si le nom contient (insensible à la casse) un mot-clé de la liste, sinon « lin »."""
        lowered = name.lower()
        return "log" if any(k and k in lowered for k in self._log_keywords) else "lin"

    def _effective_axis(self, name: str) -> str:
        """Axe réellement utilisé : préférence de l'utilisateur pour la courbe, sinon défaut par mots-clés."""
        return self._axis_overrides.get(name) or self._default_axis_for(name)

    def _on_curve_context_menu(self, pos) -> None:
        """
        Clic droit sur la case ou le nom d'une courbe (mêmes zones que le clic
        gauche de sélection ; pas sur les colonnes Lin/Log) : propose de
        basculer son axe par défaut en mode 2 axes.
        """
        item = self._curve_list.itemAt(pos)
        if item is None or self._curve_list.columnAt(pos.x()) not in (_COL_CHECK, _COL_NAME):
            return
        name = self._item_base(item)
        menu = QMenu(self._curve_list)
        if self._default_axis_for(name) == "log":
            menu.addAction(tr("Set lin by default"))
            target = "lin"
        else:
            menu.addAction(tr("Set log scale by default"))
            target = "log"
        if menu.exec(self._curve_list.viewport().mapToGlobal(pos)) is not None:
            self._set_default_axis(item, target)

    def _set_default_axis(self, item: QTreeWidgetItem, axis_key: str) -> None:
        """
        Met à jour la liste de mots-clés pour la courbe `item` :
          • « log » → ajoute son nom complet (s'il n'y est pas déjà) ;
          • « lin » → retire TOUS les mots-clés contenus dans son nom (le nom
            complet, mais aussi « pirani », « rani »… sinon elle resterait en log).
        Dans tous les cas, la courbe est AUSSI enregistrée nommément dans les
        préférences utilisateur (self._axis_overrides) avec l'axe choisi. La liste
        de mots-clés modifiée et cet enregistrement sont signalés au Contrôleur
        pour être persistés (axis_preferences_changed).
        """
        name = self._item_base(item)
        if axis_key == "log":
            keyword = name.strip().lower()
            if keyword and keyword not in self._log_keywords:
                self._log_keywords.append(keyword)
        else:
            lowered = name.lower()
            self._log_keywords = [k for k in self._log_keywords if k and k not in lowered]
        self._axis_overrides[name] = axis_key
        self._refresh_default_axes()
        self._emit_axis_preferences()

    def _refresh_default_axes(self) -> None:
        """
        Recalcule l'axe effectif de chaque courbe (préférence utilisateur si elle
        existe, sinon défaut par mots-clés). Si l'axe d'une courbe COCHÉE change,
        prévient le Contrôleur (curve_axis_changed → redessin si mode 2 axes).
        """
        changed_checked = False
        self._block_signals = True                  # setData émettrait itemChanged
        try:
            for name, item in self._all_items.items():
                new_axis = self._effective_axis(self._base_names.get(name, name))
                if item.data(_COL_CHECK, _ROLE_AXIS) != new_axis:
                    item.setData(_COL_CHECK, _ROLE_AXIS, new_axis)
                    if item.checkState(_COL_CHECK) == Qt.CheckState.Checked:
                        changed_checked = True
        finally:
            self._block_signals = False
        self._curve_list.viewport().update()
        if changed_checked:
            self.curve_axis_changed.emit()

    def _set_axis_columns_visible(self, visible: bool) -> None:
        """Affiche/masque les colonnes Lin/Log et l'en-tête de la liste (mode 2 axes)."""
        self._curve_list.setColumnHidden(_COL_LOG, not visible)
        self._curve_list.setColumnHidden(_COL_LIN, not visible)
        self._curve_list.setHeaderHidden(not visible)

    def _on_axes_mode_toggled(self, two_axes: bool) -> None:
        """
        Bascule « 1 Axis » / « 2 Axis » : grise la case « Logarithmic scale »
        (qui garde son état, restitué au retour à 1 axe), montre/masque les
        colonnes Log/Lin, puis prévient le Contrôleur.
        """
        self._chk_log.setEnabled(not two_axes)
        self._set_axis_columns_visible(two_axes)
        self.axes_mode_changed.emit(two_axes)

    def _on_sampling_toggled(self, checked: bool) -> None:
        """
        Réagit au basculement du toggle d'échantillonnage. Un passage à
        100 % est DÉFINITIF pour le fichier courant (les données une fois
        chargées intégralement restent en cache, cf. ChartManager) : le
        toggle est donc immédiatement grisé et désactivé, empêchant tout
        retour arrière accidentel.
        """
        if checked:
            self._chk_full_sampling.setEnabled(False)
            self._set_sampling_label_fonts(full=True)
        self.sampling_toggle_changed.emit(checked)

    def _on_search_changed(self, text: str) -> None:
        """
        Cache les items dont le nom ne contient pas le texte saisi.
        Les items cachés conservent leur état de coche ; ils réapparaissent
        dès que le filtre est effacé ou modifié. Met à jour au passage le
        libellé des boutons Check all / Uncheck all (nombre de courbes
        concernées par le filtre courant, cf. _update_check_buttons_label).
        """
        query = text.strip().lower()
        for i in range(self._curve_list.topLevelItemCount()):
            item = self._curve_list.topLevelItem(i)
            item.setHidden(bool(query) and query not in item.text(_COL_NAME).lower())
        self._update_check_buttons_label()

    def _update_check_buttons_label(self) -> None:
        """
        Met à jour le libellé des boutons « Check all » / « Uncheck all »
        pour y afficher le nombre de courbes actuellement CONCERNÉES par
        ces boutons, c.-à-d. les courbes visibles compte tenu du filtre de
        recherche courant (la totalité si aucun filtre n'est actif) — ex.
        « Check all (8) ». Appelé après populate_curve_list() et à chaque
        changement du filtre (cf. _on_search_changed).
        """
        visible = sum(
            1 for i in range(self._curve_list.topLevelItemCount())
            if not self._curve_list.topLevelItem(i).isHidden()
        )
        self._btn_check_all.setText(tr("Check all ({count})", count=visible))
        self._btn_uncheck_all.setText(tr("Uncheck all ({count})", count=visible))

    def _check_all_visible(self) -> None:
        """Coche tous les items actuellement visibles (résultat du filtre)."""
        self._block_signals = True
        for i in range(self._curve_list.topLevelItemCount()):
            item = self._curve_list.topLevelItem(i)
            if not item.isHidden():
                item.setCheckState(_COL_CHECK, Qt.CheckState.Checked)
        self._block_signals = False
        self._curve_list.viewport().update()
        self.curve_selection_changed.emit(self.get_selected_curves())

    def _uncheck_all_visible(self) -> None:
        """Décoche tous les items actuellement visibles (résultat du filtre)."""
        self._block_signals = True
        for i in range(self._curve_list.topLevelItemCount()):
            item = self._curve_list.topLevelItem(i)
            if not item.isHidden():
                item.setCheckState(_COL_CHECK, Qt.CheckState.Unchecked)
        self._block_signals = False
        self._curve_list.viewport().update()
        self.curve_selection_changed.emit(self.get_selected_curves())


# ═══════════════════════════════════════════════════════════════════════
# Utilitaire
# ═══════════════════════════════════════════════════════════════════════

def _make_hseparator() -> QFrame:
    """Crée une ligne horizontale de séparation."""
    sep = QFrame()
    sep.setFrameShape(QFrame.Shape.HLine)
    sep.setFrameShadow(QFrame.Shadow.Sunken)
    return sep
