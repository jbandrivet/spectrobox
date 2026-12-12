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
import base64
import glob
import io
import json
import logging
import math
import os
import queue
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
import warnings
import zlib
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Sequence, Set, Tuple

# ─────────────────────────────────────────────
# 2. THIRD-PARTY IMPORTS (échec explicite)
# ─────────────────────────────────────────────
import numpy as np
from scipy import ndimage
from scipy.ndimage import center_of_mass, gaussian_filter, shift as nd_shift
from scipy.optimize import curve_fit

from PyQt6.QtCore import QThread, pyqtSignal

from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astroquery.skyview import SkyView

# Modules optionnels
try:
    import twirl
    from skimage.feature import blob_log
    HAS_TWIRL = True
except ImportError:
    HAS_TWIRL = False

HAS_ASTROMETRY = shutil.which("solve-field") is not None

if HAS_ASTROMETRY:
    TWIRL_STATUS = " Astrometry.net local actif (plate solving)"
elif HAS_TWIRL:
    TWIRL_STATUS = " Twirl actif (plate solving en ligne)"
else:
    TWIRL_STATUS = " Plate solving indisponible (simulation uniquement)"

try:
    from skimage.feature import canny
    from skimage.transform import probabilistic_hough_line
    HAS_SKIMAGE = True
except ImportError:
    HAS_SKIMAGE = False

try:
    import cv2
    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False

warnings.filterwarnings("ignore")

# Support optionnel des GPIO de la Raspberry Pi (LED de statut et avertisseur sonore/buzzer)
try:
    from gpiozero import LED as PiLED, Buzzer as PiBuzzer
    HAS_RPI_GPIO = True
except ImportError:
    HAS_RPI_GPIO = False

# Configuration des broches GPIO pour la Raspberry Pi
GPIO_STATUS_LED = 17    # LED de statut (Clignote durant le guidage, allumée fixe au repos)
GPIO_ALARM_BUZZER = 18  # Buzzer (Signale la fin de pose, la fin de séquence ou des erreurs)


# ─────────────────────────────────────────────
# 3. CONSTANTES & CONFIGURATION
# ─────────────────────────────────────────────
APP_NAME = "AstroBox"
APP_VERSION = "1.0-rpi"
INDI_HOST = "localhost"
INDI_PORT = 7624
INDI_TIMEOUT_S = 3.0

LOG_BUFFER_MAX_LINES = 1000       # plafond anti-fuite mémoire
NASA_CACHE_MAX = 32               # LRU
GUIDE_SLEEP_SLICE_MS = 50         # tranches pour arrêt rapide
SLIT_HALF_WIDTH_PX = 1.5          # demi-fente (fente totale = 3 px)
STABLE_FRAMES_BEFORE_POSE = 2     # frames consécutives dans fente → pose

# Simulation d'une fente physique sombre sur le viseur (slit-viewer typique)
SIM_SLIT_WIDTH_PX = 3             # épaisseur fente simulée
SIM_SLIT_LENGTH_PX = 140          # longueur fente simulée
SIM_SLIT_ANGLE_DEG = 0.0          # 0 = verticale (axe spatial en Y, dispersion en X)
SIM_SLIT_TRANSMISSION = 0.03      # 3% de lumière restante dans la fente (quasi-noire)

# Catalogue d'objets pré-configurés : (RA en degrés, Dec en degrés)
# Coordonnées ICRS résolues via SIMBAD (2026-07)
import json
from pathlib import Path

# Chargement du catalogue depuis le fichier externe
try:
    _cat_path = Path(__file__).parent / "catalogue.json"
    with open(_cat_path, "r", encoding="utf-8") as _f:
        _cat_data = json.load(_f)
    # Catalogues : {nom du catalogue: [[nom de l'objet, ra en degrés, dec en degrés, numéro], …]}
    CATALOGUES: Dict[str, List[List]] = _cat_data.get("CATALOGUES", {})
    TARGETS: Dict[str, Tuple[float, float]] = {k: tuple(v) for k, v in _cat_data.get("TARGETS", {}).items()}
    for _liste in CATALOGUES.values():
        for _o in _liste:
            TARGETS.setdefault(str(_o[0]), (float(_o[1]), float(_o[2])))
    SPECTRAL_LINES: Dict[str, float] = _cat_data.get("SPECTRAL_LINES", {})
except Exception as e:
    # Repli complet : SPECTRAL_LINES doit exister aussi, sinon l'UI leve un
    # NameError a l'import (spectrobox_ui l'utilise). L'erreur est journalisee
    # au lieu d'etre avalee silencieusement : c'est ce silence qui avait laisse
    # passer un catalogue.json ampute.
    CATALOGUES: Dict[str, List[List]] = {}
    TARGETS: Dict[str, Tuple[float, float]] = {}
    SPECTRAL_LINES: Dict[str, float] = {}
    logging.getLogger(__name__).error(
        "Chargement de catalogue.json impossible (%s) : catalogue vide", e
    )

# Traduction des noms d'équipements simulateurs en binaires de pilotes INDI
DRIVER_BINARY_MAP: Dict[str, str] = {
    "Telescope Simulator": "indi_simulator_telescope",
    "CCD Simulator": "indi_simulator_ccd",
    "CCD Simulator A": "indi_simulator_ccd",
    "CCD Simulator B": "indi_simulator_ccd",
    "CCD Simulator C": "indi_simulator_ccd",
    "Focuser Simulator": "indi_simulator_focus",
}

# Noms lisibles des pilotes INDI : la liste déroulante affiche le modèle,
# le nom technique du binaire reste en donnée interne (et en infobulle).
DRIVER_LABELS: Dict[str, str] = {
    # Simulateurs
    "Telescope Simulator":        "Simu Monture",
    "CCD Simulator":              "Simu Caméra",
    "Focuser Simulator":          "Simu Focuser",
    "indi_simulator_telescope":   "Simu Monture",
    "indi_simulator_ccd":         "Simu Caméra",
    "indi_simulator_focus":       "Simu Focuser",
    "indi_simulator_dome":        "Simu Dôme",
    # Montures
    "indi_eqmod_telescope":       "SkyWatcher EQMod",
    "indi_onstep_telescope":      "OnStep",
    "indi_ap_telescope":          "Astro-Physics GTO",
    "indi_lx200ap_telescope":     "Astro-Physics LX200",
    "indi_celestron_gps":         "Celestron NexStar",
    "indi_ioptron_telescope":     "iOptron",
    "indi_meade_lx200":           "Meade LX200",
    "indi_lx200_OnStep":          "OnStep (LX200)",
    "indi_lx200classic":          "Meade LX200 Classic",
    "indi_skywatcherAltAz_telescope": "SkyWatcher Alt-Az",
    "indi_synscan_telescope":     "SkyWatcher SynScan",
    # Caméras
    "indi_asi_ccd":               "ZWO ASI",
    "indi_asi_single_ccd":        "ZWO ASI (unique)",
    "indi_qhy_ccd":               "QHY (caméras)",
    "indi_gphoto_ccd":            "Canon/Nikon GPhoto",
    "indi_atik_ccd":              "Atik (caméras)",
    "indi_sbig_ccd":              "SBIG (caméras)",
    "indi_toupcam_ccd":           "ToupTek/Omegon",
    "indi_playerone_ccd":         "Player One (caméras)",
    # Focusers
    "indi_asi_focuser":           "ZWO EAF (focuser)",
    "indi_focus_sesto_senso":     "Sesto Senso",
    "indi_sestosenso2":           "Sesto Senso 2",
    "indi_moonlite_focus":        "MoonLite",
    "indi_myfocuserpro2_focus":   "MyFocuserPro 2",
    # Spectro
    "indi_shelyak_calib":         "Shelyak calibration",
    "indi_shelyak_guide":         "Shelyak guidage",
    "indi_shelyak_spectro":       "Shelyak Alpy/Lisa",
    # Dômes
    "indi_rolloff_dome":          "Toit roulant RollOff",
    "indi_domepro2_dome":         "DomePro2",
}


def driver_label(binary: str) -> str:
    """Nom lisible d'un pilote ; à défaut, nettoie le nom technique."""
    if binary in DRIVER_LABELS:
        return DRIVER_LABELS[binary]
    pretty = binary
    for prefix in ("indi_",):
        if pretty.startswith(prefix):
            pretty = pretty[len(prefix):]
    for suffix in ("_telescope", "_ccd", "_focus", "_focuser", "_dome"):
        if pretty.endswith(suffix):
            pretty = pretty[: -len(suffix)]
    return pretty.replace("_", " ").strip() or binary


# ─────────────────────────────────────────────
# 4. STYLES D'INTERFACE : WINDOWS 95 (BLANC / ROUGE)
# ─────────────────────────────────────────────
# Même dessin Windows 95 (reliefs, onglets, cadres en creux) dans les deux modes :
# gris clair le jour, rouge sur noir la nuit pour garder la vision nocturne.
WIN95_COLORS = {
    "blanc": dict(face="#C0C0C0", light="#FFFFFF", mid="#DFDFDF", dark="#808080", shadow="#000000",
                  base="#FFFFFF", text="#000000", text_off="#808080", sel="#000080", sel_text="#FFFFFF",
                  title1="#000080", title2="#1084D0", title_text="#FFFFFF", chunk="#000080",
                  led_on="#00C000", led_on_b="#006000", led_off="#C00000", led_off_b="#600000",
                  go_text="#006400", stop_text="#B00000"),
    "rouge": dict(face="#1A0000", light="#7A0000", mid="#3A0000", dark="#300000", shadow="#000000",
                  base="#080000", text="#EE2222", text_off="#661111", sel="#880000", sel_text="#FF8080",
                  title1="#550000", title2="#2A0000", title_text="#FF4444", chunk="#990000",
                  led_on="#CC0000", led_on_b="#FF3333", led_off="#330000", led_off_b="#660000",
                  go_text="#FF4444", stop_text="#FF4444"),
}


def _arrow_files(color: str) -> tuple:
    """Petits triangles SVG (haut, bas) dans ~/.cache/spectrobox, pour les listes et champs à chiffres."""
    import os
    d = os.path.join(os.path.expanduser("~"), ".cache", "spectrobox")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        import tempfile
        d = tempfile.gettempdir()
    name = color.lstrip("#")
    paths = []
    for sens, pts in (("haut", "0,5 7,5 3.5,1"), ("bas", "0,1 7,1 3.5,5")):
        f = os.path.join(d, f"fleche2_{sens}_{name}.svg")
        if not os.path.exists(f):
            try:
                with open(f, "w") as fh:
                    fh.write(f'<svg xmlns="http://www.w3.org/2000/svg" width="7" height="6" viewBox="0 0 7 6">'
                             f'<polygon points="{pts}" fill="{color}"/></svg>')
            except OSError:
                pass
        paths.append(f.replace("\\", "/"))
    return tuple(paths)


def _signe_files(color: str) -> tuple:
    """Signes + et − en SVG (traits épais), pour les boutons des champs à chiffres."""
    import os
    d = os.path.join(os.path.expanduser("~"), ".cache", "spectrobox")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        import tempfile
        d = tempfile.gettempdir()
    name = color.lstrip("#")
    paths = []
    for nom, trait in (("plus", "M2 9H16M9 2V16"), ("moins", "M2 9H16")):
        f = os.path.join(d, f"signe_{nom}_{name}.svg")
        if not os.path.exists(f):
            try:
                with open(f, "w") as fh:
                    fh.write(f'<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 18 18">'
                             f'<path d="{trait}" stroke="{color}" stroke-width="3" fill="none"/></svg>')
            except OSError:
                pass
        paths.append(f.replace("\\", "/"))
    return tuple(paths)


def _check_file(color: str) -> str:
    """Coche SVG (comme Windows 95) dans ~/.cache/spectrobox, de la couleur du texte."""
    import os
    d = os.path.join(os.path.expanduser("~"), ".cache", "spectrobox")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        import tempfile
        d = tempfile.gettempdir()
    f = os.path.join(d, f"coche2_{color.lstrip('#')}.svg")
    if not os.path.exists(f):
        try:
            with open(f, "w") as fh:
                fh.write(f'<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9" viewBox="0 0 9 9">'
                         f'<polyline points="1.5,4.5 3.6,7 7.8,1.8" fill="none" stroke="{color}" '
                         f'stroke-width="1.8"/></svg>')
        except OSError:
            pass
    return f.replace("\\", "/")


# Tailles pour l'écran tactile : cibles d'au moins 44 px, texte lisible à bout de bras
TACTILE_POLICE = 15      # px
TACTILE_HAUTEUR = 44     # px, hauteur mini des boutons, listes et champs
TACTILE_BOUTON_CHAMP = 46  # px, largeur des boutons − et + des champs à chiffres


def _win95_qss(c: dict) -> str:
    up, down = _arrow_files(c["text"])
    plus, moins = _signe_files(c["text"])
    coche = _check_file(c["text"])
    P, H, B = TACTILE_POLICE, TACTILE_HAUTEUR, TACTILE_BOUTON_CHAMP
    raised = (f"border-top: 2px solid {c['light']}; border-left: 2px solid {c['light']}; "
              f"border-bottom: 2px solid {c['shadow']}; border-right: 2px solid {c['shadow']};")
    sunken = (f"border-top: 2px solid {c['dark']}; border-left: 2px solid {c['dark']}; "
              f"border-bottom: 2px solid {c['light']}; border-right: 2px solid {c['light']};")
    return f"""
QMainWindow, QDialog, QWidget {{
    background-color: {c['face']};
    color: {c['text']};
    font-family: 'Liberation Sans', 'DejaVu Sans', 'MS Sans Serif', sans-serif;
    font-size: {P}px;
}}
QWidget#AsiairHeader {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {c['title1']}, stop:1 {c['title2']});
    color: {c['title_text']};
}}
QWidget#AsiairHeader QLabel {{ color: {c['title_text']}; font-weight: bold; font-size: {P + 3}px; }}
QWidget#AsiairHeader QLabel#TelemetryPill {{ color: {c['text']}; background: {c['base']}; font-size: {P}px; }}
QWidget#AsiairLeftDock, QWidget#AsiairRightRail {{
    background-color: {c['face']};
    {raised}
}}
QGroupBox {{
    border: 2px groove {c['mid']};
    margin-top: 22px;
    padding-top: 10px;
    font-weight: bold;
    font-size: {P}px;
    background-color: {c['face']};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: {c['text']};
    background: {c['face']};
}}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background: {c['base']};
    color: {c['text']};
    {sunken}
    padding: 2px 8px;
    min-height: {H - 8}px;
    border-radius: 0px;
    selection-background-color: {c['sel']};
    selection-color: {c['sel_text']};
}}
QLineEdit[actif="true"] {{ background: {c['sel']}; color: {c['sel_text']}; }}
QPushButton#BoutonChoix:checked {{ background: {c['sel']}; color: {c['sel_text']}; }}
QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: {B}px;
    background: {c['face']};
    border-top: 2px solid {c['light']}; border-left: 2px solid {c['light']};
    border-bottom: 2px solid {c['shadow']}; border-right: 2px solid {c['shadow']};
}}
QComboBox::down-arrow {{ image: url({down}); width: 16px; height: 12px; }}
QComboBox::down-arrow:on {{ top: 1px; left: 1px; }}
QSpinBox, QDoubleSpinBox {{ padding: 2px 4px; }}
QSpinBox::up-button, QDoubleSpinBox::up-button,
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    width: {B}px;
    background: {c['face']};
    border-top: 2px solid {c['light']}; border-left: 2px solid {c['light']};
    border-bottom: 2px solid {c['shadow']}; border-right: 2px solid {c['shadow']};
}}
QSpinBox::up-button, QDoubleSpinBox::up-button {{ subcontrol-position: center right; height: {H - 4}px; }}
QSpinBox::down-button, QDoubleSpinBox::down-button {{ subcontrol-position: center left; height: {H - 4}px; }}
QSpinBox::up-button:pressed, QDoubleSpinBox::up-button:pressed,
QSpinBox::down-button:pressed, QDoubleSpinBox::down-button:pressed {{
    background: {c['mid']};
    border-top: 2px solid {c['dark']}; border-left: 2px solid {c['dark']};
    border-bottom: 2px solid {c['light']}; border-right: 2px solid {c['light']};
}}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url({plus}); width: 18px; height: 18px; }}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url({moins}); width: 18px; height: 18px; }}
QComboBox QAbstractItemView, QListView {{
    background: {c['base']};
    color: {c['text']};
    selection-background-color: {c['sel']};
    selection-color: {c['sel_text']};
    border: 2px solid {c['shadow']};
    font-size: {P}px;
}}
QComboBox QAbstractItemView::item, QListView::item {{ min-height: {H}px; padding: 0 8px; }}
QPushButton {{
    background: {c['face']};
    color: {c['text']};
    {raised}
    border-radius: 0px;
    padding: 6px 14px;
    min-height: {H - 16}px;
    font-weight: bold;
}}
QPushButton:hover {{ color: {c['text']}; }}
QPushButton:pressed, QPushButton:checked {{
    background: {c['mid']};
    {sunken}
    padding: 7px 13px 5px 15px;
}}
QPushButton:disabled {{ color: {c['text_off']}; }}
QDialogButtonBox QPushButton, QMessageBox QPushButton {{ min-width: 130px; min-height: {H}px; }}
QPushButton#DockNavBtn {{ padding: 8px 8px; min-height: {H - 8}px; font-size: {P + 1}px; }}
QPushButton#ShutterGoBtn {{ font-weight: bold; font-size: {P + 7}px; padding: 10px 4px; color: {c['go_text']}; }}
QPushButton#ShutterStopBtn {{ font-weight: bold; font-size: {P + 7}px; padding: 10px 4px; color: {c['stop_text']}; }}
QPushButton#ShutterGoBtn:disabled {{ color: {c['text_off']}; }}
QLabel#TelemetryPill {{
    background: {c['base']};
    {sunken}
    padding: 4px 12px;
    color: {c['text']};
    font-weight: bold;
}}
QTextEdit, QPlainTextEdit, QListWidget, QTableWidget, QTreeWidget {{
    background: {c['base']};
    color: {c['text']};
    {sunken}
    font-family: 'Liberation Mono', 'DejaVu Sans Mono', 'Courier New', monospace;
    font-size: {P - 2}px;
}}
QProgressBar {{
    background: {c['base']};
    {sunken}
    text-align: center;
    color: {c['text']};
    selection-color: {c['sel_text']};
    min-height: 28px;
}}
QProgressBar::chunk {{ background-color: {c['chunk']}; }}
QTabWidget::pane {{
    background: {c['face']};
    {raised}
    top: -2px;
}}
QTabBar::tab {{
    background: {c['face']};
    color: {c['text']};
    padding: 10px 22px;
    min-height: {H - 22}px;
    font-weight: bold;
    border-top: 2px solid {c['light']}; border-left: 2px solid {c['light']};
    border-right: 2px solid {c['shadow']}; border-bottom: none;
    border-top-left-radius: 3px; border-top-right-radius: 3px;
    margin-right: 2px; margin-top: 3px;
}}
QTabBar::tab:selected {{ margin-top: 0px; padding-bottom: 13px; background: {c['mid']}; }}
QSlider {{ min-height: {H}px; }}
QSlider::groove:horizontal {{ background: {c['base']}; {sunken} height: 8px; }}
QSlider::handle:horizontal {{
    background: {c['face']};
    {raised}
    width: 30px;
    margin: -16px 0;
}}
QScrollBar:vertical {{ background: {c['mid']}; width: 34px; margin: 0; }}
QScrollBar:horizontal {{ background: {c['mid']}; height: 34px; margin: 0; }}
QScrollBar::handle {{ background: {c['face']}; {raised} min-height: 60px; min-width: 60px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0px; height: 0px; border: none; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: {c['mid']}; }}
QLabel {{ background: transparent; color: {c['text']}; }}
QCheckBox, QRadioButton {{ background: transparent; color: {c['text']}; spacing: 10px; min-height: {H - 8}px; }}
QCheckBox::indicator, QRadioButton::indicator {{
    width: 28px; height: 28px;
    background: {c['base']};
    {sunken}
}}
QRadioButton::indicator {{ border-radius: 14px; }}
QCheckBox::indicator:checked {{ image: url({coche}); }}
QRadioButton::indicator:checked {{ background: {c['text']}; border: 7px solid {c['base']}; }}
QDial {{ background-color: {c['face']}; }}
QToolTip {{ background: {c['base']}; color: {c['text']}; border: 1px solid {c['shadow']}; font-size: {P - 1}px; }}
QLabel#LedOn {{
    background: {c['led_on']}; border: 2px solid {c['led_on_b']};
    border-radius: 9px; min-width: 18px; min-height: 18px;
}}
QLabel#LedOff {{
    background: {c['led_off']}; border: 2px solid {c['led_off_b']};
    border-radius: 9px; min-width: 18px; min-height: 18px;
}}
QStatusBar {{
    background: {c['face']};
    color: {c['text']};
    border-top: 1px solid {c['dark']};
    font-size: {P - 1}px;
    min-height: 28px;
}}
QStatusBar::item {{ {sunken} }}
*:focus {{ outline: none; }}
"""


