#!/usr/bin/env python3
"""Fabrique le site de SpectroBox dans docs/ (publié par GitHub Pages depuis la branche main, dossier docs).

Usage : python3 outils/generer_site.py
Les images (docs/images) et les fichiers communs (docs/statique) sont gardés tels quels.
"""
import html
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
SORTIE = RACINE / "docs"
GITHUB = "https://github.com/jbandrivet/spectrobox"
SITE = "https://jbandrivet.github.io/spectrobox"

GITHUB_EKOS = "https://github.com/jbandrivet/spectro-ekos"
GITHUB_LAB = "https://github.com/jbandrivet/spectrolab"
MENU = (("index.html", "Accueil"), ("captures.html", "Captures d'écran"), ("telecharger.html", "Télécharger"),
        ("installer.html", "Installer"), ("ekos.html", "Module Ekos"), ("spectrolab.html", "SpectroLab"))
LIENS = (("GotoAndrivet", "https://goto-andrivet.duckdns.org/"), ("INDI", "https://indilib.org/"),
         ("KStars et Ekos", "https://kstars.kde.org/fr/"), ("Astrometry.net", "https://astrometry.net/"),
         ("Raspberry Pi", "https://www.raspberrypi.com/"), ("Stellarium", "https://stellarium.org/fr/"))
BADGES = (("LINUX", "inside", "#000", "#ffcc00"), ("RASPBERRY", "Pi 3 et +", "#c51a4a", "#fff"),
          ("PYTHON", "powered", "#306998", "#ffd43b"), ("INDI", "compatible", "#203060", "#fff"),
          ("GPL v3", "libre !", "#a00", "#fff"))
DESCRIPTIONS = {
    "index.html": "SpectroBox : boîtier libre de spectroscopie astronomique sur Raspberry Pi, avec écran tactile, "
                  "guidage sur la fente, étalonnage du spectre et mode nuit tout rouge.",
    "captures.html": "Captures d'écran de SpectroBox : autoguidage sur la fente, viseur, dôme, lampes, "
                     "en affichage gris ou rouge.",
    "installer.html": "Installer SpectroBox : essai sur un PC Linux, fabrication d'une carte SD complète "
                      "pour Raspberry Pi et mises à jour par Internet.",
    "telecharger.html": "Télécharger SpectroBox, Spectro Ekos et SpectroLab en paquets .deb pour Ubuntu et Debian.",
    "ekos.html": "Spectro Ekos : la spectroscopie de SpectroBox dans une fenêtre à gros boutons branchée sur "
                 "KStars et Ekos, démarrés tout seuls, avec guidage sur la fente et étalonnage du spectre.",
    "spectrolab.html": "SpectroLab : traitement des spectres astronomiques sur PC, des poses brutes de la nuit aux "
                       "spectres étalonnés, pour Star'Ex, eShel et les autres spectrographes.",
}


def page(actif, titre, contenu):
    titre_complet = "SpectroBox : spectroscopie astronomique sur Raspberry Pi" if actif == "index.html" \
        else f"{titre} · SpectroBox"
    description = DESCRIPTIONS[actif]
    nav = "\n".join(f'<a class="bouton95{" actif" if href == actif else ""}" href="{href}">► {html.escape(nom)}</a>'
                    for href, nom in MENU)
    liens = "\n".join(f'<li><a href="{u}">{html.escape(n)}</a></li>' for n, u in LIENS)
    badges = "\n".join(f'<span class="badge"><b style="background:{f};color:{t}">{a}</b><i>{b}</i></span>'
                       for a, b, f, t in BADGES)
    return f"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(titre_complet)}</title>
<meta name="description" content="{html.escape(description)}">
<link rel="canonical" href="{SITE}/{actif}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="SpectroBox">
<meta property="og:title" content="{html.escape(titre_complet)}">
<meta property="og:description" content="{html.escape(description)}">
<meta property="og:url" content="{SITE}/{actif}">
<meta property="og:image" content="{SITE}/images/autoguidage-gris.png">
<meta property="og:locale" content="fr_FR">
<link rel="icon" href="statique/icone.svg" type="image/svg+xml">
<link rel="stylesheet" href="statique/style.css">
</head>
<body>
<div class="page">
<header class="entete">
  <p class="scintille" aria-hidden="true"><span>★</span> <span>☆</span> <span>★</span> <span>☆</span> <span>★</span></p>
  <p class="titre"><a href="index.html">SpectroBox</a></p>
  <p class="sous-titre">~&nbsp;La spectroscopie astronomique sur Raspberry Pi&nbsp;~</p>
  <marquee class="defile" scrollamount="5">★ Bienvenue sur le site de SpectroBox ! ★ Fente, guidage, spectre et dôme sur un seul écran tactile ★ Affichage tout rouge pour la nuit ★ Logiciel libre et gratuit, sous licence GPL v3 ★ Bon ciel à toutes et à tous ! ★</marquee>
