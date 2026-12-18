"""Mise à jour de SpectroBox par Internet, depuis les versions publiées sur GitHub.

Rien ici ne dépend de Qt : l'interface appelle ces fonctions depuis un fil d'exécution à part.

Appli installée sur un PC par son .deb : le .deb de la version est téléchargé et installé (pkexec).

Déroulé d'une installation sur la SpectroBox :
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
# Fichiers en plus, listés un par ligne dans FICHIERS : une version peut ainsi ajouter un module.
# (Les versions jusqu'à 1.2.2 ne connaissent que FICHIERS_APPLI : elles n'installent que ceux-là.)
MANIFESTE = "FICHIERS"
_NOM_SUR = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
DOSSIER_PRECEDENTE = ".version_precedente"
DRAPEAU = ".maj_a_verifier"
AGENT = "SpectroBox-mise-a-jour"
# Posé par le paquet .deb (paquet/faire_deb.rs), avec la commande qui installe le .deb suivant
MARQUE_DEB = ".paquet_deb"
COMMANDE_DEB = "/usr/libexec/spectrobox/auto-maj"


class ErreurMaj(Exception):
    """Message lisible par l'utilisateur : rien n'a été changé."""


def liste_fichiers(dossier: Path) -> Tuple[str, ...]:
    """Fichiers de l'appli dans ce dossier : ceux de base, puis FICHIERS et ce qu'il liste."""
    dossier = Path(dossier)
    try:
        lignes = (dossier / MANIFESTE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return FICHIERS_APPLI
    extra = []
    for ligne in lignes:
        n = ligne.strip()
        if n and not n.startswith("#") and _NOM_SUR.match(n) and n not in FICHIERS_APPLI \
                and n != MANIFESTE and n not in extra:
            extra.append(n)
    return FICHIERS_APPLI + (MANIFESTE,) + tuple(extra)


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


def paquet_deb(dossier: Optional[Path] = None) -> bool:
    """Appli installée par son .deb (dans /usr/share) : elle se met à jour par le .deb suivant."""
    return (Path(dossier or dossier_appli()) / MARQUE_DEB).exists()


def _installer_deb(version: str) -> None:
    """Télécharge et installe le .deb de cette version (commande du paquet, mot de passe demandé par pkexec)."""
    try:
        r = subprocess.run(["pkexec", COMMANDE_DEB, version], capture_output=True, text=True, timeout=900)
    except FileNotFoundError:
        raise ErreurMaj("La commande pkexec manque sur cette machine.")
    except subprocess.TimeoutExpired:
        raise ErreurMaj("L'installation n'a pas répondu en 15 minutes.")
    if r.returncode in (126, 127):
        raise ErreurMaj("Mot de passe refusé ou demande annulée.")
    if r.returncode != 0:
        raise ErreurMaj(r.stderr.strip()[-400:] or "Installation impossible.")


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
    if racine + MANIFESTE in noms:
        (cible / MANIFESTE).write_bytes(archive.read(racine + MANIFESTE))
        for f in liste_fichiers(cible)[len(FICHIERS_APPLI) + 1:]:
            if racine + f not in noms:
                raise ErreurMaj(f"Il manque {f} dans la nouvelle version.")
            (cible / f).write_bytes(archive.read(racine + f))


def _controler(cible: Path, version_attendue: str) -> None:
    for f in liste_fichiers(cible):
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
    if paquet_deb(dossier):
        if etape:
            etape("installation")
        _installer_deb(version)
        return version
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
        for f in liste_fichiers(dossier):
            if (dossier / f).exists():
                shutil.copy2(dossier / f, prec / f)
        # Remplacement fichier par fichier
        for f in liste_fichiers(neuf):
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
    for f in liste_fichiers(prec):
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


# ─────────────────────────────────────────────
# MISES À JOUR DE LINUX (Raspberry Pi OS)
# ─────────────────────────────────────────────
# L'appli tourne sous le compte spectrobox, sans droits. Une petite commande, installée une seule
# fois par root avec le mot de passe du compte, lance apt-get ; une règle sudo permet ensuite de
# la lancer sans mot de passe, avec ces trois mots seulement : version, verifier, installer.
COMMANDE_SYSTEME = "/usr/local/sbin/spectrobox-maj-systeme"
REGLE_SUDO = "/etc/sudoers.d/spectrobox-maj-systeme"
JOURNAL_SYSTEME = "/var/log/spectrobox-maj-systeme.log"
VERSION_SCRIPT_SYSTEME = "1"
SCRIPT_SYSTEME = r"""#!/bin/bash
# SpectroBox : mises à jour de Linux (Raspberry Pi OS).
# Installé par l'appli SpectroBox (avec le mot de passe du compte), lancé ensuite par sudo
# sans mot de passe, avec un seul mot : version, verifier ou installer.
set -u -o pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export DEBIAN_FRONTEND=noninteractive LC_ALL=C
JOURNAL=/var/log/spectrobox-maj-systeme.log
APT=(apt-get -q -o DPkg::Lock::Timeout=300)
case "${1:-}" in
    version)
        echo 1
        ;;
    verifier)
        echo "=== $(date '+%F %T') recherche" >>"$JOURNAL"
        if ! "${APT[@]}" update >>"$JOURNAL" 2>&1; then
            tail -n 5 "$JOURNAL"
            exit 2
        fi
        if ! "${APT[@]}" -s full-upgrade 2>>"$JOURNAL" | awk '/^Inst /{print "PAQUET " $2}'; then
            tail -n 5 "$JOURNAL"
            exit 3
        fi
        if [ -e /run/reboot-required ]; then echo REDEMARRAGE; fi
        ;;
    installer)
        echo "=== $(date '+%F %T') installation" >>"$JOURNAL"
        "${APT[@]}" -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \
            full-upgrade 2>&1 | tee -a "$JOURNAL"
        code=$?
        "${APT[@]}" clean >>"$JOURNAL" 2>&1 || true
        if [ -e /run/reboot-required ]; then echo REDEMARRAGE; fi
        exit "$code"
        ;;
    *)
        echo "usage : $0 version|verifier|installer" >&2
        exit 64
        ;;