WIN95_STYLE = _win95_qss(WIN95_COLORS["blanc"])
# La nuit, pas de pointillé de sélection : le style Windows le dessine en couleur
# inversée (presque blanc sur fond rouge sombre).
RED_STYLE = _win95_qss(WIN95_COLORS["rouge"]) + "\n*:focus { outline: none; }\n"
NIGHT_STYLE = RED_STYLE
XP_STYLE = WIN95_STYLE        # anciens noms gardés pour ne rien casser
ASIAIR_STYLE = WIN95_STYLE


def get_theme_qss(name: str) -> str:
    """Feuille de style : 'blanc' (Windows 95 gris) ou 'rouge' (Windows 95 en rouge, vision nocturne)."""
    if name in ("rouge", "red", "night"):
        return RED_STYLE
    return WIN95_STYLE


def apply_win95_palette(app, name: str) -> None:
    """Palette Qt assortie au thème : sert à ce que Qt dessine lui-même (cadrans, pointillés, reliefs)."""
    from PyQt6.QtGui import QPalette, QColor
    c = WIN95_COLORS["rouge" if name in ("rouge", "red", "night") else "blanc"]
    R = QPalette.ColorRole
    pal = QPalette()
    for role, key in ((R.Window, "face"), (R.Button, "face"), (R.Base, "base"), (R.AlternateBase, "mid"),
                      (R.WindowText, "text"), (R.Text, "text"), (R.ButtonText, "text"), (R.BrightText, "text"),
                      (R.ToolTipBase, "base"), (R.ToolTipText, "text"), (R.PlaceholderText, "text_off"),
                      (R.Highlight, "sel"), (R.HighlightedText, "sel_text"), (R.Light, "light"),
                      (R.Midlight, "mid"), (R.Mid, "dark"), (R.Dark, "dark"), (R.Shadow, "shadow"),
                      (R.Link, "sel"), (R.LinkVisited, "sel")):
        pal.setColor(role, QColor(c[key]))
    for role in (R.WindowText, R.Text, R.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, QColor(c["text_off"]))
    app.setPalette(pal)
    if _STYLE95 is not None:
        _STYLE95.rouge = c is WIN95_COLORS["rouge"]


_STYLE95 = None   # gardé ici : le style doit vivre aussi longtemps que l'appli


def _icone_rouge(icone):
    """La même icône en rouge (clarté gardée) : la nuit, rien de bleu ni de jaune."""
    from PyQt6.QtGui import QIcon, QImage, QPixmap
    sortie = QIcon()
    for cote in (16, 22, 24, 32, 48, 64):
        pm = icone.pixmap(cote, cote)
        if pm.isNull():
            continue
        img = pm.toImage().convertToFormat(QImage.Format.Format_ARGB32)
        h, w, ligne = img.height(), img.width(), img.bytesPerLine()
        tampon = img.bits()
        tampon.setsize(img.sizeInBytes())
        px = np.frombuffer(tampon, dtype=np.uint8).reshape(h, ligne)[:, : w * 4].reshape(h, w, 4).copy()
        b, g, r = px[..., 0].astype(np.float32), px[..., 1].astype(np.float32), px[..., 2].astype(np.float32)
        clarte = 0.3 * r + 0.59 * g + 0.11 * b
        px[..., 2] = np.clip(90 + 0.65 * clarte, 0, 255).astype(np.uint8)
        px[..., 1] = 0
        px[..., 0] = 0
        neuve = QImage(px.tobytes(), w, h, w * 4, QImage.Format.Format_ARGB32).copy()
        sortie.addPixmap(QPixmap.fromImage(neuve))
    return sortie if not sortie.isNull() else icone


def apply_win95_base(app) -> None:
    """Style Qt « Windows » (dessin de Windows 95) sous la feuille de style.

    La nuit, ses icônes (messages, dossiers…) sont redessinées en rouge.
    """
    global _STYLE95
    from PyQt6.QtWidgets import QProxyStyle, QStyleFactory

    class Style95(QProxyStyle):
        def __init__(self, base) -> None:
            super().__init__(base)
            self.rouge = False
            self._cache = {}

        def standardIcon(self, quoi, option=None, widget=None):
            icone = super().standardIcon(quoi, option, widget)
            if not self.rouge:
                return icone
            cle = int(quoi.value) if hasattr(quoi, "value") else int(quoi)
            if cle not in self._cache:
                self._cache[cle] = _icone_rouge(icone)
            return self._cache[cle]

    base = QStyleFactory.create("Windows")
    if base is not None:
        _STYLE95 = Style95(base)
        app.setStyle(_STYLE95)


# ─────────────────────────────────────────────
# 5. LOGGING
# ─────────────────────────────────────────────
_TEXTES_QT_FR = {
    "&Yes": "&Oui", "Yes": "Oui", "&No": "&Non", "No": "Non", "Yes to &All": "Oui à &tout",
    "N&o to All": "N&on à tout", "OK": "OK", "&OK": "&OK", "Cancel": "Annuler", "&Cancel": "&Annuler",
    "Close": "Fermer", "&Close": "&Fermer", "Save": "Enregistrer", "&Save": "&Enregistrer",
    "Save All": "Tout enregistrer", "Open": "Ouvrir", "&Open": "&Ouvrir", "Apply": "Appliquer",
    "Reset": "Réinitialiser", "Restore Defaults": "Valeurs par défaut", "Help": "Aide",
    "Abort": "Interrompre", "Retry": "Réessayer", "Ignore": "Ignorer", "Discard": "Ne pas enregistrer",
    "Don't Save": "Ne pas enregistrer", "Close without Saving": "Fermer sans enregistrer",
    "Show Details...": "Afficher les détails…", "Hide Details...": "Masquer les détails…",
}


def installer_traduction(app) -> list:
    """Boutons des fenêtres de Qt en français.

    Le fichier qtbase_fr de Qt est pris s'il est installé (PC) ; sinon (Pi sans le paquet de
    traductions), un petit traducteur intégré couvre les boutons standard. Garder la liste renvoyée
    en vie tant que l'appli tourne.
    """
    from PyQt6.QtCore import QLibraryInfo, QLocale, QTranslator

    class _TraducteurBoutons(QTranslator):
        def translate(self, context, source, disambiguation=None, n=-1):
            if context in ("QPlatformTheme", "QDialogButtonBox", "QMessageBox"):
                return _TEXTES_QT_FR.get(source, "")
            return ""

    gardes = []
    qm = QTranslator()
    if qm.load(QLocale(QLocale.Language.French), "qtbase", "_",
               QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(qm)
        gardes.append(qm)
    t = _TraducteurBoutons()
    app.installTranslator(t)
    gardes.append(t)
    return gardes


def setup_logging() -> Path:
    """Configure le logging global. Retourne le chemin du fichier log."""
    log_dir = Path.home() / ".spectrolab" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"session_{datetime.now():%Y%m%d_%H%M%S}.log"
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    return log_file


logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 6. DATACLASSES / CONFIG
# ─────────────────────────────────────────────
class AppMode(Enum):
    SIMULATION = "simulation"
    HARDWARE = "hardware"


@dataclass
class PIDConfig:
    """Paramètres du contrôleur PID pour l'autoguidage."""
    kp: float = 0.6
    ki: float = 0.05
    kd: float = 0.1


# Réaction du guidage, en mots simples (remplace Kp/Ki/Kd à l'écran).
# pid : guidage simulé ; travers / long : part de l'écart corrigée à chaque pose, en travers
# et le long de la fente (matériel réel) ; seuil : écart en px en dessous duquel on ne corrige pas.
REACTIONS_GUIDAGE: Dict[str, Dict[str, object]] = {
    "douce":   {"titre": "Douce", "pid": (0.40, 0.02, 0.05), "travers": 0.5, "long": 0.2, "seuil": 0.25,
                "aide": "Ciel agité ou monture souple : petites corrections, calmes."},
    "normale": {"titre": "Normale", "pid": (0.60, 0.05, 0.10), "travers": 0.7, "long": 0.3, "seuil": 0.15,
                "aide": "Convient à la plupart des nuits."},
    "ferme":   {"titre": "Ferme", "pid": (0.90, 0.08, 0.15), "travers": 0.9, "long": 0.4, "seuil": 0.10,
                "aide": "L'étoile dérive vite hors de la fente : corrections plus fortes."},
}


def pid_de_reaction(nom: str) -> "PIDConfig":
    kp, ki, kd = REACTIONS_GUIDAGE.get(nom, REACTIONS_GUIDAGE["normale"])["pid"]  # type: ignore[misc]
    return PIDConfig(kp=kp, ki=ki, kd=kd)


@dataclass
class DeviceConfig:
    """Nom d'un pilote INDI pour un rôle (monture, caméra guide, etc.)."""
    role: str
    driver_name: str


NOMS_ROLE_ASTROMETRIE = {"VISEUR": "du viseur", "GUIDE": "de guidage", "SCIENCE": "principale"}


@dataclass
class SequenceParams:
    """Paramètres d'une séquence GOTO + guidage + pose."""
    ra_hours: float
    dec_degrees: float
    mount_devices: List[str]
    mode: AppMode
    pose_duration_s: int = 15
    # Caméra qui sert à l'astrométrie : le viseur s'il y en a un, sinon la caméra de guidage
    role_astrometrie: str = "VISEUR"
    camera_astrometrie: str = ""
    # Matériel réel
    exposition_astrometrie_s: float = 3.0
    camera_guidage: str = ""
    tolerance_arcmin: float = 2.0
    # Spectro : après le pointage, l'étoile est mise sur la fente et guidée.
    # Astrophoto / photométrie : on s'arrête quand l'objet est au centre du champ.
    guidage_fente: bool = True

    @property
    def ra_degrees(self) -> float:
        return self.ra_hours * 15.0


@dataclass
class GuideCalibration:
    """Matrice de correction : signe et échelle des axes monture."""
    sign_x: float = 1.0   # +1 ou -1
    sign_y: float = 1.0
    scale_ms_per_px: float = 80.0
    calibrated: bool = False


# ─────────────────────────────────────────────
# 7. ÉTAT FOCUS PARTAGÉ (thread-safe)
# ─────────────────────────────────────────────
class FocusState:
    """État du focus partagé entre workers et simulateurs.

    L'erreur de focus normalisée (0 = parfait, ±1 = limite) pilote le FWHM
    simulé. Verrouillée car lue/écrite depuis plusieurs threads.
    """
    FOCUS_OPTIMAL = 25000
    FOCUS_RANGE = 5000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._position = self.FOCUS_OPTIMAL
        self._error = 0.0

    @property
    def position(self) -> int:
        with self._lock:
            return self._position

    @property
    def error(self) -> float:
        with self._lock:
            return self._error

    def set_position(self, pos: int) -> None:
        with self._lock:
            self._position = int(pos)
            self._error = (self._position - self.FOCUS_OPTIMAL) / self.FOCUS_RANGE


focus_state = FocusState()


# ─────────────────────────────────────────────
# 8. CLIENT INDI (socket XML)
# ─────────────────────────────────────────────
# Ports série où peuvent être branchées les montures (Teensy, Arduino,
# adaptateurs USB). Les liens de /dev/serial/by-id gardent leur nom d'un
# démarrage à l'autre, on les préfère.
MOTIFS_PORTS_SERIE = ("/dev/serial/by-id/*", "/dev/ttyACM*", "/dev/ttyUSB*")


def ports_serie_detectes() -> List[str]:
    """Ports série présents sur la machine, un seul chemin par appareil."""
    vus: Set[str] = set()
    ports: List[str] = []
    for motif in MOTIFS_PORTS_SERIE:
        for chemin in sorted(glob.glob(motif)):
            reel = os.path.realpath(chemin)
            if reel in vus or not os.path.exists(reel):
                continue
            vus.add(reel)
            ports.append(chemin)
    return ports


def _xml_attr(texte: str) -> str:
    """Texte sûr dans un attribut XML entre guillemets doubles."""
    from xml.sax.saxutils import escape
    return escape(str(texte), {'"': "&quot;"})


def _sexagesimal(texte: str) -> float:
    """« 12:30:15 » ou « -5 20 » en nombre décimal ; nan si illisible."""
    try:
        parts = [float(x) for x in texte.replace(":", " ").split()]
    except ValueError:
        return float("nan")
    if not parts:
        return float("nan")
    signe = -1.0 if texte.strip().startswith("-") else 1.0
    v = abs(parts[0])
    for i, p in enumerate(parts[1:], start=1):
        v += abs(p) / (60 ** i)
    return signe * v


def decode_fits(raw: bytes) -> Tuple[np.ndarray, Dict]:
    """Image FITS (octets) -> (données (H, W) float32, en-tête). Caméra couleur : luminance."""
    with fits.open(io.BytesIO(raw), memmap=False) as hdul:
        hdu = next((h for h in hdul if getattr(h, "data", None) is not None), hdul[0])
        data = np.asarray(hdu.data, dtype=np.float32)
        header = {k: hdu.header[k] for k in hdu.header if k and k not in ("COMMENT", "HISTORY")}
    if data.ndim == 3:
        data = data.mean(axis=0) if data.shape[0] in (3, 4) else data[..., 0]
    return np.ascontiguousarray(data), header


def _decoder_blob(texte_b64: str, fmt: str) -> Tuple[np.ndarray, Dict]:
    raw = base64.b64decode(texte_b64)
    if fmt.endswith(".z"):
        raw = zlib.decompress(raw)
        fmt = fmt[:-2]
    if not fmt.lower().startswith(".fits"):
        raise ValueError(f"format {fmt or 'inconnu'} (FITS attendu)")
    return decode_fits(raw)


def horloge_verifiee() -> bool:
    """Vrai si l'heure du système a été vérifiée par Internet (NTP). La Pi n'a pas d'horloge
    à pile : sans Internet, elle repart à l'heure de son dernier arrêt."""
    try:
        r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                           capture_output=True, text=True, timeout=3)
        return r.stdout.strip() == "yes"
    except (OSError, subprocess.SubprocessError):
        return False


def j2000_vers_date(ra_h: float, dec_deg: float, quand: Optional[float] = None) -> Tuple[float, float]:
    """Précession J2000 -> équinoxe du jour (les montures INDI travaillent « à la date »)."""
    from astropy.coordinates import FK5
    from astropy.time import Time
    c = SkyCoord(ra=ra_h * 15 * u.deg, dec=dec_deg * u.deg, frame=FK5(equinox="J2000"))
    t = Time(quand, format="unix") if quand else Time.now()
    n = c.transform_to(FK5(equinox=t))
    return float(n.ra.deg) / 15.0, float(n.dec.deg)


# Système solaire : positions calculées au moment voulu (elles bougent). Pas le Soleil :
# viser le Soleil sans filtre détruit la caméra et l'œil.
PLANETES: Dict[str, str] = {
    "Lune": "moon", "Mercure": "mercury", "Vénus": "venus", "Mars": "mars",
    "Jupiter": "jupiter", "Saturne": "saturn", "Uranus": "uranus", "Neptune": "neptune",
}