</header>
<div class="mise-en-page">
<aside class="menu">
  <nav>
{nav}
<a class="bouton95" href="{GITHUB}">► GitHub</a>
  </nav>
  <div class="cadre">
    <p class="titre-cadre">Mes liens astro</p>
    <ul>
{liens}
    </ul>
  </div>
  <div class="badges">
{badges}
  </div>
</aside>
<main class="contenu">
{contenu}
</main>
</div>
<hr class="arc-en-ciel">
<footer>
  <p>SpectroBox est un logiciel libre sous licence <a href="{GITHUB}/blob/main/LICENSE">GNU GPL v3</a>
  · code source sur <a href="{GITHUB}">GitHub</a></p>
</footer>
</div>
<script src="statique/etoiles.js"></script>
</body>
</html>
"""


def figure(image, legende):
    return (f'<figure><a href="images/{image}"><img src="images/{image}" alt="{html.escape(legende)}" '
            f'loading="lazy"></a><figcaption>{html.escape(legende)}</figcaption></figure>')


ATTENTION = """<div class="alerte warning">
<p class="titre-alerte">Pas encore essayé sous le ciel</p>
<p>Depuis la version 1.3.0, en mode <strong>Matériel réel</strong>, l'appli lit les images des caméras : GoTo puis
reconnaissance du champ, recherche de la fente, étalonnage du guidage, étoile mise sur la fente et gardée dessus,
poses du spectre, photos et photométrie.</p>
<p>Tout cela a été essayé avec un simulateur (une monture et deux caméras), pas encore avec une vraie caméra sur le
ciel. Le mode Simulation, lui, fonctionne entièrement.</p>
</div>"""

ACCUEIL = f"""<div class="panneau">
<h1>Bienvenue !</h1>
<p><strong>SpectroBox</strong> transforme un Raspberry Pi en boîtier de spectroscopie pour le télescope.
L'appli <strong>AstroBox</strong> s'affiche en plein écran sur l'écran tactile de la Pi. Elle pilote la monture,
les caméras, le focuseur et le dôme par <a href="https://indilib.org/">INDI</a>.</p>
<div class="vues">{figure("autoguidage-gris.png", "L'étoile tenue dans la fente pendant la pose")}</div>
<p class="centre"><a class="bouton" href="telecharger.html">Télécharger les .deb</a>
<a class="bouton" href="installer.html">Installer SpectroBox</a>
<a class="bouton" href="{GITHUB}">Voir le code sur GitHub</a></p>
</div>
<div class="panneau">
<h2>Ce qu'elle fait</h2>
<table class="fonctions">
<tr><td class="symbole">◆</td><td><strong>Trois modes</strong> : spectroscopie, astrophotographie et photométrie
(exoplanètes, transits).</td></tr>
<tr><td class="symbole">◆</td><td><strong>La fente</strong> est trouvée toute seule sur l'image du viseur. L'étoile y est
amenée puis tenue pendant la pose.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Le viseur est facultatif</strong> : sans lui, la reconnaissance du champ et la
recherche de la fente se font sur la caméra de guidage.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Le spectre</strong> : profil sur une zone choisie, étalonnage en longueur
d'onde en cliquant sur des raies connues, dark, empilement de poses, export CSV et FITS.</td></tr>
<tr><td class="symbole">◆</td><td><strong>La mise au point</strong> à la main ou automatique, par courbe en V.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Le dôme</strong> suit le télescope ; le cimier s'ouvre et se ferme depuis
l'écran.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Les lampes</strong> de calibration (néon) et de flat (halogène).</td></tr>
<tr><td class="symbole">◆</td><td><strong>Près de 2 700 objets</strong> : Messier, NGC, IC, Caldwell, étoiles, plus la Lune et les planètes calculées au moment du GoTo.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Gris le jour, tout rouge la nuit</strong> pour garder la vision nocturne :
un seul bouton.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Mises à jour par Internet</strong> : un bouton sur l'écran, plus besoin
de sortir la carte SD.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Sans fil</strong> : la Pi crée son propre Wi-Fi. Son écran s'affiche dans le
navigateur d'une tablette ou d'un PC.</td></tr>
</table>
</div>
<div class="panneau">
<h2>La nuit, tout passe au rouge</h2>
<p>Boutons, courbes, repères, voyants et images : rien ne reste blanc, vert ou bleu.</p>
<div class="vues">{figure("autoguidage-rouge.png", "Le même écran en mode nuit")}</div>
</div>
<div class="panneau">
<h2>Vous pilotez déjà avec KStars et Ekos ?</h2>
<p><strong>Spectro Ekos</strong> reprend la fente, le guidage sur la fente et le spectre de SpectroBox dans une
fenêtre à part, branchée sur Ekos, sur votre PC.</p>
<p class="centre"><a class="bouton" href="ekos.html">Découvrir le module Ekos</a></p>
</div>
<div class="panneau">
<h2>Et après la nuit ?</h2>
<p><strong>SpectroLab</strong> traite les poses sur votre PC : offsets, noirs, flats, lampes, puis les spectres
étalonnés, en fente longue comme à l'échelle.</p>
<p class="centre"><a class="bouton" href="spectrolab.html">Découvrir SpectroLab</a></p>
</div>
<div class="panneau">
{ATTENTION}
</div>"""

CAPTURES = f"""<div class="panneau">
<h1>Captures d'écran</h1>
<p>Toutes les captures sont prises en mode Simulation. Cliquez sur une image pour l'agrandir.</p>
<h2>Autoguidage sur la fente</h2>
<p>En haut, l'étoile et la fente ; en bas, l'écart à la fente au fil du temps et la répartition des erreurs.</p>
<div class="vues">
{figure("autoguidage-gris.png", "Autoguidage, affichage gris")}
{figure("autoguidage-rouge.png", "Autoguidage, affichage rouge")}
</div>
<h2>Viseur</h2>
<p>L'image de la caméra du viseur, avec le bouton de détection de la fente.</p>
<div class="vues">{figure("viseur-gris.png", "Viseur")}</div>
<h2>Dôme</h2>
<p>Position du dôme et du télescope vues du dessus, ouverture du cimier et commandes à la main.</p>
<div class="vues">
{figure("dome-gris.png", "Dôme, affichage gris")}
{figure("dome-rouge.png", "Dôme, affichage rouge")}
</div>
<h2>Lampes du spectroscope</h2>
<div class="vues">{figure("lampes-gris.png", "Lampes de calibration et de flat")}</div>
</div>"""

INSTALLER = f"""<div class="panneau document">
<h1>Installer SpectroBox</h1>
{ATTENTION}
<h2>Essayer sur un PC Linux</h2>
<p>Sur Ubuntu 24.04 ou plus récent, Debian 13 ou plus récent, téléchargez le paquet :</p>
<p class="centre"><a class="bouton" href="{GITHUB}/releases/latest/download/spectrobox_all.deb">Télécharger SpectroBox (.deb)</a></p>
<p>puis, dans le dossier du téléchargement :</p>
<pre><code>sudo apt install ./spectrobox_all.deb</code></pre>
<p>SpectroBox est alors dans le menu des applications.</p>
<h3>Sans le .deb</h3>
<p>Il faut un Python 3 récent (essayé avec Python 3.13 et 3.14).</p>
<pre><code>git clone {GITHUB}.git
cd spectrobox
python3 -m venv venv
venv/bin/pip install PyQt6 pyqtgraph numpy scipy astropy astroquery scikit-image opencv-python-headless
venv/bin/python main.py</code></pre>
<p>L'appli s'ouvre en plein écran. Cliquez sur <strong>MATÉRIEL RÉEL</strong> pour passer en
<strong>MODE SIMULATION</strong>, puis sur <strong>LANCER</strong>.</p>
<div class="tableau"><table>
<tr><th>Touche</th><th>Action</th></tr>
<tr><td>Échap</td><td>tout arrêter</td></tr>
<tr><td>Ctrl+G</td><td>lancer la séquence</td></tr>
<tr><td>Ctrl+F</td><td>mise au point automatique</td></tr>
<tr><td>F11</td><td>plein écran ou fenêtre</td></tr>
</table></div>
<p>Pour du vrai matériel, il faut aussi INDI (<code>indiserver</code> et les pilotes de votre matériel).</p>
<p>Pour mettre à jour une copie faite avec <code>git clone</code> : <code>git pull</code> dans le dossier.</p>
<hr class="arc-en-ciel">
<h2>Fabriquer la carte SD de la Pi</h2>
<p>Le script <code>build_and_flash_spectrobox.sh</code> prépare une carte complète pour Raspberry Pi 3 ou plus
récent : il part de Raspberry Pi OS Lite 64 bits, installe tout (INDI, PyQt6, Astropy…) puis écrit la carte.</p>
<p>Il faut un PC sous Linux avec <code>qemu-user-static</code>, une carte SD de 16 Go ou plus (l'image fait 10 Go)
et l'image de Raspberry Pi OS Lite arm64.</p>
<pre><code>sudo bash build_and_flash_spectrobox.sh ~/Téléchargements/2026-04-21-raspios-trixie-arm64-lite.img.xz</code></pre>
<p>Au début, le script demande deux mots de passe : celui du compte <code>spectrobox</code> de la Pi et celui du
Wi-Fi « SpectroBox-WiFi » (8 caractères au moins). Comptez environ une heure de préparation, puis l'écriture.
Le script refuse d'écrire sur le disque du PC et relit la carte à la fin.</p>
<h2>Se servir de la Pi</h2>
<ul class="fichiers">
<li>La Pi démarre directement sur l'appli, en plein écran.</li>
<li>Elle crée le Wi-Fi <strong>SpectroBox-WiFi</strong>.</li>
<li>Depuis une tablette ou un PC branché sur ce Wi-Fi, l'écran de la Pi s'ouvre à l'adresse
<code>http://10.42.0.1:8080</code>.</li>
</ul>
<h2>Mettre à jour</h2>
<p>Branchez la Pi sur votre box avec un câble réseau : son Wi-Fi sert à s'y connecter depuis une tablette, pas à
aller sur Internet. Au démarrage, elle regarde si une nouvelle version est sortie. Le bouton
<strong>Mise à jour</strong> en haut de l'écran l'annonce alors. Un clic : elle se met à jour et relance l'appli.</p>
<ul class="fichiers">
<li>Rien ne s'installe sans qu'on le demande, et jamais pendant une acquisition.</li>
<li>La nouvelle version est d'abord essayée à part : si elle est abîmée, rien n'est changé.</li>
<li>L'ancienne version est gardée. Si la nouvelle plante deux démarrages de suite, la Pi remet l'ancienne toute
seule.</li>
<li>Les réglages et les images restent.</li>
</ul>
<p><strong>Linux aussi</strong> : quand l'appli est à jour, le même bouton cherche les mises à jour de Linux et
propose de les installer, puis de redémarrer si besoin, sans jamais demander de mot de passe. L'appli a le droit de
mettre Linux à jour, et rien d'autre. Sur une carte faite avant la version 1.2.0, ce droit s'active une seule fois
depuis un PC (voir le <a href="{GITHUB}#linux-aussi">README</a>).</p>
<p>Les cartes faites avant la version 1.1.0 n'ont pas encore ce bouton : il faut les refaire, ou y recopier une
dernière fois les fichiers de l'appli dans <code>/home/spectrobox</code>.</p>
<div class="alerte note">
<p class="titre-alerte">À savoir</p>
<p>L'écran de la Pi est visible sans mot de passe par toute personne connectée au Wi-Fi « SpectroBox-WiFi ».
Choisissez un bon mot de passe Wi-Fi.</p>
</div>
<p class="source">Tous les détails sont dans le <a href="{GITHUB}#readme">README sur GitHub</a>.</p>
</div>"""

def paquet(nom, depot, fichier, texte, page_detail):
    return f"""<div class="panneau">
<h2>{nom}</h2>
<p>{texte}</p>
<p class="centre"><a class="bouton" href="{depot}/releases/latest/download/{fichier}">Télécharger {nom} (.deb)</a></p>
<pre><code>sudo apt install ./{fichier}</code></pre>
<p class="source"><a href="{page_detail}">En savoir plus</a> · <a href="{depot}/releases">Nouveautés et anciennes versions</a></p>
</div>"""


TELECHARGER = f"""<div class="panneau document">
<h1>Télécharger</h1>
<p>Trois applis pour PC, en paquets <strong>.deb</strong>, pour Ubuntu 24.04 ou plus récent et Debian 13 ou plus
récent. Les boutons donnent toujours la dernière version.</p>
<p>Pour installer : télécharger le fichier, ouvrir un terminal dans le dossier du téléchargement et taper la
commande indiquée. L'appli est ensuite dans le menu des applications. Plus tard, son bouton <strong>Mise à
jour</strong> installe les nouvelles versions.</p>
</div>
{paquet("Spectro Ekos", GITHUB_EKOS, "spectro-ekos_all.deb",
        "Fente, guidage sur la fente et spectres, dans une fenêtre branchée sur KStars et Ekos.", "ekos.html")}
{paquet("SpectroLab", GITHUB_LAB, "spectrolab_all.deb",
        "Traitement des poses de la nuit, jusqu'aux spectres étalonnés.", "spectrolab.html")}
{paquet("SpectroBox", GITHUB, "spectrobox_all.deb",
        "L'appli du boîtier, pour l'essayer ou s'en servir sur un PC. Pour le Raspberry Pi, il faut préparer la "
        "carte SD.", "installer.html")}"""

EKOS = f"""<div class="panneau">
<h1>Module Ekos : Spectro Ekos</h1>
<p>Vous pilotez déjà votre télescope avec <a href="https://kstars.kde.org/fr/">KStars et Ekos</a> sur un PC ?
<strong>Spectro Ekos</strong> reprend la spectroscopie de SpectroBox dans une fenêtre à part, branchée sur Ekos.
Ekos et Spectro Ekos se partagent la même monture et les mêmes caméras.</p>
<p>Rien à lancer avant : à l'ouverture, Spectro Ekos démarre lui-même KStars et Ekos, cachés en arrière-plan,
puis se connecte. Les boutons sont gros, comme sur l'écran tactile de SpectroBox : on s'en sert au doigt,
avec des gants, la nuit.</p>
<div class="vues">{figure("ekos-guidage.png", "L'étoile tenue sur la fente, avec l'écart au fil du temps")}</div>
<p class="centre"><a class="bouton" href="{GITHUB_EKOS}/releases/latest/download/spectro-ekos_all.deb">Télécharger (.deb)</a>
<a class="bouton" href="{GITHUB_EKOS}">Voir le code sur GitHub</a></p>
</div>
<div class="panneau">
<h2>Ce qu'il fait</h2>
<table class="fonctions">
<tr><td class="symbole">◆</td><td><strong>KStars et Ekos démarrés tout seuls</strong> : à l'ouverture, KStars est
lancé caché, sans fenêtre, Ekos démarre avec le dernier profil utilisé et Spectro Ekos se connecte à ses appareils.
S'il manque, KStars est téléchargé et installé avec Ekos et les pilotes INDI (mot de passe demandé une fois).
Le bouton <strong>MONTRER KSTARS</strong> le met à l'écran pour créer ou changer un profil.</td></tr>
<tr><td class="symbole">◆</td><td><strong>De gros boutons</strong> : 44 pixels de haut, texte lisible à bout de
bras, boutons de marche en vert et d'arrêt en rouge.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Deux caméras</strong> : une pour la fente et le guidage, une pour le
spectre.</td></tr>
<tr><td class="symbole">◆</td><td><strong>La cible</strong> est cherchée dans KStars par son nom (Véga, M 57…), puis
la monture y va. Jamais de synchronisation de la monture.</td></tr>
<tr><td class="symbole">◆</td><td><strong>La fente</strong> est trouvée toute seule sur l'image, ou placée en deux
clics.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Le guidage sur la fente</strong> : l'étoile est mesurée sur ce qui dépasse de
chaque côté de la fente, et tenue dessus pendant les poses.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Le spectre</strong> : série de poses qui attendent que l'étoile soit sur la
fente, image empilée, extraction.</td></tr>
<tr><td class="symbole">◆</td><td><strong>L'étalonnage en longueur d'onde</strong> en cliquant sur des raies connues
(hydrogène, néon…), puis enregistrement en .dat et en FITS.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Un simulateur</strong> : une fausse monture et deux fausses caméras pour
essayer sans matériel, sans toucher à Ekos.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Mises à jour par Internet</strong> : au démarrage, Spectro Ekos regarde s'il
existe une version plus récente, et le bouton Mise à jour l'installe.</td></tr>
</table>
</div>
<div class="panneau">
<h2>Captures d'écran</h2>
<p>Guidage et spectre pris avec le simulateur ; l'onglet Connexion montre une vraie monture GotoAndrivet
(Teensy, pilote OnStep) branchée sur Ekos. Cliquez sur une image pour l'agrandir.</p>
<div class="vues">
{figure("ekos-connexion.png", "KStars et Ekos démarrés tout seuls, cachés, et la monture connectée")}
{figure("ekos-spectre.png", "Le spectre de Véga étalonné sur les raies de l'hydrogène")}
</div>
</div>
<div class="panneau document">
<h2>Installer</h2>
<div class="alerte warning">
<p class="titre-alerte">Pas encore essayé sur le ciel</p>
<p>Spectro Ekos a été essayé avec son simulateur et branché sur une vraie monture, mais pas encore sous le ciel
avec de vraies caméras.</p>
</div>
<p>Sur Ubuntu 24.04 ou plus récent, Debian 13 ou plus récent, téléchargez le paquet :</p>
<p class="centre"><a class="bouton" href="{GITHUB_EKOS}/releases/latest/download/spectro-ekos_all.deb">Télécharger Spectro Ekos (.deb)</a></p>
<p>puis, dans le dossier du téléchargement :</p>
<pre><code>sudo apt install ./spectro-ekos_all.deb</code></pre>
<p>Spectro Ekos est alors dans le menu des applications.</p>
<h3>Sans le .deb</h3>
<p>Il faut un PC sous Linux et un Python 3 récent (essayé avec Python 3.14). KStars, Ekos et INDI sont installés
par Spectro Ekos s'ils manquent : dépôt INDI sur Ubuntu, sinon paquets de la distribution, sinon Flatpak.</p>
<pre><code>git clone {GITHUB_EKOS}.git
cd spectro-ekos
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python main.py</code></pre>
<p>Pour l'avoir dans le menu des applications : <code>./installer_lanceur.sh</code>.</p>
<p>Pour essayer sans matériel : onglet <strong>Connexion</strong>, bouton <strong>Essayer avec le
simulateur</strong>.</p>
<p class="source">Le déroulé d'une soirée est dans le <a href="{GITHUB_EKOS}#readme">README sur GitHub</a>.</p>
</div>"""

LAB = f"""<div class="panneau">
<h1>SpectroLab : traiter ses spectres</h1>
<p>La nuit est finie, les poses sont sur le disque. <strong>SpectroLab</strong> en fait des spectres étalonnés,
sur un PC sous Linux : on ouvre le dossier de la nuit, on vérifie le rangement, on appuie sur
<strong>TRAITER</strong>.</p>
<p>Il sert aux spectrographes à fente (Star'Ex, LHIRES, Alpy, LISA…) et aux spectrographes échelle (eShel).</p>
<div class="vues">{figure("spectrolab-spectre.png", "NGC 40, nébuleuse planétaire, au Star'Ex : raies en émission")}</div>
<p class="centre"><a class="bouton" href="{GITHUB_LAB}/releases/latest/download/spectrolab_all.deb">Télécharger (.deb)</a>
<a class="bouton" href="{GITHUB_LAB}">Voir le code sur GitHub</a></p>
</div>
<div class="panneau">
<h2>Ce qu'il fait</h2>
<table class="fonctions">
<tr><td class="symbole">◆</td><td><strong>Les poses rangées toutes seules</strong> dans des tuiles de couleur :
offsets, noirs, flats, lampes, objets. Le rangement lit l'en-tête, le nom du fichier, puis l'image elle-même :
une pose notée « Flat » qui montre des raies va avec les lampes.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Fente longue</strong> : trace de l'étoile suivie, inclinaison des raies
corrigée, fond de ciel retiré, poses empilées avec rejet des rayons cosmiques.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Étalonnage sans lampe</strong> : sur les raies de l'hydrogène d'une étoile
chaude de la nuit, puis les autres objets sont recalés sur les bandes de l'oxygène de l'air. Avec une lampe néon,
l'étalonnage se fait sur la lampe.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Échelle</strong> : ordres suivis sur le tungstène, numéros d'ordre et
étalonnage sur la lampe thorium-argon trouvés tout seuls, puis raccord des ordres en un seul spectre.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Réponse de l'instrument</strong> tirée d'une étoile de référence, et
correction héliocentrique calculée.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Combiner</strong> : plusieurs spectres dans des cases de couleur (autre nuit,
autre réglage du réseau), chacun avec son poids, puis raccord, moyenne ou somme. Chaque spectre est d'abord corrigé
du mouvement de la Terre : les raies de nuits différentes tombent au même endroit.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Raies connues</strong> marquées sur le spectre (hydrogène, hélium, métaux,
nébuleuses…) et bande de couleur sous la courbe.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Enregistrement</strong> en FITS 1D et en texte à deux colonnes.</td></tr>
<tr><td class="symbole">◆</td><td><strong>Mises à jour par Internet</strong> : au démarrage, SpectroLab regarde s'il
existe une version plus récente, et le bouton Mise à jour l'installe.</td></tr>
</table>
</div>
<div class="panneau">
<h2>Captures d'écran</h2>
<p>Prises sur de vraies poses : une nuit au Star'Ex et une nuit à l'eShel. Cliquez sur une image pour
l'agrandir.</p>
<div class="vues">
{figure("spectrolab-poses.png", "Les poses de la nuit rangées dans les tuiles de couleur")}
{figure("spectrolab-etalonnage.png", "Étalonnage sur les raies de l'hydrogène de 11 Peg : 0,16 Å d'écart moyen")}
{figure("spectrolab-echelle.png", "16 Cyg à l'eShel : 31 ordres raccordés, de 3945 à 8094 Å")}
{figure("spectrolab-combiner.png", "Deux spectres combinés : cases rouge et verte, résultat en noir")}
</div>
</div>
<div class="panneau document">
<h2>Installer</h2>
<div class="alerte warning">
<p class="titre-alerte">À savoir</p>
<p>Essayé sur de vraies poses Star'Ex et eShel. L'étalonnage sur lampe néon n'a été essayé que sur des poses
simulées.</p>
</div>
<p>Sur Ubuntu 24.04 ou plus récent, Debian 13 ou plus récent, téléchargez le paquet :</p>
<p class="centre"><a class="bouton" href="{GITHUB_LAB}/releases/latest/download/spectrolab_all.deb">Télécharger SpectroLab (.deb)</a></p>
<p>puis, dans le dossier du téléchargement :</p>
<pre><code>sudo apt install ./spectrolab_all.deb</code></pre>
<p>SpectroLab est alors dans le menu des applications.</p>
<h3>Sans le .deb</h3>
<p>Il faut un PC sous Linux et un Python 3 récent (essayé avec Python 3.14).</p>
<pre><code>git clone {GITHUB_LAB}.git
cd spectrolab
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python -I main.py</code></pre>
<p>Pour l'avoir dans le menu des applications : <code>./installer_lanceur.sh venv/bin/python</code>.</p>
<p class="source">Le détail du traitement est dans le <a href="{GITHUB_LAB}#readme">README sur GitHub</a>.</p>
</div>"""

ICONE = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">
<rect width="64" height="64" rx="6" fill="#000033" stroke="none"/>
<path d="M6 34 L24 30" stroke="#ffffff"/>
<path d="M32 12 L46 46 L18 46 Z" stroke="#c0c0c0"/>
<path d="M38 33 L58 24" stroke="#ff3030"/>
<path d="M38 35 L58 31" stroke="#ffcc00"/>
<path d="M38 37 L58 38" stroke="#30d030"/>
<path d="M38 39 L58 45" stroke="#3080ff"/>
</svg>
"""


def main():
    (SORTIE / "statique").mkdir(parents=True, exist_ok=True)
    (SORTIE / "statique" / "icone.svg").write_text(ICONE, encoding="utf-8")
    for actif, titre, contenu in (("index.html", "Accueil", ACCUEIL), ("captures.html", "Captures d'écran", CAPTURES),
                                  ("telecharger.html", "Télécharger", TELECHARGER),
                                  ("installer.html", "Installer", INSTALLER), ("ekos.html", "Module Ekos", EKOS),
                                  ("spectrolab.html", "SpectroLab", LAB)):
        (SORTIE / actif).write_text(page(actif, titre, contenu), encoding="utf-8")
    plan = "\n".join(f"  <url><loc>{SITE}/{a}</loc></url>" for a, _ in MENU)
    (SORTIE / "sitemap.xml").write_text('<?xml version="1.0" encoding="UTF-8"?>\n'
                                        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                                        f"{plan}\n</urlset>\n", encoding="utf-8")
    print(f"Site écrit dans {SORTIE}")


if __name__ == "__main__":
    main()