esac
"""
# Paquets qui demandent de redémarrer la Pi après leur mise à jour
_PAQUETS_REDEMARRAGE = ("linux-image", "linux-headers", "raspi-firmware", "raspberrypi-kernel",
                        "raspberrypi-bootloader", "firmware-", "libc6", "systemd", "dbus", "udev",
                        "libqt6", "python3-pyqt6", "python3.", "libpython3")


def regle_sudo(utilisateur: str) -> str:
    c = COMMANDE_SYSTEME
    return f"{utilisateur} ALL=(root) NOPASSWD: {c} version, {c} verifier, {c} installer\n"


def linux_gerable() -> bool:
    """Les mises à jour de Linux ne se font que sur la SpectroBox (Raspberry Pi), pas sur un PC."""
    if copie_git() or paquet_deb():
        return False
    try:
        modele = Path("/proc/device-tree/model").read_text(errors="ignore")
    except OSError:
        return False
    return "Raspberry Pi" in modele and shutil.which("apt-get") is not None and shutil.which("sudo") is not None


def etat_systeme() -> str:
    """« pret », « absent » (pas encore activé) ou « ancien » (commande d'une ancienne version)."""
    if not os.path.exists(COMMANDE_SYSTEME):
        return "absent"
    try:
        r = subprocess.run(["sudo", "-n", COMMANDE_SYSTEME, "version"], capture_output=True, text=True,
                           timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return "absent"
    if r.returncode != 0:
        return "absent"
    return "pret" if r.stdout.strip() == VERSION_SCRIPT_SYSTEME else "ancien"


def activer_systeme(mot_de_passe: str) -> None:
    """Installe la commande et la règle sudo, avec le mot de passe du compte (une seule fois)."""
    import getpass
    utilisateur = getpass.getuser()
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", utilisateur):
        raise ErreurMaj(f"Nom de compte inattendu : {utilisateur}")
    with tempfile.TemporaryDirectory(prefix="spectrobox-linux-") as tmp:
        script = Path(tmp) / "commande"
        regle = Path(tmp) / "regle"
        script.write_text(SCRIPT_SYSTEME, encoding="utf-8")
        regle.write_text(regle_sudo(utilisateur), encoding="utf-8")
        racine = ('set -e; visudo -cqf "$2"; '
                  f'install -o root -g root -m 755 "$1" {COMMANDE_SYSTEME}; '
                  f'install -o root -g root -m 440 "$2" {REGLE_SUDO}')
        try:
            r = subprocess.run(["sudo", "-S", "-k", "-p", "", "/bin/sh", "-c", racine, "sh", str(script), str(regle)],
                               input=mot_de_passe + "\n", capture_output=True, text=True, timeout=120,
                               env=dict(os.environ, LC_ALL="C"))
        except FileNotFoundError:
            raise ErreurMaj("La commande sudo manque sur cette machine.")
        except subprocess.TimeoutExpired:
            raise ErreurMaj("L'activation n'a pas répondu à temps.")
    if r.returncode != 0:
        err = r.stderr.strip()
        if "incorrect" in err or "Sorry" in err or "Désolé" in err or "no password" in err:
            raise ErreurMaj("Mot de passe refusé.")
        if "not in the sudoers" in err or "n'apparaît pas dans le fichier sudoers" in err:
            raise ErreurMaj("Ce compte n'a pas le droit d'administrer la machine (groupe sudo).")
        raise ErreurMaj(f"Activation impossible : {err[-300:] or r.returncode}")
    if etat_systeme() != "pret":
        raise ErreurMaj("La commande a été installée mais ne répond pas comme prévu.")


def activer_systeme_root(utilisateur: str) -> None:
    """Même installation, lancée par root (par exemple « sudo … mise_a_jour.py --activer-linux » en SSH)."""
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", utilisateur):
        raise ErreurMaj(f"Nom de compte inattendu : {utilisateur}")
    with tempfile.TemporaryDirectory(prefix="spectrobox-linux-") as tmp:
        script = Path(tmp) / "commande"
        regle = Path(tmp) / "regle"
        script.write_text(SCRIPT_SYSTEME, encoding="utf-8")
        regle.write_text(regle_sudo(utilisateur), encoding="utf-8")
        r = subprocess.run(["/bin/sh", "-c", 'set -e; visudo -cqf "$2"; '
                            f'install -o root -g root -m 755 "$1" {COMMANDE_SYSTEME}; '
                            f'install -o root -g root -m 440 "$2" {REGLE_SUDO}', "sh", str(script), str(regle)],
                           capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise ErreurMaj(f"Activation impossible : {r.stderr.strip()[-300:] or r.returncode}")


def verifier_systeme() -> Tuple[list, bool]:
    """Cherche les mises à jour de Linux. Renvoie (paquets à mettre à jour, redémarrage déjà demandé)."""
    try:
        r = subprocess.run(["sudo", "-n", COMMANDE_SYSTEME, "verifier"], capture_output=True, text=True,
                           timeout=900)
    except subprocess.TimeoutExpired:
        raise ErreurMaj("La recherche des mises à jour de Linux n'a pas répondu en 15 minutes.")
    lignes = r.stdout.splitlines()
    if r.returncode != 0:
        detail = "\n".join((lignes + r.stderr.splitlines())[-5:])
        raise ErreurMaj(f"La recherche des mises à jour de Linux a échoué.\n{detail}")
    paquets = [ligne.split(None, 1)[1] for ligne in lignes if ligne.startswith("PAQUET ")]
    return paquets, "REDEMARRAGE" in lignes


def redemarrage_conseille(paquets: list) -> bool:
    return any(p.startswith(_PAQUETS_REDEMARRAGE) for p in paquets)


def installer_systeme(total: int, ligne: Optional[Callable[[str], None]] = None,
                      progres: Optional[Callable[[int, int], None]] = None) -> bool:
    """Installe les mises à jour de Linux. Renvoie True si Linux demande un redémarrage."""
    p = subprocess.Popen(["sudo", "-n", COMMANDE_SYSTEME, "installer"], stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1)
    fait = 0
    dernieres: list = []
    redemarrage = False
    assert p.stdout is not None
    for brut in p.stdout:
        texte = brut.rstrip()
        if not texte:
            continue
        if texte == "REDEMARRAGE":
            redemarrage = True
            continue
        dernieres = (dernieres + [texte])[-5:]
        if texte.startswith(("Unpacking ", "Setting up ")):
            fait += 1
            if progres and total > 0:
                progres(min(fait, 2 * total), 2 * total)
        if ligne:
            ligne(texte)
    code = p.wait()
    if code != 0:
        raise ErreurMaj("Les mises à jour de Linux n'ont pas toutes été installées.\n"
                        + "\n".join(dernieres) + f"\n\nLe détail est dans {JOURNAL_SYSTEME}.")
    return redemarrage


if __name__ == "__main__":
    # Activation des mises à jour de Linux sur une carte faite avant la version 1.2.0, depuis un PC :
    #   ssh spectrobox@spectrobox.local
    #   sudo /opt/spectrobox-env/bin/python /home/spectrobox/mise_a_jour.py --activer-linux
    if sys.argv[1:] == ["--activer-linux"]:
        try:
            if os.geteuid() == 0:
                activer_systeme_root(os.environ.get("SUDO_USER") or "spectrobox")
            else:
                import getpass
                activer_systeme(getpass.getpass("Mot de passe du compte : "))
        except ErreurMaj as e:
            print(e, file=sys.stderr)
            sys.exit(1)
        print("Mises à jour de Linux activées : le bouton « Mise à jour » de SpectroBox s'en occupe désormais.")
    else:
        print("usage : mise_a_jour.py --activer-linux", file=sys.stderr)
        sys.exit(64)