def position_planete(nom: str, lat_deg: float, lon_deg: float,
                     quand: Optional[float] = None) -> Tuple[float, float, float]:
    """(AD en heures, DEC en degrés, hauteur en degrés) vus du lieu donné, sans Internet.

    AD/DEC dans les axes J2000 (comme les catalogues), vus depuis le lieu : la Lune est
    décalée jusqu'à 1° selon l'endroit d'où on la regarde. Hauteur : au-dessus de l'horizon."""
    from astropy.coordinates import AltAz, EarthLocation, get_body
    from astropy.time import Time
    from astropy.utils import iers
    # Sur le terrain, pas d'Internet : on ne va pas chercher les tables de rotation de la Terre
    # (l'écart qu'elles corrigent, moins d'une seconde, ne compte pas pour un GoTo).
    lieu = EarthLocation(lat=lat_deg * u.deg, lon=lon_deg * u.deg, height=0 * u.m)
    t = Time(quand, format="unix") if quand else Time.now()
    with iers.conf.set_temp("auto_download", False), iers.conf.set_temp("auto_max_age", None), \
            iers.conf.set_temp("iers_degraded_accuracy", "ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        corps = get_body(PLANETES[nom], t, location=lieu)          # vu du lieu, axes J2000
        haut = corps.transform_to(AltAz(obstime=t, location=lieu)).alt.deg
    return float(corps.ra.deg) / 15.0, float(corps.dec.deg), float(haut)


def date_vers_j2000(ra_h: float, dec_deg: float, quand: Optional[float] = None) -> Tuple[float, float]:
    from astropy.coordinates import FK5
    from astropy.time import Time
    t = Time(quand, format="unix") if quand else Time.now()
    c = SkyCoord(ra=ra_h * 15 * u.deg, dec=dec_deg * u.deg, frame=FK5(equinox=t))
    n = c.transform_to(FK5(equinox="J2000"))
    return float(n.ra.deg) / 15.0, float(n.dec.deg)



class MasterIndiClient:
    """Client INDI minimal envoyant du XML sur la socket 7624."""

    def __init__(self) -> None:
        self._sock: Optional[socket.socket] = None
        self._connected = False
        self._lock = threading.Lock()
        self.device_states: Dict[str, str] = {}  # device_name -> "Connected" / "Failed" / "Connecting" / "Disconnected"
        self.device_drivers: Dict[str, str] = {}  # device_name -> driver_exec (e.g. "ZWO CCD ASI178MM" -> "indi_asi_ccd")
        # monture -> (état de EQUATORIAL_EOD_COORD : Idle / Ok / Busy / Alert, AD h, Déc °)
        self.mount_coords: Dict[str, Tuple[str, float, float]] = {}
        # appareil -> port série annoncé par son pilote (DEVICE_PORT)
        self.device_ports: Dict[str, str] = {}
        # appareil -> type annoncé par le pilote (DRIVER_INTERFACE : 1 monture, 2 caméra, 8 focuser, 32 dôme…)
        self.device_interfaces: Dict[str, int] = {}
        # (appareil, propriété) -> état INDI (Idle / Ok / Busy / Alert) et valeurs lues
        self.prop_states: Dict[Tuple[str, str], str] = {}
        self.numbers: Dict[Tuple[str, str], Dict[str, float]] = {}
        self.switches: Dict[Tuple[str, str], Dict[str, str]] = {}
        # appareil -> dernier message du pilote (heure, texte) : explique un refus de GoTo par exemple
        self.last_message: Dict[str, Tuple[float, str]] = {}
        # caméras dont on reçoit les images : appareil -> file des images (données, en-tête FITS)
        self._frame_queues: Dict[str, "queue.Queue"] = {}
        self._listener_thread: Optional[threading.Thread] = None

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    def connect(self, host: str = INDI_HOST, port: int = INDI_PORT) -> Tuple[bool, str]:
        self.disconnect()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(INDI_TIMEOUT_S)
            sock.connect((host, port))
            sock.settimeout(1.0)
            with self._lock:
                self._sock = sock
                self._connected = True
                self.device_states.clear()
                self.device_drivers.clear()
                self.prop_states.clear()
                self.numbers.clear()
                self.switches.clear()
            
            # Démarrer le thread d'écoute en arrière-plan
            self._listener_thread = threading.Thread(target=self._listen_loop, daemon=True)
            self._listener_thread.start()

            self._send('<getProperties version="1.7" />')
            logger.info("INDI connecté sur %s:%d", host, port)
            return True, "OK"
        except Exception as exc:
            logger.error("INDI connexion échouée : %s", exc)
            with self._lock:
                self._connected = False
            return False, str(exc)

    def disconnect(self) -> None:
        with self._lock:
            if self._sock:
                try:
                    self._sock.close()
                except Exception:
                    pass
                self._sock = None
            self._connected = False

    def _send(self, xml: str) -> None:
        with self._lock:
            if not (self._sock and self._connected):
                return
            try:
                self._sock.sendall(xml.encode("utf-8") + b"\n")
            except Exception as exc:
                logger.warning("INDI send échoué : %s", exc)
                self._connected = False

    def _listen_loop(self) -> None:
        """Lit le flux XML du serveur INDI : états, positions, ports, messages et images FITS.

        XMLPullParser garde le texte des grandes images en morceaux et ne les recolle qu'une fois :
        une image pleine taille d'une ASI178MM fait 17 Mo en base64.
        """
        import xml.etree.ElementTree as ET

        def nouveau_lecteur():
            p = ET.XMLPullParser(events=("start", "end"))
            p.feed("<racine>")
            return p

        parser = nouveau_lecteur()
        profondeur = 0
        with self._lock:
            ma_sock = self._sock      # la liaison de ce fil ; une reconnexion en ouvre une autre
        while True:
            with self._lock:
                sock = self._sock
                connected = self._connected
            if not (sock and connected) or sock is not ma_sock:
                break
            try:
                data = sock.recv(262144)
                if not data:
                    with self._lock:
                        if self._sock is ma_sock:     # ne pas couper la nouvelle liaison
                            self._connected = False
                    break
                try:
                    parser.feed(data)
                    for ev, el in parser.read_events():
                        if ev == "start":
                            profondeur += 1
                            continue
                        profondeur -= 1
                        if profondeur == 1:
                            try:
                                self._handle_element(el)
                            except Exception as e:
                                logger.debug("INDI : élément illisible (%s)", e)
                            el.clear()
                except ET.ParseError as e:
                    logger.debug("INDI : flux XML abîmé (%s), lecture reprise", e)
                    parser = nouveau_lecteur()
                    profondeur = 0
            except socket.timeout:
                continue
            except Exception as e:
                logger.debug("INDI listener exception: %s", e)
                with self._lock:
                    if self._sock is ma_sock:         # ne pas couper la nouvelle liaison
                        self._connected = False
                break

    def _handle_element(self, elem) -> None:
        tag = elem.tag
        device = elem.get("device") or ""
        name = elem.get("name") or ""
        if tag == "message":
            if device and elem.get("message"):
                self.last_message[device] = (time.time(), elem.get("message"))
            return
        if tag == "delProperty":
            for d in (self.prop_states, self.numbers, self.switches):
                for k in [k for k in d if k[0] == device and (not name or k[1] == name)]:
                    del d[k]
            return
        if not (tag.endswith("Vector") and tag[:3] in ("def", "set")) or not device or not name:
            return
        key = (device, name)
        state = elem.get("state")
        if state:
            self.prop_states[key] = state
        if elem.get("message"):
            self.last_message[device] = (time.time(), elem.get("message"))

        if tag in ("defSwitchVector", "setSwitchVector"):
            vals = self.switches.setdefault(key, {})
            for child in elem:
                if child.get("name"):
                    vals[child.get("name")] = (child.text or "").strip()
            if name == "CONNECTION" and state:
                if vals.get("CONNECT") == "On":
                    if state == "Ok":
                        self.device_states[device] = "Connected"
                    elif state == "Alert":
                        self.device_states[device] = "Failed"
                    elif state == "Busy":
                        self.device_states[device] = "Connecting"
                elif vals.get("DISCONNECT") == "On" and state == "Ok":
                    self.device_states[device] = "Disconnected"
        elif tag in ("defNumberVector", "setNumberVector"):
            vals_n = self.numbers.setdefault(key, {})
            for child in elem:
                txt = (child.text or "").strip()
                try:
                    vals_n[child.get("name")] = float(txt)
                except (TypeError, ValueError):
                    vals_n[child.get("name")] = _sexagesimal(txt)
            if name == "EQUATORIAL_EOD_COORD":
                old = self.mount_coords.get(device, ("Idle", 0.0, 0.0))
                ra = vals_n.get("RA", old[1])
                dec = vals_n.get("DEC", old[2])
                self.mount_coords[device] = (state or old[0], ra, dec)
        elif tag in ("defTextVector", "setTextVector"):
            for child in elem:
                if name == "DRIVER_INFO" and child.get("name") == "DRIVER_EXEC":
                    self.device_drivers[device] = (child.text or "").strip()
                elif name == "DRIVER_INFO" and child.get("name") == "DRIVER_INTERFACE":
                    try:
                        self.device_interfaces[device] = int((child.text or "0").strip())
                    except ValueError:
                        pass
                elif name == "DEVICE_PORT" and child.get("name") == "PORT":
                    self.device_ports[device] = (child.text or "").strip()
        elif tag == "setBLOBVector":
            q = self._frame_queues.get(device)
            if q is None:
                return
            for child in elem:
                texte = (child.text or "").strip()
                if not texte:
                    continue
                try:
                    q.put(_decoder_blob(texte, child.get("format", "")))
                except Exception as e:
                    logger.warning("Image de %s illisible : %s", device, e)

    # --- Commandes de haut niveau ---------------------------------------

    def connect_device(self, device: str) -> None:
        self._send(
            f'<newSwitchVector device="{device}" name="CONNECTION">'
            f'<oneSwitch name="CONNECT">On</oneSwitch>'
            f'</newSwitchVector>'
        )

    def set_device_port(self, device: str, port: str) -> None:
        from xml.sax.saxutils import escape
        self._send(
            f'<newTextVector device="{device}" name="DEVICE_PORT">'
            f'<oneText name="PORT">{escape(port)}</oneText>'
            f'</newTextVector>'
        )
        self.device_ports[device] = port

    def move_focus_absolute(self, position: int, device: str) -> None:
        self._send(
            f'<newNumberVector device="{_xml_attr(device)}" name="ABS_FOCUS_POSITION">'
            f'<oneNumber name="FOCUS_ABSOLUTE_POSITION">{int(position)}</oneNumber>'
            f'</newNumberVector>'
        )
        # Marqué « en mouvement » tout de suite : wait_idle n'attend pas la réponse du pilote pour rien
        self.prop_states[(device, "ABS_FOCUS_POSITION")] = "Busy"

    def set_coord_action(self, device: str, action: str) -> None:
        """Arme ON_COORD_SET avant d'envoyer des coordonnees.

        action : "TRACK" (goto puis suivi), "SLEW" (goto sans suivi) ou "SYNC".
        Le vecteur est en regle OneOfMany : activer un element eteint les autres.
        """
        self._send(
            f'<newSwitchVector device="{device}" name="ON_COORD_SET">'
            f'<oneSwitch name="{action}">On</oneSwitch>'
            f'</newSwitchVector>'
        )

    def _send_radec(self, ra_hours: float, dec_degrees: float, device: str) -> None:
        self._send(
            f'<newNumberVector device="{device}" name="EQUATORIAL_EOD_COORD">'
            f'<oneNumber name="RA">{ra_hours:.6f}</oneNumber>'
            f'<oneNumber name="DEC">{dec_degrees:.6f}</oneNumber>'
            f'</newNumberVector>'
        )

    def slew_radec(self, ra_hours: float, dec_degrees: float, device: str) -> None:
        # ON_COORD_SET est un etat persistant de la monture : sans ce rearmement,
        # un GOTO qui suit un SYNC est interprete par le pilote comme un nouveau
        # SYNC (la monture ne bouge pas et redefinit sa position). CCDciel force
        # TRACK avant chaque slew pour cette raison (cf. cu_indimount.pas,
        # T_indimount.Slew / SlewAsync).
        self.set_coord_action(device, "TRACK")
        self._send_radec(ra_hours, dec_degrees, device)

    def wait_slew(self, devices: List[str], should_continue: Callable[[], bool],
                  timeout_s: float = 600.0) -> str:
        """Attend la fin du GoTo : « ok », « alerte » (refusé par la monture), « delai » ou « arret ».

        Le pilote passe EQUATORIAL_EOD_COORD à Busy pendant le GoTo. Juste après l'envoi, l'état
        peut encore être l'ancien : on laisse 3 s au pilote pour annoncer Busy.
        """
        debut = time.time()
        vu_busy = False
        alerte_depuis: Optional[float] = None
        while True:
            if not should_continue():
                return "arret"
            etats = [self.mount_coords.get(d, ("Idle", 0.0, 0.0))[0] for d in devices]
            if any(e == "Alert" for e in etats):
                # Une alerte peut être passagère : le pilote OnStep la met quand une lecture de
                # position rate pendant le trajet, puis repart au tour suivant. Refus seulement si
                # elle dure ; sinon on continue, et la position d'arrivée est vérifiée ensuite.
                if alerte_depuis is None:
                    alerte_depuis = time.time()
                    msg = " ".join(filter(None, (self.driver_message(d, 5.0) for d in devices)))
                    logger.info("Alerte du pilote pendant le GoTo%s : on attend la suite",
                                f" ({msg})" if msg else "")
                elif time.time() - alerte_depuis > self.ALERTE_GOTO_DUREE_S:
                    return "alerte"
            elif any(e == "Busy" for e in etats):
                vu_busy = True
                alerte_depuis = None
            elif vu_busy or alerte_depuis is not None or time.time() - debut > 3.0:
                return "ok"
            if time.time() - debut > timeout_s:
                return "delai"
            time.sleep(0.2)

    def sync_radec(self, ra_hours: float, dec_degrees: float, device: str) -> None:
        self.set_coord_action(device, "SYNC")
        self._send_radec(ra_hours, dec_degrees, device)
        # On repasse en TRACK pour ne pas laisser la monture armee en SYNC.
        self.set_coord_action(device, "TRACK")

    def set_exposure(self, seconds: float, device: str) -> None:
        self._send(
            f'<newNumberVector device="{device}" name="CCD_EXPOSURE">'
            f'<oneNumber name="CCD_EXPOSURE_VALUE">{seconds}</oneNumber>'
            f'</newNumberVector>'
        )

    def set_switch(self, device: str, prop: str, element: str, value: bool) -> None:
        val_str = "On" if value else "Off"
        self._send(
            f'<newSwitchVector device="{device}" name="{prop}">'
            f'<oneSwitch name="{element}">{val_str}</oneSwitch>'
            f'</newSwitchVector>'
        )

    def set_time_utc(self, device: str) -> None:
        """Met la monture à l'heure du système (TIME_UTC : heure UTC + décalage local en heures)."""
        maintenant = datetime.now(timezone.utc)
        decalage = (datetime.now().astimezone().utcoffset() or timedelta()).total_seconds() / 3600
        self.prop_states[(device, "TIME_UTC")] = "Busy"
        self._send(
            f'<newTextVector device="{_xml_attr(device)}" name="TIME_UTC">'
            f'<oneText name="UTC">{maintenant.strftime("%Y-%m-%dT%H:%M:%S")}</oneText>'
            f'<oneText name="OFFSET">{decalage:.2f}</oneText>'
            f'</newTextVector>'
        )

    def park(self, device: str, parquer: bool) -> None:
        """Parque (True) ou déparque (False) la monture."""
        self._send(
            f'<newSwitchVector device="{_xml_attr(device)}" name="TELESCOPE_PARK">'
            f'<oneSwitch name="{"PARK" if parquer else "UNPARK"}">On</oneSwitch></newSwitchVector>'
        )

    def abort_slew(self, device: str) -> None:
        self._send(
            f'<newSwitchVector device="{device}" name="TELESCOPE_ABORT_MOTION">'
            f'<oneSwitch name="ABORT">On</oneSwitch></newSwitchVector>'
        )

    def pulse_guide(self, device: str, axis: str, duration_ms: float) -> None:
        """Envoie une impulsion de guidage. axis ∈ {'X', 'Y'}."""
        value = abs(duration_ms)
        if axis == "X":
            elem = "TIMED_GUIDE_W" if duration_ms > 0 else "TIMED_GUIDE_E"
            name = "TELESCOPE_TIMED_GUIDE_WE"
        else:
            elem = "TIMED_GUIDE_N" if duration_ms > 0 else "TIMED_GUIDE_S"
            name = "TELESCOPE_TIMED_GUIDE_NS"
        self._send(
            f'<newNumberVector device="{device}" name="{name}">'
            f'<oneNumber name="{elem}">{value}</oneNumber></newNumberVector>'
        )

    def slew_dome_azimuth(self, azimuth: float, device: str) -> None:
        self._send(
            f'<newNumberVector device="{device}" name="ABS_DOME_POSITION">'
            f'<oneNumber name="DOME_ABSOLUTE_POSITION">{azimuth:.2f}</oneNumber>'
            f'</newNumberVector>'
        )

    def set_dome_shutter(self, open_shutter: bool, device: str) -> None:
        state_open = "On" if open_shutter else "Off"
        state_close = "Off" if open_shutter else "On"
        self._send(
            f'<newSwitchVector device="{device}" name="DOME_SHUTTER">'
            f'<oneSwitch name="SHUTTER_OPEN">{state_open}</oneSwitch>'
            f'<oneSwitch name="SHUTTER_CLOSE">{state_close}</oneSwitch>'
            f'</newSwitchVector>'
        )

    def abort_dome(self, device: str) -> None:
        self._send(
            f'<newSwitchVector device="{device}" name="DOME_ABORT_MOTION">'
            f'<oneSwitch name="ABORT">On</oneSwitch></newSwitchVector>'
        )

    # --- Lecture d'état ---------------------------------------------------

    def number(self, device: str, prop: str, elem: str) -> Optional[float]:
        return self.numbers.get((device, prop), {}).get(elem)

    def switch_on(self, device: str, prop: str, elem: str) -> Optional[bool]:
        v = self.switches.get((device, prop), {}).get(elem)
        return None if v is None else v == "On"

    def has_property(self, device: str, prop: str) -> bool:
        return (device, prop) in self.prop_states

    def is_parked(self, device: str) -> Optional[bool]:
        """True si la monture est parquée, None si son pilote ne le dit pas."""
        return self.switch_on(device, "TELESCOPE_PARK", "PARK")

    def driver_message(self, device: str, max_age_s: float = 30.0) -> str:
        t, txt = self.last_message.get(device, (0.0, ""))
        return txt if time.time() - t <= max_age_s else ""

    def wait_idle(self, device: str, prop: str, should_continue: Callable[[], bool],
                  timeout_s: float = 60.0) -> str:
        """Attend qu'une propriété ne soit plus « Busy » : « ok », « alerte », « delai » ou « arret »."""
        t0 = time.time()
        time.sleep(0.3)  # laisser au pilote le temps de passer à Busy
        while True:
            if not should_continue():
                return "arret"
            etat = self.prop_states.get((device, prop), "Idle")
            if etat == "Alert":
                return "alerte"
            if etat != "Busy":
                return "ok"
            if time.time() - t0 > timeout_s:
                return "delai"
            time.sleep(0.1)

    # --- Caméras ------------------------------------------------------------

    def prepare_camera(self, device: str) -> None:
        """Demande les images de cette caméra et les fait envoyer au client (pas seulement sur disque)."""
        self._frame_queues.setdefault(device, queue.Queue())
        self._send(f'<enableBLOB device="{_xml_attr(device)}">Also</enableBLOB>')
        if self.switch_on(device, "CCD_UPLOAD_MODE", "UPLOAD_LOCAL"):
            self._send(
                f'<newSwitchVector device="{_xml_attr(device)}" name="CCD_UPLOAD_MODE">'
                f'<oneSwitch name="UPLOAD_CLIENT">Off</oneSwitch>'
                f'<oneSwitch name="UPLOAD_LOCAL">Off</oneSwitch>'
                f'<oneSwitch name="UPLOAD_BOTH">On</oneSwitch></newSwitchVector>'
            )

    def set_binning(self, device: str, binning: int) -> None:
        if self.has_property(device, "CCD_BINNING"):
            self._send(
                f'<newNumberVector device="{_xml_attr(device)}" name="CCD_BINNING">'
                f'<oneNumber name="HOR_BIN">{int(binning)}</oneNumber>'
                f'<oneNumber name="VER_BIN">{int(binning)}</oneNumber></newNumberVector>'
            )

    def capture(self, device: str, seconds: float, should_continue: Callable[[], bool] = lambda: True,
                timeout_extra_s: float = 60.0,
                progress: Optional[Callable[[float], None]] = None) -> Optional[Tuple[np.ndarray, Dict]]:
        """Pose de `seconds` secondes et attente de l'image : (données (H, W) float32, en-tête FITS).

        Renvoie None si l'arrêt est demandé (la pose est alors interrompue).
        Lève RuntimeError si la caméra refuse la pose, TimeoutError si l'image n'arrive pas.
        """
        if not device:
            raise RuntimeError("aucune caméra choisie pour ce rôle")
        if not self.connected:
            raise RuntimeError("pas connecté au serveur INDI")
        if self.device_states.get(device) != "Connected":
            raise RuntimeError(f"{device} n'est pas connectée (onglet Matériel, bouton CONNECTER)")
        if device not in self._frame_queues:
            self.prepare_camera(device)
            time.sleep(0.2)
        q = self._frame_queues[device]
        while not q.empty():  # images d'avant (prises par un autre logiciel)
            q.get_nowait()
        seconds = max(float(seconds), 0.001)
        self.prop_states[(device, "CCD_EXPOSURE")] = "Busy"
        self.set_exposure(seconds, device)
        t0 = time.time()
        fin = t0 + seconds + timeout_extra_s
        while time.time() < fin:
            if not should_continue():
                self.abort_exposure(device)
                return None
            try:
                return q.get(timeout=0.1)
            except queue.Empty:
                pass
            if progress is not None:
                progress(min(time.time() - t0, seconds))
            if self.prop_states.get((device, "CCD_EXPOSURE")) == "Alert":
                msg = self.driver_message(device)
                raise RuntimeError(f"{device} : la pose a échoué" + (f" ({msg})" if msg else ""))
            if not self.connected:
                raise RuntimeError("liaison INDI perdue pendant la pose")
        raise TimeoutError(f"{device} : pas d'image reçue {seconds + timeout_extra_s:.0f} s après le début de la pose")

    def abort_exposure(self, device: str) -> None:
        self._send(
            f'<newSwitchVector device="{_xml_attr(device)}" name="CCD_ABORT_EXPOSURE">'
            f'<oneSwitch name="ABORT">On</oneSwitch></newSwitchVector>'
        )

    # --- Impulsions de guidage ------------------------------------------------

    ALERTE_GOTO_DUREE_S = 5.0   # alerte du pilote plus longue que ça pendant un GoTo = refus
    MAX_PULSE_MS = 5000.0

    def pulse(self, device: str, ns_ms: float, we_ms: float) -> float:
        """Impulsions nord (>0) / sud (<0) et ouest (>0) / est (<0) en même temps ; renvoie la plus longue (ms)."""
        ns_ms = float(np.clip(ns_ms, -self.MAX_PULSE_MS, self.MAX_PULSE_MS))
        we_ms = float(np.clip(we_ms, -self.MAX_PULSE_MS, self.MAX_PULSE_MS))
        d = _xml_attr(device)
        duree = 0.0
        if abs(ns_ms) >= 1:
            self.prop_states[(device, "TELESCOPE_TIMED_GUIDE_NS")] = "Busy"
            self._send(f'<newNumberVector device="{d}" name="TELESCOPE_TIMED_GUIDE_NS">'
                       f'<oneNumber name="TIMED_GUIDE_N">{max(ns_ms, 0):.0f}</oneNumber>'
                       f'<oneNumber name="TIMED_GUIDE_S">{max(-ns_ms, 0):.0f}</oneNumber></newNumberVector>')
            duree = abs(ns_ms)
        if abs(we_ms) >= 1:
            self.prop_states[(device, "TELESCOPE_TIMED_GUIDE_WE")] = "Busy"
            self._send(f'<newNumberVector device="{d}" name="TELESCOPE_TIMED_GUIDE_WE">'
                       f'<oneNumber name="TIMED_GUIDE_W">{max(we_ms, 0):.0f}</oneNumber>'
                       f'<oneNumber name="TIMED_GUIDE_E">{max(-we_ms, 0):.0f}</oneNumber></newNumberVector>')
            duree = max(duree, abs(we_ms))
        return duree

    def wait_pulse(self, device: str, duree_ms: float, should_continue: Callable[[], bool]) -> None:
        """Attend la fin des impulsions : durée écoulée, puis plus de propriété « Busy » (2 s au plus)."""
        fin = time.time() + duree_ms / 1000.0
        while time.time() < fin:
            if not should_continue():
                return
            time.sleep(0.02)
        t0 = time.time()
        while time.time() - t0 < 2.0:
            if all(self.prop_states.get((device, p)) != "Busy"
                   for p in ("TELESCOPE_TIMED_GUIDE_NS", "TELESCOPE_TIMED_GUIDE_WE")):
                return
            time.sleep(0.02)



# ─────────────────────────────────────────────
# 9. GESTIONNAIRE SERVEUR INDI
# ─────────────────────────────────────────────
class IndiServerManager:
    """Démarre/arrête un processus `indiserver` local avec diagnostic."""

    def __init__(self) -> None:
        self._process: Optional[subprocess.Popen] = None
        self.pilotes: List[str] = []   # pilotes du serveur en marche
        self._log_fh = None
        self.diagnostic: str = ""

    @staticmethod
    def check_indi_installed() -> Tuple[bool, str]:
        try:
            result = subprocess.run(
                ["which", "indiserver"], capture_output=True, text=True, timeout=2
            )
            path = result.stdout.strip()
            if path:
                return True, path
            return False, "indiserver introuvable dans le PATH"
        except Exception as exc:
            return False, str(exc)

    @staticmethod
    def list_drivers() -> List[str]:
        """Liste les drivers INDI disponibles (sans extension .xml)."""
        directories = ["/usr/bin", "/usr/local/bin", "/usr/share/indi"]
        found: Set[str] = set()
        for d in directories:
            p = Path(d)
            if p.is_dir():
                for f in p.iterdir():
                    if f.name.startswith("indi_"):
                        name = f.stem if f.suffix == ".xml" else f.name
                        found.add(name)
        return sorted(found)

    def start(self, drivers: List[str]) -> Tuple[bool, str]:
        self.stop()  # Arrêter d'abord toute instance en cours pour éviter les fuites
        installed, info = self.check_indi_installed()
        if not installed:
            self.diagnostic = (
                f"indiserver absent ({info}).\n"
                "Installation :\n"
                "  Ubuntu/Debian : sudo apt install indi-bin indi-full\n"
                "  Arch          : sudo pacman -S indi\n"
                "  macOS (brew)  : brew install indilib\n"
                "Ou utilisez le Mode Simulation."
            )
            return False, "NOT_INSTALLED"

        resolved = self.resoudre(drivers)
        self.pilotes = list(resolved)

        try:
            log_path = Path(f"/tmp/indiserver_{INDI_PORT}.log")
            self._log_fh = open(log_path, "w+", encoding="utf-8", errors="replace")
            self._process = subprocess.Popen(
                ["indiserver", "-u", f"/tmp/indiserver_{INDI_PORT}", "-p", str(INDI_PORT), "-v"] + resolved,
                stdout=self._log_fh,
                stderr=subprocess.STDOUT,
            )
            time.sleep(1.5)
            if self._process.poll() is not None:
                self._log_fh.flush()
                self._log_fh.seek(0)
                err = self._log_fh.read(500)
                self.diagnostic = f"indiserver s'est arrêté immédiatement.\nStderr : {err}"
                return False, "CRASHED"
            self.diagnostic = f"OK (PID {self._process.pid})"
            logger.info("indiserver démarré PID=%d", self._process.pid)
            return True, "OK"
        except FileNotFoundError:
            self.diagnostic = "indiserver introuvable (FileNotFoundError)"
            return False, "NOT_FOUND"
        except Exception as exc:
            self.diagnostic = str(exc)
            logger.error("indiserver : %s", exc)
            return False, str(exc)

    @staticmethod
    def resoudre(drivers: List[str]) -> List[str]:
        """Noms de programmes des pilotes, sans doublon (DRIVER_BINARY_MAP appliquée)."""
        resolved: List[str] = []
        for d in drivers:
            clean = (d or "").strip()
            if not clean:
                continue
            binary = DRIVER_BINARY_MAP.get(clean, clean)
            if binary not in resolved:
                resolved.append(binary)
        return resolved

    def en_marche(self) -> bool:
        """Vrai si le serveur INDI lancé par l'appli tourne encore."""
        return self._process is not None and self._process.poll() is None

    @staticmethod
    def port_occupe(host: str = INDI_HOST, port: int = INDI_PORT) -> bool:
        """Vrai si un serveur INDI répond déjà sur ce port (lancé par l'appli ou par un autre, Ekos…)."""
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            return False

    def stop(self) -> None:
        if self._process is not None:
            self._process.terminate()
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._process.kill()
            logger.info("indiserver arrêté")
            self._process = None
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None


class PiHardwareController:
    """Gère les indicateurs physiques LED et Buzzer sur Raspberry Pi."""

    def __init__(self) -> None:
        self.led = None
        self.buzzer = None
        if HAS_RPI_GPIO:
            try:
                self.led = PiLED(GPIO_STATUS_LED)
                self.buzzer = PiBuzzer(GPIO_ALARM_BUZZER)
                # Allumer la LED pour indiquer que l'application est démarrée et prête
                self.led.on()
            except Exception as exc:
                logger.warning("GPIO : Échec d'initialisation (%s)", exc)

    def set_guiding(self, active: bool) -> None:
        """Fait clignoter la LED pendant le guidage, ou la laisse allumée au repos."""
        if not self.led:
            return
        try:
            if active:
                self.led.blink(on_time=0.5, off_time=0.5, background=True)
            else:
                self.led.on()
        except Exception:
            pass

    def beep(self, duration_s: float = 0.1, count: int = 1) -> None:
        """Émet un ou plusieurs bips sonores en tâche de fond pour notifier l'utilisateur."""
        if not self.buzzer:
            return
        def _run_beep():
            try:
                for _ in range(count):
                    self.buzzer.on()
                    time.sleep(duration_s)
                    self.buzzer.off()
                    if count > 1:
                        time.sleep(0.1)
            except Exception:
                pass
        threading.Thread(target=_run_beep, daemon=True).start()

    def cleanup(self) -> None:
        """Éteint la LED et libère les broches GPIO."""
        if self.led:
            try:
                self.led.close()
            except Exception:
                pass
        if self.buzzer:
            try:
                self.buzzer.close()
            except Exception:
                pass

# Singleton global pour le contrôle matériel RPi
pi_hw = PiHardwareController()

# ─────────────────────────────────────────────
# 10. MOTEUR ASTROMÉTRIE (Twirl)
# ─────────────────────────────────────────────
class TwirlEngine:
    """Résolution plate-solving via solve-field en local (hors-ligne) ou Twirl + Gaia en ligne."""

    @staticmethod
    def solve(
        img_hw: np.ndarray, ra_deg: float, dec_deg: float, fov_deg: float = 0.5, abort_check: Callable[[], bool] = None,
        delai_guide_s: float = 15.0, aveugle: bool = True,
    ) -> Optional[Dict]:
        """Astrométrie : d'abord autour de la position attendue, puis (si aveugle) sur tout le ciel."""
        # Tenter d'abord la résolution locale via solve-field (Astrometry.net) si disponible
        try:
            import shutil
            solve_field_path = shutil.which("solve-field")
            if solve_field_path:
                import tempfile
                from astropy.io import fits
                from astropy.wcs import WCS
                
                # Écriture dans un fichier FITS temporaire
                with tempfile.TemporaryDirectory() as tmpdir:
                    fits_path = os.path.join(tmpdir, "to_solve.fits")
                    hdu = fits.PrimaryHDU(img_hw)
                    hdu.writeto(fits_path, overwrite=True)
                    
                    # 1. TENTATIVE : Hinted Solve (Rapide, ~5s)
                    cmd_hinted = [
                        "solve-field",
                        "--no-plots",
                        "--no-verify-ext",
                        "--overwrite",
                        "--ra", f"{ra_deg:.6f}",
                        "--dec", f"{dec_deg:.6f}",
                        "--radius", "5.0",
                        fits_path
                    ]
                    

                    def run_process_interruptible(cmd, timeout_sec):
                        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=tmpdir)
                        start_t = time.time()
                        while proc.poll() is None:
                            if abort_check and abort_check():
                                proc.kill()
                                proc.wait()
                                logger.warning("Astrometry.net: Processus annulé par l'utilisateur.")
                                return False
                            if time.time() - start_t > timeout_sec:
                                proc.kill()
                                proc.wait()
                                raise subprocess.TimeoutExpired(cmd, timeout_sec)
                            time.sleep(0.1)
                        return proc.returncode == 0

                    if abort_check and abort_check():
                        return None

                    try:
                        logger.info("Astrometry.net: Hinted Solve (RA=%.2f, Dec=%.2f)...", ra_deg, dec_deg)
                        run_process_interruptible(cmd_hinted, delai_guide_s)
                    except subprocess.TimeoutExpired:
                        logger.debug("Astrometry.net: Hinted Solve a expiré.")

                    if abort_check and abort_check():
                        return None

                    wcs_path = os.path.join(tmpdir, "to_solve.wcs")
                    
                    if not os.path.exists(wcs_path) and aveugle:
                        logger.warning("Astrometry.net: Hinted Solve a échoué. Lancement du Blind Solve...")
                        cmd_blind = [
                            "solve-field", "--no-plots", "--no-verify-ext", "--overwrite", fits_path
                        ]
                        try:
                            run_process_interruptible(cmd_blind, 90)
                        except subprocess.TimeoutExpired:
                            logger.error("Astrometry.net: Blind Solve a expiré après 90s.")

                    if abort_check and abort_check():
                        return None


                    # Vérification finale
                    if os.path.exists(wcs_path):
                        wcs = WCS(wcs_path)
                        h, w = img_hw.shape
                        center = wcs.pixel_to_world(w / 2, h / 2)
                        logger.info("Résolution locale Astrometry.net réussie : RA=%.6f, Dec=%.6f", center.ra.deg, center.dec.deg)
                        return {"RA": float(center.ra.deg), "Dec": float(center.dec.deg), "wcs": wcs}
                    else:
                        logger.error("Astrometry.net: Toutes les tentatives locales ont échoué.")
        except Exception as exc:
            logger.debug("Erreur système lors de la résolution locale : %s", exc)

        # En cas d'absence de solve-field ou d'échec, repli sur l'astrométrie en ligne (Twirl + Gaia)
        if not HAS_TWIRL:
            return None
        try:
            blobs = blob_log(img_hw, max_sigma=30, num_sigma=10, threshold=0.1)
            if len(blobs) < 4:
                return None
            pixel_coords = blobs[:, [1, 0]]  # (x, y) pour twirl
            sky_coords = twirl.gaia_radec([ra_deg, dec_deg], fov_deg * 1.5, limit=50)
            wcs = twirl.compute_wcs(pixel_coords, sky_coords, tolerance=10)
            h, w = img_hw.shape
            center = wcs.pixel_to_world(w / 2, h / 2)
            logger.info("Résolution en ligne Twirl + Gaia réussie : RA=%.6f, Dec=%.6f", center.ra.deg, center.dec.deg)
            return {"RA": float(center.ra.deg), "Dec": float(center.dec.deg), "wcs": wcs}
        except Exception as exc:
            logger.debug("Twirl.solve : %s", exc)
            return None


