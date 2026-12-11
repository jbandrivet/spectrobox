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
import glob
import json
import logging
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
import warnings
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Set, Tuple

# ─────────────────────────────────────────────
# 2. THIRD-PARTY IMPORTS (échec explicite)
# ─────────────────────────────────────────────
import numpy as np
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
    TARGETS: Dict[str, Tuple[float, float]] = {k: tuple(v) for k, v in _cat_data.get("TARGETS", {}).items()}
    SPECTRAL_LINES: Dict[str, float] = _cat_data.get("SPECTRAL_LINES", {})
except Exception as e:
    # Repli complet : SPECTRAL_LINES doit exister aussi, sinon l'UI leve un
    # NameError a l'import (spectrobox_ui l'utilise). L'erreur est journalisee
    # au lieu d'etre avalee silencieusement : c'est ce silence qui avait laisse
    # passer un catalogue.json ampute.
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
                  led_on="#00C000", led_on_b="#006000", led_off="#C00000", led_off_b="#600000"),
    "rouge": dict(face="#1A0000", light="#7A0000", mid="#3A0000", dark="#300000", shadow="#000000",
                  base="#080000", text="#EE2222", text_off="#661111", sel="#880000", sel_text="#FF8080",
                  title1="#550000", title2="#2A0000", title_text="#FF4444", chunk="#990000",
                  led_on="#CC0000", led_on_b="#FF3333", led_off="#330000", led_off_b="#660000"),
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
        f = os.path.join(d, f"fleche_{sens}_{name}.svg")
        if not os.path.exists(f):
            try:
                with open(f, "w") as fh:
                    fh.write(f'<svg xmlns="http://www.w3.org/2000/svg" width="7" height="6">'
                             f'<polygon points="{pts}" fill="{color}"/></svg>')
            except OSError:
                pass
        paths.append(f.replace("\\", "/"))
    return tuple(paths)


