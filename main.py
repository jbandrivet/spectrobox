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
import sys

# ─────────────────────────────────────────────
# 2. THIRD-PARTY IMPORTS
# ─────────────────────────────────────────────
from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QApplication

# ─────────────────────────────────────────────
# 3. CONSTANTES & CONFIGURATION
# ─────────────────────────────────────────────
from spectrobox_core import setup_logging, logger, APP_NAME, APP_VERSION, get_theme_qss, apply_win95_base
from spectrobox_ui import SpectroBox

def main() -> int:
    log_file = setup_logging()
    logger.info("=" * 60)
    logger.info("%s V%s démarré — log : %s", APP_NAME, APP_VERSION, log_file)
    logger.info("=" * 60)

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    # Thème global : Windows 95, en gris (Blanc) ou en rouge (vision nocturne)
    apply_win95_base(app)
    saved_theme = str(QSettings(APP_NAME, f"V{APP_VERSION}").value("ui/theme", "blanc"))
    if saved_theme in ("rouge", "red", "night"):
        saved_theme = "rouge"
    else:
        saved_theme = "blanc"
    app.setStyleSheet(get_theme_qss(saved_theme))

    try:
        # Démarrage direct en mode Spectroscopie
        window = SpectroBox("spectro")
        window.show_full_screen()
        return app.exec()
    except Exception:
        import traceback
        traceback.print_exc()
        logger.exception("Crash fatal")
        return 1


if __name__ == "__main__":
    sys.exit(main())