# ─────────────────────────────────────────────
# 11. CHARGEUR D'IMAGES NASA / DSS (LRU thread-safe)
# ─────────────────────────────────────────────
class NasaImageLoader:
    """Télécharge les images SkyView/DSS avec cache LRU borné.

    Convention de retour : **numpy (H, W) float32** normalisé 0 … 55 000.
    En cas d'échec, retourne un champ d'étoiles synthétique cohérent.
    """
    _cache: "OrderedDict[Tuple[float, float, str], np.ndarray]" = OrderedDict()
    _lock = threading.Lock()

    @classmethod
    def load(
        cls,
        ra_deg: float,
        dec_deg: float,
        radius_deg: float = 0.35,
        survey: str = "DSS2 Red",
    ) -> np.ndarray:
        key = (round(ra_deg, 3), round(dec_deg, 3), survey)
        with cls._lock:
            if key in cls._cache:
                cls._cache.move_to_end(key)
                logger.debug("NasaImageLoader : cache hit %s", key)
                return cls._cache[key].copy()

        img = cls._download(ra_deg, dec_deg, radius_deg, survey)
        with cls._lock:
            cls._cache[key] = img.copy()
            while len(cls._cache) > NASA_CACHE_MAX:
                cls._cache.popitem(last=False)
        return img

    @classmethod
    def _download(
        cls, ra_deg: float, dec_deg: float, radius_deg: float, survey: str
    ) -> np.ndarray:
        try:
            logger.info("SkyView %s @ %.3f,%.3f", survey, ra_deg, dec_deg)
            coord = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg)
            imgs = SkyView.get_images(coord, survey=[survey], radius=radius_deg * u.deg)
            if imgs:
                raw = imgs[0][0].data.astype(np.float32)
                p2, p98 = np.percentile(raw, [2, 98])
                norm = np.clip((raw - p2) / max(p98 - p2, 1e-6), 0, 1) * 55_000.0
                img_hw = np.nan_to_num(norm).astype(np.float32)
                logger.info("Image NASA chargée %s", img_hw.shape)
                return img_hw
        except Exception as exc:
            logger.warning("SkyView échoué (%s) → champ synthétique", exc)
        return HighFiSimulators.generate_star_field()


# ─────────────────────────────────────────────
# 12. SIMULATEURS HAUTE FIDÉLITÉ — convention (H, W)
# ─────────────────────────────────────────────
class HighFiSimulators:
    """Générateurs d'images synthétiques réalistes.

    IMPORTANT : tous les tableaux sont **(H, W)** (numpy standard).
    Affichage dans pyqtgraph : `setImage(img, axes={'x': 1, 'y': 0})`.
    """

    @staticmethod
    def generate_star_field(
        h: int = 600, w: int = 800, offset_x: float = 0.0, offset_y: float = 0.0,
        target_factor: float = 1.0,
    ) -> np.ndarray:
        """target_factor module la luminosité de l'étoile centrale (transit simulé)."""
        fwhm = 2.5 + abs(focus_state.error) * 20.0
        base = np.random.normal(300, 15, (h, w)).astype(np.float64)
        cx, cy = w / 2 + offset_x, h / 2 + offset_y
        # (cx, cy, amp, fwhm)
        stars = [
            (cx,       cy,       45000 * target_factor, fwhm),
            (cx - 150, cy - 100, 15000, fwhm),
            (cx + 200, cy + 150,  8000, fwhm),
            (cx -  80, cy + 200,  4000, fwhm),
            (cx + 300, cy -  80,  3000, fwhm),
        ]
        yy, xx = np.indices((h, w))
        for sx, sy, amp, fw in stars:
            sigma = fw / 2.355
            base += amp * np.exp(-((xx - sx) ** 2 + (yy - sy) ** 2) / (2 * sigma ** 2))
        return np.clip(np.random.poisson(np.clip(base, 0, None)), 0, 65535).astype(np.float32)

    @staticmethod
    def generate_2d_spectrum(h: int = 300, w: int = 800) -> np.ndarray:
        """Spectre 2D réaliste (H, W), axe W = dispersion (λ), axe H = spatial."""
        waves = np.linspace(3800, 7500, w)
        # Continuum de type étoile F (Planck modifié)
        continuum = (5e12 / waves ** 4) * np.exp(-14400 / waves)
        continuum = continuum / np.max(continuum) * 45_000.0

        # Raies d'absorption Balmer + Ca
        absorption_lines = [
            (6563, 0.82, 14),  # Hα
            (4861, 0.70, 11),  # Hβ
            (4340, 0.55,  9),  # Hγ
            (4102, 0.40,  7),  # Hδ
            (3970, 0.30,  6),  # Hε
            (3933, 0.35,  5),  # Ca K
        ]
        for wl, depth, width in absorption_lines:
            g = np.exp(-0.5 * ((waves - wl) / width) ** 2)
            continuum -= continuum * depth * g

        foc_err = abs(focus_state.error)
        sigma_spatial = 2.0 + foc_err * 12.0
        y = np.arange(h)
        cy = h / 2.0
        spatial = np.exp(-0.5 * ((y - cy) / sigma_spatial) ** 2)
        spec2d = np.outer(spatial, continuum)  # (H, W)

        # Raies du ciel (airglow) — lignes verticales
        for wl_sky, amp_sky in [(5577, 5000), (5890, 9000), (6300, 3000)]:
            col = int((wl_sky - 3800) / 3700 * w)
            if 0 < col < w:
                profile = amp_sky * np.exp(
                    -0.5 * ((np.arange(w) - col) / (1.2 + foc_err * 4)) ** 2
                )
                spec2d += profile[np.newaxis, :]

        readout = np.random.normal(200, 12, (h, w))
        spec2d = np.random.poisson(np.clip(spec2d + readout, 0, None)).astype(np.float32)
        return np.clip(spec2d, 0, 65535)

    @staticmethod
    def measure_fwhm(img_hw: np.ndarray) -> Optional[float]:
        """Mesure le FWHM de l'étoile la plus brillante.

        Corrigé : center_of_mass retourne (row, col) = (y, x) ; on extrait
        la ligne à la ligne `y_int`, pas `x_int`.
        """
        try:
            mask = img_hw > np.max(img_hw) * 0.7
            if not mask.any():
                return None
            cy, cx = center_of_mass(mask)
            if np.isnan(cx) or np.isnan(cy):
                return None
            row = img_hw[int(cy), :]
            half_max = (np.max(row) - np.min(row)) / 2 + np.min(row)
            above = np.where(row > half_max)[0]
            if len(above) < 2:
                return None
            return float(above[-1] - above[0])
        except Exception as exc:
            logger.debug("measure_fwhm : %s", exc)
            return None

    @staticmethod
    def shift_image(img_hw: np.ndarray, dx_px: float, dy_px: float) -> np.ndarray:
        """Décale une image (H, W) de (dx_px, dy_px) — convention : dx = axe X = colonnes.

        Retour même shape (H, W), bord noir.
        """
        # scipy.ndimage.shift(img, (shift_axis0, shift_axis1))
        # axis0 = Y (lignes), axis1 = X (colonnes)
        shifted = nd_shift(img_hw, (dy_px, dx_px), mode="constant", cval=0, order=1)
        return np.clip(shifted, 0, 65535).astype(np.float32)

    @staticmethod
    def generate_guide_frame(
        nasa_base_hw: np.ndarray,
        offset_x: float,
        offset_y: float,
        noise_sigma: float = 15.0,
        fwhm_seeing: float = 3.0,
    ) -> np.ndarray:
        """Frame de guidage : image NASA décalée + seeing + bruit. Shape (H, W)."""
        shifted = HighFiSimulators.shift_image(nasa_base_hw, offset_x, offset_y)
        if fwhm_seeing > 0:
            sigma_px = fwhm_seeing / 2.355
            blurred = gaussian_filter(shifted.astype(np.float32), sigma=sigma_px)
        else:
            blurred = shifted.astype(np.float32)
        sky_bg = np.random.normal(300, noise_sigma, blurred.shape)
        frame = blurred + sky_bg
        frame = np.random.poisson(np.clip(frame, 0, None)).astype(np.float32)
        return np.clip(frame, 0, 65535)

    @staticmethod
    def apply_slit_overlay(
        img_hw: np.ndarray,
        cx: Optional[float] = None,
        cy: Optional[float] = None,
        angle_deg: float = SIM_SLIT_ANGLE_DEG,
        length_px: int = SIM_SLIT_LENGTH_PX,
        width_px: int = SIM_SLIT_WIDTH_PX,
        transmission: float = SIM_SLIT_TRANSMISSION,
    ) -> np.ndarray:
        """Superpose une fente sombre sur l'image (simule un slit-viewer).

        Sur un vrai spectro à fente, la surface autour de la fente est un
        miroir poli qui renvoie l'image du ciel vers le viseur ; la fente
        elle-même est une ouverture étroite qui laisse passer la lumière
        vers le réseau et apparaît donc comme une bande quasi-noire.

        Cette fonction reproduit cet effet pour les images synthétiques,
        afin que :
          - l'utilisateur voit visuellement où se trouve la fente
          - le détecteur Hough ait une vraie cible à détecter
          - le centrage soit visible (l'étoile "disparaît" dans la fente)

        Args:
            img_hw: image (H, W) d'entrée
            cx, cy: centre de la fente dans l'image (défaut = centre)
            angle_deg: angle par rapport à la verticale (0° = vertical)
            length_px: longueur de la fente en pixels
            width_px: largeur (épaisseur) de la fente en pixels
            transmission: fraction de lumière restante dans la fente (0 = noire)

        Returns:
            Copie de l'image avec la fente appliquée (même shape, dtype).
        """
        out = img_hw.copy().astype(np.float32)
        h, w = out.shape
        if cx is None:
            cx = w / 2.0
        if cy is None:
            cy = h / 2.0

        yy, xx = np.indices((h, w))
        dx_local = xx - cx
        dy_local = yy - cy

        # Rotation inverse : repère aligné avec la fente
        theta = np.radians(angle_deg)
        u = dx_local * np.cos(theta) + dy_local * np.sin(theta)   # perpendiculaire
        v = -dx_local * np.sin(theta) + dy_local * np.cos(theta)  # parallèle

        # Masque : points à l'intérieur du rectangle de fente
        mask = (np.abs(u) <= width_px / 2) & (np.abs(v) <= length_px / 2)

        # Application : les pixels de la fente conservent seulement un
        # faible pourcentage de leur luminosité (simule le noir de la fente)
        out[mask] *= transmission
        return out

    @staticmethod
    def generate_finder_frame(
        nasa_base_hw: np.ndarray,
        offset_x: float = 0.0,
        offset_y: float = 0.0,
        add_slit: bool = True,
    ) -> np.ndarray:
        """Frame du viseur = NASA shiftée + fente sombre superposée.

        C'est la représentation réaliste de ce que voit un slit-viewer :
        champ d'étoiles avec la fente physique assombrie au centre.
        """
        shifted = HighFiSimulators.shift_image(nasa_base_hw, offset_x, offset_y)
        if add_slit:
            return HighFiSimulators.apply_slit_overlay(shifted)
        return shifted