def _win95_qss(c: dict) -> str:
    up, down = _arrow_files(c["text"])
    raised = (f"border-top: 2px solid {c['light']}; border-left: 2px solid {c['light']}; "
              f"border-bottom: 2px solid {c['shadow']}; border-right: 2px solid {c['shadow']};")
    sunken = (f"border-top: 2px solid {c['dark']}; border-left: 2px solid {c['dark']}; "
              f"border-bottom: 2px solid {c['light']}; border-right: 2px solid {c['light']};")
    return f"""
QMainWindow, QDialog, QWidget {{
    background-color: {c['face']};
    color: {c['text']};
    font-family: 'MS Sans Serif', 'Liberation Sans', 'DejaVu Sans', sans-serif;
    font-size: 11px;
}}
QWidget#AsiairHeader {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {c['title1']}, stop:1 {c['title2']});
    color: {c['title_text']};
}}
QWidget#AsiairHeader QLabel {{ color: {c['title_text']}; font-weight: bold; }}
QWidget#AsiairHeader QLabel#TelemetryPill {{ color: {c['text']}; background: {c['base']}; }}
QWidget#AsiairLeftDock, QWidget#AsiairRightRail {{
    background-color: {c['face']};
    {raised}
}}
QGroupBox {{
    border: 2px groove {c['mid']};
    margin-top: 14px;
    padding-top: 6px;
    font-weight: bold;
    background-color: {c['face']};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 8px;
    padding: 0 3px;
    color: {c['text']};
    background: {c['face']};
}}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background: {c['base']};
    color: {c['text']};
    {sunken}
    padding: 2px 4px;
    border-radius: 0px;
    selection-background-color: {c['sel']};
    selection-color: {c['sel_text']};
}}
QComboBox::drop-down, QSpinBox::up-button, QSpinBox::down-button,
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
    background: {c['face']};
    border-top: 1px solid {c['light']}; border-left: 1px solid {c['light']};
    border-bottom: 1px solid {c['shadow']}; border-right: 1px solid {c['shadow']};
    width: 14px;
}}
QComboBox::down-arrow, QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    image: url({down}); width: 7px; height: 6px;
}}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    image: url({up}); width: 7px; height: 6px;
}}
QComboBox QAbstractItemView {{
    background: {c['base']};
    color: {c['text']};
    selection-background-color: {c['sel']};
    selection-color: {c['sel_text']};
    border: 1px solid {c['shadow']};
}}
QPushButton {{
    background: {c['face']};
    color: {c['text']};
    {raised}
    border-radius: 0px;
    padding: 3px 10px;
    font-weight: normal;
}}
QPushButton:hover {{ color: {c['text']}; }}
QPushButton:pressed, QPushButton:checked {{
    background: {c['mid']};
    {sunken}
    padding: 4px 9px 2px 11px;
}}
QPushButton:checked {{ font-weight: bold; }}
QPushButton:disabled {{ color: {c['text_off']}; }}
QPushButton#DockNavBtn {{ padding: 5px 8px; font-weight: bold; }}
QPushButton#ShutterGoBtn {{ font-weight: bold; font-size: 12px; padding: 8px 6px; }}
QPushButton#ShutterStopBtn {{ font-weight: bold; padding: 6px; }}
QLabel#TelemetryPill {{
    background: {c['base']};
    {sunken}
    padding: 1px 8px;
    color: {c['text']};
    font-weight: bold;
}}
QTextEdit, QPlainTextEdit, QListWidget, QTableWidget, QTreeWidget {{
    background: {c['base']};
    color: {c['text']};
    {sunken}
    font-family: 'Liberation Mono', 'Courier New', monospace;
    font-size: 11px;
}}
QProgressBar {{
    background: {c['base']};
    {sunken}
    text-align: center;
    color: {c['text']};
    height: 16px;
}}
QProgressBar::chunk {{
    background-color: {c['chunk']};
    width: 8px;
    margin: 1px;
}}
QTabWidget::pane {{
    background: {c['face']};
    {raised}
    top: -2px;
}}
QTabBar::tab {{
    background: {c['face']};
    color: {c['text']};
    padding: 3px 12px;
    border-top: 2px solid {c['light']}; border-left: 2px solid {c['light']};
    border-right: 2px solid {c['shadow']}; border-bottom: none;
    border-top-left-radius: 3px; border-top-right-radius: 3px;
    margin-right: 1px; margin-top: 2px;
}}
QTabBar::tab:selected {{ margin-top: 0px; padding-bottom: 5px; font-weight: bold; }}
QSlider::groove:horizontal {{ background: {c['base']}; {sunken} height: 2px; }}
QSlider::handle:horizontal {{
    background: {c['face']};
    {raised}
    width: 10px;
    margin: -8px 0;
}}
QScrollBar:vertical, QScrollBar:horizontal {{ background: {c['mid']}; }}
QScrollBar::handle {{ background: {c['face']}; {raised} min-height: 16px; min-width: 16px; }}
QLabel {{ background: transparent; color: {c['text']}; }}
QCheckBox, QRadioButton {{ background: transparent; color: {c['text']}; }}
QCheckBox::indicator {{
    width: 11px; height: 11px;
    background: {c['base']};
    {sunken}
}}
QCheckBox::indicator:checked {{ background: {c['sel']}; }}
QDial {{ background-color: {c['face']}; }}
QToolTip {{ background: {c['base']}; color: {c['text']}; border: 1px solid {c['shadow']}; }}
QLabel#LedOn {{
    background: {c['led_on']}; border: 1px solid {c['led_on_b']};
    border-radius: 5px; min-width: 10px; min-height: 10px;
}}
QLabel#LedOff {{
    background: {c['led_off']}; border: 1px solid {c['led_off_b']};
    border-radius: 5px; min-width: 10px; min-height: 10px;
}}
QStatusBar {{
    background: {c['face']};
    color: {c['text']};
    border-top: 1px solid {c['dark']};
    font-size: 11px;
}}
QStatusBar::item {{ {sunken} }}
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


@dataclass
class DeviceConfig:
    """Nom d'un pilote INDI pour un rôle (monture, caméra guide, etc.)."""
    role: str
    driver_name: str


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
# Les images des caméras INDI ne sont pas encore lues : tant que c'est le cas, aucune impulsion de
# guidage n'est envoyée à une vraie monture (elle serait calculée sur une image simulée).
IMAGES_CAMERAS_LUES = False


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
        import xml.etree.ElementTree as ET

        class IndiStreamTarget:
            def __init__(self, callback):
                self.callback = callback
                self.stack = []

            def start(self, tag, attrib):
                if tag == "root":
                    return
                elem = ET.Element(tag, attrib)
                if self.stack:
                    self.stack[-1].append(elem)
                self.stack.append(elem)

            def end(self, tag):
                if tag == "root":
                    return
                if not self.stack:
                    return
                elem = self.stack.pop()
                if not self.stack:
                    try:
                        self.callback(elem)
                    except Exception as e:
                        logger.debug("Error in element callback: %s", e)

            def data(self, data):
                if self.stack:
                    if self.stack[-1].text:
                        self.stack[-1].text += data
                    else:
                        self.stack[-1].text = data

        def handle_element(elem: ET.Element):
            if elem.tag in ("defSwitchVector", "setSwitchVector"):
                device = elem.get("device")
                name = elem.get("name")
                state = elem.get("state")
                if not device or not name or not state:
                    return
                if name == "CONNECTION":
                    connect_on = False
                    disconnect_on = False
                    for child in elem:
                        if child.tag in ("defSwitch", "oneSwitch"):
                            child_name = child.get("name")
                            val = (child.text or "").strip()
                            if child_name == "CONNECT" and val == "On":
                                connect_on = True
                            elif child_name == "DISCONNECT" and val == "On":
                                disconnect_on = True
                    if connect_on:
                        if state == "Ok":
                            self.device_states[device] = "Connected"
                        elif state == "Alert":
                            self.device_states[device] = "Failed"
                        elif state == "Busy":
                            self.device_states[device] = "Connecting"
                    elif disconnect_on:
                        if state == "Ok":
                            self.device_states[device] = "Disconnected"
            elif elem.tag in ("defNumberVector", "setNumberVector"):
                device = elem.get("device")
                if not device or elem.get("name") != "EQUATORIAL_EOD_COORD":
                    return
                old = self.mount_coords.get(device, ("Idle", 0.0, 0.0))
                ra, dec = old[1], old[2]
                for child in elem:
                    try:
                        if child.get("name") == "RA":
                            ra = float((child.text or "").strip())
                        elif child.get("name") == "DEC":
                            dec = float((child.text or "").strip())
                    except ValueError:
                        pass
                self.mount_coords[device] = (elem.get("state") or old[0], ra, dec)
            elif elem.tag in ("defTextVector", "setTextVector"):
                device = elem.get("device")
                name = elem.get("name")
                if not device or not name:
                    return
                if name == "DRIVER_INFO":
                    for child in elem:
                        if child.tag in ("defText", "oneText") and child.get("name") == "DRIVER_EXEC":
                            driver_exec = (child.text or "").strip()
                            self.device_drivers[device] = driver_exec
                elif name == "DEVICE_PORT":
                    for child in elem:
                        if child.tag in ("defText", "oneText") and child.get("name") == "PORT":
                            self.device_ports[device] = (child.text or "").strip()

        target = IndiStreamTarget(handle_element)
        parser = ET.XMLParser(target=target)
        try:
            parser.feed("<root>")
        except Exception:
            pass

        while True:
            with self._lock:
                sock = self._sock
                connected = self._connected
            if not (sock and connected):
                break
            try:
                data = sock.recv(4096)
                if not data:
                    with self._lock:
                        self._connected = False
                    break
                try:
                    parser.feed(data)
                except ET.ParseError:
                    target = IndiStreamTarget(handle_element)
                    parser = ET.XMLParser(target=target)
                    try:
                        parser.feed("<root>")
                    except Exception:
                        pass
            except socket.timeout:
                continue
            except Exception as e:
                logger.debug("INDI listener exception: %s", e)
                with self._lock:
                    self._connected = False
                break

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
            f'<newNumberVector device="{device}" name="FOCUS_ABS_POS">'
            f'<oneNumber name="FOCUS_ABSOLUTE_POSITION">{position}</oneNumber>'
            f'</newNumberVector>'
        )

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
        while True:
            if not should_continue():
                return "arret"
            etats = [self.mount_coords.get(d, ("Idle", 0.0, 0.0))[0] for d in devices]
            if any(e == "Alert" for e in etats):
                return "alerte"
            if any(e == "Busy" for e in etats):
                vu_busy = True
            elif vu_busy or time.time() - debut > 3.0:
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
            f'<newNumberVector device="{device}" name="DOME_POSITION">'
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



