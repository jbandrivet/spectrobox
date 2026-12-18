#!/usr/bin/env python3
"""
SpectroLab V61 — Pipeline de spectroscopie astronomique
========================================================

Refonte complète de la V50 avec les corrections suivantes :

BUGS CORRIGÉS (V60)
-------------------
* Convention d'axes unifiée (H, W) partout — plus de .T fantômes
* Plus de QThread.terminate() (arrêt coopératif par flag)
* Bouton LANCER réactivé après fin de séquence (signal finished)
* measure_fwhm corrigée (bonne indexation Y/X)
* frames émises en .copy() pour éviter les races thread/UI
* Clic calibration : axe X en pixels (plus de confusion px/Å)
* _apply_calibration utilise réellement px_axis
* Arrêt rapide du guider (sleep par tranches de 50 ms)
* Cache NasaImageLoader borné (LRU, max 32 entrées)
* Buffer de logs plafonné (1000 lignes) pour éviter les fuites

AMÉLIORATIONS (V60)
-------------------
* PID normalisé par dt (tuning stable si exp change)
* Export FITS standard (headers RA, DEC, EXPTIME, DATE-OBS…)
* Dark frame soustractible (si fourni)
* Stacking optionnel de N poses courtes (median combine)
* Calibration guidage automatique (détection des signes d'axes)
* Raccourcis clavier : Escape = STOP, Ctrl+G = GOTO, F11 = plein écran
* QFileDialog pour tous les exports (plus de fichiers dans le cwd)
* Reconnexion INDI automatique avec backoff
* Type hints + dataclasses partout
* Logger par module (pas de singleton global)

CORRECTIONS SUPPLÉMENTAIRES (V61)
----------------------------------
* Set[str] au lieu de set nu dans IndiServerManager.list_drivers()
* Tuple[float, float, str] précis dans le cache NasaImageLoader
* Attributs _slit_cx/_slit_cy initialisés dans __init__ (évite AttributeError)
* Méthode publique GuiderWorker.update_pid() remplace l'accès direct à _pid
* Lambda para dupliquée → réutilisation de AutofocusWorker._parabola
* Annotations # type: ignore sur les membres cv2 (faux positifs mypy/pylint)
* # noqa/pylint disable sur l'import skimage.filters.gaussian (faux positif)
* Set importé explicitement depuis typing
"""
from __future__ import annotations

# ─────────────────────────────────────────────
# 1. STANDARD LIBRARY
# ─────────────────────────────────────────────
import atexit
import json
import logging
import threading
import os
import shutil
import subprocess
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple

# ─────────────────────────────────────────────
# 2. THIRD-PARTY IMPORTS (échec explicite)
# ─────────────────────────────────────────────
import numpy as np
from scipy.optimize import curve_fit

from PyQt6.QtCore import QSettings, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QCompleter, QDial,
    QDialog, QDoubleSpinBox, QFileDialog, QGraphicsRectItem, QGridLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QProgressBar, QProgressDialog, QPushButton, QSpinBox, QStackedWidget, QStatusBar,
    QTabWidget, QTextEdit, QVBoxLayout, QWidget, QScrollArea, QStyledItemDelegate,
)
import pyqtgraph as pg

from astropy.io import fits

# ─────────────────────────────────────────────
# 3. CONSTANTES & CONFIGURATION
# ─────────────────────────────────────────────
from spectrobox_core import *
import mise_a_jour

class CalibrationWidget(QWidget):
    """Calibration pixel → longueur d'onde par fit linéaire.

    Corrections :
    * Émet (px_axis, wl_axis) où `px_axis` est bien utilisé côté récepteur
    * Largeur du spectre fournie par le parent (plus de 800 hardcodé)
    """
    wavelength_updated = pyqtSignal(object, object)  # px_axis, wl_axis

    def __init__(self, spectrum_width: int = 800, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Calibration spectrale")
        self.setWindowFlags(Qt.WindowType.Window)
        self.setMinimumSize(500, 320)
        # Thème appliqué globalement via QApplication.setStyleSheet (Windows 95 gris ou rouge)
        self._width = spectrum_width
        self._points: List[Tuple[int, float]] = []

        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(
            "1) Cliquez sur une raie dans le profil 1D\n"
            "2) Choisissez la raie correspondante → λ auto-remplie\n"
            "3) Ajoutez le point, puis calculez la calibration"
        ))

        self.cb_line = QComboBox()
        self.cb_line.addItem("— Choisir une raie —", None)
        for name, wl in SPECTRAL_LINES.items():
            self.cb_line.addItem(f"{name}  ({wl:.1f} Å)", wl)
        self.cb_line.currentIndexChanged.connect(self._fill_wl)
        lay.addWidget(self.cb_line)

        row = QHBoxLayout()
        self.spin_px = QSpinBox()
        self.spin_px.setRange(0, 10000)
        self.spin_px.setPrefix("px: ")
        self.spin_wl = QDoubleSpinBox()
        self.spin_wl.setRange(3000, 12000)
        self.spin_wl.setSuffix(" Å")
        self.spin_wl.setDecimals(1)

        btn_add = QPushButton("Ajouter")
        btn_add.clicked.connect(self._add_point)
        btn_clear = QPushButton("Effacer")
        btn_clear.clicked.connect(self._clear)
        row.addWidget(self.spin_px); row.addWidget(self.spin_wl)
        row.addWidget(btn_add); row.addWidget(btn_clear)
        lay.addLayout(row)

        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(120)
        lay.addWidget(self.log)

        btn = QPushButton(" CALCULER CALIBRATION (fit linéaire)")
        btn.clicked.connect(self._compute)
        lay.addWidget(btn)

    # --- API publique -----------------------------------------------------

    def set_cursor_px(self, px: int) -> None:
        self.spin_px.setValue(int(np.clip(px, 0, self._width - 1)))

    def set_spectrum_width(self, width: int) -> None:
        self._width = max(2, int(width))

    # --- internes ---------------------------------------------------------

    def _fill_wl(self, idx: int) -> None:
        data = self.cb_line.itemData(idx)
        if data is not None:
            self.spin_wl.setValue(float(data))

    def _add_point(self) -> None:
        px = self.spin_px.value()
        wl = self.spin_wl.value()
        self._points.append((px, wl))
        self.log.append(f"  [{len(self._points)}]  px = {px:4d}   →   {wl:.1f} Å")

    def _clear(self) -> None:
        self._points.clear()
        self.log.clear()
        self.log.append("Points effacés.")

    def _compute(self) -> None:
        if len(self._points) < 2:
            self.log.append(" Au moins 2 points sont requis")
            return
        pxs = np.array([p[0] for p in self._points], dtype=float)
        wls = np.array([p[1] for p in self._points], dtype=float)
        coeffs = np.polyfit(pxs, wls, 1)

        # Résidus
        fitted = np.polyval(coeffs, pxs)
        rms = float(np.sqrt(np.mean((fitted - wls) ** 2)))
        self.log.append(
            f" Pente = {coeffs[0]:.4f} Å/px   ordonnée = {coeffs[1]:.2f} Å"
            f"   (RMS résidus = {rms:.2f} Å)"
        )

        px_axis = np.arange(self._width, dtype=float)
        wl_axis = np.polyval(coeffs, px_axis)
        self.wavelength_updated.emit(px_axis, wl_axis)


class DomeVisualizer(QWidget):
    """Widget de visualisation 2D du dôme (ciel vu du dessus).
    Affiche l'orientation du dôme (fente) et la direction du télescope.
    """
    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(220, 220)
        self.dome_az = 0.0
        self.tel_az = 0.0
        self.shutter_open = False
        self.shutter_progress = 0
        self.theme_mode = "blanc"

    def set_theme(self, mode: str) -> None:
        self.theme_mode = mode
        self.update()

    def update_angles(self, dome_az: float, tel_az: float, shutter_open: bool, shutter_progress: int) -> None:
        self.dome_az = dome_az
        self.tel_az = tel_az
        self.shutter_open = shutter_open
        self.shutter_progress = shutter_progress
        self.update()

    def paintEvent(self, event) -> None:
        from PyQt6.QtGui import QPainter, QPen, QColor, QBrush
        from PyQt6.QtCore import QPointF, Qt
        import math

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        width = self.width()
        height = self.height()
        radius = min(width, height) / 2.0 - 15.0
        cx = width / 2.0
        cy = height / 2.0

        is_red = (self.theme_mode == "rouge")
        bg_col = "#080000" if is_red else "#FFFFFF"
        border_col = "#770000" if is_red else "#808080"
        grid_col = "#440000" if is_red else "#CCCCCC"
        text_col = "#ee2222" if is_red else "#000000"
        tel_col = "#cc3333" if is_red else "#D45500"
        dome_col = "#ff3333" if is_red else "#000080"
        shutter_col = "#660000" if is_red else "#D40000"
        pivot_bg = "#140000" if is_red else "#C0C0C0"

        # Dessiner le fond (cercle de l'horizon)
        painter.setPen(QPen(QColor(border_col), 2))
        painter.setBrush(QBrush(QColor(bg_col)))
        painter.drawEllipse(QPointF(cx, cy), radius, radius)

        # Cercles d'altitude concentriques (30° et 60°) + réticule N-S / E-W
        grid_pen = QPen(QColor(grid_col), 1, Qt.PenStyle.DashLine)
        painter.setPen(grid_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(cx, cy), radius * 0.66, radius * 0.66)
        painter.drawEllipse(QPointF(cx, cy), radius * 0.33, radius * 0.33)
        painter.drawLine(QPointF(cx - radius, cy), QPointF(cx + radius, cy))
        painter.drawLine(QPointF(cx, cy - radius), QPointF(cx, cy + radius))

        # Dessiner les points cardinaux (N, E, S, W)
        painter.setPen(QPen(QColor(text_col), 1))
        font = painter.font()
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(int(cx - 5), int(cy - radius + 14), "N")
        painter.drawText(int(cx - 5), int(cy + radius - 4), "S")
        painter.drawText(int(cx + radius - 14), int(cy + 4), "E")
        painter.drawText(int(cx - radius + 4), int(cy + 4), "W")

        # Dessiner le télescope
        angle_tel_rad = math.radians(90.0 - self.tel_az)
        tx = cx + radius * 0.85 * math.cos(angle_tel_rad)
        ty = cy - radius * 0.85 * math.sin(angle_tel_rad)
        
        painter.setPen(QPen(QColor(tel_col), 3))
        painter.drawLine(QPointF(cx, cy), QPointF(tx, ty))
        painter.setBrush(QBrush(QColor(tel_col)))
        painter.drawEllipse(QPointF(tx, ty), 4, 4)

        # Dessiner le dôme (fente à dome_az)
        half_slit = 12.0
        start_angle = (90.0 - self.dome_az - half_slit)
        span_angle = 2.0 * half_slit
        
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(dome_col), 4))
        painter.drawArc(
            int(cx - radius), int(cy - radius), int(radius * 2), int(radius * 2),
            int((start_angle + 2 * half_slit) * 16), int((360.0 - span_angle) * 16)
        )

        # Dessiner le cimier
        closed_span = span_angle * (1.0 - self.shutter_progress / 100.0)
        if closed_span > 0:
            painter.setPen(QPen(QColor(shutter_col), 4))
            painter.drawArc(
                int(cx - radius), int(cy - radius), int(radius * 2), int(radius * 2),
                int((start_angle + (span_angle - closed_span)) * 16), int(closed_span * 16)
            )

        # Pivot
        painter.setPen(QPen(QColor(border_col), 1))
        painter.setBrush(QBrush(QColor(pivot_bg)))
        painter.drawEllipse(QPointF(cx, cy), 12, 12)
        painter.setPen(QPen(QColor(text_col), 1))
        painter.drawText(int(cx - 4), int(cy + 4), "T")


# ─────────────────────────────────────────────
# 18. INTERFACE GRAPHIQUE PRINCIPALE
# ─────────────────────────────────────────────