# ─────────────────────────────────────────────
# 13. DÉTECTEUR DE FENTE (Hough probabiliste)
# ─────────────────────────────────────────────
@dataclass
class SlitDetectionResult:
    found: bool
    angle_deg: float = 0.0
    cx: float = 0.0
    cy: float = 0.0
    x1: float = 0.0
    y1: float = 0.0
    x2: float = 0.0
    y2: float = 0.0
    length: float = 0.0
    orientation: str = ""
    error: str = ""


class SlitDetector:
    """Détecte la fente physique du spectro sur une image (H, W).

    Stratégie :
    1. Normalisation robuste (percentiles 1-99)
    2. Blur gaussien modéré pour éliminer les pics ponctuels (étoiles),
       qui sinon dominent le Canny et masquent la fente
    3. Canny sur l'image lissée
    4. Hough probabiliste → segment le plus long
    """

    @staticmethod
    def detect(
        img_hw: np.ndarray,
        min_length: int = 40,
        max_gap: int = 10,
        threshold: int = 15,
        blur_sigma: float = 3.0,
    ) -> SlitDetectionResult:
        if not HAS_SKIMAGE:
            return SlitDetectionResult(found=False, error="scikit-image manquant")
        try:
            from skimage.filters import gaussian as sk_gaussian  # noqa: E0611  # pylint: disable=no-name-in-module

            img_f = img_hw.astype(np.float32)
            p1, p99 = np.percentile(img_f, [1, 99])
            img_n = np.clip((img_f - p1) / max(p99 - p1, 1.0), 0, 1)

            # Flouter pour éliminer les étoiles (pics ponctuels) tout en
            # préservant les structures linéaires étendues comme la fente
            img_smooth = sk_gaussian(img_n, sigma=blur_sigma)

            edges = canny(img_smooth, sigma=1.0, low_threshold=0.05, high_threshold=0.15)
            lines = probabilistic_hough_line(
                edges, threshold=threshold, line_length=min_length, line_gap=max_gap
            )
            if not lines:
                return SlitDetectionResult(found=False)

            # Segment le plus long
            best = max(lines, key=lambda l: np.hypot(l[1][0] - l[0][0], l[1][1] - l[0][1]))
            (x1, y1), (x2, y2) = best
            dx, dy = x2 - x1, y2 - y1
            length = float(np.hypot(dx, dy))
            if length < 5:
                return SlitDetectionResult(found=False)

            angle = float(np.degrees(np.arctan2(abs(dx), abs(dy))))
            if angle < 15:
                orientation = "verticale"
            elif angle > 75:
                orientation = "horizontale"
            else:
                orientation = f"diagonale ({angle:.1f}°)"

            return SlitDetectionResult(
                found=True, angle_deg=angle,
                cx=float((x1 + x2) / 2), cy=float((y1 + y2) / 2),
                x1=float(x1), y1=float(y1), x2=float(x2), y2=float(y2),
                length=length, orientation=orientation,
            )
        except Exception as exc:
            logger.debug("SlitDetector : %s", exc)
            return SlitDetectionResult(found=False, error=str(exc))

    @staticmethod
    def overlay_on_image(
        img_hw: np.ndarray, result: SlitDetectionResult
    ) -> np.ndarray:
        """Retourne l'image RGB avec fente dessinée. Nécessite cv2 ; sinon grayscale."""
        norm_f = img_hw.astype(np.float32)
        p1, p99 = np.percentile(norm_f, [1, 99])
        norm_u8 = np.clip((norm_f - p1) / max(p99 - p1, 1.0), 0, 255).astype(np.uint8)

        if not HAS_CV2:
            return norm_u8  # fallback : grayscale

        rgb = np.stack([norm_u8] * 3, axis=-1)
        if result.found:
            p1_pt = (int(result.x1), int(result.y1))
            p2_pt = (int(result.x2), int(result.y2))
            c_pt = (int(result.cx), int(result.cy))
            # pylint: disable=no-member  # cv2 stubs incomplets
            cv2.line(rgb, p1_pt, p2_pt, (0, 255, 220), 2)               # type: ignore[attr-defined]
            cv2.drawMarker(rgb, c_pt, (0, 255, 0), cv2.MARKER_CROSS, 20, 2)  # type: ignore[attr-defined]
            label = f"Fente: {result.orientation}  L={result.length:.0f}px"
            cv2.putText(rgb, label, (10, 20),                            # type: ignore[attr-defined]
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 220), 1)  # type: ignore[attr-defined]
            # pylint: enable=no-member
        return rgb


class SlitDetectorWorker(QThread):
    """Thread pour lancer la détection de fente sans bloquer l'UI."""
    result_sig = pyqtSignal(object, object)   # SlitDetectionResult, overlay
    log_sig = pyqtSignal(str)

    def __init__(self, img_hw: np.ndarray) -> None:
        super().__init__()
        self._img = img_hw.copy()

    def run(self) -> None:
        self.log_sig.emit(" Détection fente (Hough)…")
        result = SlitDetector.detect(self._img)
        overlay = SlitDetector.overlay_on_image(self._img, result)
        if result.found:
            self.log_sig.emit(
                f" Fente {result.orientation} — "
                f"centre ({result.cx:.0f}, {result.cy:.0f}), "
                f"L={result.length:.0f} px"
            )
        elif result.error:
            self.log_sig.emit(f" Détection fente : {result.error}")
        else:
            self.log_sig.emit(" Fente non détectée")
        self.result_sig.emit(result, overlay)


# ─────────────────────────────────────────────
# 14. AUTOGUIDAGE PID
# ─────────────────────────────────────────────
class GuiderWorker(QThread):
    """Autoguidage PID du mode Simulation (ciel simulé, aucune impulsion envoyée).

    En matériel réel, c'est GuidageFenteWorker qui guide sur les vraies images.

    - Convention d'images : (H, W) partout.
    - PID normalisé par dt (le temps de pose guide).
    - Frames émises en .copy() pour éviter les courses UI/thread.
    - Sleep par tranches de GUIDE_SLEEP_SLICE_MS pour stopper en <100 ms.
    """
    update_ui = pyqtSignal(object, float, float, float, float, float, float, float)  # img, cx, cy, dx, dy, rms, p1, p995
    log_sig = pyqtSignal(str)
    fwhm_sig = pyqtSignal(float)
    slit_sig = pyqtSignal(float, float, bool)      # cx, cy, in_slit
    pose_sig = pyqtSignal(int, int)                # frames_done, total
    pose_done_sig = pyqtSignal(object)             # spec2d (H, W) ou None
    finished_sig = pyqtSignal()                    # fin clean

    def __init__(
        self,
        client: MasterIndiClient,
        mount_devices: List[str],
        guide_device: str,
        exposure_s: float,
        mode: AppMode,
        nasa_img_hw: np.ndarray,
        pose_duration_s: int,
        pid: PIDConfig,
        calibration: GuideCalibration,
        stack_count: int = 1,
        dithering_px: float = 0.0,
    ) -> None:
        super().__init__()
        self._client = client
        self._mounts = mount_devices if isinstance(mount_devices, list) else [mount_devices]
        self._guide_cam = guide_device
        self._exp_s = max(exposure_s, 0.1)
        self._mode = mode
        self._running = True
        self._pose_duration = pose_duration_s
        self._pid = pid
        self._calib = calibration
        self._stack_count = max(1, stack_count)
        self._dither = dithering_px

        self._nasa = nasa_img_hw
        self._h, self._w = nasa_img_hw.shape
        self._ref_x = self._w / 2.0
        self._ref_y = self._h / 2.0

        # L'objet démarre hors fente (erreur résiduelle de GOTO)
        self._sim_dx = random.choice([-1, 1]) * random.uniform(40, 70)
        self._sim_dy = random.uniform(-30, 30)
        self._drift_vx = random.gauss(0, 0.04)
        self._drift_vy = random.gauss(0, 0.03)

        # État PID
        self._int_x = 0.0
        self._int_y = 0.0
        self._prev_err_x = 0.0
        self._prev_err_y = 0.0
        self._err_buf: Deque[float] = deque(maxlen=50)

        # État pose science
        self._in_slit_frames = 0
        self._pose_frames_done = 0
        self._pose_total = max(1, int(pose_duration_s / self._exp_s))
        self._pose_running = False
        self._pose_done = False

    # ---------- arrêt coopératif ------------------------------------------------

    def stop(self) -> None:
        """Demande l'arrêt. Retourne immédiatement."""
        self._running = False

    def update_pid(self, cfg: PIDConfig) -> None:
        """Met à jour les gains PID en cours d'exécution (thread-safe car atomique)."""
        self._pid = cfg

    def _interruptible_sleep(self, ms: int) -> None:
        """Sleep par tranches pour stopper en < GUIDE_SLEEP_SLICE_MS."""
        remaining = ms
        while remaining > 0 and self._running:
            step = min(GUIDE_SLEEP_SLICE_MS, remaining)
            self.msleep(step)
            remaining -= step

    # ---------- boucle principale ---------------------------------------------

    def run(self) -> None:
        self.log_sig.emit(" GUIDAGE ACTIF")
        if self._mode is AppMode.SIMULATION:
            self.log_sig.emit(" Calibration monture (simulation)…")
            self._interruptible_sleep(600)

        dt = self._exp_s  # dt logique = temps entre frames

        while self._running:
            self._interruptible_sleep(int(dt * 1000))
            if not self._running:
                break

            # Dérive mécanique + turbulence
            self._sim_dx += self._drift_vx + random.gauss(0, 0.15)
            self._sim_dy += self._drift_vy + random.gauss(0, 0.12)

            seeing = 2.5 + abs(focus_state.error) * 3
            # Frame "propre" pour détection (étoile non occultée par la fente)
            frame = HighFiSimulators.generate_guide_frame(
                self._nasa, self._sim_dx, self._sim_dy, fwhm_seeing=seeing
            )
            fh, fw = frame.shape

            # Centroïde autour de la position attendue — sur frame propre
            est_x = int(np.clip(self._ref_x + self._sim_dx, 15, fw - 15))
            est_y = int(np.clip(self._ref_y + self._sim_dy, 15, fh - 15))
            margin = 50
            y0, y1 = max(0, est_y - margin), min(fh, est_y + margin)
            x0, x1 = max(0, est_x - margin), min(fw, est_x + margin)
            patch = frame[y0:y1, x0:x1]

            if patch.size > 0 and patch.max() > 300:
                thresh = patch.max() * 0.45
                mask = patch * (patch > thresh)
                if mask.sum() > 0:
                    # center_of_mass retourne (row, col) = (y, x)
                    local_y, local_x = center_of_mass(mask)
                    cx = float(x0 + local_x)
                    cy = float(y0 + local_y)
                else:
                    cx, cy = float(est_x), float(est_y)
            else:
                cx, cy = float(est_x), float(est_y)

            if np.isnan(cx) or np.isnan(cy):
                cx, cy = float(est_x), float(est_y)

            # Guidage asymétrique et Min-Move
            min_move_x = 0.4  # Ignore la turbulence de 0.4 px sur l'axe critique (X)
            min_move_y = 1.5  # Très tolérant sur l'axe Y (le long de la fente)
            
            err_x_raw = self._ref_x - cx
            err_y_raw = self._ref_y - cy
            
            # Filtre Min-Move (Deadband)
            err_x = err_x_raw if abs(err_x_raw) > min_move_x else 0.0
            err_y = err_y_raw if abs(err_y_raw) > min_move_y else 0.0

            # PID normalisé par dt
            self._int_x = float(np.clip(self._int_x + err_x * dt, -80, 80))
            self._int_y = float(np.clip(self._int_y + err_y * dt, -80, 80))
            deriv_x = (err_x - self._prev_err_x) / dt
            deriv_y = (err_y - self._prev_err_y) / dt
            
            # Agressivité asymétrique : l'axe Y (parallèle fente) est guidé de façon beaucoup plus douce (kp / 3)
            kp_y = self._pid.kp * 0.3
            ki_y = self._pid.ki * 0.2
            
            cmd_x = self._pid.kp * err_x + self._pid.ki * self._int_x + self._pid.kd * deriv_x
            cmd_y = kp_y * err_y + ki_y * self._int_y + self._pid.kd * deriv_y
            
            self._prev_err_x = err_x
            self._prev_err_y = err_y

            # Correction appliquée au ciel simulé (en matériel réel, c'est GuidageFenteWorker qui guide)
            self._sim_dx += cmd_x * 0.75
            self._sim_dy += cmd_y * 0.75
            self._drift_vx *= 0.98
            self._drift_vy *= 0.98

            # Dans la fente ?
            in_slit = abs(err_x) <= SLIT_HALF_WIDTH_PX
            self.slit_sig.emit(cx, cy, in_slit)

            # Gestion pose
            if in_slit and not self._pose_done:
                self._in_slit_frames += 1
                if self._in_slit_frames >= STABLE_FRAMES_BEFORE_POSE:
                    if not self._pose_running:
                        self._pose_running = True
                        self._pose_frames_done = 0
                        self.log_sig.emit(
                            f" Pose science démarrée ({self._pose_duration}s, "
                            f"{self._stack_count} images empilées)"
                        )
                    self._pose_frames_done += 1
                    self.pose_sig.emit(self._pose_frames_done, self._pose_total)
                    if self._pose_frames_done >= self._pose_total:
                        self._pose_done = True
                        self._pose_running = False
                        spec2d = self._acquire_spectrum()
                        self.log_sig.emit(" Pose terminée — spectre acquis")
                        self.pose_done_sig.emit(spec2d)
            else:
                if not in_slit:
                    self._in_slit_frames = 0
                    if self._pose_running:
                        self.log_sig.emit(" Objet sorti de la fente — pose suspendue")
                        self._pose_running = False

            # Statistiques
            rms = float(np.sqrt(err_x ** 2 + err_y ** 2))
            self._err_buf.append(rms)
            rms_mean = float(np.mean(self._err_buf))

            fwhm = HighFiSimulators.measure_fwhm(frame)
            if fwhm and fwhm > 0:
                self.fwhm_sig.emit(fwhm)

            # Pour l'AFFICHAGE uniquement : superposer la fente physique
            # (sombre) centrée sur la position de référence — comme le voit
            # un vrai slit-viewer. Position = centre du champ caméra.
            if self._mode is AppMode.SIMULATION:
                display = HighFiSimulators.apply_slit_overlay(
                    frame, cx=self._ref_x, cy=self._ref_y
                )
            else:
                display = frame

            # Calculer les percentiles de contraste sur le thread secondaire
            p1 = float(np.percentile(display, 1))
            p995 = float(np.percentile(display, 99.5))
            #  Copie explicite pour éviter les races thread/UI
            self.update_ui.emit(display.copy(), cx, cy, err_x, err_y, rms_mean, p1, p995)

        self.log_sig.emit(" Guidage arrêté")
        self.finished_sig.emit()

    def _acquire_spectrum(self) -> np.ndarray:
        """Acquiert le spectre 2D (stacking médian si configuré)."""
        if self._stack_count <= 1:
            return HighFiSimulators.generate_2d_spectrum()
        stack = np.stack(
            [HighFiSimulators.generate_2d_spectrum() for _ in range(self._stack_count)]
        )
        return np.median(stack, axis=0).astype(np.float32)


# ─────────────────────────────────────────────
# 15. AUTOFOCUS (V-curve inversée + fit parabolique)
# ─────────────────────────────────────────────
class AutofocusWorker(QThread):
    """Balayage en position focuser, score gradient, fit parabolique.

    NB : ce n'est pas une V-curve FWHM classique — la métrique retenue est
    la puissance moyenne du gradient spatial, qui est MAXIMALE au foyer
    (parabole inversée).
    """
    log_sig = pyqtSignal(str)
    update_foc = pyqtSignal(int)
    vcurve_sig = pyqtSignal(object, object)   # positions, scores
    finished_sig = pyqtSignal(int)            # position optimale

    def __init__(
        self,
        client: MasterIndiClient,
        device: str,
        start_pos: int,
        roi_provider: Callable[[], Optional[np.ndarray]],
        mode: AppMode,
    ) -> None:
        super().__init__()
        self._client = client
        self._device = device
        self._start_pos = start_pos
        self._roi_provider = roi_provider
        self._mode = mode
        self._running = True

    def stop(self) -> None:
        self._running = False

    @staticmethod
    def _parabola(x: np.ndarray, a: float, b: float, c: float) -> np.ndarray:
        return a * (x - b) ** 2 + c

    def run(self) -> None:
        self.log_sig.emit(" Autofocus en cours…")
        positions: List[int] = []
        scores: List[float] = []

        step = 500
        offsets = range(-2000, 2500, step)

        for offset in offsets:
            if not self._running:
                self.log_sig.emit(" Autofocus interrompu")
                self.finished_sig.emit(self._start_pos)
                return

            target = self._start_pos + offset
            if self._mode is AppMode.HARDWARE:
                self._client.move_focus_absolute(target, self._device)
            focus_state.set_position(target)
            self.update_foc.emit(target)
            if self._mode is AppMode.HARDWARE:
                fin = self._client.wait_idle(self._device, "ABS_FOCUS_POSITION", lambda: self._running, 120)
                if fin == "alerte":
                    self.log_sig.emit(f"  le focuser refuse la position {target}")
                    continue
                if fin == "delai":
                    self.log_sig.emit("  le focuser n'a pas fini son mouvement en 2 min : autofocus arrêté")
                    break
            else:
                self.msleep(600)

            try:
                roi = self._roi_provider()
            except Exception as exc:
                self.log_sig.emit(f"  image impossible : {exc}")
                break
            if roi is None:
                continue

            score = float(np.mean(np.square(np.gradient(roi.astype(float), axis=1))))
            positions.append(target)
            scores.append(score)
            self.log_sig.emit(f"  pos {target:6d} → score {score:8.1f}")
            self.vcurve_sig.emit(list(positions), list(scores))

        if len(positions) < 3:
            self.log_sig.emit(" Pas assez de points pour ajuster une parabole")
            self.finished_sig.emit(self._start_pos)
            return

        try:
            pos_arr = np.asarray(positions, dtype=float)
            score_arr = np.asarray(scores, dtype=float)
            p0 = [-1.0, pos_arr[int(np.argmax(score_arr))], float(np.max(score_arr))]
            popt, _ = curve_fit(self._parabola, pos_arr, score_arr, p0=p0, maxfev=5000)
            ecart = (float(score_arr.max()) - float(score_arr.min())) / max(abs(float(np.median(score_arr))), 1e-9)
            if popt[0] >= 0 or not (positions[0] < popt[1] < positions[-1]) or ecart < 0.05:
                self.log_sig.emit(" Courbe sans sommet net (scores presque égaux ou meilleur point au bord) : "
                                  f"focuser remis à {self._start_pos}. Vérifier la zone choisie et la pose.")
                best_pos = self._start_pos
            else:
                best_pos = int(round(popt[1]))
                self.log_sig.emit(f" Focus optimal (fit parabolique) : {best_pos}")
        except Exception as exc:
            logger.warning("Fit parabolique : %s", exc)
            best_pos = positions[int(np.argmax(scores))]
            self.log_sig.emit(f" Focus optimal (max brut) : {best_pos}")

        focus_state.set_position(best_pos)
        if self._mode is AppMode.HARDWARE:
            self._client.move_focus_absolute(best_pos, self._device)
            # Attendre l'arrivée : une pose lancée juste après serait prise en plein mouvement
            fin = self._client.wait_idle(self._device, "ABS_FOCUS_POSITION", lambda: self._running, 120)
            if fin != "ok":
                self.log_sig.emit(f"  le focuser n'a pas confirmé la position {best_pos} ({fin})")
        self.update_foc.emit(best_pos)
        self.finished_sig.emit(best_pos)


# ─────────────────────────────────────────────
# 15 bis. VISION ET GUIDAGE SUR LA FENTE (repris de Spectro Ekos)
# ─────────────────────────────────────────────
# Mêmes calculs que le module Spectro Ekos (essayés avec son simulateur) : étoiles, fente,
# étoile à cheval sur la fente, étalonnage loin de la fente, mise sur la fente et maintien.

@dataclass
class Star:
    x: float
    y: float
    flux: float
    peak: float
    fwhm: float
    snr: float


