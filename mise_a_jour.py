"""Mise à jour de SpectroBox par Internet, depuis les versions publiées sur GitHub.

Rien ici ne dépend de Qt : l'interface appelle ces fonctions depuis un fil d'exécution à part.

Déroulé d'une installation :
  1. téléchargement de l'archive de la version (zip de GitHub) ;
  2. contrôle : fichiers présents, Python qui se compile, catalogue lisible, modules qui se chargent ;
  3. copie de la version en place dans .version_precedente/ ;
  4. remplacement des fichiers un par un (écriture à côté puis renommage) ;
  5. drapeau .maj_a_verifier : si la nouvelle version plante deux démarrages de suite,
     main.py remet la version précédente tout seul.
"""
from __future__ import annotations

import io
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Optional, Tuple

DEPOT = "jbandrivet/spectrobox"
PAGE_DERNIERE = f"https://github.com/{DEPOT}/releases/latest"
ARCHIVE = "https://github.com/" + DEPOT + "/archive/refs/tags/{tag}.zip"
API_VERSION = "https://api.github.com/repos/" + DEPOT + "/releases/tags/{tag}"

# Fichiers de l'appli remplacés par une mise à jour (les réglages et journaux ne sont pas touchés)
FICHIERS_APPLI = ("main.py", "spectrobox_core.py", "spectrobox_ui.py", "mise_a_jour.py",
                  "zwo_native.py", "catalogue.json", "VERSION")
DOSSIER_PRECEDENTE = ".version_precedente"
DRAPEAU = ".maj_a_verifier"
AGENT = "SpectroBox-mise-a-jour"


class ErreurMaj(Exception):
    """Message lisible par l'utilisateur : rien n'a été changé."""


def dossier_appli() -> Path:
    return Path(__file__).resolve().parent


def version_locale(dossier: Optional[Path] = None) -> str:
    try:
        return (Path(dossier or dossier_appli()) / "VERSION").read_text(encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0"


def _nombres(version: str) -> Tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version)[:3]) or (0,)


def plus_recente(distante: str, locale: str) -> bool:
    return _nombres(distante) > _nombres(locale)


def copie_git(dossier: Optional[Path] = None) -> bool:
    """Un dossier cloné avec git se met à jour par « git pull », pas par ce module."""
    return (Path(dossier or dossier_appli()) / ".git").exists()


def _ouvrir(url: str, delai: float):
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})
    return urllib.request.urlopen(req, timeout=delai)


def derniere_version(delai: float = 8.0) -> Optional[str]:
    """Étiquette de la dernière version publiée (ex. « v1.2.0 »), ou None s'il n'y en a pas.

    Passe par la redirection de la page « latest » : pas de limite de requêtes comme avec l'API.
    Lève OSError si Internet n'est pas joignable.
    """
    with _ouvrir(PAGE_DERNIERE, delai) as rep:
        finale = rep.geturl()
    m = re.search(r"/releases/tag/([^/?#]+)$", finale)
    return m.group(1) if m else None


def notes_version(tag: str, delai: float = 8.0) -> str:
    """Texte de la version sur GitHub (nouveautés). Chaîne vide si l'API ne répond pas."""
    try:
        with _ouvrir(API_VERSION.format(tag=tag), delai) as rep:
            return str(json.load(rep).get("body") or "").strip()
    except Exception:
        return ""


def _telecharger(url: str, progres: Optional[Callable[[int, int], None]], delai: float) -> bytes:
    with _ouvrir(url, delai) as rep:
        total = int(rep.headers.get("Content-Length") or 0)
        morceaux, recu = [], 0
        while True:
            bloc = rep.read(65536)
            if not bloc:
                break
            morceaux.append(bloc)
            recu += len(bloc)
            if progres:
                progres(recu, total)
    return b"".join(morceaux)


def _extraire(contenu: bytes, cible: Path) -> None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(contenu))
    except zipfile.BadZipFile:
        raise ErreurMaj("L'archive téléchargée est abîmée.")
    noms = archive.namelist()
    racine = noms[0].split("/")[0] + "/" if noms else ""
    for f in FICHIERS_APPLI:
        if racine + f not in noms:
            raise ErreurMaj(f"Il manque {f} dans la nouvelle version.")
        (cible / f).write_bytes(archive.read(racine + f))