class BarreProgression(QProgressBar):
    """Barre de progression dont le texte reste lisible : clair sur la partie remplie,
    foncé sur la partie vide."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTextVisible(False)   # le texte est dessiné ici, en deux couleurs

    def _texte(self) -> str:
        mini, maxi = self.minimum(), self.maximum()
        val = max(mini, self.value())      # -1 = barre remise à zéro, jamais lancée
        pct = 0 if maxi <= mini else round(100 * (val - mini) / (maxi - mini))
        return self.format().replace("%p", str(pct)).replace("%v", str(val)).replace("%m", str(maxi))

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        texte = self._texte()
        if not texte:
            return
        from PyQt6.QtGui import QPainter, QPalette
        r = self.contentsRect().adjusted(2, 2, -2, -2)
        mini, maxi = self.minimum(), self.maximum()
        part = 0.0 if maxi <= mini else (max(mini, self.value()) - mini) / (maxi - mini)
        rempli = r.adjusted(0, 0, -int(r.width() * (1 - max(0.0, min(1.0, part)))), 0)
        p = QPainter(self)
        f = p.font(); f.setBold(True); p.setFont(f)
        pal = self.palette()
        p.setClipRect(r)
        p.setPen(pal.color(QPalette.ColorRole.Text))
        p.drawText(r, int(Qt.AlignmentFlag.AlignCenter), texte)
        if rempli.width() > 0:
            p.setClipRect(rempli)
            p.setPen(pal.color(QPalette.ColorRole.HighlightedText))
            p.drawText(r, int(Qt.AlignmentFlag.AlignCenter), texte)
        p.end()


def _sexa(valeur: float, decimales_s: int = 1) -> Tuple[int, int, float]:
    """Valeur positive en (unités, minutes, secondes), secondes arrondies sans donner 60."""
    total = round(abs(valeur) * 3600, decimales_s)
    u_, reste = divmod(total, 3600)
    m_, s_ = divmod(reste, 60)
    return int(u_), int(m_), round(s_, decimales_s)


class SaisieCoordonnees(QDialog):
    """Coordonnées d'une cible hors catalogue, au doigt : pavé numérique, AD en h m s,
    DEC en ° ' \" avec son signe. Coordonnées J2000 (celles des catalogues et des cartes)."""

    def __init__(self, parent, ra_h: float, dec_deg: float, nom: str = "", oubliable: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Cible sur mesure")
        self.setModal(True)
        self.oublier = False
        self.ra_h = ra_h
        self.dec_deg = dec_deg
        self.nom = nom
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(10)
        aide = QLabel("Coordonnées J2000 (celles des catalogues et des cartes du ciel)")
        aide.setWordWrap(True)
        lay.addWidget(aide)

        grille = QGridLayout()
        grille.setHorizontalSpacing(8)
        self._champs: List[QLineEdit] = []
        # (largeur en chiffres, maximum) : AD h m s puis DEC ° ' "
        self._formes = [(2, 23), (2, 59), (4, 59.9), (2, 90), (2, 59), (4, 59.9)]

        def champ() -> QLineEdit:
            c = QLineEdit()
            c.setAlignment(Qt.AlignmentFlag.AlignCenter)
            c.setMinimumWidth(84)
            c.setStyleSheet("font-size: 24px; font-weight: bold;")
            c.installEventFilter(self)
            self._champs.append(c)
            return c

        grille.addWidget(QLabel("AD"), 0, 0)
        for i, unite in enumerate(("h", "m", "s")):
            grille.addWidget(champ(), 0, 1 + 2 * i)
            grille.addWidget(QLabel(unite), 0, 2 + 2 * i)
        self.btn_signe = QPushButton("Nord +")
        self.btn_signe.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_signe.setMinimumSize(110, 52)
        self.btn_signe.setStyleSheet("font-size: 18px;")
        self.btn_signe.setToolTip("Toucher pour passer de nord (+) à sud (−)")
        self.btn_signe.clicked.connect(self._changer_signe)
        grille.addWidget(QLabel("DEC"), 1, 0)
        dec_ligne = QHBoxLayout()
        dec_ligne.addWidget(self.btn_signe)
        dec_ligne.addWidget(champ())
        grille.addLayout(dec_ligne, 1, 1)
        grille.addWidget(QLabel("°"), 1, 2)
        grille.addWidget(champ(), 1, 3)
        grille.addWidget(QLabel("'"), 1, 4)
        grille.addWidget(champ(), 1, 5)
        grille.addWidget(QLabel('"'), 1, 6)
        lay.addLayout(grille)

        h, m, s = _sexa(ra_h)
        if h >= 24:
            h = 0
        d, dm, ds = _sexa(dec_deg, 0)
        self.btn_signe.setText("Sud −" if dec_deg < 0 else "Nord +")
        for c, v in zip(self._champs, (f"{h:02d}", f"{m:02d}", f"{s:04.1f}".replace(".", ","),
                                       f"{d:02d}", f"{dm:02d}", f"{ds:02.0f}")):
            c.setText(v)

        nom_ligne = QHBoxLayout()
        nom_ligne.addWidget(QLabel("Nom (facultatif) :"))
        self.txt_nom = QLineEdit(nom)
        self.txt_nom.setPlaceholderText("rempli tout seul si vide (toucher pour écrire)")
        self.txt_nom.installEventFilter(self)
        nom_ligne.addWidget(self.txt_nom, 1)
        lay.addLayout(nom_ligne)

        # Pavé numérique (gros boutons, ne prennent pas la main sur le champ en cours)
        pave = QGridLayout()
        pave.setSpacing(6)
        touches = ["7", "8", "9", "4", "5", "6", "1", "2", "3", ",", "0", "⌫"]
        for k, t in enumerate(touches):
            b = QPushButton(t)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setMinimumSize(96, 60)
            b.setStyleSheet("font-size: 24px;")
            b.clicked.connect(lambda _c=False, t=t: self._touche(t))
            pave.addWidget(b, k // 3, k % 3)
        b_vider = QPushButton("Vider le champ")
        b_suiv = QPushButton("Champ suivant ▸")
        for b in (b_vider, b_suiv):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setMinimumHeight(60)
        b_vider.clicked.connect(lambda: self._actif.clear())
        b_suiv.clicked.connect(self._suivant)
        pave.addWidget(b_vider, 4, 0, 1, 2)
        pave.addWidget(b_suiv, 4, 2)
        lay.addLayout(pave)

        self.lbl_erreur = QLabel("")
        self.lbl_erreur.setWordWrap(True)
        self.lbl_erreur.setStyleSheet("font-weight: bold;")
        lay.addWidget(self.lbl_erreur)

        boutons = QHBoxLayout()
        if oubliable:
            b_oubli = QPushButton("Oublier cette cible")
            b_oubli.setMinimumHeight(56)
            b_oubli.clicked.connect(self._oublier)
            boutons.addWidget(b_oubli)
        boutons.addStretch(1)
        b_annuler = QPushButton("Annuler")
        b_ok = QPushButton("OK")
        for b in (b_annuler, b_ok):
            b.setMinimumSize(150, 56)
        b_annuler.clicked.connect(self.reject)
        b_ok.clicked.connect(self._valider)
        boutons.addWidget(b_annuler)
        boutons.addWidget(b_ok)
        lay.addLayout(boutons)

        self._actif = self._champs[0]
        self._nouveau = True     # premier chiffre tapé : remplace le contenu du champ
        self._marquer()

    # Champ choisi au doigt (ou au clavier)
    def eventFilter(self, obj, event) -> bool:
        from PyQt6.QtCore import QEvent
        if obj is getattr(self, "txt_nom", None) and event.type() == QEvent.Type.MouseButtonRelease:
            dlg = SaisieTexte(self, "Nom de la cible", self.txt_nom.text())
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self.txt_nom.setText(dlg.texte())
            return True
        if obj in self._champs and event.type() in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
            if obj is not self._actif:
                self._actif = obj
                self._nouveau = True
                self._marquer()
        return super().eventFilter(obj, event)

    def _marquer(self) -> None:
        # Champ en cours surligné (couleurs du thème : règle QLineEdit[actif="true"] du style)
        for c in self._champs:
            c.setProperty("actif", c is self._actif)
            c.style().unpolish(c)
            c.style().polish(c)
        self._actif.setFocus()
        self._actif.selectAll()

    def _suivant(self) -> None:
        i = self._champs.index(self._actif)
        self._actif = self._champs[(i + 1) % len(self._champs)]
        self._nouveau = True
        self._marquer()

    def _changer_signe(self) -> None:
        self.btn_signe.setText("Nord +" if self.btn_signe.text().startswith("Sud") else "Sud −")

    def _touche(self, t: str) -> None:
        c = self._actif
        i = self._champs.index(c)
        largeur = self._formes[i][0]
        if t == "⌫":
            c.setText(c.text()[:-1])
            self._nouveau = False
            return
        texte = "" if self._nouveau else c.text()
        self._nouveau = False
        if t == ",":
            if largeur < 4 or "," in texte or "." in texte:
                return
            texte = (texte or "0") + ","
        else:
            texte += t
        c.setText(texte)
        # Champ plein (2 chiffres, ou 2 chiffres + 1 décimale) : on passe au suivant
        chiffres = texte.replace(",", "").replace(".", "")
        if (largeur == 2 and len(chiffres) >= 2) or (largeur == 4 and len(chiffres) >= 3):
            if i < len(self._champs) - 1:
                self._suivant()

    def _lire(self) -> Optional[Tuple[float, float]]:
        vals = []
        noms = ("heures", "minutes d'AD", "secondes d'AD", "degrés de DEC", "minutes de DEC", "secondes de DEC")
        for c, (_l, maxi), nom in zip(self._champs, self._formes, noms):
            t = c.text().strip().replace(",", ".") or "0"
            try:
                v = float(t)
            except ValueError:
                self.lbl_erreur.setText(f"Valeur illisible pour les {nom} : {c.text()}")
                return None
            if not 0 <= v <= maxi:
                self.lbl_erreur.setText(f"Les {nom} doivent être entre 0 et {maxi:g} (ici {v:g})")
                return None
            vals.append(v)
        ra_h = vals[0] + vals[1] / 60 + vals[2] / 3600
        dec = vals[3] + vals[4] / 60 + vals[5] / 3600
        if ra_h >= 24 or dec > 90:
            self.lbl_erreur.setText("AD doit rester sous 24 h et DEC entre −90° et +90°")
            return None
        if self.btn_signe.text().startswith("Sud"):
            dec = -dec
        return ra_h, dec

    def _valider(self) -> None:
        lu = self._lire()
        if lu is None:
            return
        self.ra_h, self.dec_deg = lu
        self.nom = self.txt_nom.text().strip()
        self.accept()

    def _oublier(self) -> None:
        self.oublier = True
        self.accept()


class SaisieTexte(QDialog):
    """Texte tapé au doigt (la SpectroBox n'a pas de clavier) : lettres, chiffres, accents."""

    LIGNES = ["1234567890", "AZERTYUIOP", "QSDFGHJKLM", "WXCVBN-'.+", "ÉÈÀÇ()/_"]

    def __init__(self, parent, titre: str, texte: str = ""):
        super().__init__(parent)
        self.setWindowTitle(titre)
        self.setModal(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(6)
        lbl = QLabel(titre)
        lbl.setStyleSheet("font-size: 18px; font-weight: bold;")
        lay.addWidget(lbl)
        self.champ = QLineEdit(texte)
        self.champ.setStyleSheet("font-size: 24px;")
        self.champ.setMaxLength(40)
        lay.addWidget(self.champ)
        self._maj = False
        self._touches: List[QPushButton] = []
        for ligne in self.LIGNES:
            h = QHBoxLayout()
            h.setSpacing(4)
            for t in ligne:
                b = QPushButton(t)
                b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                b.setMinimumSize(64, 56)
                b.setStyleSheet("font-size: 20px;")
                b.clicked.connect(lambda _c=False, b=b: self._ecrire(b.text()))
                self._touches.append(b)
                h.addWidget(b)
            lay.addLayout(h)
        bas = QHBoxLayout()
        bas.setSpacing(4)
        self.b_maj = QPushButton("abc")
        self.b_maj.setToolTip("Majuscules ou minuscules")
        espace = QPushButton("Espace")
        effacer = QPushButton("⌫")
        vider = QPushButton("Vider")
        for b in (self.b_maj, espace, effacer, vider):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setMinimumHeight(56)
        self.b_maj.clicked.connect(self._basculer)
        espace.clicked.connect(lambda: self._ecrire(" "))
        effacer.clicked.connect(self.champ.backspace)
        vider.clicked.connect(self.champ.clear)
        bas.addWidget(self.b_maj)
        bas.addWidget(espace, 3)
        bas.addWidget(effacer)
        bas.addWidget(vider)
        lay.addLayout(bas)
        boutons = QHBoxLayout()
        boutons.addStretch(1)
        b_annuler = QPushButton("Annuler")
        b_ok = QPushButton("OK")
        for b in (b_annuler, b_ok):
            b.setMinimumSize(150, 56)
        b_annuler.clicked.connect(self.reject)
        b_ok.clicked.connect(self.accept)
        boutons.addWidget(b_annuler)
        boutons.addWidget(b_ok)
        lay.addLayout(boutons)
        self._basculer()          # majuscules au départ (première lettre du nom) ; « abc » pour la suite

    def _basculer(self) -> None:
        self._maj = not self._maj
        self.b_maj.setText("abc" if self._maj else "ABC")
        for b in self._touches:
            b.setText(b.text().upper() if self._maj else b.text().lower())

    def _ecrire(self, t: str) -> None:
        self.champ.insert(t)

    def texte(self) -> str:
        return self.champ.text().strip()


class SaisieNumero(QDialog):
    """Numéro d'un objet (NGC, IC, Messier, Caldwell) tapé au doigt."""

    def __init__(self, parent, catalogue: str, chercher: Callable[[int], str]):
        super().__init__(parent)
        self.setWindowTitle(f"Numéro {catalogue}")
        self.setModal(True)
        self.numero = 0
        self._chercher = chercher
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(10)
        ligne = QHBoxLayout()
        lbl = QLabel(catalogue)
        lbl.setStyleSheet("font-size: 24px; font-weight: bold;")
        ligne.addWidget(lbl)
        self.champ = QLineEdit()
        self.champ.setReadOnly(True)
        self.champ.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.champ.setStyleSheet("font-size: 28px; font-weight: bold;")
        self.champ.setMinimumWidth(200)
        ligne.addWidget(self.champ, 1)
        lay.addLayout(ligne)
        self.lbl_objet = QLabel(" ")
        self.lbl_objet.setWordWrap(True)
        self.lbl_objet.setMinimumHeight(48)
        lay.addWidget(self.lbl_objet)
        pave = QGridLayout()
        pave.setSpacing(6)
        for k, t in enumerate(["7", "8", "9", "4", "5", "6", "1", "2", "3", "Vider", "0", "⌫"]):
            b = QPushButton(t)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setMinimumSize(110, 64)
            if t not in ("Vider",):
                b.setStyleSheet("font-size: 24px;")
            b.clicked.connect(lambda _c=False, t=t: self._touche(t))
            pave.addWidget(b, k // 3, k % 3)
        lay.addLayout(pave)
        boutons = QHBoxLayout()
        boutons.addStretch(1)
        b_annuler = QPushButton("Annuler")
        self.b_ok = QPushButton("OK")
        for b in (b_annuler, self.b_ok):
            b.setMinimumSize(150, 56)
        b_annuler.clicked.connect(self.reject)
        self.b_ok.clicked.connect(self.accept)
        self.b_ok.setEnabled(False)
        boutons.addWidget(b_annuler)
        boutons.addWidget(self.b_ok)
        lay.addLayout(boutons)

    def _touche(self, t: str) -> None:
        texte = self.champ.text()
        if t == "⌫":
            texte = texte[:-1]
        elif t == "Vider":
            texte = ""
        elif len(texte) < 4:
            texte += t
        self.champ.setText(texte)
        self.numero = int(texte) if texte else 0
        trouve = self._chercher(self.numero) if self.numero else ""
        self.lbl_objet.setText(trouve or ("Pas dans la liste (objets jusqu'à la magnitude 12)" if texte else " "))
        self.b_ok.setEnabled(bool(trouve))


class AddDeviceDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Ajouter un peripherique")
        # Thème appliqué globalement via QApplication.setStyleSheet (Windows 95 gris ou rouge)
        self.setMinimumSize(520, 300)
        
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        
        lay.addWidget(QLabel("Nom du role (ex: STATION_METEO, FOCUS_2) :"))
        self.txt_role = QLineEdit()
        self.txt_role.setPlaceholderText("STATION_METEO")
        lay.addWidget(self.txt_role)
        
        lay.addWidget(QLabel("Categorie INDI associee :"))
        self.cb_category = QComboBox()
        # Doit correspondre exactement aux clés de _all_categories (accents compris)
        self.cb_category.addItems([
            "--- MONTURES (Télescopes) ---",
            "--- CAMERAS (CCD / Guidage) ---",
            "--- MISES AU POINT (Focus) ---",
            "--- DOMES & AUTRES ---",
            "--- SPECTROSCOPIE (Shelyak) ---"
        ])
        lay.addWidget(self.cb_category)
        
        row = QHBoxLayout()
        self.btn_ok = QPushButton("Ajouter")
        self.btn_ok.clicked.connect(self.accept)
        self.btn_cancel = QPushButton("Annuler")
        self.btn_cancel.clicked.connect(self.reject)
        row.addWidget(self.btn_ok)
        row.addWidget(self.btn_cancel)
        lay.addLayout(row)

# Posé quand le préchauffage des planètes est fini (réussi ou non)
PRECHAUFFAGE_FINI = threading.Event()


def _prechauffer_planetes() -> None:
    try:
        position_planete("Saturne", 45.0, 5.0)
    except Exception as exc:
        logging.getLogger(__name__).debug("Préchauffage des planètes : %s", exc)
    finally:
        PRECHAUFFAGE_FINI.set()


# Présent pendant une connexion automatique : s'il reste au démarrage suivant, la connexion
# n'a pas abouti (redémarrage de la machine) et on ne la relance pas toute seule.
DRAPEAU_CONNEXION_AUTO = Path.home() / ".spectrolab" / "connexion_auto_en_cours"


def _ecrire_sur_disque(chemin: Path, texte: str) -> None:
    """Écrit un petit fichier et attend qu'il soit vraiment sur la carte (fichier + dossier).
    Sans ça, ext4 garde l'écriture en mémoire quelques secondes : si la Pi plante juste après
    (ouverture du port du Teensy, 2026-12-13), le drapeau est perdu et la Pi recommence en boucle."""
    chemin.parent.mkdir(parents=True, exist_ok=True)
    with open(chemin, "w", encoding="utf-8") as f:
        f.write(texte)
        f.flush()
        os.fsync(f.fileno())
    try:
        dossier = os.open(chemin.parent, os.O_RDONLY)
    except OSError:
        return          # Windows : pas de fsync sur un dossier
    try:
        os.fsync(dossier)
    finally:
        os.close(dossier)

# Connexion toute seule : seulement quand la machine a fini de démarrer (au repos ≈ 4 % de calcul
# sur la Pi 3). Ça ne suffit pas à éviter les plantages de la Pi 3 à l'ouverture du port du Teensy
# (2026-12-13 : ils arrivent aussi machine au calme) : c'est le drapeau, écrit sur le disque avant
# la connexion, qui empêche la Pi de recommencer en boucle.
CONNEXION_AUTO_CPU_MAX = 0.15       # part du calcul de la machine (tous cœurs) en dessous de laquelle elle est au calme
CONNEXION_AUTO_CALME_S = 3          # secondes de calme d'affilée avant de connecter
CONNEXION_AUTO_ATTENTE_MAX_S = 120  # au-delà, on connecte quand même


def _temps_cpu() -> Optional[Tuple[int, int]]:
    """(temps occupé, temps total) de la machine depuis son démarrage, lus dans /proc/stat.
    None hors Linux."""
    try:
        with open("/proc/stat", encoding="ascii") as f:
            v = [int(x) for x in f.readline().split()[1:]]
    except (OSError, ValueError):
        return None
    if len(v) < 4:
        return None
    repos = v[3] + (v[4] if len(v) > 4 else 0)   # idle + iowait
    return sum(v) - repos, sum(v)

NOMS_DISCIPLINE = {"spectro": "Spectro", "astrophoto": "Astrophoto", "photometry": "Photométrie"}


class AstroModeSelectorDialog(QDialog):
    def __init__(self, parent=None, last_mode: Optional[str] = None):
        super().__init__(parent)
        self._last_mode = last_mode
        self.setWindowTitle("AstroBox - Que voulez-vous faire ?")
        self.setModal(True)
        self.setMinimumSize(620, 460)
        # Thème appliqué globalement via QApplication.setStyleSheet (Windows 95 gris ou rouge)
        
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(15)
        
        lbl_title = QLabel("AstroBox")
        # Couleur héritée du thème global (lisible en gris comme en vision nocturne)
        lbl_title.setStyleSheet("font-size: 26px; font-weight: bold;")
        lbl_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(lbl_title)

        lbl_sub = QLabel("Que voulez-vous faire cette nuit ?")
        lbl_sub.setStyleSheet("font-size: 17px; font-weight: bold;")
        lbl_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(lbl_sub)
        
        self.btn_astrophoto = QPushButton("Astrophoto (photos du ciel)")
        self.btn_astrophoto.setStyleSheet("padding: 16px; font-size: 18px; font-weight: bold;")
        
        self.btn_spectro = QPushButton("Spectro (spectres, avec la fente)")
        self.btn_spectro.setStyleSheet("padding: 16px; font-size: 18px; font-weight: bold;")
        
        self.btn_photometry = QPushButton("Photométrie (exoplanètes, étoiles variables)")
        self.btn_photometry.setStyleSheet("padding: 16px; font-size: 18px; font-weight: bold;")
        
        lay.addWidget(self.btn_spectro)
        lay.addWidget(self.btn_astrophoto)
        lay.addWidget(self.btn_photometry)
        btn_annuler = QPushButton("Annuler")
        btn_annuler.setMinimumHeight(56)
        btn_annuler.clicked.connect(self.reject)
        lay.addStretch(1)
        lay.addWidget(btn_annuler)
        
        self.selected_mode = None
        self.btn_astrophoto.clicked.connect(lambda: self._select("astrophoto"))
        self.btn_spectro.clicked.connect(lambda: self._select("spectro"))
        self.btn_photometry.clicked.connect(lambda: self._select("photometry"))

        # Marquer le dernier mode utilisé et lui donner le focus (Entrée = relancer pareil)
        buttons = {
            "astrophoto": self.btn_astrophoto,
            "spectro": self.btn_spectro,
            "photometry": self.btn_photometry,
        }
        btn_last = buttons.get(self._last_mode or "")
        if btn_last is not None:
            btn_last.setText(btn_last.text() + "   (en cours)")
            btn_last.setFocus()
            btn_last.setDefault(True)

    def _select(self, mode):
        self.selected_mode = mode
        self.accept()

class MajWorker(QThread):
    """Recherche ou installation d'une mise à jour, hors du fil de l'interface."""
    verifie = pyqtSignal(str, str, str)     # étiquette ('' si aucune), nouveautés, erreur
    progres = pyqtSignal(int, int)          # octets reçus, total (0 si inconnu)
    etape = pyqtSignal(str)                 # "verification", puis "installation"
    installe = pyqtSignal(str, str)         # version installée, erreur

    def __init__(self, action: str, tag: str = "", parent=None) -> None:
        super().__init__(parent)
        self.action = action
        self.tag = tag

    def run(self) -> None:
        if self.action == "verifier":
            try:
                tag = mise_a_jour.derniere_version() or ""
                notes = ""
                if tag and mise_a_jour.plus_recente(tag, mise_a_jour.version_locale()):
                    notes = mise_a_jour.notes_version(tag)
                self.verifie.emit(tag, notes, "")
            except Exception as e:      # pas d'Internet, GitHub injoignable…
                self.verifie.emit("", "", str(e))
            return
        try:
            version = mise_a_jour.installer(self.tag, progres=lambda r, t: self.progres.emit(r, t),
                                            etape=self.etape.emit)
            self.installe.emit(version, "")
        except mise_a_jour.ErreurMaj as e:
            self.installe.emit("", str(e))
        except Exception as e:
            self.installe.emit("", f"Erreur inattendue : {e}")


class LinuxWorker(QThread):
    """Mises à jour de Linux (apt-get, par la commande installée une fois avec le mot de passe)."""
    verifie = pyqtSignal(str, object, bool, str)   # état, paquets, redémarrage demandé, erreur
    ligne = pyqtSignal(str)
    progres = pyqtSignal(int, int)
    installe = pyqtSignal(bool, str)               # redémarrage demandé, erreur

    def __init__(self, action: str, total: int = 0, parent=None) -> None:
        super().__init__(parent)
        self.action = action
        self.total = total

    def run(self) -> None:
        try:
            if self.action == "installer":
                redem = mise_a_jour.installer_systeme(self.total, ligne=self.ligne.emit,
                                                      progres=self.progres.emit)
                self.installe.emit(redem, "")
                return
            etat = mise_a_jour.etat_systeme()
            if etat != "pret":
                self.verifie.emit(etat, [], False, "")
                return
            paquets, redem = mise_a_jour.verifier_systeme()
            self.verifie.emit("pret", paquets, redem, "")
        except mise_a_jour.ErreurMaj as e:
            if self.action == "installer":
                self.installe.emit(False, str(e))
            else:
                self.verifie.emit("erreur", [], False, str(e))
        except Exception as e:
            if self.action == "installer":
                self.installe.emit(False, f"Erreur inattendue : {e}")
            else:
                self.verifie.emit("erreur", [], False, f"Erreur inattendue : {e}")


class SpectroBox(QMainWindow):
    """Fenêtre principale — orchestre backend, threads et widgets."""

    DEVICE_ROLES = [
        ("MONTURE", "Telescope Simulator"),
        ("VISEUR",  "CCD Simulator"),
        ("GUIDE",   "CCD Simulator"),
        ("SCIENCE", "CCD Simulator"),
        ("FOCUS",   "Focuser Simulator"),
        ("DOME",    "indi_simulator_dome"),
        ("SPECTRO", "indi_shelyak_spectro"),
    ]
    SPECTRUM_WIDTH_PX = 800

    def __init__(self, selected_mode: str = "spectro") -> None:
        super().__init__()
        self.obs_mode = selected_mode
        self.latest_astrophoto_img: Optional[np.ndarray] = None
        self.latest_photo_img: Optional[np.ndarray] = None
        self.lightcurve_data: List[float] = []
        self.photo_target: Optional[Tuple[float, float]] = None
        self.photo_comp: Optional[Tuple[float, float]] = None
        self.photometry_selection_mode: Optional[str] = None
        self.photo_sequence_timer: Optional[QTimer] = None
        self.ap_sequence_timer: Optional[QTimer] = None
        self.ap_sequence_count = 0
        
        # Configure roles dynamically based on mode
        if self.obs_mode == "spectro":
            self.DEVICE_ROLES = [
                ("MONTURE", "Telescope Simulator"),
                ("VISEUR",  "CCD Simulator"),
                ("GUIDE",   "CCD Simulator"),
                ("SCIENCE", "CCD Simulator"),
                ("FOCUS",   "Focuser Simulator"),
                ("DOME",    "indi_simulator_dome"),
                ("SPECTRO", "indi_shelyak_spectro"),
            ]
        else:
            self.DEVICE_ROLES = [
                ("MONTURE", "Telescope Simulator"),
                ("VISEUR",  "CCD Simulator"),
                ("GUIDE",   "CCD Simulator"),
                ("SCIENCE", "CCD Simulator"),
                ("FOCUS",   "Focuser Simulator"),
                ("DOME",    "indi_simulator_dome"),
            ]
            
        self.setWindowTitle(f"{APP_NAME} V{APP_VERSION} - Mode {self.obs_mode.upper()}")
        # Pas plus grand que l'écran : sur un petit écran tactile, la fenêtre déborderait
        scr = QApplication.primaryScreen()
        if scr is not None:
            g = scr.availableGeometry()
            self.setMinimumSize(min(1650, g.width()), min(1020, g.height()))
        else:
            self.setMinimumSize(1650, 1020)
        # Thème appliqué globalement via QApplication.setStyleSheet (Windows 95 gris ou rouge)

        # --- Backend --------------------------------------------------
        self.server = IndiServerManager()
        self.client = MasterIndiClient()
        atexit.register(self.server.stop)
        atexit.register(self.client.disconnect)
        atexit.register(pi_hw.cleanup)

        self.guider: Optional[GuiderWorker] = None
        self.autofocus: Optional[AutofocusWorker] = None
        self.sequence: Optional[SequenceWorker] = None
        self._slit_worker: Optional[SlitDetectorWorker] = None

        # --- État -----------------------------------------------------
        self.pid_config = PIDConfig()
        self.guide_calib = GuideCalibration()
        # Matériel réel : étalonnage du guidage gardé d'une séance à l'autre, fente posée à la main
        self._etalonnage: Optional[EtalonnageGuidage] = None
        self._fente_manuelle: Optional[Slit] = None
        self._capture_worker: Optional[CaptureWorker] = None
        self.wl_axis: Optional[np.ndarray] = None
        self.dark_frame: Optional[np.ndarray] = None   # pour soustraction
        self.latest_spectrum_2d: Optional[np.ndarray] = None
        self.latest_finder_img: Optional[np.ndarray] = None
        self._spectrum_ready = False
        self._drift_history_x: Deque[float] = deque(maxlen=120)
        self._drift_history_y: Deque[float] = deque(maxlen=120)
        self._drift_history_rms: Deque[float] = deque(maxlen=120)
        # Initialisés ici pour éviter tout AttributeError avant le premier guidage
        self._slit_cx: float = 0.0
        self._slit_cy: float = 0.0

        # --- État Dôme ---
        self.dome_sync_enabled = False
        self.dome_azimuth = 0.0          # Azimut actuel du dôme en degrés
        self.dome_target_azimuth = 0.0   # Azimut cible du dôme en degrés
        self.dome_shutter_open = False   # Cimier ouvert ou fermé
        self.dome_shutter_state = "Closed" # "Closed", "Open", "Opening", "Closing"
        self.dome_shutter_progress = 0   # 0 à 100
        self.dome_lat = 45.0             # Latitude par défaut
        self.dome_lon = 5.0              # Longitude par défaut
        self.dome_deadband = 2.0         # Seuil de tolérance par défaut
        self.dome_update_sec = 5.0       # Fréquence de calcul par défaut
        self.last_dome_update = 0.0      # Timestamp de la dernière mise à jour
        self.is_dome_slewing = False     # En cours de rotation

        # --- Persistance ---------------------------------------------
        self.settings = QSettings(APP_NAME, f"V{APP_VERSION}")
        # Connexion toute seule en attente de la fin du démarrage (voir _connexion_auto)
        self._attente_auto: Optional[QTimer] = None

        # --- UI ------------------------------------------------------
        self._build_ui()
        self._listes_tactiles()
        # Le premier calcul de position d'une planète prend ~6 s sur la Pi (chargement d'astropy) :
        # on le fait en arrière-plan après le démarrage, pour que le choix d'une planète soit immédiat.
        QTimer.singleShot(8000, lambda: threading.Thread(target=_prechauffer_planetes, daemon=True).start())
        self._install_shortcuts()
        self._load_settings()
        self._maj_liste_profils()
        self.upd_coords()
        self._on_mode_toggled()
        # Appliquer la visibilité des onglets et la bonne page Science dès le lancement
        self.update_tab_visibilities()
        # Thème : Windows 95 gris (Blanc) ou rouge (vision nocturne)
        saved_theme = str(self.settings.value("ui/theme", "blanc"))
        if saved_theme in ("rouge", "red", "night"):
            saved_theme = "rouge"
        else:
            saved_theme = "blanc"
        self._apply_theme(saved_theme)
        # Mise à jour : recherche discrète quelques secondes après le démarrage
        QTimer.singleShot(8000, lambda: self._verifier_maj(silencieux=True))
        QTimer.singleShot(1500, self._signaler_maj_annulee)

    # =======================================================================
    # CONSTRUCTION DE L'INTERFACE
    # =======================================================================

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(6, 6, 6, 6)
        main_layout.setSpacing(6)

        # Indicateurs de télémétrie (barre supérieure)
        self.lbl_rms = QLabel("RMS: —")
        self.lbl_fwhm = QLabel("FWHM: —")
        self.lbl_pid = QLabel("Réaction : —")
        self.lbl_slit = QLabel("Fente: —")
        for w in (self.lbl_rms, self.lbl_fwhm, self.lbl_pid, self.lbl_slit):
            w.setObjectName("TelemetryPill")
        if self.obs_mode != "spectro":
            self.lbl_pid.setVisible(False)
            self.lbl_slit.setVisible(False)

        # Construire le panneau gauche d'abord (initialise self.btn_mode, self.devices, etc.)
        self.left_dock = self._build_left_panel()

        # ── 1. BARRE SUPÉRIEURE ──────────────────────────────────────────────
        header_widget = QWidget()
        header_widget.setObjectName("AsiairHeader")
        header_widget.setFixedHeight(66)
        top_bar = QHBoxLayout(header_widget)
        top_bar.setContentsMargins(8, 4, 8, 4)
        top_bar.setSpacing(8)

        # Bouton repli/dépli du panneau latéral gauche
        self.btn_toggle_dock = QPushButton("Panneau")
        self.btn_toggle_dock.setCheckable(True)
        self.btn_toggle_dock.setChecked(True)
        self.btn_toggle_dock.setToolTip("Afficher ou masquer le panneau latéral gauche")
        self.btn_toggle_dock.clicked.connect(
            lambda checked: self.left_dock.setVisible(checked)
        )

        self.lbl_title = QLabel(f"{APP_NAME}")

        # Bascule de thème : uniquement Blanc ou Rouge
        self.btn_theme = QPushButton()
        self.btn_theme.setToolTip("Basculer entre le mode Blanc (Windows 95 gris) et le mode Rouge (vision nocturne)")
        self.btn_theme.clicked.connect(self._toggle_theme)

        # Mise à jour par Internet (versions publiées sur GitHub)
        self.btn_maj = QPushButton("Mise à jour")
        self.btn_maj.setToolTip(f"Version installée : {mise_a_jour.version_locale()}. "
                                "Chercher une nouvelle version sur Internet.")
        self.btn_maj.clicked.connect(self._on_maj_clicked)
        self._maj_tag = ""
        self._maj_notes = ""
        self._maj_worker = None
        self._linux_worker = None
        self._linux_paquets: list = []

        # Discipline : spectro, astrophoto ou photométrie (l'appli redémarre dans la nouvelle)
        self.btn_discipline = QPushButton(NOMS_DISCIPLINE.get(self.obs_mode, "Spectro"))
        self.btn_discipline.setToolTip("Changer de discipline : spectro, astrophoto ou photométrie")
        self.btn_discipline.clicked.connect(self._changer_discipline)

        # Boutons système
        self.btn_reboot = QPushButton("Redémarrer")
        self.btn_reboot.clicked.connect(self._confirm_reboot)

        self.btn_shutdown = QPushButton("Éteindre")
        self.btn_shutdown.clicked.connect(self._confirm_shutdown)

        top_bar.addWidget(self.btn_toggle_dock)
        top_bar.addWidget(self.lbl_title)
        top_bar.addSpacing(8)
        top_bar.addWidget(self.lbl_rms)
        top_bar.addWidget(self.lbl_fwhm)
        top_bar.addWidget(self.lbl_slit)
        top_bar.addWidget(self.lbl_pid)
        top_bar.addStretch()
        top_bar.addWidget(self.btn_discipline)
        top_bar.addWidget(self.btn_mode)
        top_bar.addWidget(self.btn_theme)
        top_bar.addWidget(self.btn_maj)
        top_bar.addWidget(self.btn_reboot)
        top_bar.addWidget(self.btn_shutdown)
        main_layout.addWidget(header_widget)

        # ── 2. CORPS PRINCIPAL : PANNEAU GAUCHE + VUE CENTRALE + RAIL DROIT ──
        body_layout = QHBoxLayout()
        body_layout.setSpacing(6)
        body_layout.addWidget(self.left_dock)

        center_col = QVBoxLayout()
        center_col.setSpacing(4)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_tab_finder(), "Viseur")
        self.tabs.addTab(self._build_tab_guiding(), "Autoguidage")
        self.tabs.addTab(self._build_tab_science(), "Science")
        self.tabs.addTab(self._build_tab_vcurve(), "V-Curve")
        self.tabs.addTab(self._build_tab_dome(), "Dôme")
        self.tabs.addTab(self._build_tab_spectro(), "Spectro")
        center_col.addWidget(self.tabs)
        # Message à la place des onglets quand aucun appareil à images n'est coché
        self.lbl_centre_vide = QLabel()
        self.lbl_centre_vide.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_centre_vide.setWordWrap(True)
        self.lbl_centre_vide.setStyleSheet("font-size: 22px; font-weight: bold;")
        self.lbl_centre_vide.setVisible(False)
        center_col.addWidget(self.lbl_centre_vide, 1)
        body_layout.addLayout(center_col, 1)

        # Rail vertical droit (contrôles d'acquisition)
        self.right_rail = self._build_right_rail()
        body_layout.addWidget(self.right_rail)
        main_layout.addLayout(body_layout, 1)

        # Status bar
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.lbl_status = QLabel("Prêt")
        self.status_bar.addWidget(self.lbl_status, 1)
        self.lbl_weather = QLabel("")
        self.status_bar.addPermanentWidget(self.lbl_weather)
        self.lbl_time = QLabel("")
        self.status_bar.addPermanentWidget(self.lbl_time)
        self._clock = QTimer(self)
        self._clock.timeout.connect(self._update_clock)
        self._clock.start(1000)

        # Widget de calibration
        self.cal_widget = CalibrationWidget(spectrum_width=self.SPECTRUM_WIDTH_PX)
        self.cal_widget.wavelength_updated.connect(self._apply_calibration)

        self._install_tooltips()

    def _install_tooltips(self) -> None:
        """Rend découvrables les raccourcis et le rôle des commandes clés."""
        self.btn_go.setToolTip("GoTo, reconnaissance du champ, étoile mise sur la fente, guidage et poses du "
                               "spectre. Sans caméra de guidage : GoTo seulement (Ctrl+G)")
        self.btn_stop.setToolTip("Arrêter séquence, guidage et autofocus (Échap)")
        self.btn_af.setToolTip("Autofocus par balayage + fit parabolique (Ctrl+F)")
        self.btn_mode.setToolTip(
            "Simulation : images NASA/DSS, aucun matériel requis.\n"
            "Matériel réel : nécessite un serveur INDI et des équipements connectés."
        )
        self.cb_sync_mounts.setToolTip(
            "Cochée : le GoTo et les corrections de guidage vont à toutes les montures cochées "
            "dans l'onglet Matériel, pas seulement à celle choisie (case visible avec 2 montures ou plus)"
        )
        self.spin_stack.setToolTip("Nombre d'images empilées (médiane) pour réduire le bruit")
        self.btn_reboot.setToolTip("Redémarrer la machine (demande confirmation)")
        self.btn_shutdown.setToolTip("Éteindre la machine (demande confirmation)")
        self.btn_detect_slit.setToolTip(
            "Détecte automatiquement la fente du spectro sur l'image du viseur (F11 : plein écran)"
        )

    # -----------------------------------------------------------------------
    # PANNEAU GAUCHE & RAIL DROIT
    # -----------------------------------------------------------------------

    def _build_left_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("AsiairLeftDock")
        panel.setFixedWidth(560)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        # Barre de navigation segmentée du panneau gauche
        nav_row = QHBoxLayout()
        nav_row.setSpacing(4)
        self.btn_dock_mission = QPushButton("Mission")
        self.btn_dock_hw = QPushButton("Matériel")
        self.btn_dock_logs = QPushButton("Journal")
        self.dock_btn_group = QButtonGroup(self)
        self.dock_btn_group.setExclusive(True)
        for idx, b in enumerate((self.btn_dock_mission, self.btn_dock_hw, self.btn_dock_logs)):
            b.setObjectName("DockNavBtn")
            b.setCheckable(True)
            self.dock_btn_group.addButton(b, idx)
            nav_row.addWidget(b)
        self.btn_dock_mission.setChecked(True)
        lay.addLayout(nav_row)

        self.left_dock_stack = QStackedWidget()

        # Page 0 : Mission (Séquence GOTO + Focus + PID)
        page_mission = QWidget()
        lay_mission = QVBoxLayout(page_mission)
        lay_mission.setContentsMargins(0, 0, 0, 0)
        lay_mission.setSpacing(6)
        grp_seq = self._group_sequence()
        grp_foc = self._group_focus()
        self.grp_pid = self._group_pid()
        if self.obs_mode != "spectro":
            self.grp_pid.setVisible(False)
        lay_mission.addWidget(grp_seq)
        lay_mission.addWidget(grp_foc)
        lay_mission.addWidget(self.grp_pid)
        lay_mission.addStretch()

        # Page 1 : Connexion Matériel INDI
        page_hw = QWidget()
        lay_hw = QVBoxLayout(page_hw)
        lay_hw.setContentsMargins(0, 0, 0, 0)
        lay_hw.setSpacing(6)
        grp_hw = self._group_hardware()
        lay_hw.addWidget(self._group_profils())
        lay_hw.addWidget(grp_hw)
        lay_hw.addStretch()

        # Page 2 : Journal Système
        page_logs = QWidget()
        lay_logs = QVBoxLayout(page_logs)
        lay_logs.setContentsMargins(0, 0, 0, 0)
        lay_logs.setSpacing(6)
        lay_logs.addWidget(self._group_logs())

        def defilante(page: QWidget) -> QScrollArea:
            # Écran tactile : si une page dépasse, elle défile (grosse barre à droite)
            zone = QScrollArea()
            zone.setWidget(page)
            zone.setWidgetResizable(True)
            zone.setFrameShape(QScrollArea.Shape.NoFrame)
            zone.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            return zone

        self.left_dock_stack.addWidget(defilante(page_mission))
        self.left_dock_stack.addWidget(defilante(page_hw))
        self.left_dock_stack.addWidget(page_logs)
        self.dock_btn_group.idClicked.connect(self.left_dock_stack.setCurrentIndex)
        lay.addWidget(self.left_dock_stack, 1)

        # Barres de progression toujours visibles en bas du panneau gauche
        lay.addWidget(self.prog_seq)
        lay.addWidget(self.prog_pose)
        return panel

    def _build_right_rail(self) -> QWidget:
        """Rail vertical droit d'acquisition : Pose, Stack, Déclencheur, Arrêt et raccourcis."""
        rail = QWidget()
        rail.setObjectName("AsiairRightRail")
        rail.setFixedWidth(200)
        lay = QVBoxLayout(rail)
        lay.setContentsMargins(8, 10, 8, 10)
        lay.setSpacing(8)

        lbl_cam = QLabel("ACQUISITION")
        lbl_cam.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_cam.setStyleSheet("font-weight: bold;")
        lay.addWidget(lbl_cam)

        lbl_exp = QLabel("Pose (s)")
        lbl_exp.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(lbl_exp)
        lay.addWidget(self.spin_pose)

        lbl_stk = QLabel("Stack")
        lbl_stk.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(lbl_stk)
        lay.addWidget(self.spin_stack)
        self._rail_spectro = [lbl_cam, lbl_exp, self.spin_pose, lbl_stk, self.spin_stack]

        lay.addSpacing(4)

        # Bouton déclencheur principal
        self.btn_go.setObjectName("ShutterGoBtn")
        self.btn_go.setText("LANCER")
        self.btn_go.setMinimumHeight(100)
        lay.addWidget(self.btn_go)

        # Bouton d'arrêt
        self.btn_stop.setObjectName("ShutterStopBtn")
        self.btn_stop.setText("ARRÊT")
        self.btn_stop.setMinimumHeight(80)
        lay.addWidget(self.btn_stop)

        lay.addStretch(1)

        # Accès rapides latéraux
        lbl_quick = QLabel("OUTILS")
        lbl_quick.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_quick.setStyleSheet("font-weight: bold;")
        lay.addWidget(lbl_quick)

        btn_quick_slit = QPushButton("Fente")
        btn_quick_slit.setToolTip("Détecter automatiquement la fente sur l'image du viseur")
        btn_quick_slit.clicked.connect(self._detect_slit)
        btn_quick_slit.setMinimumHeight(56)
        lay.addWidget(btn_quick_slit)

        btn_quick_af = QPushButton("Autofocus")
        btn_quick_af.setToolTip("Lancer l'autofocus parabolique (Ctrl+F)")
        btn_quick_af.clicked.connect(self.run_autofocus)
        btn_quick_af.setMinimumHeight(56)
        lay.addWidget(btn_quick_af)

        btn_quick_cal = QPushButton("Calib. λ")
        btn_quick_cal.setToolTip("Ouvrir l'outil de calibration spectrale")
        btn_quick_cal.clicked.connect(self._open_calibration)
        btn_quick_cal.setMinimumHeight(56)
        lay.addWidget(btn_quick_cal)
        self._rail_spectro += [btn_quick_slit, btn_quick_cal]
        if self.obs_mode != "spectro":
            for w_ in self._rail_spectro:
                w_.setVisible(False)

        return rail

    # =======================================================================
    # PROFILS DE MATÉRIEL
    # =======================================================================

    def _group_profils(self) -> QGroupBox:
        box = QGroupBox("PROFIL DU MATÉRIEL")
        lay = QVBoxLayout(box)
        lay.setSpacing(6)
        self.cb_profil = QComboBox()
        self.cb_profil.setToolTip("Choisir un profil : le matériel est réglé et connecté tout seul")
        self.cb_profil.activated.connect(lambda _i: self._choisir_profil(self.cb_profil.currentText()))
        lay.addWidget(self.cb_profil)
        boutons = QHBoxLayout()
        self.btn_profil_nouveau = QPushButton("Nouveau")
        self.btn_profil_nouveau.setToolTip("Créer un profil avec le matériel réglé en dessous")
        self.btn_profil_enreg = QPushButton("Enregistrer")
        self.btn_profil_enreg.setToolTip("Garder dans ce profil le matériel réglé en dessous")
        self.btn_profil_renommer = QPushButton("Renommer")
        self.btn_profil_suppr = QPushButton("Supprimer")
        self.btn_profil_nouveau.clicked.connect(self._nouveau_profil)
        self.btn_profil_enreg.clicked.connect(self._enregistrer_profil)
        self.btn_profil_renommer.clicked.connect(self._renommer_profil)
        self.btn_profil_suppr.clicked.connect(self._supprimer_profil)
        for b in (self.btn_profil_nouveau, self.btn_profil_enreg, self.btn_profil_renommer, self.btn_profil_suppr):
            boutons.addWidget(b)
        lay.addLayout(boutons)
        self.chk_profil_auto = QCheckBox("Connecter tout seul au démarrage")
        self.chk_profil_auto.setToolTip("À l'allumage, le serveur INDI démarre et tout le matériel "
                                        "de ce profil se connecte sans rien toucher")
        self.chk_profil_auto.toggled.connect(self._profil_auto_change)
        lay.addWidget(self.chk_profil_auto)
        return box

    def _profils(self) -> Dict[str, Dict]:
        try:
            d = json.loads(str(self.settings.value("profils", "{}")))
            return {str(k): v for k, v in d.items() if isinstance(v, dict)}
        except (ValueError, TypeError, AttributeError):
            return {}

    def _ecrire_profils(self, profils: Dict[str, Dict]) -> None:
        self.settings.setValue("profils", json.dumps(profils, ensure_ascii=False))
        self.settings.sync()

    def _profil_actuel(self) -> str:
        nom = str(self.settings.value(f"profil/{self.obs_mode}", "") or "")
        return nom if nom in self._profils() else ""

    def _materiel_actuel(self) -> Dict[str, Dict]:
        return {role: {"active": d["active"].isChecked(),
                       "driver": self._combo_driver_binary(d["driver"]),
                       "device": d["device"].currentText().strip(),
                       "categorie": d.get("category", "")}
                for role, d in self.devices.items()}

    def _maj_liste_profils(self) -> None:
        profils = self._profils()
        actuel = self._profil_actuel()
        self.cb_profil.blockSignals(True)
        self.cb_profil.clear()
        if not profils:
            self.cb_profil.addItem("(aucun profil : régler le matériel, puis Nouveau)")
            self.cb_profil.model().item(0).setEnabled(False)
        else:
            self.cb_profil.addItems(sorted(profils, key=str.lower))
            if actuel:
                self.cb_profil.setCurrentText(actuel)
            else:
                self.cb_profil.setCurrentIndex(-1)
                self.cb_profil.setPlaceholderText("(choisir un profil)")
        self.cb_profil.blockSignals(False)
        for b in (self.btn_profil_enreg, self.btn_profil_renommer, self.btn_profil_suppr):
            b.setEnabled(bool(actuel))
        self.chk_profil_auto.blockSignals(True)
        self.chk_profil_auto.setChecked(bool(actuel and profils[actuel].get("auto")))
        self.chk_profil_auto.setEnabled(bool(actuel))
        self.chk_profil_auto.blockSignals(False)

    def _appliquer_materiel(self, materiel: Dict[str, Dict]) -> None:
        """Règle les lignes du matériel comme dans le profil."""
        for role, m in materiel.items():
            if role not in self.devices:
                if role == "SPECTRO" or not m.get("categorie"):
                    continue          # le spectrographe n'existe qu'en spectro
                self._add_device_row(role, str(m["categorie"]))
        for role, d in self.devices.items():
            m = materiel.get(role)
            if m is None:
                d["active"].setChecked(False)
                continue
            d["active"].setChecked(bool(m.get("active")))
            drv = str(m.get("driver", ""))
            if drv:
                i = d["driver"].findData(drv)
                if i >= 0:
                    d["driver"].setCurrentIndex(i)
                else:
                    d["driver"].setCurrentText(drv)
            if m.get("device"):
                d["device"].setCurrentText(str(m["device"]))
        self._update_multi_device_selectors()
        self.update_tab_visibilities()
        self._noms_par_le_debut()

    def _choisir_profil(self, nom: str) -> None:
        profils = self._profils()
        if nom not in profils:
            return
        if any(t is not None and t.isRunning() for t in (self.sequence, self.guider, self.autofocus)):
            QMessageBox.information(self, "Profil", "Une séquence, un guidage ou un autofocus est en cours : "
                                    "appuyer d'abord sur ARRÊT.")
            self._maj_liste_profils()
            return
        self.settings.setValue(f"profil/{self.obs_mode}", nom)
        self._appliquer_materiel(profils[nom].get("materiel", {}))
        self._save_settings()
        self._maj_liste_profils()
        self._log(f" Profil « {nom} » choisi")
        if self.mode() is AppMode.HARDWARE:
            self._log(f" Profil « {nom} » : connexion de tout le matériel")
            self._connect_devices()

    def _nom_propose(self) -> str:
        noms = [self._device_actif(r) for r in ("MONTURE", "SCIENCE", "GUIDE")]
        nom = " + ".join(n for n in noms if n)[:40] or "Mon matériel"
        base, k = nom, 2
        while nom in self._profils():
            nom = f"{base} {k}"
            k += 1
        return nom

    def _demander_nom(self, titre: str, texte: str) -> str:
        dlg = SaisieTexte(self, titre, texte)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return ""
        return dlg.texte()

    def _nouveau_profil(self) -> None:
        nom = self._demander_nom("Nom du nouveau profil", self._nom_propose())
        if not nom:
            return
        profils = self._profils()
        if nom in profils:
            QMessageBox.warning(self, "Profil", f"Un profil « {nom} » existe déjà : choisir un autre nom.")
            return
        profils[nom] = {"materiel": self._materiel_actuel(), "auto": False}
        self._ecrire_profils(profils)
        self.settings.setValue(f"profil/{self.obs_mode}", nom)
        self._maj_liste_profils()
        self._log(f" Profil « {nom} » créé avec le matériel réglé")

    def _enregistrer_profil(self) -> None:
        nom = self._profil_actuel()
        if not nom:
            return
        profils = self._profils()
        profils[nom]["materiel"] = self._materiel_actuel()
        self._ecrire_profils(profils)
        self._log(f" Profil « {nom} » enregistré avec le matériel réglé")
        self.statusBar().showMessage(f"Profil « {nom} » enregistré", 5000)

    def _renommer_profil(self) -> None:
        ancien = self._profil_actuel()
        if not ancien:
            return
        nom = self._demander_nom("Nouveau nom du profil", ancien)
        if not nom or nom == ancien:
            return
        profils = self._profils()
        if nom in profils:
            QMessageBox.warning(self, "Profil", f"Un profil « {nom} » existe déjà : choisir un autre nom.")
            return
        profils[nom] = profils.pop(ancien)
        self._ecrire_profils(profils)
        for mode in ("spectro", "astrophoto", "photometry"):   # les disciplines qui l'utilisaient le gardent
            if self.settings.value(f"profil/{mode}") == ancien:
                self.settings.setValue(f"profil/{mode}", nom)
        self._maj_liste_profils()
        self._log(f" Profil « {ancien} » renommé en « {nom} »")

    def _supprimer_profil(self) -> None:
        nom = self._profil_actuel()
        if not nom:
            return
        rep = QMessageBox.question(self, "Supprimer le profil",
                                   f"Supprimer le profil « {nom} » ?\n\nLe matériel réglé en dessous ne change pas.",
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if rep != QMessageBox.StandardButton.Yes:
            return
        profils = self._profils()
        profils.pop(nom, None)
        self._ecrire_profils(profils)
        self.settings.remove(f"profil/{self.obs_mode}")
        self._maj_liste_profils()
        self._log(f" Profil « {nom} » supprimé")

    def _profil_auto_change(self, coche: bool) -> None:
        nom = self._profil_actuel()
        if not nom:
            return
        profils = self._profils()
        profils[nom]["auto"] = bool(coche)
        self._ecrire_profils(profils)
        self._log(f" Profil « {nom} » : " + ("connexion toute seule au démarrage" if coche
                                              else "connexion à la main (CONNECTER)"))

    def _connexion_auto(self) -> None:
        """Démarrage : profil réglé pour se connecter tout seul → tout le matériel est connecté.
        Si la dernière connexion automatique ne s'est pas finie (redémarrage de la machine pendant
        la connexion, par exemple une alimentation trop faible), on ne recommence pas tout seul."""
        nom = self._profil_actuel()
        if not nom or not self._profils()[nom].get("auto") or self.client.connected:
            return
        if DRAPEAU_CONNEXION_AUTO.exists():
            DRAPEAU_CONNEXION_AUTO.unlink(missing_ok=True)
            self._log(" La dernière connexion automatique ne s'est pas finie (la SpectroBox a peut-être "
                      "redémarré pendant la connexion) : pas de connexion toute seule cette fois. "
                      "Toucher CONNECTER.", logging.WARNING)
            self.statusBar().showMessage("Connexion automatique sautée : toucher CONNECTER (onglet Matériel)")
            return
        if self._attente_auto is not None and self._attente_auto.isActive():
            return
        self._log(f" Profil « {nom} » : le matériel sera connecté dès que la SpectroBox aura fini de démarrer")
        self.statusBar().showMessage("Connexion du matériel dès la fin du démarrage…")
        self._auto_debut = time.monotonic()
        self._auto_calme = 0
        self._auto_cpu = _temps_cpu()
        self._attente_auto = QTimer(self)
        self._attente_auto.setInterval(1000)
        self._attente_auto.timeout.connect(self._attendre_calme_auto)
        self._attente_auto.start()

    def _attendre_calme_auto(self) -> None:
        """Chaque seconde : connecter quand le préchauffage est fini et la machine au calme
        depuis CONNEXION_AUTO_CALME_S secondes (au plus tard après CONNEXION_AUTO_ATTENTE_MAX_S)."""
        if self.client.connected or self.mode() is AppMode.SIMULATION:
            self._attente_auto.stop()
            return
        cpu = _temps_cpu()
        charge = None
        if cpu and self._auto_cpu and cpu[1] > self._auto_cpu[1]:
            charge = (cpu[0] - self._auto_cpu[0]) / (cpu[1] - self._auto_cpu[1])
        self._auto_cpu = cpu
        calme = PRECHAUFFAGE_FINI.is_set() and (charge is None or charge < CONNEXION_AUTO_CPU_MAX)
        self._auto_calme = self._auto_calme + 1 if calme else 0
        attente = time.monotonic() - self._auto_debut
        if self._auto_calme < CONNEXION_AUTO_CALME_S and attente < CONNEXION_AUTO_ATTENTE_MAX_S:
            return
        self._attente_auto.stop()
        if self._auto_calme < CONNEXION_AUTO_CALME_S:
            self._log(f" La SpectroBox est encore occupée après {CONNEXION_AUTO_ATTENTE_MAX_S // 60} min : "
                      "connexion du matériel quand même", logging.WARNING)
        nom = self._profil_actuel()
        try:
            _ecrire_sur_disque(DRAPEAU_CONNEXION_AUTO, time.strftime("%Y-%m-%d %H:%M:%S"))
        except OSError as exc:
            self._log(f" Drapeau de connexion automatique pas écrit : {exc}", logging.WARNING)
        self._log(f" Profil « {nom} » : connexion toute seule de tout le matériel "
                  f"(démarrage fini, {attente:.0f} s d'attente)")
        self._connect_devices()

    def _fin_connexion_auto(self) -> None:
        DRAPEAU_CONNEXION_AUTO.unlink(missing_ok=True)

    def _group_hardware(self) -> QGroupBox:
        box = QGroupBox("1. CONNEXION MATÉRIEL")
        grid = QGridLayout(box)
        grid.setSpacing(4)

        self.btn_mode = QPushButton("MODE SIMULATION")
        self.btn_mode.setCheckable(True)
        # Mode MATÉRIEL RÉEL par défaut (coché = simulation)
        self.btn_mode.setChecked(False)
        self.btn_mode.clicked.connect(self._on_mode_toggled)

        self.btn_srv = QPushButton("SERVEUR INDI")
        self.btn_srv.setCheckable(True)
        self.btn_srv.clicked.connect(self._toggle_server)
        self.btn_con = QPushButton("CONNECTER")
        self.btn_con.clicked.connect(self._connect_devices)
        self.btn_con.setEnabled(False)
        grid.addWidget(self.btn_srv, 0, 0, 1, 2)
        grid.addWidget(self.btn_con, 0, 2, 1, 2)

        self.devices: Dict[str, Dict] = {}
        self._hw_widgets: List[QWidget] = []
        
        try:
            available_drivers = IndiServerManager.list_drivers()
        except Exception:
            available_drivers = []

        popular_drivers = {
            "--- SIMULATEURS (Simulation) ---": [
                "Telescope Simulator",
                "CCD Simulator",
                "Focuser Simulator",
                "indi_simulator_telescope",
                "indi_simulator_ccd",
                "indi_simulator_focus"
            ],
            "--- MONTURES (Télescopes) ---": [
                "indi_eqmod_telescope",
                "indi_onstep_telescope",
                "indi_ap_telescope",
                "indi_lx200ap_telescope",
                "indi_celestron_gps",
                "indi_ioptron_telescope",
                "indi_meade_lx200",
                "indi_skywatcherAltAz_telescope"
            ],
            "--- CAMERAS (CCD / Guidage) ---": [
                "indi_asi_ccd",
                "indi_qhy_ccd",
                "indi_gphoto_ccd",
                "indi_atik_ccd",
                "indi_sbig_ccd"
            ],
            "--- MISES AU POINT (Focus) ---": [
                "indi_asi_focuser",
                "indi_focus_sesto_senso",
                "indi_moonlite_focus",
                "indi_myfocuserpro2_focus"
            ],
            "--- SPECTROSCOPIE (Shelyak) ---": [
                "indi_shelyak_calib",
                "indi_shelyak_guide",
                "indi_shelyak_spectro"
            ],
            "--- DOMES & AUTRES ---": [
                "indi_rolloff_dome",
                "indi_simulator_dome"
            ]
        }

        categories = {
            "--- SIMULATEURS (Simulation) ---": list(popular_drivers["--- SIMULATEURS (Simulation) ---"]),
            "--- MONTURES (Télescopes) ---": list(popular_drivers["--- MONTURES (Télescopes) ---"]),
            "--- CAMERAS (CCD / Guidage) ---": list(popular_drivers["--- CAMERAS (CCD / Guidage) ---"]),
            "--- MISES AU POINT (Focus) ---": list(popular_drivers["--- MISES AU POINT (Focus) ---"]),
            "--- SPECTROSCOPIE (Shelyak) ---": list(popular_drivers["--- SPECTROSCOPIE (Shelyak) ---"]),
            "--- DOMES & AUTRES ---": list(popular_drivers["--- DOMES & AUTRES ---"]),
        }

        all_popular = set()
        for lst in popular_drivers.values():
            all_popular.update(lst)

        for drv in available_drivers:
            if drv in all_popular:
                continue
            drv_lower = drv.lower()
            if "simulator" in drv_lower:
                categories["--- SIMULATEURS (Simulation) ---"].append(drv)
            elif any(k in drv_lower for k in ("telescope", "mount", "eqmod", "onstep", "lx200", "ap_", "celestron", "ioptron", "meade")):
                categories["--- MONTURES (Télescopes) ---"].append(drv)
            elif any(k in drv_lower for k in ("ccd", "camera", "asi", "qhy", "gphoto", "atik", "sbig")):
                categories["--- CAMERAS (CCD / Guidage) ---"].append(drv)
            elif "focus" in drv_lower:
                categories["--- MISES AU POINT (Focus) ---"].append(drv)
            elif any(k in drv_lower for k in ("shelyak", "spectro", "alpy", "lisa", "lhires")):
                categories["--- SPECTROSCOPIE (Shelyak) ---"].append(drv)
            else:
                categories["--- DOMES & AUTRES ---"].append(drv)

        role_filters = {
            "MONTURE": {
                "cats": ["--- MONTURES (Télescopes) ---"],
                "sims": ["Telescope Simulator", "indi_simulator_telescope"]
            },
            "VISEUR": {
                "cats": ["--- CAMERAS (CCD / Guidage) ---"],
                "sims": ["CCD Simulator", "indi_simulator_ccd"]
            },
            "GUIDE": {
                "cats": ["--- CAMERAS (CCD / Guidage) ---", "--- SPECTROSCOPIE (Shelyak) ---"],
                "sims": ["CCD Simulator", "indi_simulator_ccd"]
            },
            "SCIENCE": {
                "cats": ["--- CAMERAS (CCD / Guidage) ---", "--- SPECTROSCOPIE (Shelyak) ---"],
                "sims": ["CCD Simulator", "indi_simulator_ccd"]
            },
            "FOCUS": {
                "cats": ["--- MISES AU POINT (Focus) ---"],
                "sims": ["Focuser Simulator", "indi_simulator_focus"]
            },
            "DOME": {
                "cats": ["--- DOMES & AUTRES ---"],
                "sims": ["indi_simulator_dome"]
            },
            "SPECTRO": {
                "cats": ["--- SPECTROSCOPIE (Shelyak) ---"],
                "sims": ["indi_shelyak_spectro"]
            }
        }

        # Header titles
        hdr_actif = QLabel("Actif")
        hdr_pilote = QLabel("Pilote")
        hdr_equip = QLabel("Équipement")
        hdr_etat = QLabel("État")
        grid.addWidget(hdr_actif, 2, 0)
        grid.addWidget(hdr_pilote, 2, 1)
        grid.addWidget(hdr_equip, 2, 2)
        grid.addWidget(hdr_etat, 2, 3)
        self._hw_widgets.extend([self.btn_srv, self.btn_con, hdr_actif, hdr_pilote, hdr_equip, hdr_etat])
        # Priorité de largeur aux colonnes Pilote et Équipement
        grid.setColumnStretch(1, 5)
        grid.setColumnStretch(2, 5)

        self.hw_grid = grid
        self._all_categories = categories
        self._all_role_filters = role_filters
        
        for i, (role, default_driver) in enumerate(self.DEVICE_ROLES):
            cat_name = ""
            for cat, rfilters in role_filters.items():
                if cat == role:
                    cat_name = rfilters["cats"][0] if rfilters["cats"] else ""
                    break
            self._add_device_row(role, cat_name, default_driver)

        self.btn_add_device = QPushButton("Ajouter un peripherique")
        self.btn_add_device.clicked.connect(self._add_custom_device)
        # Ligne haute (50) pour laisser la place aux périphériques ajoutés dynamiquement
        grid.addWidget(self.btn_add_device, 50, 0, 1, 4)
        self._hw_widgets.append(self.btn_add_device)
        
        self._update_multi_device_selectors()
        return box

    def _group_sequence(self) -> QGroupBox:
        box = QGroupBox("2. SEQUENCE")
        lay = QVBoxLayout(box)
        lay.setSpacing(4)

        # Multi-mount selection & Sync option
        mount_row = QHBoxLayout()
        mount_row.addWidget(QLabel("Monture :"))
        self.cb_active_mount = QComboBox()
        mount_row.addWidget(self.cb_active_mount)
        self.cb_sync_mounts = QCheckBox("Toutes les montures")
        mount_row.addWidget(self.cb_sync_mounts)
        lay.addLayout(mount_row)

        park_row = QHBoxLayout()
        self.btn_unpark = QPushButton("Déparquer")
        self.btn_unpark.setToolTip("Déparquer la monture (matériel réel) : nécessaire avant un GoTo")
        self.btn_unpark.clicked.connect(lambda: self._parquer(False))
        self.btn_park = QPushButton("Parquer")
        self.btn_park.setToolTip("Envoyer la monture à sa position de parking (matériel réel)")
        self.btn_park.clicked.connect(lambda: self._parquer(True))
        park_row.addWidget(self.btn_unpark)
        park_row.addWidget(self.btn_park)
        lay.addLayout(park_row)

        # Catalogue choisi, puis l'objet dans ce catalogue
        self.cb_catalogue = QComboBox()
        self.cb_catalogue.addItems([c for c in CATALOGUES if c == "Cibles conseillées"]
                                   + ["Système solaire"]
                                   + [c for c in CATALOGUES if c != "Cibles conseillées"]
                                   + ["Mes cibles"])
        self.cb_catalogue.setToolTip("Catalogue où choisir la cible")
        self.cb_target = QComboBox()
        # Saisie avec autocomplétion sur tous les catalogues (au clavier) :
        # taper "orion", "M31", "NGC 7027"… (recherche par sous-chaîne).
        self.cb_target.setEditable(True)
        self.cb_target.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        completer = QCompleter(list(TARGETS.keys()) + list(PLANETES), self.cb_target)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.cb_target.setCompleter(completer)
        completer.activated.connect(lambda _t: QTimer.singleShot(0, self.upd_coords))
        self.cb_target.currentIndexChanged.connect(self.upd_coords)
        # Couvre aussi la validation au clavier (Entrée) sur le même index
        self.cb_target.textActivated.connect(lambda _t: self.upd_coords())

        lay.addWidget(QLabel(TWIRL_STATUS))
        cat_ligne = QHBoxLayout()
        cat_ligne.addWidget(self.cb_catalogue, 1)
        self.btn_numero = QPushButton("N°")
        self.btn_numero.setToolTip("Taper le numéro de l'objet (NGC, IC, Messier, Caldwell)")
        self.btn_numero.clicked.connect(self._saisir_numero)
        cat_ligne.addWidget(self.btn_numero)
        self.btn_sur_mesure = QPushButton("Sur mesure")
        self.btn_sur_mesure.setToolTip("Cible hors catalogue : taper ses coordonnées J2000")
        self.btn_sur_mesure.clicked.connect(self._saisir_coordonnees)
        cat_ligne.addWidget(self.btn_sur_mesure)
        lay.addLayout(cat_ligne)
        lay.addWidget(self.cb_target)
        self._charger_cibles_perso()
        self.cb_catalogue.currentTextChanged.connect(self._remplir_cibles)
        self._remplir_cibles(self.cb_catalogue.currentText())

        coords = QHBoxLayout()
        self.ra_spin = QDoubleSpinBox()
        self.ra_spin.setRange(0, 24)
        self.ra_spin.setDecimals(4)
        self.ra_spin.setSuffix(" h")
        self.dec_spin = QDoubleSpinBox()
        self.dec_spin.setRange(-90, 90)
        self.dec_spin.setDecimals(4)
        self.dec_spin.setSuffix(" °")
        # Toucher le nombre ouvre la saisie au doigt (les boutons − et + restent pour les petits pas)
        for sp in (self.ra_spin, self.dec_spin):
            sp.lineEdit().installEventFilter(self)
        coords.addWidget(QLabel("AD:"))
        coords.addWidget(self.ra_spin, 1)
        coords.addWidget(QLabel("DEC:"))
        coords.addWidget(self.dec_spin, 1)
        lay.addLayout(coords)

        # Pose + stacking + Barres de progression + Boutons (affichés dans le rail droit ASIAIR et bas du dock)
        self.spin_pose = QSpinBox()
        self.spin_pose.setRange(5, 3600)
        self.spin_pose.setValue(15)
        self.spin_pose.setSuffix(" s")

        self.spin_stack = QSpinBox()
        self.spin_stack.setRange(1, 50)
        self.spin_stack.setValue(1)
        self.spin_stack.setPrefix("× ")
        self.spin_stack.setToolTip("Nombre d'images empilées (median combine)")

        self.prog_seq = BarreProgression()
        self.prog_seq.setRange(0, 100)
        self.prog_seq.setFormat("Séquence GOTO : %p%")

        self.prog_pose = BarreProgression()
        self.prog_pose.setRange(0, 100)
        self.prog_pose.setFormat("Pose Science : %p%")
        self.prog_pose.setVisible(False)

        self.btn_go = QPushButton(" LANCER")
        self.btn_go.clicked.connect(self.run_sequence)
        self.btn_stop = QPushButton(" ARRÊT")
        self.btn_stop.clicked.connect(self.stop_all)
        return box

    def _group_focus(self) -> QGroupBox:
        box = QGroupBox("3. FOCUS MANUEL")
        lay = QVBoxLayout(box)
        lay.setSpacing(4)

        # Multi-focuser selection
        foc_row = QHBoxLayout()
        foc_row.addWidget(QLabel("Mise au point :"))
        self.cb_active_focuser = QComboBox()
        lay.addLayout(foc_row)
        foc_row.addWidget(self.cb_active_focuser)

        row = QHBoxLayout()
        self.spin_focus = QSpinBox()
        self.spin_focus.setRange(0, 50000)
        self.spin_focus.setValue(FocusState.FOCUS_OPTIMAL)
        btn_ffm = QPushButton("<<")
        btn_ffm.clicked.connect(lambda: self.move_focus(-500))
        btn_fm = QPushButton("<")
        btn_fm.clicked.connect(lambda: self.move_focus(-100))
        btn_fp = QPushButton(">")
        btn_fp.clicked.connect(lambda: self.move_focus(100))
        btn_fpp = QPushButton(">>")
        btn_fpp.clicked.connect(lambda: self.move_focus(500))
        row.addWidget(btn_ffm); row.addWidget(btn_fm)
        row.addWidget(self.spin_focus, 3)
        row.addWidget(btn_fp); row.addWidget(btn_fpp)
        lay.addLayout(row)

        self.btn_af = QPushButton(" AUTOFOCUS (balayage + fit)")
        self.btn_af.clicked.connect(self.run_autofocus)
        lay.addWidget(self.btn_af)
        return box

    def _group_pid(self) -> QGroupBox:
        box = QGroupBox("4. GUIDAGE")
        grid = QGridLayout(box)

        # Réaction du guidage : trois choix en mots simples au lieu de Kp / Ki / Kd
        grid.addWidget(QLabel("Réaction :"), 0, 0)
        self.grp_reaction = QButtonGroup(self)
        self.grp_reaction.setExclusive(True)
        self.btn_reaction: Dict[str, QPushButton] = {}
        for col, (cle, r) in enumerate(REACTIONS_GUIDAGE.items()):
            b = QPushButton(str(r["titre"]))
            b.setObjectName("BoutonChoix")   # le choix en cours est surligné
            b.setCheckable(True)
            b.setToolTip(str(r["aide"]))
            self.grp_reaction.addButton(b)
            self.btn_reaction[cle] = b
            grid.addWidget(b, 1, col)
            b.clicked.connect(lambda _c=False, cle=cle: self._choisir_reaction(cle))
        self.lbl_reaction = QLabel("")
        self.lbl_reaction.setWordWrap(True)
        grid.addWidget(self.lbl_reaction, 2, 0, 1, 3)
        self.reaction_guidage = "normale"
        self.btn_reaction["normale"].setChecked(True)
        self.lbl_reaction.setText(str(REACTIONS_GUIDAGE["normale"]["aide"]))

        grid.addWidget(QLabel("Pose guidage :"), 3, 0)
        self.spin_guide_exp = QDoubleSpinBox()
        self.spin_guide_exp.setRange(0.1, 15.0)
        self.spin_guide_exp.setSingleStep(0.5)
        self.spin_guide_exp.setDecimals(1)
        self.spin_guide_exp.setValue(1.0)
        self.spin_guide_exp.setSuffix(" s")
        self.spin_guide_exp.setToolTip("Durée des poses de la caméra de guidage (matériel réel)")
        grid.addWidget(self.spin_guide_exp, 3, 1, 1, 2)
        self.lbl_etalonnage = QLabel("Étalonnage : pas encore fait")
        grid.addWidget(self.lbl_etalonnage, 4, 0, 1, 2)
        self.btn_etalonnage = QPushButton("Refaire")
        self.btn_etalonnage.setToolTip("Oublier l'étalonnage du guidage : il sera refait au prochain guidage "
                                       "(après avoir tourné une caméra ou changé de monture)")
        self.btn_etalonnage.clicked.connect(self._oublier_etalonnage)
        grid.addWidget(self.btn_etalonnage, 4, 2)
        return box

    def _group_logs(self) -> QGroupBox:
        box = QGroupBox("5. JOURNAL")
        lay = QVBoxLayout(box)
        self.logs = QTextEdit()
        self.logs.setReadOnly(True)
        # Limite anti-fuite
        self.logs.document().setMaximumBlockCount(LOG_BUFFER_MAX_LINES)
        lay.addWidget(self.logs)

        btn_row = QHBoxLayout()
        btn_save = QPushButton("Sauver journal")
        btn_save.clicked.connect(self._save_logs)
        btn_clear = QPushButton("Vider")
        btn_clear.clicked.connect(self.logs.clear)
        btn_row.addWidget(btn_save)
        btn_row.addWidget(btn_clear)
        lay.addLayout(btn_row)
        return box

    # -----------------------------------------------------------------------
    # ONGLETS
    # -----------------------------------------------------------------------

    def _build_tab_finder(self) -> QWidget:
        widget = QWidget()
        lay = QVBoxLayout(widget)

        self.view_finder = pg.ImageView()
        self.view_finder.ui.roiBtn.hide()
        self.view_finder.ui.menuBtn.hide()
        self.view_finder.getView().setBackgroundColor("#000")

        # Overlay fente détectée
        self.slit_overlay = pg.LineSegmentROI(
            [[0, 0], [0, 1]], pen=pg.mkPen(color=self._col("slit_overlay"), width=2), movable=False
        )
        self.slit_overlay.setVisible(False)
        self.view_finder.addItem(self.slit_overlay)

        lay.addWidget(self.view_finder)

        row = QHBoxLayout()
        self.btn_detect_slit = QPushButton("Détecter fente (Hough)")
        self.btn_detect_slit.clicked.connect(self._detect_slit)
        self.lbl_slit_detect = QLabel("Fente: —")
        self.lbl_slit_detect.setStyleSheet("font-weight:bold;")
        row.addWidget(self.btn_detect_slit)
        row.addWidget(self.lbl_slit_detect, 1)
        lay.addLayout(row)
        return widget

    def _build_tab_guiding(self) -> QWidget:
        widget = QWidget()
        lay = QVBoxLayout(widget)

        self.lbl_slit_status = QLabel("En attente…")
        self.lbl_slit_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_slit_status.setStyleSheet("font-size:17px; font-weight:bold; padding:6px;")
        lay.addWidget(self.lbl_slit_status)

        self.view_guide = pg.ImageView()
        self.view_guide.ui.roiBtn.hide()
        self.view_guide.ui.menuBtn.hide()
        self.view_guide.getView().setBackgroundColor("#000")

        # Fente : rectangle 2 × 80 px centré sur origine, puis positionné
        self.slit_rect = QGraphicsRectItem(-1, -40, 2, 80)
        self.slit_rect.setPen(pg.mkPen(color=self._col("slit_out"), width=1))
        self.slit_rect.setBrush(pg.mkBrush(*self._col("slit_out_fill")))
        self.view_guide.getView().addItem(self.slit_rect)

        # Marqueur étoile
        self.star_marker = pg.ScatterPlotItem()
        self.view_guide.addItem(self.star_marker)

        # Ligne d'erreur objet → fente
        self.error_line = pg.PlotDataItem(
            pen=self._dash_pen("error_line")
        )
        self.view_guide.addItem(self.error_line)
        lay.addWidget(self.view_guide, 2)

        # Courbes & histogramme
        plots_row = QHBoxLayout()
        self.plot_drift = pg.PlotWidget(title="Dérive (px)")
        self.plot_drift.setYRange(-5, 5)
        self.plot_drift.showGrid(x=True, y=True, alpha=0.3)
        self.plot_drift.addLegend()
        self.curve_dx = self.plot_drift.plot(pen=self._col("dx"), name="ΔX (fente)")
        self.curve_dy = self.plot_drift.plot(pen=self._col("dy"), name="ΔY")
        self.curve_rms = self.plot_drift.plot(pen=self._col("rms"), name="RMS")
        self.drift_zero = pg.InfiniteLine(pos=0, angle=0, pen=pg.mkPen(self._col("zero")))
        self.plot_drift.addItem(self.drift_zero)
        self.drift_band = pg.LinearRegionItem(
            [-1, 1], orientation="horizontal",
            brush=pg.mkBrush(*self._col("band")), movable=False
        )
        self.plot_drift.addItem(self.drift_band)

        self.plot_hist = pg.PlotWidget(title="Distribution erreurs radiales (px)")
        self.plot_hist.showGrid(x=True, y=True, alpha=0.3)
        self.hist_item = pg.BarGraphItem(x=[], height=[], width=0.3, brush="#660000")
        self.plot_hist.addItem(self.hist_item)

        plots_row.addWidget(self.plot_drift, 3)
        plots_row.addWidget(self.plot_hist, 1)
        lay.addLayout(plots_row, 1)
        return widget

    def _build_tab_science(self) -> QWidget:
        widget = QWidget()
        lay = QVBoxLayout(widget)
        
        self.science_stack = QStackedWidget()
        lay.addWidget(self.science_stack)
        
        # ───────────────────────────────────────────────────────────────────
        # PAGE 0: ASTROPHOTOGRAPHIE CLASSIQUE
        # ───────────────────────────────────────────────────────────────────
        page_ap = QWidget()
        lay_ap = QHBoxLayout(page_ap)
        
        self.view_sci_ap = pg.ImageView()
        self.view_sci_ap.ui.roiBtn.hide()
        self.view_sci_ap.ui.menuBtn.hide()
        self.view_sci_ap.getView().setBackgroundColor("#000")
        self.view_sci_ap.setPredefinedGradient("thermal")
        lay_ap.addWidget(self.view_sci_ap, 3)
        
        ctrl_ap = QVBoxLayout()
        ctrl_ap.setSpacing(10)
        
        grp_ctrl_ap = QGroupBox("CONTRÔLES CAPTURE")
        lay_grp_ap = QVBoxLayout(grp_ctrl_ap)
        lay_grp_ap.setSpacing(8)
        
        # Exposure
        lay_grp_ap.addWidget(QLabel("Temps d'exposition (s) :"))
        self.spin_expo_ap = QDoubleSpinBox()
        self.spin_expo_ap.setRange(0.1, 300.0)
        self.spin_expo_ap.setValue(2.0)
        self.spin_expo_ap.setSuffix(" s")
        lay_grp_ap.addWidget(self.spin_expo_ap)
        
        # Gain
        lay_grp_ap.addWidget(QLabel("Gain :"))
        self.spin_gain_ap = QSpinBox()
        self.spin_gain_ap.setRange(0, 600)
        self.spin_gain_ap.setValue(100)
        lay_grp_ap.addWidget(self.spin_gain_ap)
        
        # Single Capture Button
        self.btn_capture_ap = QPushButton("CAPTURER UNIQUE")
        self.btn_capture_ap.clicked.connect(self._capture_ap_single)
        lay_grp_ap.addWidget(self.btn_capture_ap)
        
        # Sequence Capture Button
        self.btn_sequence_ap = QPushButton("DÉMARRER SÉQUENCE")
        self.btn_sequence_ap.clicked.connect(self._toggle_ap_sequence)
        lay_grp_ap.addWidget(self.btn_sequence_ap)
        
        # Dark subtraction check
        self.cb_dark_ap = QCheckBox("Soustraction du Dark")
        lay_grp_ap.addWidget(self.cb_dark_ap)
        
        ctrl_ap.addWidget(grp_ctrl_ap)
        
        self.btn_save_fits_ap = QPushButton("Sauvegarder Image (FITS)")
        self.btn_save_fits_ap.clicked.connect(self._export_ap_fits)
        ctrl_ap.addWidget(self.btn_save_fits_ap)
        ctrl_ap.addStretch()
        
        lay_ap.addLayout(ctrl_ap, 1)
        self.science_stack.addWidget(page_ap)
        
        # ───────────────────────────────────────────────────────────────────
        # PAGE 1: SPECTROSCOPIE (Original Layout)
        # ───────────────────────────────────────────────────────────────────
        page_spectro = QWidget()
        lay_spectro = QVBoxLayout(page_spectro)
        
        self.view_sci = pg.ImageView()
        self.view_sci.ui.roiBtn.hide()
        self.view_sci.ui.menuBtn.hide()
        self.view_sci.getView().setBackgroundColor("#000")
        self.view_sci.setPredefinedGradient("thermal")
        
        self.roi = pg.RectROI([0, 130], [self.SPECTRUM_WIDTH_PX, 40], pen=pg.mkPen(self._col("roi"), width=2))
        self.roi.addScaleHandle([1, 1], [0, 0])
        self.view_sci.addItem(self.roi)
        self.roi.sigRegionChanged.connect(self._update_profile)
        
        self.plot_spectrum = pg.PlotWidget(title="Profil spectral 1D (ROI)")
        self.plot_spectrum.showGrid(x=True, y=True, alpha=0.3)
        self.plot_spectrum.setLabel("left", "Intensité", units="ADU")
        self.plot_spectrum.setLabel("bottom", "Pixel")
        self.curve_spectrum = self.plot_spectrum.plot(pen=self._col("spectrum"), name="Signal")
        self.line_markers = []
        self.plot_spectrum.scene().sigMouseClicked.connect(self._on_spectrum_click)
        
        lay_spectro.addWidget(self.view_sci, 2)
        lay_spectro.addWidget(self.plot_spectrum, 1)
        
        self.lbl_focus_score = QLabel("Focus Spectroscopique (Netteté) : —")
        self.lbl_focus_score.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_focus_score.setStyleSheet("font-size: 17px; font-weight: bold; padding: 6px;")
        lay_spectro.addWidget(self.lbl_focus_score)
        
        btn_row = QHBoxLayout()
        self.btn_cal = QPushButton("Calibration λ")
        self.btn_cal.clicked.connect(self._open_calibration)
        self.btn_dark = QPushButton("Charger dark")
        self.btn_dark.clicked.connect(self._load_dark)
        self.btn_export_csv = QPushButton("Export CSV")
        self.btn_export_csv.clicked.connect(self._export_csv)
        self.btn_export_fits = QPushButton("Export FITS")
        self.btn_export_fits.clicked.connect(self._export_fits)
        for b in (self.btn_cal, self.btn_dark, self.btn_export_csv, self.btn_export_fits):
            btn_row.addWidget(b)
        lay_spectro.addLayout(btn_row)
        
        self.science_stack.addWidget(page_spectro)
        
        # ───────────────────────────────────────────────────────────────────
        # PAGE 2: PHOTOMÉTRIE (Light Curve Mode)
        # ───────────────────────────────────────────────────────────────────
        page_photo = QWidget()
        lay_photo = QHBoxLayout(page_photo)
        
        self.view_sci_photo = pg.ImageView()
        self.view_sci_photo.ui.roiBtn.hide()
        self.view_sci_photo.ui.menuBtn.hide()
        self.view_sci_photo.getView().setBackgroundColor("#000")
        self.view_sci_photo.setPredefinedGradient("thermal")
        self.view_sci_photo.getView().scene().sigMouseClicked.connect(self._on_photo_image_click)
        
        self.photo_markers_item = pg.ScatterPlotItem()
        self.view_sci_photo.addItem(self.photo_markers_item)
        lay_photo.addWidget(self.view_sci_photo, 3)
        
        ctrl_photo = QVBoxLayout()
        ctrl_photo.setSpacing(10)
        
        # Plot Curve
        self.plot_lightcurve = pg.PlotWidget(title="Courbe de Lumière (Aperture Photometry)")
        self.plot_lightcurve.showGrid(x=True, y=True, alpha=0.3)
        self.plot_lightcurve.setLabel("left", "Flux Cible / Comparaison")
        self.plot_lightcurve.setLabel("bottom", "Mesure Index")
        self.curve_lightcurve = self.plot_lightcurve.plot(pen=self._col("lightcurve"), symbol="o", symbolSize=6,
                                                          symbolBrush=self._col("lightcurve"))
        ctrl_photo.addWidget(self.plot_lightcurve, 2)
        
        # Calibration unit switches
        grp_pick = QGroupBox("SÉLECTION ÉTOILES")
        lay_pick = QVBoxLayout(grp_pick)
        
        self.btn_photo_target = QPushButton("Sélectionner Cible")
        self.btn_photo_target.setCheckable(True)
        self.btn_photo_target.clicked.connect(self._toggle_select_target)
        
        self.btn_photo_comp = QPushButton("Sélectionner Comparaison")
        self.btn_photo_comp.setCheckable(True)
        self.btn_photo_comp.clicked.connect(self._toggle_select_comp)
        
        lay_pick.addWidget(self.btn_photo_target)
        lay_pick.addWidget(self.btn_photo_comp)
        ctrl_photo.addWidget(grp_pick)
        
        grp_status_photo = QGroupBox("STATUT PHOTOMÉTRIE")
        lay_sp = QVBoxLayout(grp_status_photo)
        self.lbl_photo_target = QLabel("Cible : Non configurée")
        self.lbl_photo_comp = QLabel("Comp : Non configurée")
        self.lbl_photo_ratio = QLabel("Ratio Flux : —")
        for l in (self.lbl_photo_target, self.lbl_photo_comp, self.lbl_photo_ratio):
            lay_sp.addWidget(l)
        ctrl_photo.addWidget(grp_status_photo)
        
        row_photo_btns = QHBoxLayout()
        self.btn_photo_run = QPushButton("Lancer Séquence")
        self.btn_photo_run.clicked.connect(self._toggle_photo_sequence)
        
        self.btn_photo_clear = QPushButton("Effacer Courbe")
        self.btn_photo_clear.clicked.connect(self._clear_photo_curve)
        
        self.btn_photo_export = QPushButton("Exporter Courbe (.csv)")
        self.btn_photo_export.clicked.connect(self._export_photo_csv)
        
        row_photo_btns.addWidget(self.btn_photo_run)
        row_photo_btns.addWidget(self.btn_photo_clear)
        row_photo_btns.addWidget(self.btn_photo_export)
        ctrl_photo.addLayout(row_photo_btns)
        
        lay_photo.addLayout(ctrl_photo, 2)
        self.science_stack.addWidget(page_photo)
        
        # Par défaut, visible
        self.view_sci.setVisible(True)
        self.plot_spectrum.setVisible(True)
        return widget

    def _build_tab_vcurve(self) -> QWidget:
        widget = QWidget()
        lay = QVBoxLayout(widget)

        self.plot_vc = pg.PlotWidget(title="Courbe d'autofocus (gradient²)")
        self.plot_vc.showGrid(x=True, y=True, alpha=0.3)
        self.plot_vc.setLabel("left", "Score gradient²")
        self.plot_vc.setLabel("bottom", "Position focuser")
        self.vc_points = self.plot_vc.plot(
            pen=None, symbol="o", symbolBrush=self._col("vc_points"), symbolSize=8
        )
        self.vc_fit = self.plot_vc.plot(pen=pg.mkPen(self._col("vc_fit"), width=2))
        lay.addWidget(self.plot_vc)
        return widget

    def _build_tab_dome(self) -> QWidget:
        widget = QWidget()
        main_layout = QHBoxLayout(widget)
        main_layout.setSpacing(10)
        main_layout.setContentsMargins(10, 10, 10, 10)

        # --- PANNEAU DE CONTRÔLE GAUCHE ---
        left_panel = QVBoxLayout()
        left_panel.setSpacing(10)

        # 1. Groupe État
        grp_status = QGroupBox("1. ÉTAT DU DÔME")
        lay_status = QGridLayout(grp_status)
        lay_status.setSpacing(8)

        lay_status.addWidget(QLabel("Statut général :"), 0, 0)
        self.lbl_dome_status = QLabel("Prêt / Fixe")
        self.lbl_dome_status.setStyleSheet("font-weight:bold;")
        lay_status.addWidget(self.lbl_dome_status, 0, 1)

        lay_status.addWidget(QLabel("Azimut dôme :"), 1, 0)
        self.lbl_dome_az = QLabel("0.0°")
        self.lbl_dome_az.setStyleSheet("font-size:18px; font-weight:bold;")
        lay_status.addWidget(self.lbl_dome_az, 1, 1)

        lay_status.addWidget(QLabel("Azimut télescope :"), 2, 0)
        self.lbl_tel_az = QLabel("0.0°")
        self.lbl_tel_az.setStyleSheet("font-size:18px; font-weight:bold;")
        lay_status.addWidget(self.lbl_tel_az, 2, 1)

        lay_status.addWidget(QLabel("Cimier (Shutter) :"), 3, 0)
        self.lbl_dome_shutter = QLabel("Fermé")
        self.lbl_dome_shutter.setStyleSheet("font-weight:bold;")
        lay_status.addWidget(self.lbl_dome_shutter, 3, 1)

        lay_status.addWidget(QLabel("Ouverture cimier :"), 4, 0)
        self.prog_shutter = BarreProgression()
        self.prog_shutter.setRange(0, 100)
        self.prog_shutter.setValue(0)
        self.prog_shutter.setFormat("%p%")
        lay_status.addWidget(self.prog_shutter, 4, 1)

        left_panel.addWidget(grp_status)

        # 2. Groupe Mode de Fonctionnement
        grp_mode = QGroupBox("2. MODE DE SYNCHRONISATION")
        lay_mode = QVBoxLayout(grp_mode)
        lay_mode.setSpacing(6)

        self.btn_dome_manual = QPushButton("CONTRÔLE MANUEL")
        self.btn_dome_manual.setCheckable(True)
        self.btn_dome_manual.setChecked(True)
        self.btn_dome_manual.clicked.connect(self._on_dome_mode_changed)

        self.btn_dome_sync = QPushButton("SYNCHRONISÉ AVEC TÉLESCOPE")
        self.btn_dome_sync.setCheckable(True)
        self.btn_dome_sync.clicked.connect(self._on_dome_mode_changed)

        # Regrouper les boutons pour comportement exclusif
        self.dome_mode_group = QButtonGroup(self)
        self.dome_mode_group.addButton(self.btn_dome_manual)
        self.dome_mode_group.addButton(self.btn_dome_sync)
        self.dome_mode_group.setExclusive(True)

        lay_mode.addWidget(self.btn_dome_manual)
        lay_mode.addWidget(self.btn_dome_sync)
        left_panel.addWidget(grp_mode)
        
        # 3. Groupe Paramètres de Sync
        grp_params = QGroupBox("3. PARAMÈTRES D'ALIGNEMENT")
        lay_params = QGridLayout(grp_params)
        lay_params.setSpacing(6)
        
        lay_params.addWidget(QLabel("Tolérance (°):"), 0, 0)
        self.spin_dome_deadband = QDoubleSpinBox()
        self.spin_dome_deadband.setRange(0.5, 20.0)
        self.spin_dome_deadband.setValue(2.0)
        self.spin_dome_deadband.setSuffix(" °")
        self.spin_dome_deadband.valueChanged.connect(self._on_dome_params_changed)
        lay_params.addWidget(self.spin_dome_deadband, 0, 1)
        
        lay_params.addWidget(QLabel("Mise à jour (s):"), 1, 0)
        self.spin_dome_update = QSpinBox()
        self.spin_dome_update.setRange(1, 60)
        self.spin_dome_update.setValue(5)
        self.spin_dome_update.setSuffix(" s")
        self.spin_dome_update.valueChanged.connect(self._on_dome_params_changed)
        lay_params.addWidget(self.spin_dome_update, 1, 1)

        lay_params.addWidget(QLabel("Latitude Obs :"), 2, 0)
        self.spin_dome_lat = QDoubleSpinBox()
        self.spin_dome_lat.setRange(-90.0, 90.0)
        self.spin_dome_lat.setValue(45.0)
        self.spin_dome_lat.setSuffix(" °")
        lay_params.addWidget(self.spin_dome_lat, 2, 1)

        lay_params.addWidget(QLabel("Longitude Obs :"), 3, 0)
        self.spin_dome_lon = QDoubleSpinBox()
        self.spin_dome_lon.setRange(-180.0, 180.0)
        self.spin_dome_lon.setValue(5.0)
        self.spin_dome_lon.setSuffix(" °")
        lay_params.addWidget(self.spin_dome_lon, 3, 1)

        left_panel.addWidget(grp_params)
        left_panel.addStretch(1)

        main_layout.addLayout(left_panel, 1)

        # --- PANNEAU DE CONTRÔLE CENTRAL (Visualisation radar) ---
        center_panel = QVBoxLayout()
        center_panel.setSpacing(10)
        grp_vis = QGroupBox("VISUALISATION RADAR (NORD EN HAUT)")
        lay_vis = QVBoxLayout(grp_vis)
        lay_vis.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.dome_vis = DomeVisualizer()
        lay_vis.addWidget(self.dome_vis)
        center_panel.addWidget(grp_vis)
        main_layout.addLayout(center_panel, 1)

        # --- PANNEAU DE CONTRÔLE DROIT (Commandes manuelles) ---
        right_panel = QVBoxLayout()
        right_panel.setSpacing(10)

        grp_ctrl = QGroupBox("4. COMMANDES MANUELLES")
        lay_ctrl = QVBoxLayout(grp_ctrl)
        lay_ctrl.setSpacing(10)

        # Azimut manuel
        az_row = QHBoxLayout()
        az_row.addWidget(QLabel("Azimut cible :"))
        self.spin_manual_az = QDoubleSpinBox()
        self.spin_manual_az.setRange(0.0, 359.9)
        self.spin_manual_az.setValue(0.0)
        self.spin_manual_az.setSuffix(" °")
        az_row.addWidget(self.spin_manual_az)
        lay_ctrl.addLayout(az_row)

        self.dial_dome_az = QDial()
        self.dial_dome_az.setRange(0, 359)
        self.dial_dome_az.setValue(0)
        self.dial_dome_az.setWrapping(True)
        self.dial_dome_az.setNotchesVisible(True)
        lay_ctrl.addWidget(self.dial_dome_az, 0, Qt.AlignmentFlag.AlignCenter)

        # Link dial and spinbox
        self.dial_dome_az.valueChanged.connect(self._on_dial_val_changed)
        self.spin_manual_az.valueChanged.connect(lambda val: self.dial_dome_az.setValue(int(val)))

        self.btn_dome_slew = QPushButton("TOURNER DÔME")
        self.btn_dome_slew.clicked.connect(self._on_dome_manual_slew)
        lay_ctrl.addWidget(self.btn_dome_slew)

        # Cimier
        lay_ctrl.addWidget(QLabel("Contrôle du cimier (Shutter) :"))
        shutter_row = QHBoxLayout()
        self.btn_shutter_open = QPushButton("OUVRIR")
        self.btn_shutter_open.clicked.connect(self._open_dome_shutter)
        
        self.btn_shutter_close = QPushButton("FERMER")
        self.btn_shutter_close.clicked.connect(self._close_dome_shutter)
        
        shutter_row.addWidget(self.btn_shutter_open)
        shutter_row.addWidget(self.btn_shutter_close)
        lay_ctrl.addLayout(shutter_row)

        # Stop urgence
        self.btn_dome_stop = QPushButton("ARRÊT D'URGENCE DÔME")
        self.btn_dome_stop.setStyleSheet("font-weight: bold;")
        self.btn_dome_stop.clicked.connect(self._abort_dome_motion)
        lay_ctrl.addWidget(self.btn_dome_stop)

        right_panel.addWidget(grp_ctrl)
        right_panel.addStretch(1)

        main_layout.addLayout(right_panel, 1)

        # Synchroniser les états
        self._update_dome_ui_elements()
        return widget

    def _on_dial_val_changed(self, val: int) -> None:
        if int(self.spin_manual_az.value()) != val:
            self.spin_manual_az.blockSignals(True)
            self.spin_manual_az.setValue(float(val))
            self.spin_manual_az.blockSignals(False)

    def _on_dome_mode_changed(self) -> None:
        self.dome_sync_enabled = self.btn_dome_sync.isChecked()
        mode_str = "TÉLESCOPE" if self.dome_sync_enabled else "MANUEL"
        self._log(f" Dôme : Mode de fonctionnement réglé sur {mode_str}")
        self._update_dome_ui_elements()

    def _on_dome_params_changed(self) -> None:
        self.dome_deadband = self.spin_dome_deadband.value()
        self.dome_update_sec = float(self.spin_dome_update.value())

    def _on_dome_manual_slew(self) -> None:
        if self.dome_sync_enabled:
            return
        self.dome_target_azimuth = self.spin_manual_az.value()
        self._log(f" Dôme : Commande rotation manuelle vers {self.dome_target_azimuth:.1f}°")
        self._slew_dome_to_target()

    def _update_dome_state(self) -> None:
        now = time.time()
        
        # 1. Calcul du télescope et sync (toutes les self.dome_update_sec secondes)
        tel_az = self._get_telescope_azimuth()
        if hasattr(self, 'lbl_tel_az'):
            self.lbl_tel_az.setText(f"{tel_az:.1f}°")
            
        if self.dome_sync_enabled:
            if now - self.last_dome_update >= self.dome_update_sec:
                self.last_dome_update = now
                diff = abs(tel_az - self.dome_target_azimuth)
                if diff > 180:
                    diff = 360 - diff
                if diff > self.dome_deadband:
                    self.dome_target_azimuth = tel_az
                    self._log(f" Dôme sync : Alignement vers l'azimut télescope {tel_az:.1f}°")
                    self._slew_dome_to_target()

        # 2. Simulation physique du mouvement et du cimier (si Simulation ou pilote de simulation)
        dome_device = self._resolve_device_name("DOME")
        is_sim = (self.mode() is AppMode.SIMULATION or 
                  "simulator" in dome_device.lower() or 
                  "simulation" in dome_device.lower())
                  
        if is_sim:
            # Simulation rotation azimuth (disons 8 degrés par seconde)
            if self.dome_azimuth != self.dome_target_azimuth:
                self.is_dome_slewing = True
                step = 8.0 # degrés par seconde
                diff = self.dome_target_azimuth - self.dome_azimuth
                # Gérer le passage par 0/360
                if diff > 180:
                    diff -= 360
                elif diff < -180:
                    diff += 360
                    
                if abs(diff) <= step:
                    self.dome_azimuth = self.dome_target_azimuth
                    self.is_dome_slewing = False
                else:
                    self.dome_azimuth = (self.dome_azimuth + (step if diff > 0 else -step)) % 360.0
            else:
                self.is_dome_slewing = False
                
            # Simulation cimier (shutter)
            if self.dome_shutter_state == "Opening":
                self.dome_shutter_progress += 20  # prend 5 secondes à 100%
                if self.dome_shutter_progress >= 100:
                    self.dome_shutter_progress = 100
                    self.dome_shutter_state = "Open"
                    self.dome_shutter_open = True
                    self._log(" Dôme : Cimier complètement ouvert")
            elif self.dome_shutter_state == "Closing":
                self.dome_shutter_progress -= 20
                if self.dome_shutter_progress <= 0:
                    self.dome_shutter_progress = 0
                    self.dome_shutter_state = "Closed"
                    self.dome_shutter_open = False
                    self._log(" Dôme : Cimier complètement fermé")
        else:
            # Mode réel (matériel)
            if self.dome_azimuth != self.dome_target_azimuth:
                self.is_dome_slewing = True
                step = 8.0
                diff = self.dome_target_azimuth - self.dome_azimuth
                if diff > 180:
                    diff -= 360
                elif diff < -180:
                    diff += 360
                if abs(diff) <= step:
                    self.dome_azimuth = self.dome_target_azimuth
                    self.is_dome_slewing = False
                else:
                    self.dome_azimuth = (self.dome_azimuth + (step if diff > 0 else -step)) % 360.0
            else:
                self.is_dome_slewing = False

            if self.dome_shutter_state == "Opening":
                self.dome_shutter_progress += 20
                if self.dome_shutter_progress >= 100:
                    self.dome_shutter_progress = 100
                    self.dome_shutter_state = "Open"
                    self.dome_shutter_open = True
            elif self.dome_shutter_state == "Closing":
                self.dome_shutter_progress -= 20
                if self.dome_shutter_progress <= 0:
                    self.dome_shutter_progress = 0
                    self.dome_shutter_state = "Closed"
                    self.dome_shutter_open = False

        # 3. Mise à jour de l'UI
        self._update_dome_ui_elements()

    def _get_telescope_azimuth(self) -> float:
        ra_h = self.ra_spin.value()
        dec_deg = self.dec_spin.value()
        ra_deg = ra_h * 15.0

        lat = self.spin_dome_lat.value() if hasattr(self, 'spin_dome_lat') else 45.0
        lon = self.spin_dome_lon.value() if hasattr(self, 'spin_dome_lon') else 5.0

        # Cache : la transformation astropy est coûteuse (surtout sur RPi) et
        # cette méthode est appelée par l'horloge chaque seconde. L'azimut ne
        # bouge que de ~0.004°/s ; un recalcul toutes les 2 s suffit largement.
        now = time.time()
        cache_key = (ra_deg, dec_deg, lat, lon)
        cached = getattr(self, "_tel_az_cache", None)
        if cached is not None and cached[0] == cache_key and now - cached[1] < 2.0:
            return cached[2]

        try:
            from astropy.time import Time
            from astropy.coordinates import EarthLocation, AltAz, SkyCoord
            from astropy.utils.iers import conf as iers_conf
            import astropy.units as u
            
            iers_conf.auto_download = False
            loc = EarthLocation(lat=lat*u.deg, lon=lon*u.deg, height=100*u.m)
            t = Time.now()
            coord = SkyCoord(ra=ra_deg*u.deg, dec=dec_deg*u.deg, frame='icrs')
            altaz = coord.transform_to(AltAz(obstime=t, location=loc))
            az = float(altaz.az.deg)
        except Exception:
            t_sec = time.time()
            lst = (t_sec / 240.0) % 360.0
            ha = (lst - ra_deg) % 360.0
            az = (ha + 180.0) % 360.0
        self._tel_az_cache = (cache_key, now, az)
        return az

    def _slew_dome_to_target(self) -> None:
        dome_device = self._resolve_device_name("DOME")
        is_sim = (self.mode() is AppMode.SIMULATION or 
                  "simulator" in dome_device.lower() or 
                  "simulation" in dome_device.lower())
        if not is_sim and self.client.connected:
            self.client.slew_dome_azimuth(self.dome_target_azimuth, dome_device)
        else:
            self._log(f" Dôme (Simu) : Rotation vers l'azimut {self.dome_target_azimuth:.1f}°")

    def _open_dome_shutter(self) -> None:
        if self.dome_shutter_state in ("Open", "Opening"):
            return
        self.dome_shutter_state = "Opening"
        self._log(" Dôme : Commande ouverture du cimier envoyée")
        
        dome_device = self._resolve_device_name("DOME")
        is_sim = (self.mode() is AppMode.SIMULATION or 
                  "simulator" in dome_device.lower() or 
                  "simulation" in dome_device.lower())
        if not is_sim and self.client.connected:
            self.client.set_dome_shutter(True, dome_device)

    def _close_dome_shutter(self) -> None:
        if self.dome_shutter_state in ("Closed", "Closing"):
            return
        self.dome_shutter_state = "Closing"
        self._log(" Dôme : Commande fermeture du cimier envoyée")
        
        dome_device = self._resolve_device_name("DOME")
        is_sim = (self.mode() is AppMode.SIMULATION or 
                  "simulator" in dome_device.lower() or 
                  "simulation" in dome_device.lower())
        if not is_sim and self.client.connected:
            self.client.set_dome_shutter(False, dome_device)

    def _abort_dome_motion(self) -> None:
        self.dome_target_azimuth = self.dome_azimuth
        self.is_dome_slewing = False
        self._log(" Dôme : Rotation arrêtée en urgence")
        
        dome_device = self._resolve_device_name("DOME")
        is_sim = (self.mode() is AppMode.SIMULATION or 
                  "simulator" in dome_device.lower() or 
                  "simulation" in dome_device.lower())
        if not is_sim and self.client.connected:
            self.client.abort_dome(dome_device)

    def _update_dome_ui_elements(self) -> None:
        if not hasattr(self, 'lbl_dome_az'):
            return
            
        self.lbl_dome_az.setText(f"{self.dome_azimuth:.1f}°")
        
        if self.dome_shutter_state == "Closed":
            shutter_text = "Fermé"
        elif self.dome_shutter_state == "Open":
            shutter_text = "Ouvert"
        elif self.dome_shutter_state == "Opening":
            shutter_text = f"Ouverture ({self.dome_shutter_progress}%)"
        else:
            shutter_text = f"Fermeture ({self.dome_shutter_progress}%)"
            
        self.lbl_dome_shutter.setText(shutter_text)
        self.prog_shutter.setValue(self.dome_shutter_progress)
        
        if self.is_dome_slewing:
            status_text = "Rotation en cours..."
        elif self.dome_shutter_state in ("Opening", "Closing"):
            status_text = "Cimier en mouvement..."
        else:
            status_text = "Prêt / Fixe"
            
        self.lbl_dome_status.setText(status_text)
        
        sync_active = self.dome_sync_enabled
        self.dial_dome_az.setEnabled(not sync_active)
        self.spin_manual_az.setEnabled(not sync_active)
        self.btn_dome_slew.setEnabled(not sync_active)
        
        # Mettre à jour le visualiseur radar
        tel_az = self._get_telescope_azimuth()
        self.dome_vis.update_angles(self.dome_azimuth, tel_az, self.dome_shutter_open, self.dome_shutter_progress)

    # =======================================================================
    # RACCOURCIS CLAVIER
    # =======================================================================

    def _install_shortcuts(self) -> None:
        QShortcut(QKeySequence("Escape"), self).activated.connect(self.stop_all)
        QShortcut(QKeySequence("Ctrl+G"), self).activated.connect(self.run_sequence)
        QShortcut(QKeySequence("Ctrl+F"), self).activated.connect(self.run_autofocus)
        QShortcut(QKeySequence("F11"), self).activated.connect(self._toggle_fullscreen)

    def show_full_screen(self) -> None:
        """Plein écran, même sans gestionnaire de fenêtres (cas de la Pi : X lancé seul par .xinitrc).

        Sans gestionnaire, showFullScreen() ne change pas la taille : on la donne nous-mêmes.
        """
        scr = self.screen() or QApplication.primaryScreen()
        if scr is not None:
            self.setGeometry(scr.geometry())
        self.showFullScreen()

    def _toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.show_full_screen()

    # =======================================================================
    # THÈME (Mode Blanc / Mode Rouge uniquement)
    # =======================================================================

    # Couleurs des voyants, repères et courbes : celles d'origine le jour,
    # uniquement des rouges la nuit (le texte dit l'état, la teinte ne sert plus).
    THEME_COLORS = {
        "blanc": {
            "ok": "#008000", "warn": "#b36b00", "bad": "#d00000",
            "banner_ok": "color:#00ff00; background:#001a00; border:1px solid #005500;",
            "banner_bad": "color:#ff4400; background:#1a0000; border:1px solid #660000;",
            "slit_overlay": "#00ffdd", "slit_in": "#00ff00", "slit_out": "#ff2200",
            "slit_in_fill": (0, 255, 0, 35), "slit_out_fill": (255, 34, 0, 25),
            "star_ok": "#00ff00", "star_warn": "#ffaa00", "star_bad": "#ff2200",
            "error_line": "y", "dx": "r", "dy": "b", "rms": "y", "zero": "#333333",
            "band": (0, 100, 0, 30), "band_edge": (200, 200, 100), "hist": "#660000", "roi": "y", "spectrum": "y",
            "line": "#006600", "line_label": "#00aa00", "lightcurve": "g",
            "vc_points": "r", "vc_fit": "y", "target": "g", "target_fill": (0, 255, 0, 40),
            "comp": "r", "comp_fill": (255, 0, 0, 40), "axis": None,
            "led_on": ("#10b981", "#059669"), "led_busy": ("#f59e0b", "#d97706"),
            "led_bad": ("#ef4444", "#dc2626"), "led_idle": ("#374151", "#1f2937"),
        },
        "rouge": {
            "ok": "#ff6060", "warn": "#dd3030", "bad": "#ff2020",
            "banner_ok": "color:#ff6060; background:#140000; border:1px solid #440000;",
            "banner_bad": "color:#ff2020; background:#2a0000; border:1px solid #990000;",
            "slit_overlay": "#ff4040", "slit_in": "#ff6060", "slit_out": "#aa1010",
            "slit_in_fill": (255, 60, 60, 35), "slit_out_fill": (170, 16, 16, 25),
            "star_ok": "#ff6060", "star_warn": "#cc3030", "star_bad": "#991818",
            "error_line": "#aa2020", "dx": "#ff3030", "dy": "#b02020", "rms": "#702020",
            "zero": "#440000", "band": (110, 0, 0, 40), "band_edge": "#661818", "hist": "#660000", "roi": "#ff3030",
            "spectrum": "#ff3030", "line": "#882222", "line_label": "#cc3333",
            "lightcurve": "#ff3030", "vc_points": "#ff3030", "vc_fit": "#aa2020",
            "target": "#ff6060", "target_fill": (255, 60, 60, 40),
            "comp": "#aa2020", "comp_fill": (170, 32, 32, 40), "axis": "#cc2222",
            "led_on": ("#ff3030", "#ff8080"), "led_busy": ("#aa1a1a", "#dd3030"),
            "led_bad": ("#550000", "#ff2020"), "led_idle": ("#1a0000", "#440000"),
        },
    }

    def _col(self, key: str):
        return self.THEME_COLORS[getattr(self, "ui_theme", "blanc")][key]

    def _dash_pen(self, key: str, width: int = 1):
        return pg.mkPen(self._col(key), width=width, style=Qt.PenStyle.DashLine)

    def _set_led(self, led, state: str) -> None:
        """state : on, busy, bad ou idle ; gardé sur le voyant pour le changement de mode."""
        led.setProperty("etat_led", state)
        led.setObjectName("LedOn" if state == "on" else ("LedBusy" if state == "busy" else "LedOff"))
        fond, bord = self._col(f"led_{state}")
        led.setStyleSheet(f"background:{fond}; border:2px solid {bord}; "
                          "border-radius:10px; min-width:20px; min-height:20px; max-width:20px; max-height:20px;")

    def _set_slit_banner(self, ok: bool) -> None:
        self._slit_banner_ok = ok
        self.lbl_slit_status.setStyleSheet(
            "font-size:18px; font-weight:bold; padding:6px; "
            + self._col("banner_ok" if ok else "banner_bad"))

    def _retheme_graphics(self) -> None:
        """Réapplique les couleurs des courbes, repères et voyants déjà créés."""
        for attr, key in (("curve_dx", "dx"), ("curve_dy", "dy"), ("curve_rms", "rms"),
                          ("curve_spectrum", "spectrum"), ("vc_fit", "vc_fit")):
            item = getattr(self, attr, None)
            if item is not None:
                item.setPen(pg.mkPen(self._col(key), width=2 if attr == "vc_fit" else 1))
        if getattr(self, "curve_lightcurve", None) is not None:
            self.curve_lightcurve.setPen(pg.mkPen(self._col("lightcurve")))
            self.curve_lightcurve.setSymbolBrush(self._col("lightcurve"))
        if getattr(self, "vc_points", None) is not None:
            self.vc_points.setSymbolBrush(self._col("vc_points"))
        if getattr(self, "drift_zero", None) is not None:
            self.drift_zero.setPen(pg.mkPen(self._col("zero")))
        if getattr(self, "drift_band", None) is not None:
            self.drift_band.setBrush(pg.mkBrush(*self._col("band")))
            for ln in self.drift_band.lines:
                ln.setPen(pg.mkPen(self._col("band_edge")))
            self.drift_band.update()
        if getattr(self, "hist_item", None) is not None:
            bord = self._col("axis") or pg.getConfigOption("foreground")
            self.hist_item.setOpts(brush=self._col("hist"), pen=pg.mkPen(bord))
        if getattr(self, "slit_overlay", None) is not None:
            self.slit_overlay.setPen(pg.mkPen(self._col("slit_overlay"), width=2))
        if getattr(self, "error_line", None) is not None:
            self.error_line.setPen(self._dash_pen("error_line"))
        if getattr(self, "roi", None) is not None:
            self.roi.setPen(pg.mkPen(self._col("roi"), width=2))
            poignee = pg.mkPen(self._col("roi") if self.ui_theme == "rouge" else (150, 255, 255))
            self.roi.handlePen = poignee
            for h in self.roi.getHandles():
                h.pen = poignee
                h.currentPen = poignee
                h.update()
        for line in getattr(self, "line_markers", []) or []:
            line.setPen(self._dash_pen("line"))
            if getattr(line, "label", None) is not None:
                line.label.setColor(self._col("line_label"))
        if getattr(self, "slit_rect", None) is not None:
            inside = getattr(self, "_slit_inside", None)
            if inside is None:
                self.slit_rect.setPen(pg.mkPen(self._col("slit_out"), width=1))
                self.slit_rect.setBrush(pg.mkBrush(*self._col("slit_out_fill")))
            else:
                self._update_slit_indicator(0.0, 0.0, inside)
        if getattr(self, "_slit_banner_ok", None) is not None:
            self._set_slit_banner(self._slit_banner_ok)
        if getattr(self, "_slit_detect_ok", None) is not None:
            self.lbl_slit_detect.setStyleSheet(
                f"color:{self._col('ok' if self._slit_detect_ok else 'bad')}; font-weight:bold;")
        if hasattr(self, "photo_markers_item"):
            self._update_photo_markers()
        for d in getattr(self, "devices", {}).values():
            led = d.get("led")
            if led is not None and led.property("etat_led"):
                self._set_led(led, led.property("etat_led"))
        # Axes, titres et légendes des graphiques : gris d'origine le jour, rouge la nuit
        axis = self._col("axis")
        for attr in ("plot_drift", "plot_hist", "plot_spectrum", "plot_lightcurve", "plot_vc"):
            pw = getattr(self, attr, None)
            if pw is None:
                continue
            pi = pw.getPlotItem()
            for name in ("left", "bottom", "right", "top"):
                ax = pi.getAxis(name)
                if axis is None:
                    ax.setPen()          # sans argument : couleur d'origine de pyqtgraph
                    ax.setTextPen()
                else:
                    ax.setPen(pg.mkPen(axis))
                    ax.setTextPen(pg.mkPen(axis))
            if pi.titleLabel is not None and pi.titleLabel.text:
                pi.setTitle(pi.titleLabel.text, color=axis or "#969696")
            if pi.legend is not None:
                pi.legend.setLabelTextColor(axis or "#969696")
                for _sample, label in pi.legend.items:   # les noms déjà écrits ne suivent pas seuls
                    label.setText(label.text, color=axis or "#969696")

    def _apply_theme(self, name: str) -> None:
        if name in ("rouge", "red", "night"):
            name = "rouge"
        else:
            name = "blanc"
        self.ui_theme = name
        app = QApplication.instance()
        if app is not None:
            apply_win95_palette(app, name)
            app.setStyleSheet(get_theme_qss(name))
        if name == "rouge":
            title_color = "#ff4444"
            theme_label = "Mode : Rouge"
            plot_bg = "#080000"
        else:
            title_color = "#FFFFFF"   # sur la barre de titre bleu marine
            theme_label = "Mode : Blanc"
            plot_bg = "#FFFFFF"
        self.lbl_title.setStyleSheet(
            f"font-size: 15px; font-weight: bold; color: {title_color};"
        )
        self.btn_theme.setText(theme_label)
        if hasattr(self, "dome_vis") and self.dome_vis is not None:
            self.dome_vis.set_theme(name)
        for pw in (
            getattr(self, "plot_drift", None),
            getattr(self, "plot_hist", None),
            getattr(self, "plot_spectrum", None),
            getattr(self, "plot_lightcurve", None),
            getattr(self, "plot_vc", None),
        ):
            if pw is not None:
                pw.setBackground(plot_bg)
        self._theme_image_views(name)
        self._retheme_graphics()
        self.settings.setValue("ui/theme", name)

    def _theme_image_views(self, name: str) -> None:
        """Barre de niveaux des images : grise le jour, entièrement rouge la nuit.

        Le dégradé sert aussi à afficher l'image : en mode Rouge, l'image passe
        en rouge et noir, rien ne reste blanc ou bleu à l'écran.
        """
        red = name == "rouge"
        for attr in ("view_finder", "view_guide", "view_sci_ap", "view_sci", "view_sci_photo"):
            v = getattr(self, attr, None)
            if v is None:
                continue
            try:
                h = v.ui.histogram.item
            except AttributeError:
                continue
            if not hasattr(v, "_gradient_jour"):
                v._gradient_jour = h.gradient.saveState()
            if red:
                h.gradient.restoreState({"mode": "rgb",
                                         "ticks": [(0.0, (0, 0, 0, 255)), (1.0, (255, 40, 40, 255))]})
                region_brush, line_pen = (140, 0, 0, 70), (220, 30, 30)
                fill, curve, text = (110, 0, 0), (200, 30, 30, 150), "#cc2222"
            else:
                h.gradient.restoreState(v._gradient_jour)
                region_brush, line_pen = (0, 0, 128, 50), (0, 0, 128)
                fill, curve, text = (100, 100, 200), (200, 200, 200, 100), "#C0C0C0"
            tick_pen = pg.mkPen((220, 30, 30) if red else (0, 0, 0))
            for t in list(h.gradient.ticks):
                t.pen = tick_pen
                t.currentPen = tick_pen
                t.update()
            h.region.setBrush(pg.mkBrush(*region_brush))
            for ln in h.region.lines:
                ln.setPen(pg.mkPen(line_pen))
            h.fillHistogram(True, 0.0, fill)
            h.plot.setPen(pg.mkPen(curve))
            h.axis.setTextPen(pg.mkPen(text))
            h.axis.setPen(pg.mkPen(text))
            h.update()

    def _toggle_theme(self) -> None:
        next_theme = "rouge" if self.ui_theme == "blanc" else "blanc"
        self._apply_theme(next_theme)

    # =======================================================================
    # UTILITAIRES
    # =======================================================================

    def _update_clock(self) -> None:
        self.lbl_time.setText(datetime.now().strftime("  %H:%M:%S  "))
        self._update_dome_state()

    def mode(self) -> AppMode:
        return AppMode.SIMULATION if self.btn_mode.isChecked() else AppMode.HARDWARE

    def _log(self, msg: str, level: int = logging.INFO) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.logs.append(f"[{ts}] {msg}")
        logger.log(level, msg)
        self.lbl_status.setText(msg.strip())

    # Cibles sur mesure (hors catalogue), gardées dans les réglages
    def _cibles_perso(self) -> Dict[str, List[float]]:
        try:
            d = json.loads(str(self.settings.value("cibles/perso", "{}")))
            return {str(k): [float(v[0]), float(v[1])] for k, v in d.items()}
        except (ValueError, TypeError, IndexError, AttributeError):
            return {}

    def _charger_cibles_perso(self) -> None:
        for nom, (ra_deg, dec_deg) in self._cibles_perso().items():
            TARGETS[nom] = (ra_deg, dec_deg)
        self._maj_completion()

    def _maj_completion(self) -> None:
        modele = self.cb_target.completer().model() if self.cb_target.completer() else None
        if modele is not None and hasattr(modele, "setStringList"):
            modele.setStringList(list(PLANETES) + list(TARGETS.keys()))

    def _noms_du_catalogue(self, cat: str) -> List[str]:
        if cat == "Système solaire":
            return list(PLANETES)
        if cat == "Mes cibles":
            return list(self._cibles_perso())
        return [str(o[0]) for o in CATALOGUES.get(cat, [])]

    def _remplir_cibles(self, cat: str, choisir: str = "") -> None:
        """Met dans la liste les objets du catalogue choisi."""
        noms = self._noms_du_catalogue(cat)
        self.cb_target.blockSignals(True)
        self.cb_target.clear()
        self.cb_target.addItems(noms)
        self.cb_target.blockSignals(False)
        self.btn_numero.setEnabled(any(len(o) > 3 and o[3] for o in CATALOGUES.get(cat, [])))
        if choisir and choisir in noms:
            self.cb_target.setCurrentIndex(noms.index(choisir))
        if noms and hasattr(self, "ra_spin"):       # pas pendant la construction de l'écran
            self.upd_coords()
        le = self.cb_target.lineEdit()
        if le is not None:
            le.setCursorPosition(0)

    def _catalogue_de(self, nom: str) -> str:
        if nom in PLANETES:
            return "Système solaire"
        if nom in self._cibles_perso():
            return "Mes cibles"
        for cat, liste in CATALOGUES.items():
            if any(o[0] == nom for o in liste):
                return cat
        return ""

    def _choisir_cible(self, nom: str) -> None:
        """Sélectionne une cible par son nom, dans son catalogue."""
        cat = self._catalogue_de(nom)
        if not cat:
            return
        if self.cb_catalogue.currentText() != cat:
            self.cb_catalogue.blockSignals(True)
            self.cb_catalogue.setCurrentText(cat)
            self.cb_catalogue.blockSignals(False)
            self._remplir_cibles(cat, choisir=nom)
        else:
            i = self.cb_target.findText(nom)
            if i >= 0:
                self.cb_target.setCurrentIndex(i)
            self.upd_coords()

    def _saisir_numero(self) -> None:
        cat = self.cb_catalogue.currentText()
        liste = CATALOGUES.get(cat, [])

        def chercher(num: int) -> str:
            return next((str(o[0]) for o in liste if len(o) > 3 and o[3] == num), "")

        prefixe = {"Messier": "M", "Caldwell": "C"}.get(cat, cat)
        dlg = SaisieNumero(self, prefixe, chercher)
        if dlg.exec() == QDialog.DialogCode.Accepted and chercher(dlg.numero):
            self._choisir_cible(chercher(dlg.numero))

    def _lieu(self) -> Tuple[float, float]:
        """Latitude et longitude (degrés, est positif) : celles de la monture si elle les donne,
        sinon celles réglées dans l'onglet Dôme."""
        for m in self._selected_mounts() if self.client.connected else []:
            lat = self.client.number(m, "GEOGRAPHIC_COORD", "LAT")
            lon = self.client.number(m, "GEOGRAPHIC_COORD", "LONG")
            if lat is not None and lon is not None:
                return float(lat), (float(lon) + 180.0) % 360.0 - 180.0
        return self.spin_dome_lat.value(), self.spin_dome_lon.value()

    def eventFilter(self, obj, event) -> bool:
        from PyQt6.QtCore import QEvent
        if (event.type() == QEvent.Type.MouseButtonRelease
                and obj in (self.ra_spin.lineEdit(), self.dec_spin.lineEdit())):
            QTimer.singleShot(0, self._saisir_coordonnees)
        return super().eventFilter(obj, event)

    def _saisir_coordonnees(self) -> None:
        if getattr(self, "_saisie_ouverte", False):
            return
        self._saisie_ouverte = True
        try:
            perso = self._cibles_perso()
            nom_actuel = self.cb_target.currentText()
            dlg = SaisieCoordonnees(self, self.ra_spin.value(), self.dec_spin.value(),
                                    nom_actuel if nom_actuel in perso else "",
                                    oubliable=nom_actuel in perso)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            if dlg.oublier:
                perso.pop(nom_actuel, None)
                TARGETS.pop(nom_actuel, None)
                self.settings.setValue("cibles/perso", json.dumps(perso, ensure_ascii=False))
                self._maj_completion()
                if self.cb_catalogue.currentText() == "Mes cibles":
                    self._remplir_cibles("Mes cibles")
                self._log(f" Cible « {nom_actuel} » oubliée")
                return
            ra_h, dec = dlg.ra_h, dlg.dec_deg
            h, m, s = _sexa(ra_h, 0)
            d, dm, _ds = _sexa(dec, 0)
            nom = dlg.nom or f"Perso {h:02d}h{m:02d} {'−' if dec < 0 else '+'}{d:02d}°{dm:02d}"
            if nom in TARGETS and nom not in perso:
                nom += " (perso)"      # ne jamais écraser une cible du catalogue
            perso.pop(nom, None)
            perso = {nom: [ra_h * 15.0, dec], **perso}
            perso = dict(list(perso.items())[:30])   # les 30 dernières suffisent
            self.settings.setValue("cibles/perso", json.dumps(perso, ensure_ascii=False))
            TARGETS[nom] = (ra_h * 15.0, dec)
            self._maj_completion()
            self.cb_catalogue.blockSignals(True)
            self.cb_catalogue.setCurrentText("Mes cibles")
            self.cb_catalogue.blockSignals(False)
            self._remplir_cibles("Mes cibles", choisir=nom)
            self.ra_spin.setValue(ra_h)
            self.dec_spin.setValue(dec)
            self._log(f" Cible sur mesure « {nom} » : AD {h:02d}h{m:02d}m{s:02.0f}s  "
                      f"DEC {'−' if dec < 0 else '+'}{d:02d}°{dm:02d}' (J2000)")
        finally:
            self._saisie_ouverte = False

    def upd_coords(self) -> None:
        # Combo éditable : le texte peut ne correspondre à aucune cible
        name = self.cb_target.currentText()
        if name in PLANETES and hasattr(self, "spin_dome_lat"):
            # Position calculée pour maintenant (elle sera recalculée au moment de LANCER)
            lat, lon = self._lieu()
            try:
                ra_h, dec, haut = position_planete(name, lat, lon)
            except Exception as exc:
                self._log(f" {name} : position impossible à calculer ({exc})", logging.ERROR)
                return
            self.ra_spin.setValue(ra_h)
            self.dec_spin.setValue(dec)
            self._log(f" {name} : position de {datetime.now():%H:%M}, "
                      + (f"hauteur {haut:.0f}°" if haut > 0 else f"sous l'horizon ({haut:.0f}°)"))
            return
        coords = TARGETS.get(name)
        if coords is None:
            return
        ra_deg, dec_deg = coords
        self.ra_spin.setValue(ra_deg / 15.0)
        self.dec_spin.setValue(dec_deg)

    def _choisir_reaction(self, cle: str) -> None:
        if cle not in REACTIONS_GUIDAGE:
            cle = "normale"
        self.reaction_guidage = cle
        self.btn_reaction[cle].setChecked(True)
        self.lbl_reaction.setText(str(REACTIONS_GUIDAGE[cle]["aide"]))
        self.pid_config = pid_de_reaction(cle)
        if self.guider is not None:
            if hasattr(self.guider, "regler_reaction"):
                self.guider.regler_reaction(cle)
            elif hasattr(self.guider, "update_pid"):
                self.guider.update_pid(self.pid_config)
            self.lbl_pid.setText(f"Réaction : {REACTIONS_GUIDAGE[cle]['titre']}")

    # =======================================================================
    # PERSISTANCE
    # =======================================================================

    def _load_settings(self) -> None:
        # Configuration matérielle propre à chaque mode d'observation :
        # spectro, astrophoto et photométrie sont des instances distinctes
        # et ne partagent pas leurs équipements pré-enregistrés.
        prefix = self.obs_mode
        for role, d in self.devices.items():
            # Checkbox status
            active_val = self.settings.value(f"dev_active/{prefix}/{role}", "true")
            d["active"].setChecked(active_val == "true" or active_val is True)

            # Driver selection (stocké sous forme de nom technique)
            driver_val = self.settings.value(f"dev_driver/{prefix}/{role}")
            if driver_val:
                idx = d["driver"].findData(str(driver_val))
                if idx >= 0:
                    d["driver"].setCurrentIndex(idx)
                else:
                    d["driver"].setCurrentText(str(driver_val))

            # Device name selection
            device_val = self.settings.value(f"dev_device/{prefix}/{role}", d["device"].currentText())
            d["device"].setCurrentText(str(device_val))
            
        foc = self.settings.value("focus/pos", FocusState.FOCUS_OPTIMAL)
        try:
            self.spin_focus.setValue(int(foc))
        except (ValueError, TypeError):
            pass

        # Réglages de session : PID, séquence, dôme
        def _restore(widget, key, cast):
            val = self.settings.value(key)
            if val is None:
                return
            try:
                widget.setValue(cast(val))
            except (ValueError, TypeError):
                pass

        self._choisir_reaction(str(self.settings.value("guide/reaction", "normale")))
        _restore(self.spin_pose, "seq/pose_s", int)
        _restore(self.spin_stack, "seq/stack", int)
        _restore(self.spin_guide_exp, "guide/pose_s", float)
        self._charger_etalonnage()
        _restore(self.spin_dome_lat, "dome/lat", float)
        _restore(self.spin_dome_lon, "dome/lon", float)
        target = str(self.settings.value("seq/target", "") or "")
        if target:
            self._choisir_cible(target)
        _restore(self.spin_dome_deadband, "dome/deadband", float)
        _restore(self.spin_dome_update, "dome/update_s", int)
        self._on_dome_params_changed()

    def _save_settings(self) -> None:
        self.settings.setValue("obs_mode", getattr(self, "_discipline_suivante", "") or self.obs_mode)
        prefix = self.obs_mode
        for role, d in self.devices.items():
            self.settings.setValue(f"dev_active/{prefix}/{role}", d["active"].isChecked())
            self.settings.setValue(f"dev_driver/{prefix}/{role}", self._combo_driver_binary(d["driver"]))
            self.settings.setValue(f"dev_device/{prefix}/{role}", d["device"].currentText())
        self.settings.setValue("focus/pos", self.spin_focus.value())
        self.settings.setValue("guide/reaction", self.reaction_guidage)
        self.settings.setValue("seq/pose_s", self.spin_pose.value())
        self.settings.setValue("seq/stack", self.spin_stack.value())
        self.settings.setValue("guide/pose_s", self.spin_guide_exp.value())
        self.settings.setValue("seq/target", self.cb_target.currentText())
        self.settings.setValue("dome/lat", self.spin_dome_lat.value())
        self.settings.setValue("dome/lon", self.spin_dome_lon.value())
        self.settings.setValue("dome/deadband", self.spin_dome_deadband.value())
        self.settings.setValue("dome/update_s", self.spin_dome_update.value())

    def _save_logs(self) -> None:
        default = f"session_{datetime.now():%Y%m%d_%H%M%S}.txt"
        path, _ = QFileDialog.getSaveFileName(
            self, "Sauvegarder le journal", default, "Texte (*.txt)"
        )
        if not path:
            return
        Path(path).write_text(self.logs.toPlainText(), encoding="utf-8")
        self._log(f"Journal sauvegardé → {path}")

    # =======================================================================
    # MODE SIMULATION / MATÉRIEL
    # =======================================================================

    def _on_mode_toggled(self) -> None:
        simu = self.mode() is AppMode.SIMULATION
        self.btn_mode.setText("MODE SIMULATION" if simu else "MATÉRIEL RÉEL")
        self.btn_srv.setEnabled(not simu)
        
        if simu:
            self.client.disconnect()
            self.server.stop()
            self.btn_srv.setChecked(False)
            self.btn_con.setEnabled(False)
            for role, d in self.devices.items():
                self._set_led(d["led"], "bad")
        
        else:
            # CONNECTER lance lui-même le serveur INDI s'il le faut
            self.btn_con.setEnabled(True)
            QTimer.singleShot(800, self._serveur_auto)

        self.btn_go.setEnabled(simu or self.client.connected)
        self._log(
            " Simulation — images NASA, aucun INDI requis" if simu
            else " Matériel réel — appuyer sur CONNECTER (onglet Matériel)"
        )
        # Reset état affichage
        self._spectrum_ready = False
        self.prog_pose.setVisible(False)
        self.prog_pose.setValue(0)

    # =======================================================================
    # SERVEUR & CONNEXION INDI
    # =======================================================================

    def _pilote_absent(self, d: dict) -> bool:
        """Matériel réel : le pilote de cette ligne n'est pas installé sur cette machine."""
        if self.mode() is not AppMode.HARDWARE:
            return False
        progs = IndiServerManager.resoudre([self._combo_driver_binary(d["driver"])])
        return bool(progs) and shutil.which(progs[0]) is None

    def _pilotes_coches(self) -> List[str]:
        """Programmes des pilotes des lignes cochées (ceux que le serveur INDI doit lancer)."""
        return IndiServerManager.resoudre([self._combo_driver_binary(d["driver"])
                                           for d in self.devices.values() if d["active"].isChecked()])

    def _demarrer_serveur(self, interactif: bool) -> bool:
        """Lance le serveur INDI avec les pilotes des lignes cochées. Les pilotes absents de
        la machine sont laissés de côté (avec un message), pour ne pas faire tomber les autres."""
        installed, _info = IndiServerManager.check_indi_installed()
        if not installed:
            self.btn_srv.setChecked(False)
            if interactif:
                self._show_indi_missing_dialog()
            else:
                self._log(" INDI n'est pas installé : seul le mode Simulation est possible", logging.WARNING)
            return False
        presents = []
        for p in self._pilotes_coches():
            if shutil.which(p):
                presents.append(p)
            else:
                self._log(f" Pilote {p} absent de cette machine : sa ligne est laissée de côté", logging.WARNING)
        if not presents:
            self.btn_srv.setChecked(False)
            self._log(" Aucun pilote à lancer : cocher le matériel dans l'onglet Matériel", logging.WARNING)
            return False
        ok, reason = self.server.start(presents)
        if not ok:
            self.btn_srv.setChecked(False)
            if interactif:
                self._show_error_dialog(
                    "Erreur démarrage INDI",
                    f"<b>Impossible de démarrer indiserver.</b><br><br>"
                    f"{self.server.diagnostic.replace(chr(10), '<br>')}"
                )
            self._log(f" INDI : {reason} — {self.server.diagnostic}", logging.ERROR)
            return False
        self.btn_srv.setChecked(True)
        self.btn_con.setEnabled(True)
        self._log(f" Serveur INDI : {self.server.diagnostic} — pilotes : {', '.join(presents)}")
        # Le choix du matériel est gardé même si la connexion échoue ensuite
        self._save_settings()
        return True

    def _serveur_auto(self) -> None:
        """Au démarrage (et au passage en Matériel réel) : serveur INDI lancé tout seul,
        il ne reste qu'à appuyer sur CONNECTER."""
        if self.mode() is AppMode.SIMULATION:
            return
        if not self.server.en_marche():
            if IndiServerManager.port_occupe():
                self._log(" Un serveur INDI tourne déjà sur cette machine (Ekos ?) : l'appli s'en servira")
            elif self._demarrer_serveur(interactif=False):
                nom = self._profil_actuel()
                auto = bool(nom and self._profils()[nom].get("auto")) and not DRAPEAU_CONNEXION_AUTO.exists()
                self._log(" Serveur INDI démarré tout seul" + ("" if auto else
                          " : appuyer sur CONNECTER pour relier le matériel"))
            else:
                return
        self._connexion_auto()

    def _toggle_server(self) -> None:
        if self.mode() is AppMode.SIMULATION:
            return
        if self.btn_srv.isChecked():
            self._demarrer_serveur(interactif=True)
        else:
            self.client.disconnect()
            self.server.stop()
            self.btn_go.setEnabled(False)
            self._log(" Serveur INDI arrêté (CONNECTER le relance)")

    def _show_indi_missing_dialog(self) -> None:
        msg = (
            "<b>indiserver non trouvé sur ce système.</b><br><br>"
            "Installation :<br>"
            "<code>sudo apt install indi-bin indi-full</code> (Ubuntu/Debian)<br>"
            "<code>sudo pacman -S indi</code> (Arch)<br><br>"
            " <b>Le mode Simulation reste pleinement fonctionnel</b>"
        )
        self._show_error_dialog("INDI non installé", msg,
                                icon=QMessageBox.Icon.Warning)

    def _show_error_dialog(
        self, title: str, html: str,
        icon: QMessageBox.Icon = QMessageBox.Icon.Critical
    ) -> None:
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(html)
        box.setIcon(icon)
        # Thème appliqué globalement via QApplication.setStyleSheet (Windows 95 gris ou rouge)
        box.exec()

    def _resolve_device_name(self, role: str) -> str:
        if role not in self.devices:
            return ""
        return self.devices[role]["device"].currentText().strip()

    @staticmethod
    def _combo_driver_binary(cb: QComboBox) -> str:
        """Nom technique du pilote sélectionné (le combo affiche le modèle).

        Si l'utilisateur a tapé un nom à la main (texte ≠ libellé de l'item),
        on retourne ce texte tel quel.
        """
        idx = cb.currentIndex()
        data = cb.itemData(idx) if idx >= 0 else None
        if data and cb.currentText().strip() == cb.itemText(idx):
            return str(data)
        return cb.currentText().strip()

    def _selected_mounts(self) -> List[str]:
        """Montures à piloter : celle du sélecteur, ou toutes si « Toutes les montures » est cochée."""
        if self.cb_sync_mounts.isChecked():
            roles = [self.cb_active_mount.itemText(i)
                     for i in range(self.cb_active_mount.count())]
        else:
            roles = [self.cb_active_mount.currentText()]
        mounts = [self._resolve_device_name(r) for r in roles if r]
        mounts = [m for m in mounts if m]
        return mounts or [self._resolve_device_name("MONTURE")]

    # =======================================================================
    # MISE À JOUR PAR INTERNET
    # =======================================================================

    def _signaler_maj_annulee(self) -> None:
        f = Path(mise_a_jour.dossier_appli()) / "derniere_maj_annulee.txt"
        if f.exists():
            texte = f.read_text(encoding="utf-8").strip()
            f.unlink(missing_ok=True)
            self._log(" " + texte, logging.WARNING)
            QMessageBox.warning(self, "Mise à jour annulée", texte)

    def _occupe(self) -> bool:
        return any(w is not None and w.isRunning() for w in (self.guider, self.sequence, self.autofocus))

    def _verifier_maj(self, silencieux: bool) -> None:
        if self._maj_worker is not None and self._maj_worker.isRunning():
            return
        self._maj_silencieux = silencieux
        if not silencieux:
            self.btn_maj.setText("Recherche…")
            self.btn_maj.setEnabled(False)
        w = MajWorker("verifier", parent=self)
        w.verifie.connect(self._on_maj_verifiee)
        self._maj_worker = w
        w.start()

    def _on_maj_verifiee(self, tag: str, notes: str, erreur: str) -> None:
        self.btn_maj.setEnabled(True)
        locale = mise_a_jour.version_locale()
        nouvelle = bool(tag) and mise_a_jour.plus_recente(tag, locale)
        self._maj_tag = tag if nouvelle else ""
        self._maj_notes = notes if nouvelle else ""
        self.btn_maj.setText(f"Mise à jour : {tag} disponible" if nouvelle else "Mise à jour")
        self.btn_maj.setStyleSheet("font-weight: bold;" if nouvelle else "")
        if nouvelle:
            self._log(f" Nouvelle version {tag} disponible (installée : {locale})")
        if self._maj_silencieux:
            return
        if erreur:
            QMessageBox.warning(
                self, "Mise à jour",
                "Pas d'accès à Internet.\n\nPour les mises à jour, branchez la SpectroBox sur votre box "
                f"avec un câble réseau, puis réessayez.\n\n(Détail : {erreur})")
        elif not nouvelle:
            self._maj_linux(locale)
        else:
            self._proposer_maj()

    def _on_maj_clicked(self) -> None:
        if self._maj_tag:
            self._proposer_maj()
        else:
            self._verifier_maj(silencieux=False)

    def _proposer_maj(self) -> None:
        if mise_a_jour.copie_git():
            QMessageBox.information(
                self, "Mise à jour",
                f"La version {self._maj_tag} est disponible.\n\n"
                "Cette copie de SpectroBox vient de git : mettez-la à jour avec « git pull ».")
            return
        if self._occupe():
            QMessageBox.warning(self, "Mise à jour",
                                "Une acquisition est en cours. Arrêtez-la avant d'installer la mise à jour.")
            return
        notes = self._maj_notes
        if len(notes) > 1500:
            notes = notes[:1500].rstrip() + "…"
        texte = (f"Version installée : {mise_a_jour.version_locale()}\n"
                 f"Nouvelle version : {self._maj_tag.lstrip('vV')}\n\n")
        if notes:
            texte += f"Nouveautés :\n{notes}\n\n"
        texte += "Installer maintenant ? SpectroBox redémarrera tout seul.\n"
        if mise_a_jour.paquet_deb():
            texte += "Le mot de passe de l'ordinateur sera demandé."
        else:
            texte += "Si la nouvelle version ne démarre pas, l'ancienne sera remise automatiquement."
        rep = QMessageBox.question(self, "Mise à jour", texte,
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if rep == QMessageBox.StandardButton.Yes:
            self._installer_maj()

    def _installer_maj(self) -> None:
        dlg = QProgressDialog("Téléchargement de la nouvelle version…", "", 0, 0, self)
        dlg.setWindowTitle("Mise à jour")
        dlg.setCancelButton(None)
        dlg.setWindowModality(Qt.WindowModality.ApplicationModal)
        dlg.setMinimumDuration(0)
        dlg.setMinimumWidth(420)
        dlg.show()
        self._maj_dialog = dlg
        self.btn_maj.setEnabled(False)
        w = MajWorker("installer", self._maj_tag, self)
        w.progres.connect(self._on_maj_progres)
        w.etape.connect(self._on_maj_etape)
        w.installe.connect(self._on_maj_installee)
        self._maj_worker = w
        w.start()

    def _on_maj_progres(self, recu: int, total: int) -> None:
        if total > 0:
            self._maj_dialog.setRange(0, total)
            self._maj_dialog.setValue(recu)
        self._maj_dialog.setLabelText(f"Téléchargement de la nouvelle version… {recu // 1024} Ko")

    def _on_maj_etape(self, etape: str) -> None:
        self._maj_dialog.setRange(0, 0)
        if etape == "verification":
            self._maj_dialog.setLabelText("Vérification de la nouvelle version (une minute environ)…")
        else:
            self._maj_dialog.setLabelText("Installation…")

    def _on_maj_installee(self, version: str, erreur: str) -> None:
        self._maj_dialog.close()
        self.btn_maj.setEnabled(True)
        if erreur:
            self._log(f" Mise à jour non installée : {erreur}", logging.ERROR)
            QMessageBox.critical(self, "Mise à jour",
                                 f"La mise à jour n'a pas été installée. Rien n'a été changé.\n\n{erreur}")
            return
        self._log(f" Version {version} installée, redémarrage de l'appli")
        QMessageBox.information(self, "Mise à jour", f"Version {version} installée.\nSpectroBox redémarre.")
        self._redemarrer_appli()

    # ----------------------------------------------------------- mises à jour de Linux
    def _attente(self, titre: str, texte: str) -> QProgressDialog:
        dlg = QProgressDialog(texte, "", 0, 0, self)
        dlg.setWindowTitle(titre)
        dlg.setCancelButton(None)
        dlg.setWindowModality(Qt.WindowModality.ApplicationModal)
        dlg.setMinimumDuration(0)
        dlg.setMinimumWidth(520)
        dlg.show()
        return dlg

    def _maj_linux(self, locale: str) -> None:
        """Après « SpectroBox est à jour » : les mises à jour de Linux (seulement sur la Pi)."""
        self._maj_locale = locale
        if not mise_a_jour.linux_gerable():
            QMessageBox.information(self, "Mise à jour", f"SpectroBox est à jour (version {locale}).")
            return
        if self._linux_worker is not None and self._linux_worker.isRunning():
            return
        self._lancer_linux("verifier")

    def _lancer_linux(self, action: str) -> None:
        texte = "Recherche des mises à jour de Linux (une minute environ)…"
        self._linux_dialog = self._attente("Mise à jour", texte)
        self.btn_maj.setEnabled(False)
        w = LinuxWorker(action, parent=self)
        w.verifie.connect(self._on_linux_verifie)
        self._linux_worker = w
        w.start()

    def _on_linux_verifie(self, etat: str, paquets: list, redem: bool, erreur: str) -> None:
        self._linux_dialog.close()
        self.btn_maj.setEnabled(True)
        appli = f"SpectroBox est à jour (version {self._maj_locale})."
        if etat == "erreur":
            self._log(f" Mises à jour de Linux : {erreur}", logging.ERROR)
            QMessageBox.warning(self, "Mise à jour", f"{appli}\n\nLinux : {erreur}")
            return
        if etat in ("absent", "ancien"):
            # Jamais de mot de passe demandé ici : sur le terrain, il n'y a pas de clavier.
            QMessageBox.information(
                self, "Mise à jour",
                f"{appli}\n\nLes mises à jour de Linux ne sont pas activées sur cette carte "
                "(faite avant la version 1.2.0).\n"
                "Elles s'activent une seule fois depuis un PC du même réseau :\n"
                "  ssh spectrobox@spectrobox.local\n"
                "  sudo /opt/spectrobox-env/bin/python /home/spectrobox/mise_a_jour.py --activer-linux")
            return
        if not paquets:
            texte = f"{appli}\nLinux est à jour aussi."
            if redem:
                texte += "\n\nLinux demande encore un redémarrage depuis la dernière mise à jour."
            QMessageBox.information(self, "Mise à jour", texte)
            return
        self._linux_paquets = list(paquets)
        noms = ", ".join(paquets[:25]) + (" …" if len(paquets) > 25 else "")
        rep = QMessageBox.question(
            self, "Mise à jour",
            f"{appli}\n\nLinux : {len(paquets)} mise(s) à jour à installer :\n{noms}\n\n"
            "Les installer maintenant ? Cela prend de quelques minutes à une demi-heure.\n"
            "N'éteignez pas la SpectroBox pendant l'installation.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if rep == QMessageBox.StandardButton.Yes:
            self._installer_linux()

    def _installer_linux(self) -> None:
        if self._occupe():
            QMessageBox.warning(self, "Mise à jour",
                                "Une acquisition est en cours. Arrêtez-la avant de mettre Linux à jour.")
            return
        total = len(self._linux_paquets)
        dlg = self._attente("Mise à jour de Linux",
                            f"Installation de {total} mise(s) à jour de Linux…\nN'éteignez pas la SpectroBox.")
        dlg.setRange(0, 2 * total)
        dlg.setValue(0)
        self._linux_dialog = dlg
        self.btn_maj.setEnabled(False)
        self._log(f" Installation de {total} mise(s) à jour de Linux")
        w = LinuxWorker("installer", total=total, parent=self)
        w.ligne.connect(self._on_linux_ligne)
        w.progres.connect(self._on_linux_progres)
        w.installe.connect(self._on_linux_installe)
        self._linux_worker = w
        w.start()

    def _on_linux_ligne(self, texte: str) -> None:
        total = len(self._linux_paquets)
        if len(texte) > 70:
            texte = texte[:70] + "…"
        self._linux_dialog.setLabelText(f"Installation de {total} mise(s) à jour de Linux…\n"
                                        f"N'éteignez pas la SpectroBox.\n\n{texte}")

    def _on_linux_progres(self, fait: int, total: int) -> None:
        self._linux_dialog.setRange(0, total)
        self._linux_dialog.setValue(fait)

    def _on_linux_installe(self, redem: bool, erreur: str) -> None:
        self._linux_dialog.close()
        self.btn_maj.setEnabled(True)
        if erreur:
            self._log(f" Mises à jour de Linux : {erreur}", logging.ERROR)
            QMessageBox.critical(self, "Mise à jour de Linux", erreur)
            return
        self._log(" Mises à jour de Linux installées")
        conseil = redem or mise_a_jour.redemarrage_conseille(self._linux_paquets)
        texte = ("Mises à jour de Linux installées.\n\n"
                 + ("Il faut redémarrer la SpectroBox pour les utiliser. " if conseil else
                    "Un redémarrage n'est pas indispensable. ")
                 + "Redémarrer maintenant ?")
        rep = QMessageBox.question(self, "Mise à jour de Linux", texte,
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if rep == QMessageBox.StandardButton.Yes:
            self._redemarrer_systeme()

    def _changer_discipline(self) -> None:
        occupe = any(t is not None and t.isRunning() for t in (self.sequence, self.guider))
        occupe = occupe or any(getattr(self, n, None) is not None and getattr(self, n).isActive()
                               for n in ("ap_sequence_timer", "photo_sequence_timer"))
        if occupe:
            QMessageBox.information(self, "Changer de discipline",
                                    "Une séquence ou des poses sont en cours : appuyer d'abord sur ARRÊT.")
            return
        dlg = AstroModeSelectorDialog(self, last_mode=self.obs_mode)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.selected_mode:
            return
        nouveau = dlg.selected_mode
        if nouveau == self.obs_mode:
            return
        self._save_settings()
        # Première fois dans cette discipline : on reprend le matériel déjà réglé (même télescope)
        if self.settings.value(f"dev_driver/{nouveau}/MONTURE") is None:
            for role, _defaut in self.DEVICE_ROLES:
                if role == "SPECTRO":
                    continue
                for cle in ("dev_active", "dev_driver", "dev_device"):
                    v = self.settings.value(f"{cle}/{self.obs_mode}/{role}")
                    if v is not None:
                        self.settings.setValue(f"{cle}/{nouveau}/{role}", v)
        self._log(f" Passage en {NOMS_DISCIPLINE.get(nouveau, nouveau)} : l'appli redémarre")
        self._redemarrer_appli(discipline=nouveau)

    def _redemarrer_appli(self, discipline: str = "") -> None:
        """Relance l'appli sur place. os.execv saute les fonctions atexit : on les appelle ici."""
        if discipline:
            self._discipline_suivante = discipline
        self._save_settings()
        self.settings.sync()
        self.stop_all()
        for arret in (self.server.stop, self.client.disconnect, pi_hw.cleanup):
            try:
                arret()
            except Exception:
                pass
        mise_a_jour.relancer()

    def _confirm_reboot(self) -> None:
        reply = QMessageBox.question(
            self, "Confirmer redémarrage",
            f"Voulez-vous vraiment redémarrer l'{APP_NAME} ?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._redemarrer_systeme()

    def _redemarrer_systeme(self) -> None:
        self._log(" Redémarrage du système...")
        self._save_settings()
        self.settings.sync()
        try:
            subprocess.run(["systemctl", "reboot"], check=True)
        except Exception:
            try:
                subprocess.run(["reboot"], check=True)
            except Exception:
                subprocess.run(["sudo", "reboot"])

    def _confirm_shutdown(self) -> None:
        reply = QMessageBox.question(
            self, "Confirmer l'arrêt",
            f"Voulez-vous vraiment éteindre l'{APP_NAME} ?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._log(" Arrêt du système...")
            try:
                subprocess.run(["systemctl", "poweroff"], check=True)
            except Exception:
                try:
                    subprocess.run(["poweroff"], check=True)
                except Exception:
                    subprocess.run(["sudo", "poweroff"])

    def _connect_devices(self) -> None:
        # CONNECTER touché (ou profil choisi) pendant l'attente de la connexion toute seule
        if self._attente_auto is not None:
            self._attente_auto.stop()
        if self.mode() is AppMode.HARDWARE:
            # LANCER se rallume quand tout le matériel coché aura répondu
            self.btn_go.setEnabled(False)
            voulus = [p for p in self._pilotes_coches() if shutil.which(p)]
            if self.server.en_marche():
                if sorted(voulus) != sorted(self.server.pilotes):
                    self._log(" Choix du matériel changé : serveur INDI relancé avec les nouveaux pilotes")
                    self.client.disconnect()
                    if not self._demarrer_serveur(interactif=True):
                        self._fin_connexion_auto()
                        return
            elif not IndiServerManager.port_occupe():
                if not self._demarrer_serveur(interactif=True):
                    self._fin_connexion_auto()
                    return
        ok, msg = self.client.connect()
        if not ok:
            self._fin_connexion_auto()
            self._log(f" Connexion INDI : {msg}", logging.ERROR)
            return

        self._log(" Connexion aux matériels en cours...")
        # 1.5 s : laisser le temps aux drivers d'annoncer leurs équipements
        # (DRIVER_INFO) pour que les vrais noms (ex: "ZWO CCD ASI178MM")
        # remplacent les valeurs par défaut dans les listes déroulantes.
        QTimer.singleShot(1500, self._send_connect_commands)

    def _send_connect_commands(self) -> None:
        self._port_absent_signale = False
        self._refresh_discovered_devices()
        for role, d in self.devices.items():
            if not d["active"].isChecked() or self._pilote_absent(d):
                continue
            device_name = self._resolve_device_name(role)
            if device_name:
                self._connecter_appareil(device_name)
                self._set_led(d["led"], "busy")

        # Lancer la surveillance périodique de l'état réel de connexion
        self._connection_check_count = 0
        self._connection_timer = QTimer(self)
        self._connection_timer.timeout.connect(self._check_devices_connected)
        self._connection_timer.start(500)

    def _connecter_appareil(self, device_name: str) -> None:
        """Envoie CONNECT, après avoir donné au pilote un port série qui existe.

        Les pilotes série INDI démarrent sur /dev/ttyUSB0, et leur recherche
        automatique ne se lance que s'ils voient au moins deux ports : avec un
        Teensy seul (/dev/ttyACM0), la monture ne se connectait jamais.
        """
        port = self.client.device_ports.get(device_name)
        if port and not os.path.exists(port):
            pris = {
                os.path.realpath(p)
                for d, p in self.client.device_ports.items()
                if d != device_name and p and os.path.exists(p)
            }
            libres = [p for p in ports_serie_detectes() if os.path.realpath(p) not in pris]
            if libres:
                self.client.set_device_port(device_name, libres[0])
                self._log(f" {device_name} : pas de port {port}, essai sur {libres[0]}")
            elif not getattr(self, "_port_absent_signale", False):
                self._port_absent_signale = True
                self._log(f" {device_name} : aucun port série libre trouvé (câble USB branché ?)",
                          logging.WARNING)
        self.client.connect_device(device_name)

    def _check_devices_connected(self) -> None:
        self._connection_check_count += 1
        all_connected = True
        # Les équipements peuvent s'annoncer tardivement (caméras ZWO…) :
        # rafraîchir les listes à chaque passage
        self._refresh_discovered_devices()

        for role, d in self.devices.items():
            if not d["active"].isChecked():
                self._set_led(d["led"], "idle")
                continue
            if self._pilote_absent(d):
                self._set_led(d["led"], "bad")   # pilote pas installé : ligne laissée de côté
                continue
            device_name = self._resolve_device_name(role)
            # En mode matériel, on ne fait confiance qu'à l'état INDI réel —
            # même pour les drivers simulateurs (ils se connectent vraiment).
            if self.mode() is AppMode.SIMULATION:
                status = "Connected"
            else:
                status = self.client.device_states.get(device_name, "Connecting")

            if status == "Connected":
                self._set_led(d["led"], "on")
            elif status == "Failed":
                all_connected = False
                self._set_led(d["led"], "bad")
            else:
                all_connected = False
                # Laisser en Orange (Busy). Relancer CONNECT toutes les 2 s :
                # si l'équipement s'est annoncé après le 1er envoi (caméras
                # USB lentes), la commande initiale visait un ancien nom.
                if device_name and self._connection_check_count % 4 == 0:
                    self._connecter_appareil(device_name)

        # Timeout après 20 secondes (40 itérations de 500ms) ou si tout est
        # connecté — les caméras USB (ZWO…) peuvent être lentes à s'annoncer
        if all_connected or self._connection_check_count >= 40:
            self._connection_timer.stop()
            self._fin_connexion_auto()
            nom = self._profil_actuel()
            if nom and self._profils()[nom].get("materiel") != self._materiel_actuel():
                self._log(f" Le matériel réglé n'est plus celui du profil « {nom} » : "
                          "toucher Enregistrer (onglet Matériel) pour le garder")
            if all_connected:
                self.btn_go.setEnabled(True)
                self._log(" Tous les matériels physiques sont RÉELLEMENT CONNECTÉS")
                self._save_settings()
            else:
                failed = []
                for role, d in self.devices.items():
                    if not d["active"].isChecked() or self._pilote_absent(d):
                        continue
                    device_name = self._resolve_device_name(role)
                    if self.mode() is AppMode.SIMULATION:
                        status = "Connected"
                    else:
                        status = self.client.device_states.get(device_name, "Connecting")
                    if status != "Connected":
                        failed.append(f"{role} ({device_name})")
                        self._set_led(d["led"], "bad")
                self.btn_go.setEnabled(self.mode() is AppMode.SIMULATION)
                self._log(f" Échec de connexion réelle pour : {', '.join(failed)}", logging.ERROR)

    # =======================================================================
    # FOCUS
    # =======================================================================

    def _manque_pour_focus(self, camera_aussi: bool) -> List[str]:
        """Ce qui manque en matériel réel pour la mise au point (liste vide = tout est prêt)."""
        if self.mode() is not AppMode.HARDWARE:
            return []
        if not self.client.connected:
            return ["Le matériel n'est pas connecté : toucher CONNECTER (onglet Matériel)."]
        manque = []
        role_foc = self.cb_active_focuser.currentText()
        foc = self._device_actif(role_foc) if role_foc else ""
        if not foc:
            manque.append("Aucun focuseur : cocher la ligne FOCUS dans l'onglet Matériel, puis CONNECTER.")
        elif self.client.device_states.get(foc) != "Connected":
            manque.append(f"Le focuseur « {foc} » n'est pas connecté : vérifier son câble, puis CONNECTER.")
        elif not self.client.has_property(foc, "ABS_FOCUS_POSITION"):
            manque.append(f"« {foc} » n'accepte pas de position de mise au point : "
                          "choisir un autre appareil dans la ligne FOCUS.")
        if camera_aussi:
            cam = self._device_actif("SCIENCE")
            if not cam:
                manque.append("Aucune caméra pour juger la netteté : cocher la ligne SCIENCE "
                              "dans l'onglet Matériel, puis CONNECTER.")
            elif self.client.device_states.get(cam) != "Connected":
                manque.append(f"La caméra « {cam} » n'est pas connectée : vérifier son câble, puis CONNECTER.")
        return manque

    def _dire_manque(self, titre: str, manque: List[str]) -> None:
        for m in manque:
            self._log(f" {titre} : {m}", logging.WARNING)
        pi_hw.beep(0.8, 1)
        QMessageBox.warning(self, titre, "\n\n".join(manque))

    def move_focus(self, step: int) -> None:
        manque = self._manque_pour_focus(camera_aussi=False)
        if manque:
            self._dire_manque("Mise au point impossible", manque)
            return
        new_pos = self.spin_focus.value() + step
        self.spin_focus.setValue(new_pos)
        focus_state.set_position(new_pos)
        if self.mode() is AppMode.HARDWARE and self.client.connected:
            active_foc = self.cb_active_focuser.currentText() or "FOCUS"
            self.client.move_focus_absolute(new_pos, self._resolve_device_name(active_foc))
        # En simu : mettre à jour le spectre si affiché
        if self._spectrum_ready:
            self._regenerate_spectrum()

    def _make_roi_provider(self) -> Callable[[], Optional[np.ndarray]]:
        """Fabrique un fournisseur de ROI sûr pour le thread d'autofocus.

        Les bornes de la ROI sont lues ici (thread UI) ; le worker ne fait
        ensuite que du numpy pur — aucun accès aux widgets Qt hors du
        thread principal.
        """
        pos = self.roi.pos()
        size = self.roi.size()
        x0, y0 = int(pos.x()), int(pos.y())
        rw, rh = max(1, int(size.x())), max(1, int(size.y()))

        materiel = self.mode() is AppMode.HARDWARE and self.client.connected
        camera = self._device_actif("SCIENCE")
        pose_s = float(min(self.spin_pose.value(), 5))
        client = self.client

        def provider() -> Optional[np.ndarray]:
            if materiel:
                if not camera:
                    raise RuntimeError("pas de caméra SCIENCE active")
                res = client.capture(camera, pose_s)
                if res is None:
                    return None
                img = res[0]
            else:
                img = HighFiSimulators.generate_2d_spectrum()
            ih, iw = img.shape
            # ROI en coordonnées image : x = colonnes, y = lignes
            c0, c1 = max(0, x0), min(iw, x0 + rw)
            r0, r1 = max(0, y0), min(ih, y0 + rh)
            region = img[r0:r1, c0:c1]
            return region if region.size > 0 else None

        return provider

    def run_autofocus(self) -> None:
        if self.autofocus is not None and self.autofocus.isRunning():
            self._log(" Autofocus déjà en cours")
            return
        manque = self._manque_pour_focus(camera_aussi=True)
        if manque:
            self._dire_manque("Autofocus impossible", manque)
            return
        self.tabs.setCurrentIndex(3)
        self.btn_af.setEnabled(False)
        self.vc_points.setData(x=[], y=[])
        self.vc_fit.setData(x=[], y=[])

        active_foc = self.cb_active_focuser.currentText() or "FOCUS"
        self.autofocus = AutofocusWorker(
            self.client,
            self._resolve_device_name(active_foc),
            self.spin_focus.value(),
            self._make_roi_provider(),
            self.mode(),
        )
        self.autofocus.log_sig.connect(self._log)
        self.autofocus.update_foc.connect(self.spin_focus.setValue)
        self.autofocus.vcurve_sig.connect(self._update_vcurve)
        self.autofocus.finished_sig.connect(self._on_autofocus_done)
        self.autofocus.start()

    def _update_vcurve(self, positions: List[int], scores: List[float]) -> None:
        pos_arr = np.asarray(positions, dtype=float)
        score_arr = np.asarray(scores, dtype=float)
        self.vc_points.setData(x=pos_arr, y=score_arr)
        if len(positions) < 4:
            return
        try:
            p0 = [-1.0, pos_arr[int(np.argmax(score_arr))], float(np.max(score_arr))]
            popt, _ = curve_fit(
                AutofocusWorker._parabola, pos_arr, score_arr, p0=p0, maxfev=2000
            )
            x_fit = np.linspace(pos_arr[0], pos_arr[-1], 200)
            self.vc_fit.setData(x=x_fit, y=AutofocusWorker._parabola(x_fit, *popt))
        except Exception:
            pass

    def _on_autofocus_done(self, best_pos: int) -> None:
        self.btn_af.setEnabled(True)
        self._log(f" Autofocus terminé → position {best_pos}")
        pi_hw.beep(0.1, 2)  # Deux bips courts pour signaler la fin d'autofocus
        if self._spectrum_ready:
            self._regenerate_spectrum()

    # =======================================================================
    # SÉQUENCE
    # =======================================================================

    def run_sequence(self) -> None:
        if self.sequence is not None and self.sequence.isRunning():
            self._log(" Séquence déjà en cours")
            return
        if self.cb_target.currentText() in PLANETES:
            self.upd_coords()          # les planètes bougent : position du moment
        self.tabs.setCurrentIndex(0)
        self.btn_go.setEnabled(False)
        self.prog_seq.setValue(0)
        self._spectrum_ready = False
        self.prog_pose.setVisible(False)
        self.prog_pose.setValue(0)
        self._drift_history_x.clear()
        self._drift_history_y.clear()
        self._drift_history_rms.clear()

        params = SequenceParams(
            ra_hours=self.ra_spin.value(),
            dec_degrees=self.dec_spin.value(),
            mount_devices=self._selected_mounts(),
            mode=self.mode(),
            pose_duration_s=self.spin_pose.value(),
            role_astrometrie=self._role_astrometrie(),
            camera_astrometrie=self._device_actif(self._role_astrometrie()),
            exposition_astrometrie_s=max(2.0, 2 * self.spin_guide_exp.value()),
            camera_guidage=self._device_actif("GUIDE") if self.obs_mode == "spectro" else "",
            guidage_fente=self.obs_mode == "spectro",
        )
        self.sequence = SequenceWorker(params, self.client)
        self.sequence.log_sig.connect(self._log)
        self.sequence.finder_sig.connect(self._show_finder_image)
        self.sequence.update_foc_sig.connect(self.spin_focus.setValue)
        self.sequence.progress_sig.connect(self.prog_seq.setValue)
        self.sequence.centering_sig.connect(self._update_centering_status)
        self.sequence.ready_guide_sig.connect(self._start_guiding)
        self.sequence.finished_sig.connect(self._on_sequence_finished)
        self.sequence.start()

    def _on_sequence_finished(self, ok: bool) -> None:
        # Réactiver le bouton LANCER (bug corrigé)
        guidage = self.guider is not None and self.guider.isRunning()
        if not guidage:
            self.btn_go.setEnabled(self.mode() is AppMode.SIMULATION or self.client.connected)
        if not ok:
            pi_hw.beep(0.8, 1)  # Un bip long pour signaler une erreur ou annulation de séquence
        else:
            pi_hw.beep(0.4, 1)  # Un bip moyen pour signaler le succès de la séquence

    def _update_centering_status(self, dx: float, dy: float, status: str) -> None:
        self.lbl_slit_status.setText(f"{status}   ΔX={dx:+.1f}px   ΔY={dy:+.1f}px")

    def _viseur_actif(self) -> bool:
        d = getattr(self, "devices", {}).get("VISEUR")
        return d is not None and d["active"].isChecked()

    def _role_astrometrie(self) -> str:
        """Le viseur est facultatif : sans lui, l'astrométrie se fait sur la caméra de guidage,
        et en astrophoto / photométrie sans caméra de guidage, sur la caméra principale."""
        if self._viseur_actif():
            return "VISEUR"
        if self.obs_mode != "spectro":
            d_g, d_s = self.devices.get("GUIDE"), self.devices.get("SCIENCE")
            if (d_g is None or not d_g["active"].isChecked()) and d_s is not None and d_s["active"].isChecked():
                return "SCIENCE"
        return "GUIDE"

    def _show_finder_image(self, img_hw: np.ndarray) -> None:
        """Affiche une image (H, W) d'astrométrie : dans le viseur, ou dans l'onglet Autoguidage sans viseur."""
        self.latest_finder_img = img_hw.copy()
        if self._role_astrometrie() == "SCIENCE":
            vue = self.view_sci_ap if self.obs_mode == "astrophoto" else self.view_sci_photo
            vue.setImage(img_hw, autoRange=False, autoLevels=False,
                         levels=(np.percentile(img_hw, 1), np.percentile(img_hw, 99.5)),
                         axes={"x": 1, "y": 0})
            self.tabs.setCurrentIndex(2)
            return
        if not self._viseur_actif():
            self.view_guide.setImage(
                img_hw, autoRange=False, autoLevels=False,
                levels=(np.percentile(img_hw, 1), np.percentile(img_hw, 99.5)),
                axes={"x": 1, "y": 0},
            )
            if self.tabs.currentIndex() == 0 or not self.tabs.isTabVisible(self.tabs.currentIndex()):
                self.tabs.setCurrentIndex(1)
            return
        self.view_finder.setImage(
            img_hw, autoRange=False, autoLevels=False,
            levels=(np.percentile(img_hw, 1), np.percentile(img_hw, 99.5)),
            axes={"x": 1, "y": 0},
        )

    # =======================================================================
    # GUIDAGE
    # =======================================================================

    def _start_guiding(self, nasa_img: np.ndarray) -> None:
        # Arrêter proprement un éventuel guidage précédent avant d'en relancer un
        if self.guider is not None and self.guider.isRunning():
            self.guider.stop()
            self.guider.wait(2000)
        if self.mode() is AppMode.HARDWARE:
            self._start_guiding_materiel()
            return
        pi_hw.set_guiding(True)
        pi_hw.beep(0.2, 1)  # Un bip court pour signaler le début du guidage
        self.tabs.setCurrentIndex(1)
        self.lbl_slit_status.setText(" Objet hors fente — mise sur la fente en cours…")
        self._set_slit_banner(False)
        h, w = nasa_img.shape
        self._slit_cx = w / 2.0
        self._slit_cy = h / 2.0
        self.slit_rect.setPos(self._slit_cx, self._slit_cy)

        self.guider = GuiderWorker(
            client=self.client,
            mount_devices=self._selected_mounts(),
            guide_device=self._resolve_device_name("GUIDE"),
            exposure_s=0.8,
            mode=self.mode(),
            nasa_img_hw=nasa_img,
            pose_duration_s=self.spin_pose.value(),
            pid=self.pid_config,
            calibration=self.guide_calib,
            stack_count=self.spin_stack.value(),
        )
        self.guider.update_ui.connect(self._update_guide_ui)
        self.guider.log_sig.connect(self._log)
        self.guider.fwhm_sig.connect(
            lambda v: self.lbl_fwhm.setText(f"FWHM: {v:.1f}px")
        )
        self.guider.slit_sig.connect(self._update_slit_indicator)
        self.guider.pose_sig.connect(self._on_pose_progress)
        self.guider.pose_done_sig.connect(self._on_pose_done)
        self.guider.finished_sig.connect(self._on_guider_finished)
        self.guider.start()

    def _start_guiding_materiel(self) -> None:
        """Guidage sur la fente avec les vraies images (même méthode que Spectro Ekos)."""
        pi_hw.set_guiding(True)
        pi_hw.beep(0.2, 1)
        self.tabs.setCurrentIndex(1)
        self.lbl_slit_status.setText(" Recherche de la fente…")
        self._set_slit_banner(False)
        cible = getattr(self.sequence, "cible_px", None) if self.sequence is not None else None
        guide = self._device_actif("GUIDE")
        etal = self._etalonnage
        if etal is not None and getattr(self, "_etalonnage_pour", "") != self._cle_etalonnage():
            self._log(" Étalonnage du guidage fait avec une autre caméra ou monture : il sera refait")
            etal = None
        self.guider = GuidageFenteWorker(
            client=self.client,
            mount_devices=self._selected_mounts(),
            guide_device=guide,
            science_device=self._device_actif("SCIENCE"),
            exposure_s=self.spin_guide_exp.value(),
            pose_duration_s=self.spin_pose.value(),
            stack_count=self.spin_stack.value(),
            etalonnage=etal,
            fente_secours=self._fente_manuelle,
            cible_px=cible,
            reaction=self.reaction_guidage,
        )
        self.guider.update_ui.connect(self._update_guide_ui)
        self.guider.log_sig.connect(self._log)
        self.guider.fwhm_sig.connect(lambda v: self.lbl_fwhm.setText(f"FWHM: {v:.1f}px"))
        self.guider.slit_sig.connect(self._update_slit_indicator)
        self.guider.slit_found_sig.connect(self._on_fente_trouvee)
        self.guider.etalonnage_sig.connect(self._on_etalonnage)
        self.guider.pose_sig.connect(self._on_pose_progress)
        self.guider.pose_done_sig.connect(self._on_pose_done)
        self.guider.finished_sig.connect(self._on_guider_finished)
        self.guider.start()

    def _on_fente_trouvee(self, fente) -> None:
        """Dessine la vraie fente (position, angle, largeur) sur l'image de guidage."""
        self._slit_cx, self._slit_cy = fente.point(0.0, 0.0)
        longueur = fente.length if fente.length > 20 else 80.0
        largeur = max(fente.width, 2.0)
        self.slit_rect.setRect(-largeur / 2, -longueur / 2, largeur, longueur)
        self.slit_rect.setRotation(-fente.angle_deg)
        self.slit_rect.setPos(self._slit_cx, self._slit_cy)

    def _cle_etalonnage(self) -> str:
        """L'étalonnage ne vaut que pour cette caméra de guidage et ces montures."""
        return f"{self._device_actif('GUIDE')}|{','.join(self._selected_mounts())}"

    def _on_etalonnage(self, cal) -> None:
        self._etalonnage = cal
        self._etalonnage_pour = self._cle_etalonnage()
        self.settings.setValue("guide/etalonnage", json.dumps(cal.to_dict()))
        self.settings.setValue("guide/etalonnage_pour", self._etalonnage_pour)
        self._afficher_etalonnage()

    def _charger_etalonnage(self) -> None:
        brut = self.settings.value("guide/etalonnage")
        self._etalonnage = None
        self._etalonnage_pour = str(self.settings.value("guide/etalonnage_pour", "") or "")
        if brut:
            try:
                cal = EtalonnageGuidage.from_dict(json.loads(str(brut)))
                if cal.done:
                    self._etalonnage = cal
            except (ValueError, TypeError):
                pass
        self._afficher_etalonnage()

    def _afficher_etalonnage(self) -> None:
        cal = self._etalonnage
        if cal is None:
            self.lbl_etalonnage.setText("Étalonnage : pas encore fait")
        else:
            self.lbl_etalonnage.setText(f"Étalonnage : {cal.date} ({cal.angle_between_axes():.0f}°)")

    def _oublier_etalonnage(self) -> None:
        self._etalonnage = None
        self.settings.remove("guide/etalonnage")
        self.settings.remove("guide/etalonnage_pour")
        self._afficher_etalonnage()
        self._log(" Étalonnage du guidage oublié : il sera refait au prochain guidage")

    def _device_actif(self, role: str) -> str:
        """Nom de l'appareil d'un rôle, ou "" si sa ligne est décochée."""
        d = getattr(self, "devices", {}).get(role)
        if d is None or not d["active"].isChecked():
            return ""
        return self._resolve_device_name(role)

    def _parquer(self, parquer: bool) -> None:
        if self.mode() is not AppMode.HARDWARE or not self.client.connected:
            self._log(" Parquer / déparquer : seulement en matériel réel, une fois connecté")
            return
        for m in self._selected_mounts():
            if not self.client.has_property(m, "TELESCOPE_PARK"):
                self._log(f" {m} : son pilote ne gère pas le parking", logging.WARNING)
                continue
            self.client.park(m, parquer)
            self._log(f" {m} : {'parking demandé' if parquer else 'déparquée'}")

    def _update_guide_ui(
        self, img_hw: np.ndarray, cx: float, cy: float,
        dx: float, dy: float, rms: float, p1: float, p995: float
    ) -> None:
        self.view_guide.setImage(
            img_hw, autoRange=False, autoLevels=False,
            levels=(p1, p995),
            axes={"x": 1, "y": 0},
        )
        color = self._col("star_ok" if abs(dx) < 3 else ("star_warn" if abs(dx) < 8 else "star_bad"))
        self.star_marker.setData(
            pos=[(cx, cy)], symbol="+", size=24, pen=pg.mkPen(color, width=2), brush=pg.mkBrush(color)
        )

        if abs(dx) > 2 or abs(dy) > 2:
            self.error_line.setData([cx, self._slit_cx], [cy, self._slit_cy])
        else:
            self.error_line.setData([], [])

        self._drift_history_x.append(dx)
        self._drift_history_y.append(dy)
        self._drift_history_rms.append(rms)
        self.curve_dx.setData(list(self._drift_history_x))
        self.curve_dy.setData(list(self._drift_history_y))
        self.curve_rms.setData(list(self._drift_history_rms))

        # Histogramme radial
        errs = [np.sqrt(x ** 2 + y ** 2)
                for x, y in zip(self._drift_history_x, self._drift_history_y)]
        if len(errs) > 5:
            counts, edges = np.histogram(errs, bins=12, range=(0, 8))
            centers = (edges[:-1] + edges[1:]) / 2
            self.hist_item.setOpts(
                x=centers, height=counts, width=(edges[1] - edges[0]) * 0.8
            )

        self.lbl_rms.setText(f"RMS: {rms:.2f}px")
        self.lbl_pid.setText(f"Réaction : {REACTIONS_GUIDAGE[self.reaction_guidage]['titre']}")

    def _update_slit_indicator(self, cx: float, cy: float, in_slit: bool) -> None:
        self._slit_inside = in_slit
        if in_slit:
            self.lbl_slit.setText("Fente:  DANS")
            self.lbl_slit.setStyleSheet(f"color:{self._col('ok')}; font-weight:bold;")
            self.slit_rect.setPen(pg.mkPen(color=self._col("slit_in"), width=2))
            self.slit_rect.setBrush(pg.mkBrush(*self._col("slit_in_fill")))
            if not self._spectrum_ready:
                self.lbl_slit_status.setText(" Dans la fente — pose en cours…")
                self._set_slit_banner(True)
        else:
            self.lbl_slit.setText("Fente:  HORS")
            self.lbl_slit.setStyleSheet(f"color:{self._col('bad')}; font-weight:bold;")
            self.slit_rect.setPen(pg.mkPen(color=self._col("slit_out"), width=2))
            self.slit_rect.setBrush(pg.mkBrush(*self._col("slit_out_fill")))
            if not self._spectrum_ready:
                self.lbl_slit_status.setText(" Hors fente — retour sur la fente…")
                self._set_slit_banner(False)

    def _on_pose_progress(self, frames_done: int, frames_total: int) -> None:
        pct = int(frames_done / max(frames_total, 1) * 100)
        self.prog_pose.setValue(pct)
        unite = "s" if self.mode() is AppMode.HARDWARE else "images guide"
        self.prog_pose.setFormat(f"Pose : {pct}% ({frames_done}/{frames_total} {unite})")
        if not self.prog_pose.isVisible():
            self.prog_pose.setVisible(True)

    def _on_pose_done(self, spec2d: Optional[np.ndarray]) -> None:
        self._spectrum_ready = True
        self.prog_pose.setValue(100)
        pi_hw.beep(0.1, 3)  # Trois bips courts pour signaler la fin d'exposition et de stacking
        self.prog_pose.setFormat(" Pose terminée")
        if spec2d is not None:
            self.latest_spectrum_2d = spec2d
            self._show_spectrum_image(spec2d)
        self.view_sci.setVisible(True)
        self.plot_spectrum.setVisible(True)
        self.tabs.setCurrentIndex(2)
        self._update_profile()
        self._log(" Spectre disponible → onglet SCIENCE")

    def _on_guider_finished(self) -> None:
        pi_hw.set_guiding(False)
        # Réactivation du bouton une fois que tout est arrêté
        self.btn_go.setEnabled(self.mode() is AppMode.SIMULATION or self.client.connected)

    # =======================================================================
    # SCIENCE : PROFIL, CALIBRATION, EXPORTS
    # =======================================================================

    def _show_spectrum_image(self, img_hw: np.ndarray) -> None:
        """Affiche un spectre 2D (H, W) avec axes explicites."""
        display = img_hw
        if self.dark_frame is not None and self.dark_frame.shape == img_hw.shape:
            display = np.clip(img_hw - self.dark_frame, 0, None)
        self.view_sci.setImage(
            display, autoRange=False, autoLevels=True, axes={"x": 1, "y": 0}
        )

    def _regenerate_spectrum(self) -> None:
        """Regénère le spectre (utile si le focus change en simu)."""
        self.latest_spectrum_2d = HighFiSimulators.generate_2d_spectrum()
        self._show_spectrum_image(self.latest_spectrum_2d)
        self._update_profile()

    def _update_profile(self) -> None:
        if self.latest_spectrum_2d is None:
            return
        img = self.latest_spectrum_2d
        if self.dark_frame is not None and self.dark_frame.shape == img.shape:
            img = np.clip(img - self.dark_frame, 0, None)
        region = self.roi.getArrayRegion(img, self.view_sci.getImageItem(), axes=(1, 0))
        if region is None or region.size == 0:
            return
        profile = np.mean(region, axis=1) if region.ndim == 2 else region.flatten()
        if len(profile) < 2:
            return

        x0 = max(0, int(self.roi.pos().x()))
        if self.wl_axis is not None and len(self.wl_axis) >= x0 + len(profile):
            self.curve_spectrum.setData(x=self.wl_axis[x0 : x0 + len(profile)], y=profile)
            self.plot_spectrum.setLabel("bottom", "Longueur d'onde", units="Å")
        else:
            # Axe en pixels
            self.curve_spectrum.setData(x=np.arange(x0, x0 + len(profile)), y=profile)
            self.plot_spectrum.setLabel("bottom", "Pixel")

        # Calcul d'un "Score de Focus Spectroscopique"
        # Plus les raies d'absorption ou d'émission sont nettes, plus le gradient
        # (la dérivée) du signal 1D est fort. La variance du gradient est un
        # excellent indicateur de la qualité de la mise au point du spectroscope !
        try:
            grad = np.gradient(profile)
            focus_score = np.var(grad)
            self.lbl_focus_score.setText(f"Focus Spectroscopique (Netteté) : {focus_score:.1f}")
        except Exception:
            self.lbl_focus_score.setText("Focus Spectroscopique (Netteté) : Erreur")

    def _open_calibration(self) -> None:
        spec_w = (
            self.latest_spectrum_2d.shape[1]
            if self.latest_spectrum_2d is not None
            else self.SPECTRUM_WIDTH_PX
        )
        self.cal_widget.set_spectrum_width(spec_w)
        self.cal_widget.show()
        self.cal_widget.raise_()

    def _on_spectrum_click(self, evt) -> None:
        """Clic sur le plot → injecte la position EN PIXELS dans le widget de calibration.

        Bug corrigé : si un axe en Å était actif, la valeur était envoyée
        comme si c'étaient des pixels. Désormais, on reconvertit.
        """
        try:
            view_pos = self.plot_spectrum.plotItem.vb.mapSceneToView(evt.scenePos())
            x_val = float(view_pos.x())
            spec_w = (
                self.latest_spectrum_2d.shape[1]
                if self.latest_spectrum_2d is not None
                else self.SPECTRUM_WIDTH_PX
            )

            if self.wl_axis is not None and len(self.wl_axis) > 1:
                # Axe en Å : reconvertir en pixels via interpolation inverse
                wl_arr = np.asarray(self.wl_axis)
                if wl_arr[0] < wl_arr[-1]:
                    px = int(np.clip(
                        np.interp(x_val, wl_arr, np.arange(len(wl_arr))),
                        0, len(wl_arr) - 1
                    ))
                else:
                    px = int(np.clip(
                        np.interp(x_val, wl_arr[::-1], np.arange(len(wl_arr))[::-1]),
                        0, len(wl_arr) - 1
                    ))
            else:
                px = int(np.clip(x_val, 0, spec_w - 1))

            self.cal_widget.set_spectrum_width(spec_w)
            self.cal_widget.set_cursor_px(px)
        except Exception as exc:
            logger.debug("clic spectre : %s", exc)

    def _apply_calibration(self, px_axis: np.ndarray, wl_axis: np.ndarray) -> None:
        # Bug corrigé : px_axis est effectivement utilisé pour l'alignement
        if len(px_axis) != len(wl_axis):
            self._log(" Calibration : longueurs px_axis/wl_axis incohérentes",
                      logging.ERROR)
            return
        self.wl_axis = np.asarray(wl_axis, dtype=float)
        self._log(f" Calibration appliquée : {wl_axis[0]:.0f}–{wl_axis[-1]:.0f} Å")

        # Marquer les raies connues
        for item in self.line_markers:
            self.plot_spectrum.removeItem(item)
        self.line_markers.clear()
        wl_min, wl_max = min(wl_axis[0], wl_axis[-1]), max(wl_axis[0], wl_axis[-1])
        for name, wl in SPECTRAL_LINES.items():
            if wl_min <= wl <= wl_max:
                line = pg.InfiniteLine(
                    pos=wl, angle=90,
                    pen=self._dash_pen("line"),
                    label=name,
                    labelOpts={"color": self._col("line_label"), "position": 0.9},
                )
                self.plot_spectrum.addItem(line)
                self.line_markers.append(line)
        self._update_profile()

    def _load_dark(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Charger un dark", "", "FITS (*.fits *.fit);;Tous (*)"
        )
        if not path:
            return
        try:
            with fits.open(path) as hdul:
                data = hdul[0].data.astype(np.float32)
            self.dark_frame = data
            self._log(f" Dark chargé : {path} (shape={data.shape})")
            if self.latest_spectrum_2d is not None:
                self._show_spectrum_image(self.latest_spectrum_2d)
                self._update_profile()
        except Exception as exc:
            self._log(f" Échec chargement dark : {exc}", logging.ERROR)

    def _export_csv(self) -> None:
        if self.latest_spectrum_2d is None:
            self._log(" Aucun spectre à exporter")
            return
        default = f"spectrum_{datetime.now():%Y%m%d_%H%M%S}.csv"
        path, _ = QFileDialog.getSaveFileName(
            self, "Exporter le profil en CSV", default, "CSV (*.csv)"
        )
        if not path:
            return
        img = self.latest_spectrum_2d
        if self.dark_frame is not None and self.dark_frame.shape == img.shape:
            img = np.clip(img - self.dark_frame, 0, None)
        region = self.roi.getArrayRegion(
            img, self.view_sci.getImageItem(), axes=(1, 0)
        )
        if region is None or region.size == 0:
            return
        profile = np.mean(region, axis=1) if region.ndim == 2 else region.flatten()
        x0 = max(0, int(self.roi.pos().x()))
        pixels = np.arange(x0, x0 + len(profile))
        if self.wl_axis is not None and len(self.wl_axis) >= x0 + len(profile):
            data = np.column_stack([pixels, self.wl_axis[x0 : x0 + len(profile)], profile])
            header = "pixel,wavelength_angstrom,intensity_adu"
        else:
            data = np.column_stack([pixels, profile])
            header = "pixel,intensity_adu"
        np.savetxt(path, data, delimiter=",", header=header, comments="")
        self._log(f"Spectre exporté → {path}")

    def _export_fits(self) -> None:
        if self.latest_spectrum_2d is None:
            self._log(" Aucun spectre à exporter")
            return
        default = f"spectrum_{datetime.now():%Y%m%d_%H%M%S}.fits"
        path, _ = QFileDialog.getSaveFileName(
            self, "Exporter en FITS", default, "FITS (*.fits)"
        )
        if not path:
            return
        hdu = fits.PrimaryHDU(self.latest_spectrum_2d.astype(np.float32))
        hdr = hdu.header
        hdr["INSTRUME"] = APP_NAME
        hdr["OBSERVER"] = os.environ.get("USER", "unknown")
        hdr["DATE-OBS"] = datetime.now(timezone.utc).isoformat()
        hdr["EXPTIME"] = self.spin_pose.value()
        hdr["RA"] = self.ra_spin.value() * 15.0
        hdr["DEC"] = self.dec_spin.value()
        hdr["OBJECT"] = self.cb_target.currentText()
        if self.wl_axis is not None and len(self.wl_axis) >= 2:
            # Linear WCS for λ (approx)
            hdr["CRVAL1"] = float(self.wl_axis[0])
            hdr["CDELT1"] = float(self.wl_axis[1] - self.wl_axis[0])
            hdr["CRPIX1"] = 1.0
            hdr["CTYPE1"] = "WAVE"
            hdr["CUNIT1"] = "Angstrom"
        try:
            hdu.writeto(path, overwrite=True)
            self._log(f" FITS écrit → {path}")
        except Exception as exc:
            self._log(f" Export FITS : {exc}", logging.ERROR)

    # =======================================================================
    # DÉTECTION DE FENTE
    # =======================================================================

    def _detect_slit(self) -> None:
        vue = self.view_finder if self._viseur_actif() else self.view_guide
        img = self.latest_finder_img if self.latest_finder_img is not None else vue.image
        if img is None:
            source = "le viseur" if self._viseur_actif() else "la caméra de guidage"
            self._log(f" Aucune image dans {source} — lancez d'abord la séquence")
            return
        # Récupérer image 2D (H, W)
        if img.ndim == 3:
            img2d = img[0] if img.shape[0] == 1 else img[:, :, 0]
        else:
            img2d = img
        self.btn_detect_slit.setEnabled(False)
        self.lbl_slit_detect.setText("Détection…")
        self._slit_worker = SlitDetectorWorker(img2d)
        self._slit_worker.log_sig.connect(self._log)
        self._slit_worker.result_sig.connect(self._on_slit_detected)
        self._slit_worker.finished.connect(self._slit_worker.deleteLater)
        self._slit_worker.start()

    def _on_slit_detected(
        self, result: SlitDetectionResult, overlay: Optional[np.ndarray]
    ) -> None:
        self.btn_detect_slit.setEnabled(True)
        if result.found:
            self._slit_cx = result.cx
            self._slit_cy = result.cy
            # Trait de la fente : recréé à chaque détection (LineSegmentROI n'a pas de setPoints)
            self.view_finder.removeItem(self.slit_overlay)
            self.slit_overlay = pg.LineSegmentROI(
                [[result.x1, result.y1], [result.x2, result.y2]],
                pen=pg.mkPen(color=self._col("slit_overlay"), width=2), movable=False)
            self.view_finder.addItem(self.slit_overlay)
            self.slit_overlay.setVisible(self._viseur_actif())
            self.lbl_slit_detect.setText(
                f" {result.orientation}  L={result.length:.0f}px  "
                f"({result.cx:.0f},{result.cy:.0f})"
            )
            self._slit_detect_ok = True
            self.lbl_slit_detect.setStyleSheet(f"color:{self._col('ok')}; font-weight:bold;")
            if not self._viseur_actif():
                # Sans viseur, la fente est repérée directement sur l'image de guidage
                self._fente_manuelle = slit_from_points((result.x1, result.y1), (result.x2, result.y2))
                self.slit_rect.setPos(result.cx, result.cy)
                self._log(f" Fente trouvée sur la caméra de guidage : ({result.cx:.0f}, {result.cy:.0f}) px")
                return
            if overlay is not None and overlay.ndim == 3:
                # Même convention (H, W) que le reste : y=lignes, x=colonnes
                self.view_finder.setImage(
                    overlay, autoLevels=True, axes={"y": 0, "x": 1, "c": 2}
                )
        else:
            self.slit_overlay.setVisible(False)
            self.lbl_slit_detect.setText(" Non détectée")
            self._slit_detect_ok = False
            self.lbl_slit_detect.setStyleSheet(f"color:{self._col('bad')}; font-weight:bold;")

    # =======================================================================
    # ARRÊT & FERMETURE
    # =======================================================================

    def stop_all(self) -> None:
        """Arrêt coopératif de tous les workers — jamais terminate().

        Bug corrigé : on demande l'arrêt via un flag, puis on attend
        quelques centaines de ms que les threads finissent proprement.
        """
        self._log(" Arrêt demandé")
        # 1. Signaler l'arrêt à tous les workers
        if self.guider is not None and self.guider.isRunning():
            self.guider.stop()
        if self.autofocus is not None and self.autofocus.isRunning():
            self.autofocus.stop()
        if self.sequence is not None and self.sequence.isRunning():
            self.sequence.stop()
        if self._capture_worker is not None and self._capture_worker.isRunning():
            self._capture_worker.stop()

        # 1bis. Stopper aussi les séquences pilotées par timer (astrophoto, photométrie)
        if self.ap_sequence_timer is not None and self.ap_sequence_timer.isActive():
            self.ap_sequence_timer.stop()
            self.btn_sequence_ap.setText("DÉMARRER SÉQUENCE")
        if self.photo_sequence_timer is not None and self.photo_sequence_timer.isActive():
            self.photo_sequence_timer.stop()
            self.btn_photo_run.setText("Lancer Séquence")

        # 2. Stopper les montures actives si connectées
        if self.client.connected and self.mode() is AppMode.HARDWARE:
            for m in self._selected_mounts():
                self.client.abort_slew(m)

        # 3. Attendre la fin (timeout 2s chacun)
        for worker in (self.guider, self.autofocus, self.sequence):
            if worker is not None and worker.isRunning():
                worker.wait(2000)

        pi_hw.set_guiding(False)

        # 4. Réinitialiser UI
        self.prog_seq.setValue(0)
        self.prog_pose.setVisible(False)
        self.btn_go.setEnabled(self.mode() is AppMode.SIMULATION or self.client.connected)
        self.btn_af.setEnabled(True)

    def closeEvent(self, event) -> None:
        # Confirmation si une acquisition est en cours (évite de perdre une pose)
        busy = any(
            w is not None and w.isRunning()
            for w in (self.guider, self.sequence, self.autofocus)
        )
        if busy:
            reply = QMessageBox.question(
                self, "Acquisition en cours",
                "Une acquisition est en cours. Quitter quand même ?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self._save_settings()
        self._clock.stop()
        self.stop_all()
        super().closeEvent(event)




    def _add_device_row(self, role: str, category: str, default_driver: str = "") -> None:
        row_idx = len(self.devices) + 3
        
        cb_active = QCheckBox(role)
        cb_active.setChecked(role != "SPECTRO" or self.obs_mode == "spectro")
        if role == "VISEUR":
            cb_active.setToolTip("Facultatif : sans viseur, l'astrométrie et la détection de la fente "
                                 "se font sur la caméra de guidage.")
        cb_active.toggled.connect(self._on_active_checkbox_toggled)
        
        cb_driver = QComboBox()
        cb_driver.setEditable(True)
        cb_driver.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)

        # Determine category list
        cat_list = self._all_categories.get(category, [])
        if not cat_list and category:
            cat_list = [category]

        # Les simulateurs du rôle sont TOUJOURS proposés en tête de liste :
        # on peut ainsi revenir en simulation après avoir choisi un vrai pilote.
        sims = list(self._all_role_filters.get(role, {}).get(
            "sims", ["CCD Simulator", "Telescope Simulator",
                     "Focuser Simulator", "indi_simulator_dome"]
        ))

        binaries: List[str] = []
        for b in sims + sorted(set(cat_list)):
            if b and not b.startswith("---") and b not in binaries:
                binaries.append(b)

        # Affichage : nom du modèle lisible ; nom technique en donnée + infobulle
        cb_driver.addItem(category if category else "--- PILOTES ---", None)
        cb_driver.model().item(0).setEnabled(False)
        for b in binaries:
            cb_driver.addItem(driver_label(b), b)
            cb_driver.setItemData(cb_driver.count() - 1, b,
                                  Qt.ItemDataRole.ToolTipRole)
        cb_driver.view().setMinimumWidth(300)

        if default_driver:
            idx = cb_driver.findData(default_driver)
            if idx >= 0:
                cb_driver.setCurrentIndex(idx)
            else:
                cb_driver.setCurrentText(default_driver)
        elif cb_driver.count() > 1:
            cb_driver.setCurrentIndex(1)
            
        cb_device = QComboBox()
        cb_device.setEditable(True)
        cb_device.view().setMinimumWidth(260)
        default_device = "Telescope Simulator" if "MONTURE" in role or "MONTURE" in category else \
                         "Focuser Simulator" if "FOCUS" in role or "MISES" in category else \
                         "indi_simulator_dome" if "DOME" in role or "DOMES" in category else \
                         "indi_shelyak_spectro" if "SPECTRO" in role else \
                         "CCD Simulator"
        cb_device.addItem(default_device)
        cb_device.setCurrentText(default_device)
        
        led = QLabel()
        self._set_led(led, "bad")
        
        self.hw_grid.addWidget(cb_active, row_idx, 0)
        self.hw_grid.addWidget(cb_driver, row_idx, 1)
        self.hw_grid.addWidget(cb_device, row_idx, 2)
        self.hw_grid.addWidget(led, row_idx, 3)
        
        self.devices[role] = {
            "active": cb_active,
            "driver": cb_driver,
            "device": cb_device,
            "led": led,
            "category": category
        }
        
        cb_driver.setEnabled(cb_active.isChecked())
        cb_device.setEnabled(cb_active.isChecked())

        # Infobulle = texte complet (utile quand le combo est trop étroit)
        cb_driver.currentTextChanged.connect(cb_driver.setToolTip)
        cb_driver.setToolTip(cb_driver.currentText())
        cb_device.currentTextChanged.connect(cb_device.setToolTip)
        cb_device.setToolTip(cb_device.currentText())

        self._hw_widgets.extend([cb_active, cb_driver, cb_device, led])
        for cb in (cb_driver, cb_device):
            cb.setItemDelegate(QStyledItemDelegate(cb))
            # Les listes peuvent rétrécir pour tenir dans le panneau ; la liste dépliée reste large
            cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            cb.setMinimumContentsLength(6)
        self.hw_grid.setColumnStretch(1, 1)
        self.hw_grid.setColumnStretch(2, 1)

    def _noms_par_le_debut(self) -> None:
        """Listes du matériel où l'on peut écrire : un nom trop long est montré par son début."""
        for d in self.devices.values():
            for cb in (d["driver"], d["device"]):
                le = cb.lineEdit() if cb.isEditable() else None
                if le is not None and not le.hasFocus():
                    le.setCursorPosition(0)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._noms_par_le_debut)

    def _listes_tactiles(self) -> None:
        """Écran tactile : lignes des listes déroulantes assez hautes pour le doigt."""
        for cb in self.findChildren(QComboBox):
            cb.setItemDelegate(QStyledItemDelegate(cb))
            c = cb.completer()
            if c is not None and c.popup() is not None:
                c.popup().setItemDelegate(QStyledItemDelegate(c.popup()))

    def _add_custom_device(self) -> None:
        dlg = AddDeviceDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            role = dlg.txt_role.text().strip().upper()
            if not role:
                return
            category = dlg.cb_category.currentText()
            if role in self.devices:
                QMessageBox.warning(self, "Erreur", f"Le role {role} existe deja.")
                return
                
            self._add_device_row(role, category)
            self._update_multi_device_selectors()
            self.update_tab_visibilities()
            self._log(f" Peripherique ajoute : {role} ({category})")

    def _update_multi_device_selectors(self) -> None:
        if not hasattr(self, "cb_active_mount") or not hasattr(self, "cb_active_focuser"):
            return
            
        active_mounts = []
        for role, d in self.devices.items():
            if d["active"].isChecked():
                if role == "MONTURE" or "MONTURE" in role or d.get("category") == "--- MONTURES (Télescopes) ---":
                    active_mounts.append(role)
        
        current_m = self.cb_active_mount.currentText()
        self.cb_active_mount.blockSignals(True)
        self.cb_active_mount.clear()
        self.cb_active_mount.addItems(active_mounts)
        if current_m in active_mounts:
            self.cb_active_mount.setCurrentText(current_m)
        elif active_mounts:
            self.cb_active_mount.setCurrentIndex(0)
        self.cb_active_mount.blockSignals(False)
        # « Toutes les montures » ne sert qu'avec au moins deux montures cochées
        plusieurs = len(active_mounts) > 1
        self.cb_sync_mounts.setVisible(plusieurs)
        if not plusieurs:
            self.cb_sync_mounts.setChecked(False)

        active_focusers = []
        for role, d in self.devices.items():
            if d["active"].isChecked():
                if role == "FOCUS" or "FOCUS" in role or d.get("category") == "--- MISES AU POINT (Focus) ---":
                    active_focusers.append(role)
                    
        current_f = self.cb_active_focuser.currentText()
        self.cb_active_focuser.blockSignals(True)
        self.cb_active_focuser.clear()
        self.cb_active_focuser.addItems(active_focusers)
        if current_f in active_focusers:
            self.cb_active_focuser.setCurrentText(current_f)
        elif active_focusers:
            self.cb_active_focuser.setCurrentIndex(0)
        self.cb_active_focuser.blockSignals(False)

    # =======================================================================
    # NOUVELLES METHODES ASTROBOX (MODES, PHOTOMETRIE, SPECTRO, ETC.)
    # =======================================================================
    def update_tab_visibilities(self) -> None:
        """Met à jour la visibilité et l'état des onglets selon le mode d'observation."""
        if not hasattr(self, "devices"):
            return
            
        # Visibilité par rapport au checkbox de connexion
        self.tabs.setTabVisible(0, self.devices["VISEUR"]["active"].isChecked())
        self.tabs.setTabVisible(1, self.devices["GUIDE"]["active"].isChecked())
        self.tabs.setTabVisible(2, self.devices["SCIENCE"]["active"].isChecked())
        self.tabs.setTabVisible(3, self.devices["FOCUS"]["active"].isChecked())
        self.tabs.setTabVisible(4, self.devices["DOME"]["active"].isChecked())
        
        # Onglet 5: Spectrographe (le rôle SPECTRO n'existe qu'en mode spectro)
        is_spectro_mode = (self.obs_mode == "spectro")
        spectro_dev = self.devices.get("SPECTRO")
        self.tabs.setTabVisible(
            5, is_spectro_mode and spectro_dev is not None
            and spectro_dev["active"].isChecked()
        )
        
        # Aucun onglet à montrer : dire pourquoi au lieu d'un grand vide
        aucun = not any(self.tabs.isTabVisible(i) for i in range(self.tabs.count()))
        self.tabs.setVisible(not aucun)
        if hasattr(self, "lbl_centre_vide"):
            if self.obs_mode == "spectro":
                quoi = ("la caméra de guidage (ligne GUIDE) et la caméra du spectre (ligne SCIENCE)")
            else:
                quoi = "la caméra qui prend les photos (ligne SCIENCE)"
            self.lbl_centre_vide.setText(
                "Aucune caméra cochée : rien à afficher ici.\n\n"
                f"Onglet Matériel : cocher {quoi}, puis toucher CONNECTER.")
            self.lbl_centre_vide.setVisible(aucun)

        # Personnalisation de l'onglet Science
        if self.obs_mode == "astrophoto":
            self.tabs.setTabText(2, "IMAGEUR")
            self.science_stack.setCurrentIndex(0)
            if self.latest_astrophoto_img is not None:
                self.view_sci_ap.setImage(self.latest_astrophoto_img, autoLevels=True, axes={"x": 1, "y": 0})
        elif self.obs_mode == "spectro":
            self.tabs.setTabText(2, "SCIENCE (SPECTRO)")
            self.science_stack.setCurrentIndex(1)
        elif self.obs_mode == "photometry":
            self.tabs.setTabText(2, "SCIENCE (PHOTOMÉTRIE)")
            self.science_stack.setCurrentIndex(2)
            if self.latest_photo_img is not None:
                self.view_sci_photo.setImage(self.latest_photo_img, autoLevels=True, axes={"x": 1, "y": 0})

    def _on_active_checkbox_toggled(self, checked: bool) -> None:
        sender = self.sender()
        for role, d in self.devices.items():
            if d["active"] == sender:
                d["driver"].setEnabled(checked)
                d["device"].setEnabled(checked)
                break
        self._update_multi_device_selectors()
        self.update_tab_visibilities()

    def _refresh_discovered_devices(self) -> None:
        """Met à jour la liste des équipements INDI détectés depuis le serveur."""
        all_devices = sorted(list(self.client.device_drivers.keys()))
        if not all_devices:
            return
            
        for role, d in self.devices.items():
            cb_device = d["device"]
            current = cb_device.currentText()
            role_filtered = []
            
            for dev in all_devices:
                drv = self.client.device_drivers[dev].lower()
                dev_lower = dev.lower()
                cat = d.get("category", "")
                # Type annoncé par le pilote (INDI DRIVER_INTERFACE) ; les mots-clés restent en secours
                itf = self.client.device_interfaces.get(dev, 0)

                if role in ("VISEUR", "GUIDE", "SCIENCE") or "CAMERAS" in cat:
                    if itf & 2 or any(k in drv for k in ("ccd", "camera", "asi", "qhy", "atik", "gphoto", "sbig", "toupcam", "playerone")) or "ccd" in dev_lower:
                        role_filtered.append(dev)
                elif role == "MONTURE" or "MONTURE" in role or "MONTURES" in cat:
                    if itf & 1 or any(k in drv for k in ("telescope", "mount", "eqmod", "onstep", "lx200", "celestron", "ioptron", "meade", "synscan")) or "telescope" in dev_lower:
                        role_filtered.append(dev)
                elif role == "FOCUS" or "FOCUS" in role or "MISES AU POINT" in cat:
                    if itf & 8 or "focus" in drv or "sesto" in drv or "focus" in dev_lower:
                        role_filtered.append(dev)
                elif role == "DOME" or "DOME" in role or "DOMES" in cat:
                    if itf & 32 or "dome" in drv or "rolloff" in drv or "dome" in dev_lower:
                        role_filtered.append(dev)
                elif role == "SPECTRO" or "SPECTRO" in role or "SPECTROSCOPIE" in cat:
                    if itf & 8192 or any(k in drv for k in ("shelyak", "spectro", "calib")) or "spectro" in dev_lower:
                        role_filtered.append(dev)
            
            # Les simulateurs du rôle restent toujours proposés : on peut
            # revenir en simulation après avoir sélectionné un vrai matériel.
            sims = list(self._all_role_filters.get(role, {}).get("sims", []))
            items: List[str] = []
            for name in role_filtered + sims:
                if name and name not in items:
                    items.append(name)
            if not items:
                continue

            existing = [cb_device.itemText(i) for i in range(cb_device.count())]
            if existing == items:
                # Liste inchangée : ne pas toucher au choix de l'utilisateur
                continue

            real_devices = [n for n in role_filtered if "simulator" not in n.lower()]
            # Équipements provenant du PILOTE choisi pour ce rôle : si
            # l'utilisateur a mis SCIENCE sur "ZWO ASI", c'est la caméra ZWO
            # qu'il faut sélectionner, même si un simulateur CCD tourne aussi.
            desired_bin = self._combo_driver_binary(d["driver"])
            desired_bin = DRIVER_BINARY_MAP.get(desired_bin, desired_bin)
            driver_devs = [n for n in role_filtered
                           if self.client.device_drivers.get(n) == desired_bin]

            cb_device.blockSignals(True)
            cb_device.clear()
            cb_device.addItems(items)
            if current in driver_devs:
                cb_device.setCurrentText(current)
            elif driver_devs:
                cb_device.setCurrentText(driver_devs[0])
            elif current in role_filtered:
                # L'équipement choisi existe réellement côté INDI : le garder
                cb_device.setCurrentText(current)
            elif real_devices:
                # La sélection n'était qu'une valeur par défaut non découverte
                cb_device.setCurrentText(real_devices[0])
            elif current in items:
                cb_device.setCurrentText(current)
            cb_device.blockSignals(False)
        self._noms_par_le_debut()

    # Astrophotographie
    def _pose_materiel(self, quoi: str, quand_fini: Callable[[np.ndarray], None],
                       en_echec: Optional[Callable[[], None]] = None, seconds: Optional[float] = None) -> bool:
        """Matériel réel : une pose de la caméra SCIENCE, puis quand_fini(image) dans l'interface.

        Renvoie False si on est en simulation (l'appelant fait alors son image simulée).
        """
        if self.mode() is not AppMode.HARDWARE:
            return False
        camera = self._device_actif("SCIENCE")
        if not self.client.connected or not camera:
            self._log(f" {quoi} : pas de caméra SCIENCE connectée", logging.WARNING)
            if en_echec:
                en_echec()
            return True
        if self._capture_worker is not None and self._capture_worker.isRunning():
            self._log(f" {quoi} : une pose est déjà en cours")
            return True
        if seconds is None:
            seconds = float(self.spin_expo_ap.value()) if hasattr(self, "spin_expo_ap") else 1.0
        w = CaptureWorker(self.client, camera, seconds)

        def fini(img, erreur):
            if img is None:
                self._log(f" {quoi} : {erreur}", logging.WARNING)
                if en_echec:
                    en_echec()
            else:
                quand_fini(img)
        w.done_sig.connect(fini)
        self._capture_worker = w
        w.start()
        return True

    def _capture_ap_single(self) -> None:
        self.btn_capture_ap.setEnabled(False)
        self.btn_capture_ap.setText("EXPOSITION EN COURS...")
        self._log(" Astrophoto : Début exposition unique...")

        def remettre():
            self.btn_capture_ap.setEnabled(True)
            self.btn_capture_ap.setText("CAPTURER UNIQUE")

        def recue(img):
            if self.cb_dark_ap.isChecked() and self.dark_frame is not None and self.dark_frame.shape == img.shape:
                img = np.clip(img - self.dark_frame, 0, None)
            self.latest_astrophoto_img = img
            self.view_sci_ap.setImage(img, autoLevels=True, axes={"x": 1, "y": 0})
            remettre()
            self._log(" Astrophoto : Image capturée avec succès.")

        if self._pose_materiel("Astrophoto", recue, remettre):
            return
        
        expo_ms = int(self.spin_expo_ap.value() * 1000)
        
        def on_done():
            # Génération d'une image simulée
            drift_x = np.random.normal(0, 2)
            drift_y = np.random.normal(0, 2)
            img = HighFiSimulators.generate_star_field(offset_x=drift_x, offset_y=drift_y)
            
            if self.cb_dark_ap.isChecked() and self.dark_frame is not None and self.dark_frame.shape == img.shape:
                img = np.clip(img - self.dark_frame, 0, None)
                
            self.latest_astrophoto_img = img
            self.view_sci_ap.setImage(img, autoLevels=True, axes={"x": 1, "y": 0})
            
            self.btn_capture_ap.setEnabled(True)
            self.btn_capture_ap.setText("CAPTURER UNIQUE")
            self._log(" Astrophoto : Image capturée avec succès.")
            
        QTimer.singleShot(max(100, expo_ms // 4), on_done) # Simuler capture accélérée pour confort

    def _toggle_ap_sequence(self) -> None:
        if self.ap_sequence_timer and self.ap_sequence_timer.isActive():
            self.ap_sequence_timer.stop()
            self.btn_sequence_ap.setText("DÉMARRER SÉQUENCE")
            self._log(" Séquence astrophotographie arrêtée.")
        else:
            self._log(" Séquence astrophotographie démarrée.")
            self.ap_sequence_count = 0
            self.btn_sequence_ap.setText("ARRÊTER SÉQUENCE")
            
            self.ap_sequence_timer = QTimer(self)
            self.ap_sequence_timer.timeout.connect(self._capture_ap_tick)
            self.ap_sequence_timer.start(int(self.spin_expo_ap.value() * 1000) + 500)
            self._capture_ap_tick()

    def _capture_ap_tick(self) -> None:
        if self.mode() is AppMode.HARDWARE and self._capture_worker is not None and self._capture_worker.isRunning():
            return  # la pose précédente n'est pas finie : on attend le tour suivant
        self.ap_sequence_count += 1
        self._log(f" Séquence astrophoto : image n° {self.ap_sequence_count}…")

        def recue(img):
            if self.cb_dark_ap.isChecked() and self.dark_frame is not None and self.dark_frame.shape == img.shape:
                img = np.clip(img - self.dark_frame, 0, None)
            self.latest_astrophoto_img = img
            self.view_sci_ap.setImage(img, autoLevels=True, axes={"x": 1, "y": 0})

        if self._pose_materiel("Séquence astrophoto", recue):
            return
        img = HighFiSimulators.generate_star_field(offset_x=np.random.normal(0, 3), offset_y=np.random.normal(0, 3))
        if self.cb_dark_ap.isChecked() and self.dark_frame is not None and self.dark_frame.shape == img.shape:
            img = np.clip(img - self.dark_frame, 0, None)
        self.latest_astrophoto_img = img
        self.view_sci_ap.setImage(img, autoLevels=True, axes={"x": 1, "y": 0})

    def _export_ap_fits(self) -> None:
        if self.latest_astrophoto_img is None:
            self._log(" Aucune image astrophoto disponible pour export", logging.WARNING)
            return
        default = f"imager_{datetime.now():%Y%m%d_%H%M%S}.fits"
        path, _ = QFileDialog.getSaveFileName(self, "Sauvegarder en FITS", default, "Fits (*.fits)")
        if not path:
            return
        try:
            from astropy.io import fits
            hdu = fits.PrimaryHDU(self.latest_astrophoto_img)
            hdu.header["EXPTIME"] = self.spin_expo_ap.value()
            hdu.header["GAIN"] = self.spin_gain_ap.value()
            hdu.header["INSTRUME"] = APP_NAME
            hdu.writeto(path, overwrite=True)
            self._log(f" Image FITS sauvegardée → {path}")
        except Exception as e:
            self._log(f" Échec écriture FITS : {e}", logging.ERROR)

    # Photométrie
    def _toggle_select_target(self, checked: bool) -> None:
        if checked:
            self.btn_photo_comp.setChecked(False)
            self.photometry_selection_mode = "target"
            self._log(" Photométrie : Cliquez sur la cible (étoile verte)...")
        else:
            self.photometry_selection_mode = None

    def _toggle_select_comp(self, checked: bool) -> None:
        if checked:
            self.btn_photo_target.setChecked(False)
            self.photometry_selection_mode = "comp"
            self._log(" Photométrie : Cliquez sur l'étoile de comparaison (étoile rouge)...")
        else:
            self.photometry_selection_mode = None

    def _on_photo_image_click(self, event) -> None:
        if self.photometry_selection_mode is None:
            return
        pos = event.scenePos()
        mouse_point = self.view_sci_photo.getView().mapSceneToView(pos)
        x, y = mouse_point.x(), mouse_point.y()
        
        if self.photometry_selection_mode == "target":
            self.photo_target = (x, y)
            self.lbl_photo_target.setText(f"Cible : x={x:.1f}, y={y:.1f}")
            self.btn_photo_target.setChecked(False)
        elif self.photometry_selection_mode == "comp":
            self.photo_comp = (x, y)
            self.lbl_photo_comp.setText(f"Comp : x={x:.1f}, y={y:.1f}")
            self.btn_photo_comp.setChecked(False)
            
        self.photometry_selection_mode = None
        self._update_photo_markers()

    def _update_photo_markers(self) -> None:
        spots = []
        if self.photo_target is not None:
            tx, ty = self.photo_target
            spots.append({"pos": (tx, ty), "size": 18, "pen": pg.mkPen(self._col("target"), width=2),
                          "brush": pg.mkBrush(*self._col("target_fill"))})
        if self.photo_comp is not None:
            cx, cy = self.photo_comp
            spots.append({"pos": (cx, cy), "size": 18, "pen": pg.mkPen(self._col("comp"), width=2),
                          "brush": pg.mkBrush(*self._col("comp_fill"))})
        self.photo_markers_item.setData(spots)

    def _clear_photo_curve(self) -> None:
        self.lightcurve_data.clear()
        self.curve_lightcurve.setData([])
        self.lbl_photo_ratio.setText("Ratio Flux : —")
        self._log(" Courbe de photométrie effacée.")

    def _toggle_photo_sequence(self) -> None:
        if self.photo_sequence_timer and self.photo_sequence_timer.isActive():
            self.photo_sequence_timer.stop()
            self.btn_photo_run.setText("Lancer Séquence")
            self._log(" Séquence photométrique arrêtée.")
        else:
            self._log(" Séquence photométrique démarrée.")
            self.btn_photo_run.setText("Arrêter Séquence")
            self.photo_sequence_timer = QTimer(self)
            self.photo_sequence_timer.timeout.connect(self._capture_photo_sequence_tick)
            self.photo_sequence_timer.start(2500)
            self._capture_photo_sequence_tick()

    def _capture_photo_sequence_tick(self) -> None:
        if self.mode() is AppMode.HARDWARE:
            if self._capture_worker is not None and self._capture_worker.isRunning():
                return
            pose = float(self.spin_expo_ap.value()) if hasattr(self, "spin_expo_ap") else 2.0
            self._pose_materiel("Photométrie", self._photo_image_recue, seconds=pose)
            return
        # Simulation d'un transit dip (exoplanète)
        idx = len(self.lightcurve_data)
        # Baisse temporaire de 1.8% de l'étoile cible entre index 15 et 35
        factor = 0.982 if 15 <= idx <= 35 else 1.0
        img = HighFiSimulators.generate_star_field(target_factor=factor)
        self._photo_image_recue(img, bruit=True)

    def _photo_image_recue(self, img: np.ndarray, bruit: bool = False) -> None:
        self.latest_photo_img = img
        self.view_sci_photo.setImage(img, autoLevels=True, axes={"x": 1, "y": 0})
        self._update_photo_markers()
        
        if self.photo_target is not None and self.photo_comp is not None:
            ft = self._get_flux(img, self.photo_target)
            fc = self._get_flux(img, self.photo_comp)
            ratio = ft / max(1.0, fc)
            if bruit:  # image simulée : petit bruit pour faire réaliste
                ratio += np.random.normal(0, 0.001)
            
            self.lightcurve_data.append(ratio)
            self.curve_lightcurve.setData(self.lightcurve_data)
            self.lbl_photo_ratio.setText(f"Ratio Flux : {ratio:.4f}")
        else:
            self._log(" Photométrie : Veuillez sélectionner la Cible et la Comparaison.", logging.WARNING)

    def _get_flux(self, img: np.ndarray, coords: Tuple[float, float]) -> float:
        h, w = img.shape
        cx, cy = int(coords[0]), int(coords[1])
        if not (0 <= cx < w and 0 <= cy < h):
            return 1.0
        y1, y2 = max(0, cy - 4), min(h, cy + 5)
        x1, x2 = max(0, cx - 4), min(w, cx + 5)
        sub = img[y1:y2, x1:x2]
        return float(np.sum(sub))

    def _export_photo_csv(self) -> None:
        if not self.lightcurve_data:
            self._log(" Pas de données de courbe à exporter", logging.WARNING)
            return
        default = f"lightcurve_{datetime.now():%Y%m%d_%H%M%S}.csv"
        path, _ = QFileDialog.getSaveFileName(self, "Exporter la courbe de lumière", default, "Fichier CSV (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("mesure_index,flux_relatif\n")
                for i, val in enumerate(self.lightcurve_data):
                    f.write(f"{i},{val:.6f}\n")
            self._log(f" Courbe sauvegardée → {path}")
        except Exception as e:
            self._log(f" Échec sauvegarde : {e}", logging.ERROR)

    # SPECTRO TAB (Onglet 5)
    def _build_tab_spectro(self) -> QWidget:
        widget = QWidget()
        lay = QVBoxLayout(widget)
        
        box = QGroupBox("CONTRÔLE SPECTROGRAPHE & LAMPES (SHELYAK)")
        grid = QGridLayout(box)
        grid.setSpacing(20)
        
        # Calibration Lamp (Neon)
        lbl_neon = QLabel("Lampe de Calibration (Néon/Thorium) :")
        lbl_neon.setStyleSheet("font-size: 17px; font-weight: bold;")
        self.btn_lamp_neon = QPushButton("NÉON ALLUMÉ")
        self.btn_lamp_neon.setCheckable(True)
        self.btn_lamp_neon.clicked.connect(self._toggle_neon_lamp)
        
        self.led_neon = QLabel()
        self.led_neon.setFixedSize(22, 22)
        self.led_neon.setObjectName("LedOff")
        
        grid.addWidget(lbl_neon, 0, 0)
        grid.addWidget(self.btn_lamp_neon, 0, 1)
        grid.addWidget(self.led_neon, 0, 2)
        
        # Flat Lamp (Halogen)
        lbl_flat = QLabel("Lampe de Flat (Halogène) :")
        lbl_flat.setStyleSheet("font-size: 17px; font-weight: bold;")
        self.btn_lamp_flat = QPushButton("HALOGÈNE ALLUMÉ")
        self.btn_lamp_flat.setCheckable(True)
        self.btn_lamp_flat.clicked.connect(self._toggle_flat_lamp)
        
        self.led_flat = QLabel()
        self.led_flat.setFixedSize(22, 22)
        self.led_flat.setObjectName("LedOff")
        
        grid.addWidget(lbl_flat, 1, 0)
        grid.addWidget(self.btn_lamp_flat, 1, 1)
        grid.addWidget(self.led_flat, 1, 2)
        
        lay.addWidget(box)
        lay.addStretch()
        return widget
        
    def _toggle_neon_lamp(self, checked: bool) -> None:
        self._log(f" Lampe Néon : {'ALLUMÉE' if checked else 'ÉTEINTE'}")
        self.led_neon.setObjectName("LedOn" if checked else "LedOff")
        self.led_neon.style().unpolish(self.led_neon)
        self.led_neon.style().polish(self.led_neon)
        if self.mode() is AppMode.HARDWARE and self.client.connected:
            self.client.set_switch(self._resolve_device_name("SPECTRO"), "CALIB_LAMP", "NEON", checked)

    def _toggle_flat_lamp(self, checked: bool) -> None:
        self._log(f" Lampe Halogène : {'ALLUMÉE' if checked else 'ÉTEINTE'}")
        self.led_flat.setObjectName("LedOn" if checked else "LedOff")
        self.led_flat.style().unpolish(self.led_flat)
        self.led_flat.style().polish(self.led_flat)
        if self.mode() is AppMode.HARDWARE and self.client.connected:
            self.client.set_switch(self._resolve_device_name("SPECTRO"), "FLAT_LAMP", "HALOGEN", checked)

# ─────────────────────────────────────────────
# 19. POINT D'ENTRÉE
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