def background(img: np.ndarray) -> Tuple[float, float]:
    """Fond de ciel et bruit (médiane, écart robuste)."""
    sub = img[:: max(1, img.shape[0] // 256), :: max(1, img.shape[1] // 256)]
    med = float(np.median(sub))
    mad = float(np.median(np.abs(sub - med))) * 1.4826
    return med, max(mad, 1e-3)


def find_stars(img: np.ndarray, sigma: float = 6.0, max_stars: int = 30,
               mask: Optional[np.ndarray] = None) -> List[Star]:
    """Étoiles les plus brillantes, triées par flux décroissant."""
    sm = ndimage.gaussian_filter(img.astype(np.float32), 1.0)
    bg = ndimage.median_filter(sm[::4, ::4], size=9)
    bg = ndimage.zoom(bg, (img.shape[0] / bg.shape[0], img.shape[1] / bg.shape[1]), order=1)
    bg = bg[: img.shape[0], : img.shape[1]]
    resid = sm - bg
    _, noise = background(resid)
    det = resid > sigma * noise
    if mask is not None:
        det &= ~mask
    lab, n = ndimage.label(det)
    if n == 0:
        return []
    raw = img.astype(np.float32) - bg
    stars: List[Star] = []
    objs = ndimage.find_objects(lab)
    for i, sl in enumerate(objs, start=1):
        if sl is None:
            continue
        h = sl[0].stop - sl[0].start
        w = sl[1].stop - sl[1].start
        if h < 2 or w < 2 or h > img.shape[0] / 3 or w > img.shape[1] / 3:
            continue  # pixel chaud, ou grande structure (bord de fente éclairé)
        if max(h, w) > 4 * min(h, w):
            continue  # trop allongé : ce n'est pas une étoile
        cut = np.clip(raw[sl] * (lab[sl] == i), 0, None)
        flux = float(cut.sum())
        if flux <= 0:
            continue
        yy, xx = np.indices(cut.shape)
        cy = float((yy * cut).sum() / flux) + sl[0].start
        cx = float((xx * cut).sum() / flux) + sl[1].start
        peak = float(cut.max())
        area = float((cut > peak / 2).sum())
        fwhm = 2.0 * math.sqrt(area / math.pi)
        snr = flux / (noise * math.sqrt(max(cut.size, 1)))
        stars.append(Star(cx, cy, flux, peak, fwhm, snr))
    stars.sort(key=lambda s: s.flux, reverse=True)
    return stars[:max_stars]


def refine_centroid(img: np.ndarray, x: float, y: float, radius: int = 10,
                    weight_mask: Optional[np.ndarray] = None) -> Optional[Tuple[float, float, float]]:
    """Barycentre dans une fenêtre autour de (x, y). Renvoie (x, y, flux)."""
    h, w = img.shape
    x0, x1 = int(max(0, round(x) - radius)), int(min(w, round(x) + radius + 1))
    y0, y1 = int(max(0, round(y) - radius)), int(min(h, round(y) + radius + 1))
    if x1 - x0 < 3 or y1 - y0 < 3:
        return None
    win = img[y0:y1, x0:x1].astype(np.float32)
    ring = np.concatenate([win[0], win[-1], win[:, 0], win[:, -1]])
    bgv = float(np.median(ring))
    noise = float(np.median(np.abs(ring - bgv))) * 1.4826 + 1e-3
    v = win - bgv
    v[v < 3 * noise] = 0
    if weight_mask is not None:
        v = v * weight_mask[y0:y1, x0:x1]
    s = float(v.sum())
    if s <= 10 * noise:
        return None
    yy, xx = np.indices(v.shape)
    return float((xx * v).sum() / s) + x0, float((yy * v).sum() / s) + y0, s


# ================================================================ fente
@dataclass
class Slit:
    """Fente vue comme une droite : un point, un angle, une largeur (pixels)."""
    x: float
    y: float
    angle_deg: float          # angle de la fente par rapport à l'axe vertical de l'image
    width: float = 3.0
    length: float = 0.0
    dark: bool = True         # fente sombre sur fond éclairé (cas habituel)

    @property
    def u(self) -> np.ndarray:
        """Vecteur unité le long de la fente."""
        a = math.radians(self.angle_deg)
        return np.array([math.sin(a), math.cos(a)])

    @property
    def n(self) -> np.ndarray:
        """Vecteur unité perpendiculaire à la fente."""
        a = math.radians(self.angle_deg)
        return np.array([math.cos(a), -math.sin(a)])

    def decompose(self, x: float, y: float) -> Tuple[float, float]:
        """Écart d'un point à la fente : (travers, long) en pixels."""
        d = np.array([x - self.x, y - self.y])
        return float(d @ self.n), float(d @ self.u)

    def point(self, along: float, across: float = 0.0) -> Tuple[float, float]:
        p = np.array([self.x, self.y]) + along * self.u + across * self.n
        return float(p[0]), float(p[1])

    def band_mask(self, shape: Tuple[int, int], extra: float = 1.0) -> np.ndarray:
        """Masque des pixels couverts par la fente (largeur + marge)."""
        yy, xx = np.indices(shape)
        dist = (xx - self.x) * self.n[0] + (yy - self.y) * self.n[1]
        return np.abs(dist) <= self.width / 2.0 + extra

    def ends(self, shape: Tuple[int, int]) -> Tuple[Tuple[float, float], Tuple[float, float]]:
        half = self.length / 2 if self.length > 0 else max(shape) * 0.6
        return self.point(-half), self.point(half)


def detect_slit(img: np.ndarray, hint: Optional[Slit] = None) -> Optional[Slit]:
    """Cherche la fente : droite fine, longue, plus sombre (ou plus claire) que le fond.

    1. Angle par transformée de Hough sur l'image lissée (les étoiles s'effacent).
    2. Position et largeur affinées sur le profil perpendiculaire (moyenne le long
       de la fente), au dixième de pixel.
    """
    from skimage.feature import canny
    from skimage.transform import hough_line, hough_line_peaks

    f = img.astype(np.float32)
    p1, p99 = np.percentile(f, [1, 99.5])
    norm = np.clip((f - p1) / max(p99 - p1, 1.0), 0, 1)
    # Les étoiles sont petites : un filtre médian les retire sans abîmer la fente
    clean = ndimage.median_filter(norm, size=5)
    smooth = ndimage.gaussian_filter(clean, 1.5)

    angles = np.deg2rad(np.linspace(-89.5, 90, 360))
    if hint is not None:
        a0 = hint.angle_deg
        angles = np.deg2rad(np.linspace(a0 - 10, a0 + 10, 81))
    edges = canny(smooth, sigma=1.0, low_threshold=0.03, high_threshold=0.1)
    if edges.sum() < 20:
        return None
    hspace, theta, dist = hough_line(edges, theta=angles)
    _, th_peaks, d_peaks = hough_line_peaks(hspace, theta, dist, num_peaks=6,
                                            threshold=0.3 * hspace.max())
    if len(th_peaks) == 0:
        return None

    best: Optional[Slit] = None
    best_score = 0.0
    tried = set()
    for th in th_peaks:
        # hough_line : x*cos(th) + y*sin(th) = d ; la droite a pour direction (-sin, cos)
        ang = round(-math.degrees(th), 1)
        if ang in tried:
            continue
        tried.add(ang)
        cand = _fit_slit_profile(clean, ang)
        if cand is not None and cand[1] > best_score:
            best, best_score = cand[0], cand[1]
    if best is None:
        return None
    best.angle_deg = _norm_angle(best.angle_deg)
    _refine_slit(clean, best)
    return best


def _refine_slit(img: np.ndarray, sl: Slit) -> None:
    """Affine la position en travers et la largeur sur l'image d'origine (pas de rotation)."""
    h, w = img.shape
    yy, xx = np.indices((h, w))
    d = (xx - sl.x) * sl.n[0] + (yy - sl.y) * sl.n[1]
    al = (xx - sl.x) * sl.u[0] + (yy - sl.y) * sl.u[1]
    span = 2 * sl.width + 6
    lim = sl.length * 0.4 if sl.length > 20 else max(h, w)
    sel = (np.abs(d) <= span) & (np.abs(al) <= lim)
    if sel.sum() < 50:
        return
    db = np.round(d[sel] * 5) / 5
    vals = img[sel]
    bins = np.unique(db)
    prof = np.array([np.median(vals[db == b]) for b in bins])
    outer = np.abs(bins) >= sl.width + 2
    if outer.sum() < 4:
        return
    base = float(np.median(prof[outer]))
    dip = (base - prof) if sl.dark else (prof - base)
    core = np.abs(bins) <= sl.width + 1.5
    wgt = np.clip(dip * core, 0, None)
    if wgt.sum() <= 0:
        return
    corr = float((bins * wgt).sum() / wgt.sum())
    sl.x += corr * sl.n[0]
    sl.y += corr * sl.n[1]
    depth = float(wgt.max())
    if depth > 0:
        sl.width = float(np.clip(wgt.sum() * 0.2 / depth, 1.0, 50.0))


def _norm_angle(a: float) -> float:
    while a > 90:
        a -= 180
    while a <= -90:
        a += 180
    return a


def _fit_slit_profile(img: np.ndarray, angle_deg: float) -> Optional[Tuple[Slit, float]]:
    """Fait tourner l'image pour mettre la fente verticale et lit le profil horizontal."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return _fit_slit_profile_(img, angle_deg)


def _fit_slit_profile_(img: np.ndarray, angle_deg: float) -> Optional[Tuple[Slit, float]]:
    h, w = img.shape
    rot = ndimage.rotate(img, -angle_deg, reshape=False, order=1, mode="nearest")
    valid = ndimage.rotate(np.ones_like(img), -angle_deg, reshape=False, order=0, cval=0) > 0.5
    m = np.where(valid, rot, np.nan)
    with np.errstate(invalid="ignore"):
        prof = np.nanmedian(m, axis=0)
    cols = np.where(np.isfinite(prof))[0]
    if len(cols) < 20:
        return None
    prof = np.interp(np.arange(w), cols, prof[cols])
    base = ndimage.median_filter(prof, size=41, mode="nearest")
    resid = prof - base
    noise = float(np.median(np.abs(resid - np.median(resid)))) * 1.4826 + 1e-4
    results = []
    for dark in (True, False):
        r = -resid if dark else resid
        i = int(np.argmax(r[5:-5])) + 5
        depth = float(r[i])
        if depth < 6 * noise:
            continue
        half = depth / 2
        lo = i
        while lo > 0 and r[lo] > half:
            lo -= 1
        hi = i
        while hi < w - 1 and r[hi] > half:
            hi += 1
        width = float(max(hi - lo - 1, 1))
        # sous-pixel : parabole sur les 3 points du creux
        a, b, c = r[i - 1], r[i], r[i + 1]
        den = a - 2 * b + c
        frac = 0.5 * (a - c) / den if abs(den) > 1e-9 else 0.0
        xr = i + float(np.clip(frac, -0.5, 0.5))
        # longueur : partie de la colonne où le creux est visible
        col = m[:, int(round(xr))]
        side = np.nanmedian(m[:, max(0, int(xr - 3 * width - 3)):int(xr - 2 * width)], axis=1) \
            if xr > 3 * width + 3 else np.nanmedian(m[:, int(xr + 2 * width):int(xr + 3 * width + 3)], axis=1)
        contrast = (side - col) if dark else (col - side)
        rows = np.where(np.nan_to_num(contrast, nan=0.0) > half)[0]
        if len(rows) < 10:
            continue
        y0r, y1r = float(rows.min()), float(rows.max())
        length = y1r - y0r
        ymid = (y0r + y1r) / 2
        # retour dans le repère de l'image d'origine
        cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
        a = math.radians(angle_deg)
        dx, dy = xr - cx, ymid - cy
        x0 = cx + dx * math.cos(a) + dy * math.sin(a)
        y0 = cy - dx * math.sin(a) + dy * math.cos(a)
        score = depth / noise * math.sqrt(max(length, 1))
        results.append((Slit(x0, y0, angle_deg, width, length, dark), score))
    if not results:
        return None
    return max(results, key=lambda t: t[1])


def slit_from_points(p1: Tuple[float, float], p2: Tuple[float, float], width: float = 3.0) -> Slit:
    """Fente posée à la main : deux clics sur ses extrémités."""
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    ang = _norm_angle(math.degrees(math.atan2(dx, dy)))
    return Slit((p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2, ang, width, math.hypot(dx, dy))


# ================================================================ étoile dans la fente
@dataclass
class SlitMeasure:
    x: float
    y: float
    across: float             # écart perpendiculaire à la fente (px), + = côté n
    along: float              # écart le long de la fente (px)
    flux: float
    in_slit: bool


def measure_on_slit(img: np.ndarray, slit: Slit, guess: Tuple[float, float],
                    radius: int = 12) -> Optional[SlitMeasure]:
    """Position de l'étoile même quand elle est dans la fente.

    La lumière qui passe dans la fente disparaît : on ne voit que les « ailes »
    de chaque côté. Deux mesures :
    - une étoile en cloche ajustée sur les pixels visibles (hors fente) ;
    - quand l'étoile est à cheval, la comparaison de la lumière qui déborde à
      gauche et à droite, convertie en écart.
    Renvoie None si rien n'est visible (étoile entièrement dans la fente, ou perdue).
    """
    h, w = img.shape
    gx, gy = guess
    g_across, _ = slit.decompose(gx, gy)
    if abs(g_across) > radius + slit.width:
        # loin de la fente : barycentre classique
        r = refine_centroid(img, gx, gy, radius)
        if r is None:
            return None
        r2 = refine_centroid(img, r[0], r[1], radius) or r
        a, b = slit.decompose(r2[0], r2[1])
        return SlitMeasure(r2[0], r2[1], a, b, r2[2], False)

    x0, x1 = int(max(0, round(gx) - radius)), int(min(w, round(gx) + radius + 1))
    y0, y1 = int(max(0, round(gy) - radius)), int(min(h, round(gy) + radius + 1))
    if x1 - x0 < 5 or y1 - y0 < 5:
        return None
    win = img[y0:y1, x0:x1].astype(np.float64)
    yy, xx = np.mgrid[y0:y1, x0:x1]
    d = (xx - slit.x) * slit.n[0] + (yy - slit.y) * slit.n[1]
    al = (xx - slit.x) * slit.u[0] + (yy - slit.y) * slit.u[1]
    outside = np.abs(d) > slit.width / 2.0 + 0.6
    if outside.sum() < 10:
        return None
    # fond : pixels hors fente les plus éloignés de l'étoile
    far = outside & (np.hypot(xx - gx, yy - gy) > radius * 0.75)
    ref = win[far] if far.sum() > 8 else win[outside]
    bgv = float(np.median(ref))
    noise = float(np.median(np.abs(ref - bgv))) * 1.4826 + 1e-3
    v = win - bgv
    # position le long de la fente : barycentre des ailes
    vw = np.where(outside & (v > 3 * noise), v, 0.0)
    flux = float(vw.sum())
    if flux <= 15 * noise:
        return None
    along = float((al * vw).sum() / flux)
    from scipy.optimize import curve_fit

    # étoile en cloche ajustée en 2D sur les pixels visibles (hors fente)
    xs, ys, vs = xx[outside].astype(float), yy[outside].astype(float), v[outside]
    s_x, s_y = float(gx), float(gy)
    pos_w = np.clip(vs, 0, None)
    if pos_w.sum() > 0:
        s_x = float((xs * pos_w).sum() / pos_w.sum())
        s_y = float((ys * pos_w).sum() / pos_w.sum())

    def g2(c, amp, x0_, y0_, sg):
        return amp * np.exp(-((c[0] - x0_) ** 2 + (c[1] - y0_) ** 2) / (2 * sg * sg))

    best = None
    starts = [(s_x, s_y), (gx, gy)]
    pa_, pl_ = slit.point(along, 0.0)
    starts.append((pa_, pl_))
    for sx0, sy0 in starts:
        try:
            p, _ = curve_fit(g2, (xs, ys), vs, p0=(max(vs.max(), 1.0) * 2, sx0, sy0, 1.5),
                             bounds=([0, x0 - 2, y0 - 2, 0.5], [np.inf, x1 + 2, y1 + 2, radius / 2]),
                             maxfev=3000)
            res = float(np.sum((g2((xs, ys), *p) - vs) ** 2))
            if best is None or res < best[1]:
                best = (p, res)
        except (RuntimeError, ValueError):
            continue
    if best is None:
        return None
    amp_f, fx, fy, sig = (float(t) for t in best[0])
    e_fit, along_fit = slit.decompose(fx, fy)
    across = e_fit
    along = along_fit

    # équilibre gauche / droite : lumière qui déborde de chaque côté de la fente
    hm = slit.width / 2.0 + 0.6
    zone = (np.abs(al - along) <= 3 * sig + 2) & (np.abs(d) <= hm + 4 * sig + 1)
    right = max(float(v[zone & (d > hm)].sum()), 0.0)
    left = max(float(v[zone & (d < -hm)].sum()), 0.0)
    tot = right + left
    if tot > 20 * noise:
        rho = (right - left) / tot
        if abs(rho) < 0.97 and abs(e_fit) < hm + 2 * sig:
            across = _balance_to_offset(rho, sig, hm - 0.5)
    x, y = slit.point(along, across)
    return SlitMeasure(x, y, across, along, flux, abs(across) <= max(slit.width / 2.0, 1.0))


def _balance_to_offset(rho: float, sigma: float, h: float) -> float:
    """Écart de l'étoile (px) d'après le déséquilibre droite/gauche, étoile en cloche."""
    from scipy.special import erfc

    def ratio(e: float) -> float:
        r = 0.5 * erfc((h - e) / (sigma * math.sqrt(2)))
        l_ = 0.5 * erfc((h + e) / (sigma * math.sqrt(2)))
        return (r - l_) / (r + l_ + 1e-300)

    lo, hi = -6 * sigma - h, 6 * sigma + h
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if ratio(mid) < rho:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


class ErreurGuidage(RuntimeError):
    pass


class _ArretDemande(Exception):
    """Arrêt demandé par l'utilisateur pendant une pose."""


@dataclass
class EtalonnageGuidage:
    """Déplacement de l'étoile sur la caméra de fente pour 1 ms d'impulsion."""
    ra_px_per_ms: Tuple[float, float] = (0.0, 0.0)     # impulsion OUEST
    dec_px_per_ms: Tuple[float, float] = (0.0, 0.0)    # impulsion NORD
    done: bool = False
    date: str = ""

    def matrix(self) -> np.ndarray:
        return np.array([[self.ra_px_per_ms[0], self.dec_px_per_ms[0]],
                         [self.ra_px_per_ms[1], self.dec_px_per_ms[1]]])

    def pulses_for(self, dx: float, dy: float) -> Tuple[float, float]:
        """Impulsions (ouest ms, nord ms) pour déplacer l'étoile de (dx, dy) pixels."""
        m = self.matrix()
        if abs(np.linalg.det(m)) < 1e-12:
            raise ErreurGuidage("étalonnage inutilisable (axes alignés)")
        we, ns = np.linalg.solve(m, np.array([dx, dy]))
        return float(we), float(ns)

    def angle_between_axes(self) -> float:
        a = np.array(self.ra_px_per_ms)
        b = np.array(self.dec_px_per_ms)
        c = float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-12))
        return math.degrees(math.acos(max(-1.0, min(1.0, c))))

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "EtalonnageGuidage":
        return cls(tuple(d.get("ra_px_per_ms", (0, 0))), tuple(d.get("dec_px_per_ms", (0, 0))),
                   bool(d.get("done", False)), str(d.get("date", "")))


@dataclass
class ReglagesGuidage:
    exposure_s: float = 1.0
    aggr_across: float = 0.7        # agressivité en travers de la fente (axe qui compte)
    aggr_along: float = 0.3         # le long de la fente : on peut être plus doux
    min_move_across: float = 0.15   # en dessous (px), pas de correction
    min_move_along: float = 0.8
    max_pulse_ms: float = 2000.0
    calib_pulse_ms: float = 1000.0
    calib_steps: int = 5
    calib_target_px: float = 25.0   # distance visée pendant l'étalonnage
    acquire_tol_px: float = 0.5
    lost_frames_max: int = 5
    hidden_frames_max: int = 60     # étoile cachée dans la fente : on tient sans corriger
    search_radius: int = 14
    target_along: float = 0.0       # point visé le long de la fente (px depuis son centre)


@dataclass
class MesureGuidage:
    t: float
    across: float
    along: float
    pulse_we: float
    pulse_ns: float
    flux: float
    in_slit: bool


