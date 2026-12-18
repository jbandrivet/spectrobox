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
import os
import shutil
import sys
from pathlib import Path

# ─────────────────────────────────────────────
# 1b. GARDE APRÈS MISE À JOUR
# ─────────────────────────────────────────────
# Écrite sans rien importer de l'appli : elle doit marcher même si la nouvelle version est cassée.
# mise_a_jour.installer() pose le drapeau « <version> 0 ». Chaque démarrage ajoute 1 ;
# l'appli l'efface après 30 s sans plantage. Au 3e démarrage sans effacement (deux plantages
# de suite), on remet la version gardée dans .version_precedente/.
DOSSIER = Path(__file__).resolve().parent
DRAPEAU = DOSSIER / ".maj_a_verifier"
PRECEDENTE = DOSSIER / ".version_precedente"
FICHIERS_APPLI = ("main.py", "spectrobox_core.py", "spectrobox_ui.py", "mise_a_jour.py",
                  "zwo_native.py", "catalogue.json", "VERSION")


def _remettre_precedente_et_relancer(raison: str) -> None:
    if not (PRECEDENTE / "main.py").exists():
        DRAPEAU.unlink(missing_ok=True)
        return
    fichiers = list(FICHIERS_APPLI)
    try:  # modules en plus listés dans FICHIERS (même règle que mise_a_jour.liste_fichiers)
        for ligne in (PRECEDENTE / "FICHIERS").read_text(encoding="utf-8").splitlines():
            n = ligne.strip()
            if n and not n.startswith("#") and "/" not in n and "\\" not in n and not n.startswith("."):
                fichiers.append(n)
        fichiers.append("FICHIERS")
    except OSError:
        pass
    for f in fichiers:
        if (PRECEDENTE / f).exists():
            shutil.copyfile(PRECEDENTE / f, DOSSIER / (f + ".nouveau"))
            os.replace(DOSSIER / (f + ".nouveau"), DOSSIER / f)
    DRAPEAU.unlink(missing_ok=True)
    shutil.rmtree(DOSSIER / "__pycache__", ignore_errors=True)
    (DOSSIER / "derniere_maj_annulee.txt").write_text(raison + "\n", encoding="utf-8")
    os.execv(sys.executable, [sys.executable, str(DOSSIER / "main.py")] + sys.argv[1:])


def _garde_maj() -> None:
    if not DRAPEAU.exists():
        return
    try:
        version, essais = DRAPEAU.read_text(encoding="utf-8").split()[:2]
        essais = int(essais)
    except (OSError, ValueError):
        version, essais = "?", 0
    if essais >= 2:
        _remettre_precedente_et_relancer(f"La version {version} a planté deux démarrages de suite : "
                                         "la version précédente a été remise.")
    DRAPEAU.write_text(f"{version} {essais + 1}\n", encoding="utf-8")


_garde_maj()
# Les modules de l'appli sont à côté de main.py, quelle que soit la façon dont Python est lancé
if str(DOSSIER) not in sys.path:
    sys.path.insert(0, str(DOSSIER))

# ─────────────────────────────────────────────
# 2. THIRD-PARTY IMPORTS
# ─────────────────────────────────────────────
from PyQt6.QtCore import QSettings, QTimer
from PyQt6.QtWidgets import QApplication

# ─────────────────────────────────────────────
# 3. CONSTANTES & CONFIGURATION
# ─────────────────────────────────────────────
from spectrobox_core import setup_logging, logger, APP_NAME, APP_VERSION, get_theme_qss, apply_win95_base
from spectrobox_core import installer_traduction
from spectrobox_ui import SpectroBox

def main() -> int:
    log_file = setup_logging()
    logger.info("=" * 60)
    logger.info("%s V%s démarré — log : %s", APP_NAME, APP_VERSION, log_file)
    logger.info("=" * 60)

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setDesktopFileName("spectrobox")
    # Thème global : Windows 95, en gris (Blanc) ou en rouge (vision nocturne)
    apply_win95_base(app)
    _traductions = installer_traduction(app)  # noqa: F841 (gardées en vie)
    saved_theme = str(QSettings(APP_NAME, f"V{APP_VERSION}").value("ui/theme", "blanc"))
    if saved_theme in ("rouge", "red", "night"):
        saved_theme = "rouge"
    else:
        saved_theme = "blanc"
    app.setStyleSheet(get_theme_qss(saved_theme))

    try:
        # Démarrage dans la dernière discipline choisie (spectro au premier démarrage)
        discipline = str(QSettings(APP_NAME, f"V{APP_VERSION}").value("obs_mode", "spectro"))
        if discipline not in ("spectro", "astrophoto", "photometry"):
            discipline = "spectro"
        window = SpectroBox(discipline)
        window.show_full_screen()
        if DRAPEAU.exists():
            # 30 s sans plantage : la nouvelle version est gardée
            QTimer.singleShot(30000, lambda: DRAPEAU.unlink(missing_ok=True))
        return app.exec()
    except Exception:
        import traceback
        traceback.print_exc()
        logger.exception("Crash fatal")
        if DRAPEAU.exists():
            _remettre_precedente_et_relancer("La nouvelle version a planté au démarrage : "
                                             "la version précédente a été remise.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