# ─────────────────────────────────────────────
# 9. GESTIONNAIRE SERVEUR INDI
# ─────────────────────────────────────────────
class IndiServerManager:
    """Démarre/arrête un processus `indiserver` local avec diagnostic."""

    def __init__(self) -> None:
        self._process: Optional[subprocess.Popen] = None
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

        mapping = DRIVER_BINARY_MAP
        resolved = []
        for d in drivers:
            clean = d.strip()
            if not clean:
                continue
            binary = mapping.get(clean, clean)
            if binary not in resolved:
                resolved.append(binary)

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
        img_hw: np.ndarray, ra_deg: float, dec_deg: float, fov_deg: float = 0.5, abort_check: Callable[[], bool] = None
    ) -> Optional[Dict]:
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
                        run_process_interruptible(cmd_hinted, 15)
                    except subprocess.TimeoutExpired:
                        logger.debug("Astrometry.net: Hinted Solve a expiré.")

                    if abort_check and abort_check():
                        return None

                    wcs_path = os.path.join(tmpdir, "to_solve.wcs")
                    
                    if not os.path.exists(wcs_path):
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
    """Autoguidage PID avec arrêt coopératif rapide.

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

            # Application correction
            if self._mode is AppMode.HARDWARE and self._client.connected and IMAGES_CAMERAS_LUES:
                # Appliquer signes de calibration
                ms_x = cmd_x * self._calib.scale_ms_per_px * self._calib.sign_x
                ms_y = cmd_y * self._calib.scale_ms_per_px * self._calib.sign_y
                for m in self._mounts:
                    self._client.pulse_guide(m, "X", ms_x)
                    self._client.pulse_guide(m, "Y", ms_y)
            else:
                # SIMU : corriger directement sim_dx/sim_dy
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
            self.msleep(600)

            roi = self._roi_provider()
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
            best_pos = int(np.clip(popt[1], positions[0], positions[-1]))
            self.log_sig.emit(f" Focus optimal (fit parabolique) : {best_pos}")
        except Exception as exc:
            logger.warning("Fit parabolique : %s", exc)
            best_pos = positions[int(np.argmax(scores))]
            self.log_sig.emit(f" Focus optimal (max brut) : {best_pos}")

        focus_state.set_position(best_pos)
        if self._mode is AppMode.HARDWARE:
            self._client.move_focus_absolute(best_pos, self._device)
        self.update_foc.emit(best_pos)
        self.finished_sig.emit(best_pos)


# ─────────────────────────────────────────────
# 16. SÉQUENCEUR (GOTO + solve + centrage)
# ─────────────────────────────────────────────
def _ecart_degres(ra1_h: float, dec1: float, ra2_h: float, dec2: float) -> float:
    """Écart angulaire en degrés entre deux positions (AD en heures, Déc en degrés)."""
    import math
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

    def stop(self) -> None:
        self._running = False

    def _should_continue(self) -> bool:
        return self._running

    def _goto_materiel(self, ra_h: float, dec_deg: float) -> None:
        """Matériel réel : GoTo, puis attente de l'arrivée. Jamais de SYNC.

        Les images des caméras ne sont pas encore lues : le centrage et le guidage sur la fente
        seraient calculés sur des images simulées. La séquence s'arrête donc après le GoTo.
        """
        mounts = list(self._p.mount_devices)
        if not mounts:
            self.log_sig.emit(" Aucune monture choisie : GoTo impossible")
            self.finished_sig.emit(False)
            return
        for m in mounts:
            self._client.slew_radec(ra_h, dec_deg, m)
        self.log_sig.emit(" GoTo en cours, attente de l'arrivée de la monture…")
        self.progress_sig.emit(30)
        fin = self._client.wait_slew(mounts, self._should_continue)
        if fin == "arret":
            self.log_sig.emit(" Séquence interrompue par l'utilisateur")
            self.finished_sig.emit(False)
            return
        if fin == "alerte":
            self.log_sig.emit(" GoTo refusé par la monture (parquée, limites, cible sous l'horizon ?)")
            self.finished_sig.emit(False)
            return
        if fin == "delai":
            self.log_sig.emit(" La monture n'est pas arrivée en 10 minutes : séquence arrêtée")
            self.finished_sig.emit(False)
            return
        # Un pilote peut refuser le GoTo sans alerte (monture parquée…) : on vérifie la position.
        rate = False
        for m in mounts:
            etat, ra, dec = self._client.mount_coords.get(m, ("?", float("nan"), float("nan")))
            ecart = _ecart_degres(ra, dec, ra_h, dec_deg)
            if not ecart <= 0.5:
                self.log_sig.emit(f" {m} n'est pas sur la cible : AD={ra:.4f}h  DEC={dec:+.3f}° "
                                  f"(écart {ecart:.1f}°). GoTo refusé ? Monture parquée ?")
                rate = True
            else:
                self.log_sig.emit(f" {m} arrivée : AD={ra:.4f}h  DEC={dec:+.3f}°")
        if rate:
            self.finished_sig.emit(False)
            return
        self.log_sig.emit(" Matériel réel : centrage et guidage sur la fente pas encore possibles "
                          "(les images des caméras ne sont pas encore lues). Séquence arrêtée après le GoTo.")
        self.progress_sig.emit(100)
        self.finished_sig.emit(True)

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
        nom_role = "du viseur" if self._p.role_astrometrie == "VISEUR" else "de guidage"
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