class GuideurFente:
    """Boucle de guidage. camera.expose() et port.pulse() viennent d'indi_client."""

    def __init__(self, camera, port, slit: Slit, calib: EtalonnageGuidage,
                 settings: ReglagesGuidage) -> None:
        self.camera = camera
        self.port = port
        self.slit = slit
        self.calib = calib
        self.s = settings
        self.stop_event = threading.Event()
        self.history: Deque[MesureGuidage] = deque(maxlen=3000)
        self.on_log: Callable[[str], None] = lambda m: None
        self.on_frame: Callable[[np.ndarray, Optional[Tuple[float, float]]], None] = lambda img, pos: None
        self.on_sample: Callable[[MesureGuidage], None] = lambda s: None
        self.on_state: Callable[[str], None] = lambda s: None
        self.star_pos: Optional[Tuple[float, float]] = None
        self.last_header: dict = {}
        self.locked = False         # étoile tenue sur la fente
        self._stable = 0

    # ------------------------------------------------------------ outils
    def stop(self) -> None:
        self.stop_event.set()

    def _expose(self) -> np.ndarray:
        fr = self.camera.expose(self.s.exposure_s, stop=self.stop_event)
        if fr is None:
            raise _ArretDemande()
        self.last_header = fr.header
        return fr.data

    def _pulse(self, we: float, ns: float) -> None:
        lim = self.s.max_pulse_ms
        we = float(np.clip(we, -lim, lim))
        ns = float(np.clip(ns, -lim, lim))
        dur = self.port.pulse(ns, we)
        if dur > 0:
            self.port.wait_done(dur, self.stop_event)

    def target_xy(self) -> Tuple[float, float]:
        return self.slit.point(self.s.target_along, 0.0)

    def pick_star(self, img: np.ndarray, near: Optional[Tuple[float, float]] = None) -> Optional[Star]:
        mask = self.slit.band_mask(img.shape, extra=1.0)
        stars = find_stars(img, mask=mask)
        if not stars:
            stars = find_stars(img)
        if not stars:
            return None
        if near is not None:
            return min(stars, key=lambda s: math.hypot(s.x - near[0], s.y - near[1]))
        return stars[0]

    def _locate(self, img: np.ndarray) -> Optional[Tuple[float, float, float]]:
        """Position de l'étoile suivie (dans la fente ou en dehors)."""
        if self.star_pos is None:
            return None
        m = measure_on_slit(img, self.slit, self.star_pos, self.s.search_radius)
        if m is not None:
            return m.x, m.y, m.flux
        r = refine_centroid(img, self.star_pos[0], self.star_pos[1], self.s.search_radius * 2)
        return r

    # ------------------------------------------------------------ étalonnage
    def calibrate(self, start: Optional[Tuple[float, float]] = None) -> EtalonnageGuidage:
        """Impulsions ouest puis nord, mesure du déplacement, retour au départ.

        L'étoile choisie (si pas de clic) est la plus brillante loin de la fente,
        et on part dans le sens qui éloigne de la fente : une étoile qui passe dans
        la fente fausserait la mesure.
        """
        self.on_state("étalonnage")
        img = self._expose()
        star = self.pick_star(img, start) if start is not None else self._pick_far_star(img)
        if star is None:
            raise ErreurGuidage("aucune étoile trouvée pour l'étalonnage")
        # même mesure que pendant les pas : sinon le premier pas compte la différence entre les deux
        c = self._centre(img, star.x, star.y)
        x0, y0 = (c[0], c[1]) if c is not None else (star.x, star.y)
        self.on_log(f"Étalonnage sur l'étoile en ({x0:.1f}, {y0:.1f})")
        self.on_frame(img, (x0, y0))
        vecs = []
        for axis, (we, ns) in (("ouest", (1, 0)), ("nord", (0, 1))):
            v, (x0, y0) = self._calib_axis(axis, we, ns, x0, y0)
            vecs.append(v)
        cal = EtalonnageGuidage(vecs[0], vecs[1], True, time.strftime("%Y-%m-%d %H:%M"))
        ang = cal.angle_between_axes()
        self.on_log(f"Étalonnage fini : angle entre les axes {ang:.0f}° (idéal 90°)")
        if abs(ang - 90) > 20:
            self.on_log("Attention : axes loin de 90°, le guidage risque d'être mauvais. "
                        "Refaire l'étalonnage sur une autre étoile, loin de la fente.")
        self.calib = cal
        self.star_pos = None
        return cal

    def _pick_far_star(self, img: np.ndarray) -> Optional[Star]:
        mask = self.slit.band_mask(img.shape, extra=1.0)
        stars = find_stars(img, mask=mask) or find_stars(img)
        if not stars:
            return None
        h, w = img.shape
        margin = self.s.calib_target_px + 10
        far = [st for st in stars
               if abs(self.slit.decompose(st.x, st.y)[0]) > self.s.calib_target_px + 12
               and margin < st.x < w - margin and margin < st.y < h - margin
               and st.peak < 0.9 * float(img.max())]
        # une voisine dans la fenêtre de mesure fausserait le centre de l'étoile
        isole = 2 * self.s.search_radius + 8
        seules = [st for st in far
                  if all(o is st or math.hypot(o.x - st.x, o.y - st.y) > isole for o in stars)]
        return (seules or far or stars)[0]

    def _centre(self, img: np.ndarray, x: float, y: float, large: float = 2.0):
        """Centre de l'étoile : grande fenêtre pour la retrouver, puis petite pour ne pas mêler une voisine."""
        r = refine_centroid(img, x, y, int(self.s.search_radius * large))
        if r is None:
            return None
        return refine_centroid(img, r[0], r[1], self.s.search_radius) or r

    def _too_close(self, x: float, y: float) -> bool:
        return abs(self.slit.decompose(x, y)[0]) < self.slit.width / 2 + 8

    def _calib_axis(self, axis: str, we: int, ns: int, x0: float, y0: float):
        sign = 1
        for attempt in range(2):
            pos = (x0, y0)
            pulse = self.s.calib_pulse_ms
            steps = 0
            total_ms = 0.0
            reversed_ = False
            while steps < self.s.calib_steps * 3:
                self._pulse(sign * we * pulse, sign * ns * pulse)
                total_ms += pulse
                steps += 1
                img = self._expose()
                r = self._centre(img, pos[0], pos[1])
                if r is None:
                    raise ErreurGuidage(f"étoile perdue pendant l'étalonnage ({axis})")
                pos = (r[0], r[1])
                self.on_frame(img, pos)
                dist = math.hypot(pos[0] - x0, pos[1] - y0)
                if steps == 1 and attempt == 0 and dist > 1.0:
                    # où arriverait l'étoile au bout du trajet prévu ?
                    ux, uy = (pos[0] - x0) / dist, (pos[1] - y0) / dist
                    ex = x0 + ux * self.s.calib_target_px
                    ey = y0 + uy * self.s.calib_target_px
                    a0 = self.slit.decompose(x0, y0)[0]
                    a1 = self.slit.decompose(ex, ey)[0]
                    if self._too_close(ex, ey) or (a0 * a1 < 0):
                        reversed_ = True
                        break
                if dist >= self.s.calib_target_px and steps >= 2:
                    break
                if steps == 2 and dist < 2.0:
                    pulse *= 2.5  # monture lente : on allonge les impulsions
            # retour au point de départ
            back = total_ms
            while back > 0 and not self.stop_event.is_set():
                step = min(back, self.s.max_pulse_ms)
                self._pulse(-sign * we * step, -sign * ns * step)
                back -= step
            if reversed_:
                self.on_log(f"  {axis} : la fente est de ce côté, on part dans l'autre sens")
                img = self._expose()
                r = self._centre(img, x0, y0, 3.0)
                if r is not None:
                    x0, y0 = r[0], r[1]
                sign = -1
                continue
            dist = math.hypot(pos[0] - x0, pos[1] - y0)
            if dist < 3.0:
                raise ErreurGuidage(f"l'étoile n'a presque pas bougé vers le {axis} ({dist:.1f} px) : "
                                 "vérifier le câble de guidage et le suivi de la monture")
            v = ((pos[0] - x0) / (sign * total_ms), (pos[1] - y0) / (sign * total_ms))
            self.on_log(f"  {axis} : {dist:.1f} px en {total_ms:.0f} ms "
                        f"({math.hypot(*v) * 1000:.2f} px/s)")
            img = self._expose()
            r = self._centre(img, x0, y0, 3.0)
            if r is not None:
                x0, y0 = r[0], r[1]
            self.on_frame(img, (x0, y0))
            return v, (x0, y0)
        raise ErreurGuidage(f"étalonnage {axis} impossible")

    # ------------------------------------------------------------ mise sur la fente
    def acquire(self, start: Optional[Tuple[float, float]] = None, max_iter: int = 12) -> bool:
        """Amène l'étoile sur le point visé de la fente."""
        if not self.calib.done:
            raise ErreurGuidage("faire l'étalonnage d'abord")
        self.on_state("mise sur la fente")
        img = self._expose()
        star = self.pick_star(img, start)
        if star is None:
            raise ErreurGuidage("aucune étoile trouvée")
        self.star_pos = (star.x, star.y)
        tx, ty = self.target_xy()
        for it in range(max_iter):
            if self.stop_event.is_set():
                return False
            loc = self._locate(img)
            if loc is None:
                if self.star_pos is not None and abs(self.slit.decompose(*self.star_pos)[0]) <= self.slit.width:
                    self.on_log("Étoile entièrement dans la fente")
                    return True
                raise ErreurGuidage("étoile perdue pendant la mise sur la fente")
            x, y, _ = loc
            self.star_pos = (x, y)
            self.on_frame(img, (x, y))
            across, along = self.slit.decompose(x, y)
            err_across = -across
            err_along = self.s.target_along - along
            self.on_log(f"Mise sur la fente {it + 1} : écart {err_across:+.2f} px en travers, "
                        f"{err_along:+.2f} px le long")
            if abs(err_across) <= self.s.acquire_tol_px and abs(err_along) <= max(2.0, 4 * self.s.acquire_tol_px):
                self.on_log("Étoile sur la fente")
                return True
            dx, dy = tx - x, ty - y
            if math.hypot(dx, dy) < 4:
                # près du but : correction partielle, pour ne pas sauter par-dessus à cause de l'agitation
                dx, dy = 0.7 * dx, 0.7 * dy
            we, ns = self.calib.pulses_for(dx, dy)
            # grand déplacement : on le découpe en impulsions successives
            while (abs(we) > 0.5 or abs(ns) > 0.5) and not self.stop_event.is_set():
                swe = float(np.clip(we, -self.s.max_pulse_ms, self.s.max_pulse_ms))
                sns = float(np.clip(ns, -self.s.max_pulse_ms, self.s.max_pulse_ms))
                self._pulse(swe, sns)
                we -= swe
                ns -= sns
            # l'étoile devrait être près du point visé
            self.star_pos = (tx, ty) if math.hypot(dx, dy) > self.s.search_radius else (x + dx, y + dy)
            img = self._expose()
        return False

    # ------------------------------------------------------------ guidage
    def guide(self) -> None:
        """Garde l'étoile sur la fente jusqu'à stop()."""
        try:
            self._guide_loop()
        except _ArretDemande:
            pass
        self.locked = False
        self.on_state("arrêté")
        self.on_log("Guidage arrêté")

    def calibrate_safe(self, start=None) -> Optional[EtalonnageGuidage]:
        try:
            return self.calibrate(start)
        except _ArretDemande:
            self.on_log("Étalonnage interrompu")
            return None

    def acquire_safe(self, start=None) -> bool:
        try:
            return self.acquire(start)
        except _ArretDemande:
            self.on_log("Mise sur la fente interrompue")
            return False

    def _guide_loop(self) -> None:
        if not self.calib.done:
            raise ErreurGuidage("faire l'étalonnage d'abord")
        self.on_state("guidage")
        lost = 0
        hidden = 0
        last_across: Optional[float] = None
        self.on_log("Guidage sur la fente démarré")
        while not self.stop_event.is_set():
            img = self._expose()
            if self.star_pos is None:
                star = self.pick_star(img, self.target_xy())
                if star is None:
                    raise ErreurGuidage("aucune étoile")
                self.star_pos = (star.x, star.y)
            m = measure_on_slit(img, self.slit, self.star_pos, self.s.search_radius)
            if m is None:
                self.on_frame(img, None)
                if last_across is not None and abs(last_across) <= self.slit.width:
                    # étoile entièrement passée dans la fente : rien à corriger
                    hidden += 1
                    self._stable += 1
                    self.locked = self._stable >= 3
                    if hidden == 1:
                        self.on_log("Étoile entièrement dans la fente (rien ne déborde) : pas de correction")
                    if hidden >= self.s.hidden_frames_max:
                        self.on_state("étoile perdue")
                        raise ErreurGuidage("étoile invisible depuis trop longtemps (nuage ?) : guidage arrêté")
                    continue
                lost += 1
                self.locked = False
                self._stable = 0
                self.on_log(f"Étoile perdue ({lost}/{self.s.lost_frames_max})")
                if lost >= self.s.lost_frames_max:
                    self.on_state("étoile perdue")
                    raise ErreurGuidage("étoile perdue : guidage arrêté (nuage, ou monture qui a bougé ?)")
                continue
            hidden = 0
            last_across = m.across
            lost = 0
            self.star_pos = (m.x, m.y)
            self.on_frame(img, (m.x, m.y))
            err_across = -m.across
            err_along = self.s.target_along - m.along
            c_across = self.s.aggr_across * err_across if abs(err_across) > self.s.min_move_across else 0.0
            c_along = self.s.aggr_along * err_along if abs(err_along) > self.s.min_move_along else 0.0
            dx, dy = c_across * self.slit.n + c_along * self.slit.u
            we = ns = 0.0
            if c_across or c_along:
                we, ns = self.calib.pulses_for(float(dx), float(dy))
                self._pulse(we, ns)
            ok = abs(m.across) <= max(self.slit.width / 2, 1.0)
            self._stable = self._stable + 1 if ok else 0
            self.locked = self._stable >= 3
            sample = MesureGuidage(time.time(), m.across, m.along - self.s.target_along, we, ns, m.flux, ok)
            self.history.append(sample)
            self.on_sample(sample)

    def rms(self, n: int = 30) -> Tuple[float, float]:
        h = list(self.history)[-n:]
        if not h:
            return float("nan"), float("nan")
        a = np.array([s.across for s in h])
        b = np.array([s.along for s in h])
        return float(np.sqrt(np.mean(a ** 2))), float(np.sqrt(np.mean(b ** 2)))


class _PoseCamera:
    """Image reçue d'une caméra INDI (même forme que dans Spectro Ekos)."""

    def __init__(self, data: np.ndarray, header: Dict) -> None:
        self.data = data
        self.header = header


class _CameraGuidage:
    """Caméra de guidage vue par GuideurFente : expose() renvoie l'image, ou None si arrêt."""

    def __init__(self, client: "MasterIndiClient", device: str) -> None:
        self.client = client
        self.device = device

    def expose(self, seconds: float, stop: Optional[threading.Event] = None) -> Optional[_PoseCamera]:
        res = self.client.capture(self.device, seconds,
                                  lambda: not (stop is not None and stop.is_set()), timeout_extra_s=30.0)
        return None if res is None else _PoseCamera(res[0], res[1])


class _PortGuidage:
    """Impulsions envoyées à toutes les montures choisies (nord > 0, ouest > 0)."""

    def __init__(self, client: "MasterIndiClient", devices: List[str]) -> None:
        self.client = client
        self.devices = [d for d in devices if d]

    def pulse(self, ns_ms: float, we_ms: float) -> float:
        return max([self.client.pulse(d, ns_ms, we_ms) for d in self.devices] or [0.0])

    def wait_done(self, max_ms: float, stop: Optional[threading.Event] = None) -> None:
        for d in self.devices:
            self.client.wait_pulse(d, max_ms, lambda: not (stop is not None and stop.is_set()))
            max_ms = 0.0


class GuidageFenteWorker(QThread):
    """Matériel réel : fente, étalonnage, mise sur la fente, guidage, et poses du spectre.

    Émet les mêmes signaux que GuiderWorker (simulation), pour que l'interface reste la même.
    pose_sig donne ici (secondes faites, secondes au total) de la série d'images du spectre.
    """
    update_ui = pyqtSignal(object, float, float, float, float, float, float, float)
    log_sig = pyqtSignal(str)
    fwhm_sig = pyqtSignal(float)
    slit_sig = pyqtSignal(float, float, bool)
    slit_found_sig = pyqtSignal(object)          # Slit
    etalonnage_sig = pyqtSignal(object)          # EtalonnageGuidage à garder
    pose_sig = pyqtSignal(int, int)
    pose_done_sig = pyqtSignal(object)
    finished_sig = pyqtSignal()

    def __init__(
        self,
        client: "MasterIndiClient",
        mount_devices: List[str],
        guide_device: str,
        science_device: str,
        exposure_s: float,
        pose_duration_s: float,
        stack_count: int = 1,
        etalonnage: Optional[EtalonnageGuidage] = None,
        fente_secours: Optional[Slit] = None,
        cible_px: Optional[Tuple[float, float]] = None,
        reglages: Optional[ReglagesGuidage] = None,
        reaction: str = "",
    ) -> None:
        super().__init__()
        self._client = client
        self._mounts = [m for m in mount_devices if m]
        self._guide = guide_device
        self._science = science_device
        self._reglages = reglages or ReglagesGuidage()
        self._reglages.exposure_s = max(float(exposure_s), 0.05)
        if reaction:
            self.regler_reaction(reaction)
        self._pose_s = max(float(pose_duration_s), 0.001)
        self._stack = max(1, int(stack_count))
        self._etalonnage = etalonnage
        self._fente_secours = fente_secours
        self._cible_px = cible_px
        self._stop = threading.Event()
        self._guideur: Optional[GuideurFente] = None
        self._fente: Optional[Slit] = None
        self._derniere_pos: Optional[Tuple[float, float]] = None
        self._n_images = 0

    def regler_reaction(self, nom: str) -> None:
        """Douce / normale / ferme, même pendant le guidage (pris en compte à la pose suivante)."""
        r = REACTIONS_GUIDAGE.get(nom)
        if r is None:
            return
        self._reglages.aggr_across = float(r["travers"])   # type: ignore[arg-type]
        self._reglages.aggr_along = float(r["long"])       # type: ignore[arg-type]
        self._reglages.min_move_across = float(r["seuil"])  # type: ignore[arg-type]

    def stop(self) -> None:
        self._stop.set()
        if self._guideur is not None:
            self._guideur.stop()

    def _continuer(self) -> bool:
        return not self._stop.is_set()

    # ---------- affichage ---------------------------------------------------
    def _on_frame(self, img: np.ndarray, pos: Optional[Tuple[float, float]]) -> None:
        self._n_images += 1
        fente = self._fente
        if pos is not None:
            self._derniere_pos = pos
        cx, cy = self._derniere_pos if self._derniere_pos else (fente.point(0, 0) if fente else (0.0, 0.0))
        dx = dy = 0.0
        dans = False
        if fente is not None:
            across, along = fente.decompose(cx, cy)
            dx = -across
            dy = self._reglages.target_along - along
            dans = pos is not None and abs(across) <= max(fente.width / 2.0, 1.0)
        rms = 0.0
        if self._guideur is not None and self._guideur.history:
            r = self._guideur.rms()[0]
            rms = 0.0 if np.isnan(r) else r
        petit = img[::2, ::2] if img.size > 400_000 else img
        p1, p995 = (float(v) for v in np.percentile(petit, [1, 99.5]))
        self.slit_sig.emit(float(cx), float(cy), bool(dans))
        self.update_ui.emit(img.copy(), float(cx), float(cy), float(dx), float(dy), float(rms), p1, p995)
        if self._n_images % 5 == 1:
            try:
                masque = fente.band_mask(img.shape, extra=1.0) if fente is not None else None
                etoiles = find_stars(img, mask=masque)
                if etoiles:
                    self.fwhm_sig.emit(float(etoiles[0].fwhm))
            except Exception:
                pass

    # ---------- poses du spectre --------------------------------------------
    def _poses_science(self) -> None:
        total = self._pose_s * self._stack
        images: List[np.ndarray] = []
        try:
            self._client.prepare_camera(self._science)
            for i in range(self._stack):
                prevenu = False
                t0 = time.time()
                while self._continuer() and not (self._guideur is not None and self._guideur.locked):
                    if not prevenu and time.time() - t0 > 5:
                        self.log_sig.emit(" Pose du spectre en attente : l'étoile n'est pas encore tenue sur la fente")
                        prevenu = True
                    time.sleep(0.3)
                if not self._continuer():
                    break
                if i == 0:
                    self.log_sig.emit(f" Pose du spectre démarrée ({self._stack} × {self._pose_s:g} s, "
                                      f"caméra {self._science})")
                base = i * self._pose_s
                res = self._client.capture(
                    self._science, self._pose_s, self._continuer, timeout_extra_s=60.0,
                    progress=lambda t, b=base: self.pose_sig.emit(int(b + t), int(total)))
                if res is None:
                    break
                images.append(res[0])
                self.pose_sig.emit(int(base + self._pose_s), int(total))
                self.log_sig.emit(f" Image du spectre {i + 1}/{self._stack} reçue")
        except Exception as exc:
            self.log_sig.emit(f" Pose du spectre arrêtée : {exc}")
        if images:
            spec = images[0] if len(images) == 1 else np.median(np.stack(images), axis=0).astype(np.float32)
            self.log_sig.emit(" Pose terminée — spectre acquis" +
                              (f" ({len(images)} images empilées, médiane)" if len(images) > 1 else ""))
            self.pose_done_sig.emit(spec)

    # ---------- déroulé -------------------------------------------------------
    def run(self) -> None:
        science: Optional[threading.Thread] = None
        try:
            if not self._guide:
                raise ErreurGuidage("aucune caméra de guidage active (ligne GUIDE du matériel)")
            if not self._mounts:
                raise ErreurGuidage("aucune monture choisie")
            self.log_sig.emit(f" GUIDAGE SUR LA FENTE — caméra {self._guide}, monture {', '.join(self._mounts)}")
            self._client.prepare_camera(self._guide)
            cam = _CameraGuidage(self._client, self._guide)
            pose = cam.expose(self._reglages.exposure_s, self._stop)
            if pose is None:
                return
            fente = detect_slit(pose.data)
            if fente is None and self._fente_secours is not None:
                fente = self._fente_secours
                self.log_sig.emit(" Fente prise sur la détection faite à la main")
            if fente is None:
                raise ErreurGuidage("fente introuvable sur l'image de guidage (mors éclairés ? mise au point ?)")
            self._fente = fente
            self.slit_found_sig.emit(fente)
            self.log_sig.emit(f" Fente trouvée : ({fente.x:.1f}, {fente.y:.1f}) px, angle {fente.angle_deg:+.1f}°, "
                              f"largeur {fente.width:.1f} px")
            self._on_frame(pose.data, None)

            g = GuideurFente(cam, _PortGuidage(self._client, self._mounts), fente,
                             self._etalonnage or EtalonnageGuidage(), self._reglages)
            g.stop_event = self._stop
            g.on_log = lambda m: self.log_sig.emit(" " + m)
            g.on_frame = self._on_frame
            self._guideur = g

            if not g.calib.done:
                self.log_sig.emit(" Étalonnage du guidage (une fois, sur une étoile loin de la fente)…")
                cal = g.calibrate_safe()
                if cal is None:
                    return
                self.etalonnage_sig.emit(cal)
            else:
                self.log_sig.emit(f" Étalonnage du guidage repris (fait le {g.calib.date})")
            if not self._continuer():
                return
            if self._cible_px is not None:
                self.log_sig.emit(f" Cible repérée par l'astrométrie en ({self._cible_px[0]:.0f}, "
                                  f"{self._cible_px[1]:.0f}) px")
            if not g.acquire_safe(self._cible_px):
                if self._continuer():
                    raise ErreurGuidage("l'étoile n'a pas pu être amenée sur la fente")
                return
            if self._science:
                science = threading.Thread(target=self._poses_science, daemon=True)
                science.start()
            else:
                self.log_sig.emit(" Pas de caméra SCIENCE active : guidage seul")
            g.guide()
        except _ArretDemande:
            pass
        except (ErreurGuidage, RuntimeError, TimeoutError, ValueError) as exc:
            self.log_sig.emit(f" Guidage arrêté : {exc}")
        except Exception as exc:
            logger.exception("Guidage sur la fente")
            self.log_sig.emit(f" Guidage arrêté (erreur imprévue) : {exc}")
        finally:
            self._stop.set()
            if science is not None:
                science.join(timeout=5)
            self.finished_sig.emit()