def _controler(cible: Path, version_attendue: str) -> None:
    for f in FICHIERS_APPLI:
        if f.endswith(".py"):
            try:
                py_compile.compile(str(cible / f), cfile=str(cible / (f + "c")), doraise=True)
            except py_compile.PyCompileError as e:
                raise ErreurMaj(f"{f} contient une erreur : {e.msg.strip().splitlines()[-1]}")
            finally:
                (cible / (f + "c")).unlink(missing_ok=True)
    try:
        json.loads((cible / "catalogue.json").read_text(encoding="utf-8"))
    except ValueError:
        raise ErreurMaj("Le catalogue de la nouvelle version est illisible.")
    lue = version_locale(cible)
    if _nombres(lue) != _nombres(version_attendue):
        raise ErreurMaj(f"La nouvelle version se dit {lue} au lieu de {version_attendue}.")
    # Les modules doivent se charger avec les bibliothèques installées sur cette machine
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1")
    try:
        r = subprocess.run([sys.executable, "-I", "-c",
                            "import sys; sys.path.insert(0, '.'); import spectrobox_core, spectrobox_ui, mise_a_jour"],
                           cwd=cible, env=env, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise ErreurMaj("La nouvelle version met trop de temps à se charger.")
    if r.returncode != 0:
        derniere = (r.stderr.strip().splitlines() or ["erreur inconnue"])[-1]
        raise ErreurMaj(f"La nouvelle version ne se charge pas sur cette machine : {derniere}")


def installer(tag: str, dossier: Optional[Path] = None, progres: Optional[Callable[[int, int], None]] = None,
              url: Optional[str] = None, delai: float = 30.0,
              etape: Optional[Callable[[str], None]] = None) -> str:
    """Télécharge, contrôle et installe la version `tag`. Renvoie le numéro installé.

    En cas d'ErreurMaj, les fichiers en place n'ont pas été touchés.
    """
    dossier = Path(dossier or dossier_appli())
    if copie_git(dossier):
        raise ErreurMaj("Ce dossier est une copie git : mettez-le à jour avec « git pull ».")
    version = tag.lstrip("vV")
    try:
        contenu = _telecharger(url or ARCHIVE.format(tag=tag), progres, delai)
    except OSError as e:
        raise ErreurMaj(f"Téléchargement impossible : {e}")
    with tempfile.TemporaryDirectory(prefix="spectrobox-maj-") as tmp:
        neuf = Path(tmp)
        if etape:
            etape("verification")
        _extraire(contenu, neuf)
        _controler(neuf, version)
        if etape:
            etape("installation")
        # Copie de secours de la version en place
        prec = dossier / DOSSIER_PRECEDENTE
        if prec.exists():
            shutil.rmtree(prec)
        prec.mkdir()
        for f in FICHIERS_APPLI:
            if (dossier / f).exists():
                shutil.copy2(dossier / f, prec / f)
        # Remplacement fichier par fichier
        for f in FICHIERS_APPLI:
            tmp_f = dossier / (f + ".nouveau")
            shutil.copyfile(neuf / f, tmp_f)
            os.replace(tmp_f, dossier / f)
    (dossier / DRAPEAU).write_text(f"{version} 0\n", encoding="utf-8")
    shutil.rmtree(dossier / "__pycache__", ignore_errors=True)
    return version


def restaurer_precedente(dossier: Optional[Path] = None) -> bool:
    """Remet la version gardée dans .version_precedente/. Renvoie False s'il n'y en a pas."""
    dossier = Path(dossier or dossier_appli())
    prec = dossier / DOSSIER_PRECEDENTE
    if not (prec / "main.py").exists():
        return False
    for f in FICHIERS_APPLI:
        if (prec / f).exists():
            shutil.copyfile(prec / f, dossier / (f + ".nouveau"))
            os.replace(dossier / (f + ".nouveau"), dossier / f)
    (dossier / DRAPEAU).unlink(missing_ok=True)
    shutil.rmtree(dossier / "__pycache__", ignore_errors=True)
    return True


def relancer() -> None:
    """Remplace le programme en cours par une nouvelle copie de main.py (même processus, même écran)."""
    main = str(dossier_appli() / "main.py")
    os.execv(sys.executable, [sys.executable, main] + sys.argv[1:])
