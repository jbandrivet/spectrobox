# SpectroBox

Un boîtier de spectroscopie astronomique sur Raspberry Pi. L'appli **AstroBox** s'affiche en plein écran sur l'écran tactile de la Pi. Elle pilote le télescope, les caméras et le spectroscope par INDI.

**Site du projet : https://jbandrivet.github.io/spectrobox/**

![SpectroBox en mode clair, onglet Autoguidage](docs/images/autoguidage-gris.png)

## Ce qu'elle fait

- **Trois disciplines** : spectro, astrophoto, photométrie (exoplanètes, étoiles variables). Bouton dans le bandeau du haut pour en changer : l'appli redémarre dans la discipline choisie et la garde. En astrophoto et en photométrie, LANCER pointe l'objet et le met au centre du champ (avec la caméra principale s'il n'y a ni viseur ni caméra de guidage), sans fente ni guidage.
- **Matériel par INDI** : monture, caméra du viseur, caméra de guidage, caméra du spectre, focuseur, dôme. Les caméras ZWO sont reconnues par leur nom de modèle. Le serveur INDI démarre tout seul : il suffit d'appuyer sur **CONNECTER**. **Profils du matériel** (onglet Matériel) : un profil garde les lignes cochées, les pilotes et les appareils ; le choisir relance le serveur avec les bons pilotes et connecte tout. Nouveau, Enregistrer, Renommer, Supprimer, noms tapés sur un clavier à l'écran. Case « Connecter tout seul au démarrage » : la connexion attend que la SpectroBox ait fini de démarrer (machine au calme) ; si une connexion automatique ne s'est pas finie (la machine a redémarré pendant la connexion), la suivante ne se fait pas toute seule.
- **Écran tactile** : gros boutons, listes à lignes hautes, champs à chiffres avec des boutons − et + pour le doigt. LANCER en vert et ARRÊT en rouge (tout en rouge la nuit).
- **Viseur facultatif** : sans caméra de viseur (case VISEUR décochée dans l'onglet Matériel), la reconnaissance du champ et la détection de la fente se font sur la caméra de guidage.
- **Catalogues** (les mêmes que la carte du ciel de GotoAndrivet) : cibles conseillées pour la spectro, Système solaire (Lune et planètes, position calculée au moment du GoTo, sans Internet ; pas le Soleil), 567 étoiles qui ont un nom, Messier, NGC (1 670), IC (208) et Caldwell jusqu'à la magnitude 12. Bouton « N° » : taper le numéro NGC, IC, Messier ou Caldwell au doigt. **Cibles sur mesure** : bouton « Sur mesure » (ou toucher AD / DEC), coordonnées J2000 tapées au doigt, cible rangée dans « Mes cibles ».
- **Fente** : détection automatique de la fente sur l'image du viseur, puis centrage et guidage de l'étoile sur la fente.
- **Spectre** : profil 1D sur une zone choisie, étalonnage en longueur d'onde en cliquant sur des raies connues, soustraction d'un dark, empilement de poses, export CSV et FITS.
- **Mise au point** : à la main ou automatique (courbe en V).
- **Dôme** : rotation qui suit le télescope, ouverture et fermeture du cimier.
- **Lampes** de calibration (néon) et de flat (halogène).
- **Deux affichages** : gris le jour, entièrement rouge la nuit pour garder la vision nocturne (bouton « Mode »).
- **Mises à jour par Internet** : un bouton suffit, plus besoin de sortir la carte SD.
- **Sans fil** : la Pi crée son propre réseau Wi-Fi « SpectroBox-WiFi ». On voit et on commande son écran depuis le navigateur d'une tablette ou d'un PC : http://10.42.0.1:8080.

![Le même écran en mode nuit](docs/images/autoguidage-rouge.png)

> [!WARNING]
> **Pas encore essayé sous le ciel.** Depuis la version 1.3.0, en « Matériel réel », l'appli lit les images des caméras : GoTo puis reconnaissance du champ, recherche de la fente, étalonnage du guidage, étoile mise sur la fente et gardée dessus, poses du spectre, photos et photométrie. Tout cela a été essayé avec un simulateur INDI (une monture et deux caméras), pas encore avec une vraie caméra sur le ciel.
>
> L'étalonnage du guidage se fait une fois, sur une étoile loin de la fente, puis il est gardé (bouton **Refaire** dans GUIDAGE). La monture n'est synchronisée que si la reconnaissance du champ a réussi et que l'écart fait moins de 10°. Une monture parquée doit d'abord être déparquée (bouton **Déparquer**). Avant chaque GoTo, la monture est mise à l'heure de la Pi, si cette heure a été vérifiée par Internet. Le bouton **ARRÊT** arrête la monture et les poses en cours.
>
> Les lampes de calibration ne sont pas encore reliées aux pilotes Shelyak.
>
> Le mode Simulation fonctionne entièrement. La connexion INDI d'une vraie caméra ZWO ASI178MM et d'une vraie monture OnStep a été essayée et marche.

## Essayer sur un PC

Sur Ubuntu 24.04 ou plus récent, Debian 13 ou plus récent : télécharger
**[spectrobox_all.deb](https://github.com/jbandrivet/spectrobox/releases/latest/download/spectrobox_all.deb)**,
puis, dans le dossier du téléchargement :

```bash
sudo apt install ./spectrobox_all.deb
```

SpectroBox est alors dans le menu des applications, et le bouton **Mise à jour** installe les versions suivantes.
Le .deb est fait pour un PC : sur le Raspberry Pi, on prépare la [carte SD](#fabriquer-la-carte-sd).

### Sans le .deb

Il faut un Python 3 récent (essayé avec Python 3.13 et 3.14).

```bash
git clone https://github.com/jbandrivet/spectrobox.git
cd spectrobox
python3 -m venv venv
venv/bin/pip install PyQt6 pyqtgraph numpy scipy astropy astroquery scikit-image opencv-python-headless
venv/bin/python main.py
```

L'appli s'ouvre en plein écran. Cliquez sur **MATÉRIEL RÉEL** pour passer en **MODE SIMULATION**, puis sur **LANCER**.

Raccourcis clavier :

| Touche | Action |
|---|---|
| Échap | tout arrêter |
| Ctrl+G | lancer la séquence |
| Ctrl+F | mise au point automatique |
| F11 | plein écran ou fenêtre |

Pour piloter du vrai matériel, il faut aussi INDI (`indiserver` et les pilotes de votre matériel). Avec `solve-field` (Astrometry.net) installé, l'appli s'en sert pour la reconnaissance du champ.

## Mettre à jour

Quand la SpectroBox est reliée à Internet, elle regarde au démarrage si une nouvelle version est publiée sur GitHub. Le bouton **Mise à jour** de la barre du haut l'annonce alors (« Mise à jour : v1.2.0 disponible »). On peut aussi cliquer dessus pour chercher soi-même.

- Rien ne s'installe sans qu'on le demande : une mise à jour ne coupe jamais une séance.
- Pendant une acquisition, l'installation est refusée.
- La nouvelle version est d'abord essayée à part. Si elle est abîmée ou ne se charge pas, rien n'est changé.
- L'ancienne version est gardée. Si la nouvelle plante deux démarrages de suite, la SpectroBox remet l'ancienne toute seule et le signale.
- Seuls les fichiers de l'appli sont remplacés : les réglages et les images restent.

### Linux aussi

Quand SpectroBox est à jour, le même bouton cherche les mises à jour de Linux (Raspberry Pi OS) et propose de les installer, puis de redémarrer si besoin.

- L'appli ne demande jamais de mot de passe (sur le terrain, il n'y a pas de clavier). Elle passe par une petite commande (`/usr/local/sbin/spectrobox-maj-systeme`) et une règle sudo qui permet de la lancer sans mot de passe, avec trois mots seulement : `version`, `verifier`, `installer`. Le compte n'a aucun autre droit de plus. Les cartes faites avec le script à partir de la version 1.2.0 l'ont déjà.
- Sur une carte plus ancienne, on l'active une seule fois depuis un PC du même réseau :

  ```bash
  ssh spectrobox@spectrobox.local
  sudo /opt/spectrobox-env/bin/python /home/spectrobox/mise_a_jour.py --activer-linux
  ```
- Jamais automatiquement, et refusé pendant une acquisition.
- Le détail de chaque mise à jour de Linux est dans `/var/log/spectrobox-maj-systeme.log`.

Pour avoir Internet, branchez la SpectroBox sur votre box avec un câble réseau : son Wi-Fi sert à s'y connecter depuis une tablette, pas à aller sur Internet.

Sur un PC où SpectroBox a été récupéré avec `git clone`, la mise à jour se fait avec `git pull`.

## Fabriquer la carte SD

Le script `build_and_flash_spectrobox.sh` prépare une carte SD complète pour Raspberry Pi 3 ou plus récent. Il part de Raspberry Pi OS Lite 64 bits, installe tout ce qu'il faut (INDI, PyQt6, Astropy…), puis écrit la carte.

Il faut un PC sous Linux avec `qemu-user-static` (pour faire tourner les programmes de la Pi sur le PC), une carte SD de 16 Go ou plus (l'image fait 10 Go), et l'image de Raspberry Pi OS Lite arm64.

```bash
sudo bash build_and_flash_spectrobox.sh ~/Téléchargements/2026-04-21-raspios-trixie-arm64-lite.img.xz
```

Au début, le script demande deux mots de passe : celui du compte `spectrobox` de la Pi et celui du Wi-Fi « SpectroBox-WiFi » (8 caractères au moins). On peut aussi les donner par les variables `SPECTROBOX_MDP` et `SPECTROBOX_WIFI_MDP`.

Autres réglages possibles :

| Variable | Rôle |
|---|---|
| `SD_DEV=/dev/sdX` | carte à écrire (sinon le script la cherche) |
| `ASSUME_YES=1` | ne pas demander de confirmation avant d'écrire |
| `REUTILISER_IMAGE=1` | garder l'image déjà préparée au lieu de repartir de zéro |

Comptez environ une heure de préparation, puis l'écriture de la carte. Le script refuse d'écrire sur le disque du PC ou sur celui qui porte ses propres fichiers. Il relit la carte après l'écriture.

> [!NOTE]
> L'écran de la Pi est visible sans mot de passe par toute personne connectée au Wi-Fi « SpectroBox-WiFi ». Choisissez un bon mot de passe Wi-Fi.

## Les fichiers

| Fichier | Contenu |
|---|---|
| `main.py` | point de départ de l'appli |
| `spectrobox_ui.py` | l'interface |
| `spectrobox_core.py` | INDI, traitements d'image, guidage, styles d'affichage |
| `catalogue.json` | catalogues d'objets et raies spectrales (refait par `outils/generer_catalogue.py` depuis les données de GotoAndrivet) |
| `zwo_native.py` | accès direct aux caméras ZWO (pas encore branché sur l'interface) |
| `mise_a_jour.py` | mise à jour par Internet depuis les versions publiées sur GitHub |
| `VERSION` | numéro de la version |
| `paquet/` | fabrication du .deb pour PC (programme en Rust) |
| `build_and_flash_spectrobox.sh` | fabrication de la carte SD |
| `test_spectrolab.py`, `test_dome_integration.py` | essais automatiques |

Lancer les essais :

```bash
QT_QPA_PLATFORM=offscreen venv/bin/python -m unittest test_spectrolab
```

## Publier une nouvelle version

Les SpectroBox ne reçoivent que les versions publiées (pas chaque modification du code) :

1. mettre le nouveau numéro dans `VERSION` (par exemple `1.2.0`) et l'envoyer sur GitHub ;
2. fabriquer le .deb et publier la version avec lui, la même étiquette précédée de `v`, et les nouveautés en quelques lignes :

```bash
mkdir -p dist && rustc -O paquet/faire_deb.rs -o dist/faire_deb && dist/faire_deb
gh release create v1.2.0 dist/*.deb --title "SpectroBox 1.2.0" --notes "- ce qui change, en mots simples"
```

Une SpectroBox refuse une version dont le fichier `VERSION` ne correspond pas à l'étiquette.

Pour ajouter un nouveau fichier à l'appli, écrire son nom dans un fichier `FICHIERS` à côté de `VERSION` (un nom par ligne), sinon la mise à jour ne le copie pas. Les SpectroBox en 1.2.2 ou avant ne lisent pas ce fichier : elles doivent d'abord passer en 1.3.0.

## Licence

SpectroBox est un logiciel libre sous licence [GNU GPL v3](LICENSE).

## Sources des catalogues

- Étoiles : Yale Bright Star Catalogue, 5e éd. (Hoffleit & Warren 1991), via CDS VizieR V/50 ; noms propres : Stellarium, culture du ciel « modern » (https://stellarium.org), licence CC BY-SA 4.0.
- Ciel profond : OpenNGC (Mattia Verga, https://github.com/mattiaverga/OpenNGC), licence CC BY-SA 4.0 ; noms français ajoutés.
- Lune et planètes : calculées par astropy (éphémérides intégrées).