class CaptureWorker(QThread):
    """Une pose d'une caméra INDI, hors du fil de l'interface (astrophoto, photométrie)."""
    done_sig = pyqtSignal(object, str)   # image (H, W) ou None, message d'erreur

    def __init__(self, client: "MasterIndiClient", device: str, seconds: float) -> None:
        super().__init__()
        self._client = client
        self._device = device
        self._seconds = seconds
        self._running = True

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        try:
            res = self._client.capture(self._device, self._seconds, lambda: self._running)
            self.done_sig.emit(None if res is None else res[0], "" if res is not None else "pose interrompue")
        except Exception as exc:
            self.done_sig.emit(None, str(exc))


# ─────────────────────────────────────────────
# 16. SÉQUENCEUR (GOTO + solve + centrage)
# ─────────────────────────────────────────────
def _ecart_degres(ra1_h: float, dec1: float, ra2_h: float, dec2: float) -> float:
    """Écart angulaire en degrés entre deux positions (AD en heures, Déc en degrés)."""
    import math
    if not all(math.isfinite(v) for v in (ra1_h, dec1, ra2_h, dec2)):
        return float("inf")   # position inconnue : jamais « arrivée »
    a1, d1, a2, d2 = (math.radians(ra1_h * 15), math.radians(dec1), math.radians(ra2_h * 15), math.radians(dec2))
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(a1 - a2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


class SequenceWorker(QThread):
    """Enchaînement complet : GOTO → NASA → autofocus → plate solve → centrage.

    Arrêt 100% coopératif via flag `self._running` (plus de terminate()).
    Signal `finished_sig` émis en fin de séquence (succès ou interruption).
    """
    log_sig = pyqtSignal(str)
    finder_sig = pyqtSignal(object)             # image viseur (H, W)
    ready_guide_sig = pyqtSignal(object)        # image NASA finale pour le guider
    update_foc_sig = pyqtSignal(int)
    progress_sig = pyqtSignal(int)
    centering_sig = pyqtSignal(float, float, str)  # dx, dy, statut
    finished_sig = pyqtSignal(bool)             # ok ?

    def __init__(
        self,
        params: SequenceParams,
        client: MasterIndiClient,
    ) -> None:
        super().__init__()
        self._p = params
        self._client = client
        self._solver = TwirlEngine()
        self._running = True
        self.cible_px: Optional[Tuple[float, float]] = None

    def stop(self) -> None:
        self._running = False

    def _should_continue(self) -> bool:
        return self._running

    def _goto_materiel(self, ra_h: float, dec_deg: float) -> None:
        """Matériel réel : GoTo (coordonnées à la date), arrivée vérifiée, image d'astrométrie,
        astrométrie si elle est installée, puis passage au guidage sur la fente.

        SYNC seulement d'après une vraie astrométrie réussie, jamais sur une image simulée.
        """
        mounts = list(self._p.mount_devices)
        if not mounts:
            self.log_sig.emit(" Aucune monture choisie : GoTo impossible")
            self.finished_sig.emit(False)
            return
        parquees = [m for m in mounts if self._client.is_parked(m)]
        if parquees:
            self.log_sig.emit(f" {', '.join(parquees)} : monture parquée. La déparquer d'abord "
                              "(bouton Déparquer), puis relancer.")
            self.finished_sig.emit(False)
            return
        self._regler_heure_montures(mounts)
        try:
            ra_now, dec_now = j2000_vers_date(ra_h, dec_deg)
        except Exception as exc:
            logger.warning("Précession impossible (%s) : coordonnées J2000 envoyées telles quelles", exc)
            ra_now, dec_now = ra_h, dec_deg
        if not self._goto_et_attente(mounts, ra_now, dec_now):
            return

        cam = self._p.camera_astrometrie
        if not cam:
            self.log_sig.emit(" Pas de caméra active pour reconnaître le champ : séquence arrêtée après le GoTo")
            self.progress_sig.emit(100)
            self.finished_sig.emit(True)
            return
        nom_role = NOMS_ROLE_ASTROMETRIE.get(self._p.role_astrometrie, "de guidage")
        img = None
        for essai in range(2):
            self.log_sig.emit(f" Image de la caméra {nom_role} ({cam}, {self._p.exposition_astrometrie_s:g} s)…")
            self.progress_sig.emit(50 + 20 * essai)
            try:
                res = self._client.capture(cam, self._p.exposition_astrometrie_s, self._should_continue)
            except Exception as exc:
                self.log_sig.emit(f" Caméra {nom_role} : {exc}")
                self.finished_sig.emit(False)
                return
            if res is None:
                self.log_sig.emit(" Séquence interrompue par l'utilisateur")
                self.finished_sig.emit(False)
                return
            img = res[0]
            self.finder_sig.emit(img.copy())
            if not (HAS_ASTROMETRY or HAS_TWIRL):
                self.log_sig.emit(" Astrométrie non installée : " + (
                    "le guidage prendra l'étoile la plus brillante près de la fente" if self._p.guidage_fente
                    else "pas de recentrage, l'objet est là où la monture a pointé"))
                break
            self.log_sig.emit(" Astrométrie sur l'image…")
            # Recherche autour de la position visée seulement : on sait où la monture pointe,
            # et une recherche sur tout le ciel prendrait des minutes sur la Pi.
            sol = self._solver.solve(img, ra_h * 15.0, dec_deg,
                                     abort_check=lambda: not self._should_continue(),
                                     delai_guide_s=60.0, aveugle=False)
            if not self._should_continue():
                self.log_sig.emit(" Séquence interrompue par l'utilisateur")
                self.finished_sig.emit(False)
                return
            if not sol:
                self.log_sig.emit(" Astrométrie impossible sur cette image : " + (
                    "le guidage prendra l'étoile la plus brillante près de la fente" if self._p.guidage_fente
                    else "pas de recentrage, l'objet est là où la monture a pointé"))
                break
            centre_ra_h, centre_dec = sol["RA"] / 15.0, sol["Dec"]
            ecart = _ecart_degres(centre_ra_h, centre_dec, ra_h, dec_deg)
            px = None
            try:
                x, y = sol["wcs"].world_to_pixel(SkyCoord(ra=ra_h * 15 * u.deg, dec=dec_deg * u.deg))
                h, w = img.shape
                if 10 <= float(x) <= w - 10 and 10 <= float(y) <= h - 10:
                    px = (float(x), float(y))
            except Exception as exc:
                logger.debug("Position de la cible sur l'image : %s", exc)
            self.log_sig.emit(f" Astrométrie réussie : centre de l'image à {ecart * 60:.1f}′ de la cible"
                              + (f", cible en ({px[0]:.0f}, {px[1]:.0f}) px" if px else ", cible hors de l'image"))
            if px is not None and self._p.role_astrometrie == "GUIDE":
                self.cible_px = px   # le guidage amènera cette étoile sur la fente
                break
            if ecart * 60 <= self._p.tolerance_arcmin or essai == 1:
                break
            if ecart > 10:
                self.log_sig.emit(f" Écart de {ecart:.1f}° : trop grand pour être vrai, pas de SYNC "
                                  "(vérifier la date, l'heure et le lieu de la monture)")
                break
            # Recentrage : la monture apprend où elle pointe vraiment, puis refait le GoTo
            try:
                c_ra, c_dec = j2000_vers_date(centre_ra_h, centre_dec)
            except Exception:
                c_ra, c_dec = centre_ra_h, centre_dec
            self.log_sig.emit(" SYNC sur la position mesurée, puis nouveau GoTo")
            for m in mounts:
                self._client.sync_radec(c_ra, c_dec, m)
            time.sleep(1.0)
            if not self._goto_et_attente(mounts, ra_now, dec_now):
                return

        if not self._p.guidage_fente:
            self.log_sig.emit(" Pointage terminé : prêt pour les photos")
            self.progress_sig.emit(100)
            self.finished_sig.emit(True)
            return
        if not self._p.camera_guidage:
            self.log_sig.emit(" Pas de caméra de guidage active : séquence arrêtée après le pointage")
            self.progress_sig.emit(100)
            self.finished_sig.emit(True)
            return
        self.log_sig.emit(" Pointage terminé — passage au guidage sur la fente")
        self.progress_sig.emit(100)
        self.ready_guide_sig.emit(img.copy() if img is not None else np.zeros((10, 10), np.float32))
        self.finished_sig.emit(True)

    def _regler_heure_montures(self, mounts: List[str]) -> None:
        """La monture calcule le ciel avec sa propre horloge : une heure fausse = GoTo à côté.
        On lui donne l'heure de la Pi, seulement si celle-ci a été vérifiée par Internet."""
        avec_heure = [m for m in mounts if self._client.has_property(m, "TIME_UTC")]
        if not avec_heure:
            return
        if not horloge_verifiee():
            self.log_sig.emit(" Heure de la Pi non vérifiée par Internet : l'heure de la monture n'est pas "
                              "réglée par l'appli. Si le GoTo pointe à côté, vérifier l'heure de la monture.")
            return
        for m in avec_heure:
            self._client.set_time_utc(m)
        for m in avec_heure:
            fin = self._client.wait_idle(m, "TIME_UTC", self._should_continue, 10)
            if fin == "ok":
                self.log_sig.emit(f" {m} mise à l'heure de la Pi")
            elif fin != "arret":
                msg = self._client.driver_message(m, 10)
                self.log_sig.emit(f" {m} : mise à l'heure refusée ou sans réponse" + (f" ({msg})" if msg else ""))

    def _goto_et_attente(self, mounts: List[str], ra_now: float, dec_now: float) -> bool:
        """GoTo de toutes les montures, attente, contrôle de la position. False si échec (déjà signalé)."""
        for m in mounts:
            self._client.slew_radec(ra_now, dec_now, m)
        self.log_sig.emit(f" GoTo en cours (à la date : AD={ra_now:.4f}h  DEC={dec_now:+.3f}°), "
                          "attente de l'arrivée de la monture…")
        self.progress_sig.emit(30)
        fin = self._client.wait_slew(mounts, self._should_continue)
        if fin == "arret":
            self.log_sig.emit(" Séquence interrompue par l'utilisateur")
            self.finished_sig.emit(False)
            return False
        if fin in ("alerte", "delai"):
            msg = " ".join(filter(None, (self._client.driver_message(m) for m in mounts)))
            self.log_sig.emit(" GoTo refusé par la monture (parquée, limites, cible sous l'horizon ?)"
                              if fin == "alerte" else " La monture n'est pas arrivée en 10 minutes : séquence arrêtée")
            if msg:
                self.log_sig.emit(f"  message du pilote : {msg}")
            self.finished_sig.emit(False)
            return False
        # Un pilote peut refuser le GoTo sans alerte (monture parquée…) : on vérifie la position.
        rate = False
        for m in mounts:
            etat, ra, dec = self._client.mount_coords.get(m, ("?", float("nan"), float("nan")))
            ecart = _ecart_degres(ra, dec, ra_now, dec_now)
            if not ecart <= 0.5:
                msg = self._client.driver_message(m)
                self.log_sig.emit(f" {m} n'est pas sur la cible : AD={ra:.4f}h  DEC={dec:+.3f}° "
                                  f"(écart {ecart:.1f}°). GoTo refusé ? Monture parquée ?"
                                  + (f" Pilote : {msg}" if msg else ""))
                rate = True
            else:
                self.log_sig.emit(f" {m} arrivée : AD={ra:.4f}h  DEC={dec:+.3f}°")
        if rate:
            self.finished_sig.emit(False)
            return False
        return True

    def _sleep(self, ms: int) -> None:
        remaining = ms
        while remaining > 0 and self._running:
            step = min(GUIDE_SLEEP_SLICE_MS, remaining)
            self.msleep(step)
            remaining -= step

    def run(self) -> None:
        ra_h = self._p.ra_hours
        dec_deg = self._p.dec_degrees
        ra_deg = self._p.ra_degrees

        # 1) GOTO ---------------------------------------------------------
        self.log_sig.emit(f" GOTO  AD={ra_h:.4f}h  DEC={dec_deg:+.3f}°")
        self.progress_sig.emit(8)
        if self._p.mode is AppMode.HARDWARE:
            self._goto_materiel(ra_h, dec_deg)
            return
        self._sleep(2000)
        if not self._should_continue():
            self.finished_sig.emit(False)
            return

        # 2) Image de référence NASA --------------------------------------
        self.log_sig.emit(" Téléchargement image NASA/DSS…")
        self.progress_sig.emit(18)
        nasa_img = NasaImageLoader.load(ra_deg, dec_deg)
        if not self._should_continue():
            self.finished_sig.emit(False)
            return

        # 3) Autofocus préliminaire --------------------------------------
        self.log_sig.emit(" Autofocus préliminaire…")
        self.progress_sig.emit(30)
        for f in (20000, 22500, 25000):
            if not self._should_continue():
                self.finished_sig.emit(False)
                return
            self.update_foc_sig.emit(f)
            focus_state.set_position(f)
            self._sleep(350)
        self.log_sig.emit(" Focus préliminaire OK")
        self.progress_sig.emit(48)

        # 4) Simulation erreur de pointage --------------------------------
        point_err_x = random.uniform(-80, 80)
        point_err_y = random.uniform(-60, 60)
        shifted = HighFiSimulators.shift_image(nasa_img, point_err_x, point_err_y)
        # En simu, superposer la fente physique noire (comme un vrai slit-viewer)
        finder_img = self._add_slit_if_simu(shifted)
        self.finder_sig.emit(finder_img.copy())
        self.log_sig.emit(
            f" Erreur pointage : ΔX={point_err_x:+.1f}px  ΔY={point_err_y:+.1f}px"
        )
        self.progress_sig.emit(55)
        self._sleep(800)

        # 5) Plate solving + centrage itératif ----------------------------
        nom_role = NOMS_ROLE_ASTROMETRIE.get(self._p.role_astrometrie, "de guidage")
        camera = f" ({self._p.camera_astrometrie})" if self._p.camera_astrometrie else ""
        self.log_sig.emit(f" Plate-solving + centrage astrométrique sur la caméra {nom_role}{camera}…")
        offset_x, offset_y = point_err_x, point_err_y

        for iteration in range(6):
            if not self._should_continue():
                break

            current = HighFiSimulators.shift_image(nasa_img, offset_x, offset_y)
            self.finder_sig.emit(self._add_slit_if_simu(current).copy())

            # En mode réel uniquement : vraie résolution Twirl
            if self._p.mode is AppMode.HARDWARE and (HAS_TWIRL or HAS_ASTROMETRY) and iteration == 0:
                sol = self._solver.solve(current, ra_deg, dec_deg, abort_check=lambda: not self._should_continue())
                if sol:
                    err_ra = (sol["RA"] - ra_deg) * 3600
                    err_dec = (sol["Dec"] - dec_deg) * 3600
                    self.log_sig.emit(
                        f"  solved : ΔRA={err_ra:+.1f}\"  ΔDEC={err_dec:+.1f}\""
                    )

            # Correction proportionnelle
            gain = 0.65
            offset_x *= (1.0 - gain)
            offset_y *= (1.0 - gain)

            dist = float(np.sqrt(offset_x ** 2 + offset_y ** 2))
            if dist > 10:
                status = " centrage…"
            elif dist > 3:
                status = " presque…"
            else:
                status = " CENTRÉ"
            self.centering_sig.emit(offset_x, offset_y, status)
            self.log_sig.emit(f"  iter {iteration + 1}: résidu {dist:.1f}px  {status}")
            self.progress_sig.emit(55 + int(iteration * 7))
            self._sleep(700)

            if dist < 2.0:
                self.log_sig.emit(" Cible centrée dans la fente")
                break

        if not self._should_continue():
            self.log_sig.emit(" Séquence interrompue par l'utilisateur")
            self.finished_sig.emit(False)
            return

        # 6) Image finale & sync monture ---------------------------------
        final_img = HighFiSimulators.shift_image(nasa_img, offset_x, offset_y)
        self.finder_sig.emit(self._add_slit_if_simu(final_img).copy())
        self.progress_sig.emit(95)

        if not self._p.guidage_fente:
            self.log_sig.emit(" Pointage terminé : prêt pour les photos")
            self.progress_sig.emit(100)
            self.finished_sig.emit(True)
            return
        self.log_sig.emit(" Séquence terminée — guidage prêt")
        self.progress_sig.emit(100)
        self._sleep(300)
        # L'image passée au guider est la version SANS fente (l'étoile doit
        # rester détectable). Le guider ajoutera lui-même la fente à l'affichage.
        self.ready_guide_sig.emit(final_img.copy())
        self.finished_sig.emit(True)

    def _add_slit_if_simu(self, img_hw: np.ndarray) -> np.ndarray:
        """Superpose la fente sombre si on est en simulation, sinon passe-plat."""
        if self._p.mode is AppMode.SIMULATION:
            return HighFiSimulators.apply_slit_overlay(img_hw)
        return img_hw


# ─────────────────────────────────────────────
# 17. WIDGET DE CALIBRATION SPECTRALE
# ─────────────────────────────────────────────
