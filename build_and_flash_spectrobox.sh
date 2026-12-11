#!/usr/bin/env bash
# =============================================================================
# Script de Pré-installation et Écriture de SpectroBox sur Carte SD (/dev/sdb)
# =============================================================================
# Ce script pré-installe toutes les dépendances (PyQt6, INDI, Astropy...)
# directement dans l'image système arm64 en utilisant QEMU static chroot.
# Ensuite, il démonte la carte SD actuelle (/dev/sdb) et y flashe l'image prête.
# =============================================================================

set -euo pipefail

# Sous sudo/pkexec, $HOME vaut /root : on retrouve le dossier de l'utilisateur
REAL_UID="${PKEXEC_UID:-${SUDO_UID:-$(id -u)}}"
REAL_HOME="$(getent passwd "$REAL_UID" | cut -d: -f6)"
REAL_HOME="${REAL_HOME:-$HOME}"
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

IMAGE_XZ="${1:-$REAL_HOME/Téléchargements/2026-04-21-raspios-trixie-arm64-lite.img.xz}"
IMAGE_IMG="${2:-$REAL_HOME/Téléchargements/spectrobox-rpi.img}"
# Carte cible imposable : 3e argument ou variable SD_DEV (sinon détection)
SD_DEV="${3:-${SD_DEV:-}}"
# ASSUME_YES=1 : pas de question de confirmation
ASSUME_YES="${ASSUME_YES:-0}"
# REUTILISER_IMAGE=1 : garder l'image déjà construite (sinon on repart de l'image propre)
REUTILISER_IMAGE="${REUTILISER_IMAGE:-0}"
# Mots de passe : jamais écrits dans ce script. Donnés par variables ou demandés au lancement.
#   SPECTROBOX_MDP       : mot de passe du compte « spectrobox » de la Pi
#   SPECTROBOX_WIFI_MDP  : mot de passe du point d'accès Wi-Fi « SpectroBox-WiFi » (8 caractères au moins)
SPECTROBOX_MDP="${SPECTROBOX_MDP:-}"
SPECTROBOX_WIFI_MDP="${SPECTROBOX_WIFI_MDP:-}"
MNT_BOOT="/tmp/mnt_boot"
MNT_ROOT="/tmp/mnt_root"
export DEBIAN_FRONTEND=noninteractive

# 1. Vérification root
if [[ $EUID -ne 0 ]]; then
   echo "❌ Ce script doit être exécuté avec les privilèges root (sudo)."
   exit 1
fi

if [[ ! -f "$IMAGE_XZ" && ! ( "$REUTILISER_IMAGE" = 1 && -f "$IMAGE_IMG" ) ]]; then
    echo "❌ Image de base introuvable : $IMAGE_XZ"
    exit 1
fi

# 1a. Mots de passe de la future carte
demander_mdp() {   # $1 = nom de la variable, $2 = question
    local v1 v2
    if [[ ! -t 0 ]]; then
        echo "❌ Variable $1 vide et pas de terminal pour la demander."
        exit 1
    fi
    while true; do
        read -rsp "$2 : " v1; echo
        read -rsp "Encore une fois : " v2; echo
        [[ -n "$v1" && "$v1" == "$v2" ]] && break
        echo "Les deux saisies diffèrent ou sont vides, recommencez."
    done
    printf -v "$1" '%s' "$v1"
}
[[ -n "$SPECTROBOX_MDP" ]] || demander_mdp SPECTROBOX_MDP "Mot de passe du compte spectrobox de la Pi"
[[ -n "$SPECTROBOX_WIFI_MDP" ]] || demander_mdp SPECTROBOX_WIFI_MDP "Mot de passe du Wi-Fi SpectroBox-WiFi (8 caractères au moins)"
if (( ${#SPECTROBOX_WIFI_MDP} < 8 || ${#SPECTROBOX_WIFI_MDP} > 63 )); then
    echo "❌ Le mot de passe Wi-Fi doit faire de 8 à 63 caractères (règle du WPA2)."
    exit 1
fi
case "$SPECTROBOX_MDP$SPECTROBOX_WIFI_MDP" in
    *$'\n'*|*:*) echo "❌ Pas de retour à la ligne ni de « : » dans les mots de passe."; exit 1 ;;
esac

# 1b. Détection de la carte SD cible via le label bootfs
BOOT_PART=$(blkid -L bootfs 2>/dev/null | grep -v '^/dev/loop' | head -n1 || true)
if [[ -n "$SD_DEV" ]]; then
    echo "[INFO] Carte SD imposée : $SD_DEV"
elif [[ -n "$BOOT_PART" && -b "$BOOT_PART" ]]; then
    SD_DEV="/dev/$(lsblk -no PKNAME "$BOOT_PART" | head -n1)"
    echo "[INFO] Carte SD détectée via la partition bootfs ($BOOT_PART) : $SD_DEV"
elif [ -b /dev/sdb1 ] && [ -b /dev/sdb2 ]; then
    SD_DEV="/dev/sdb"
    echo "[INFO] Carte SD détectée par défaut : $SD_DEV"
elif [ -b /dev/sda1 ] && [ -b /dev/sda2 ]; then
    SD_DEV="/dev/sda"
    echo "[INFO] Carte SD détectée par défaut : $SD_DEV"
else
    echo "[ERREUR] Impossible de détecter automatiquement la carte SD."
    echo -n "Veuillez spécifier le périphérique cible (ex: /dev/sdb) : "
    read -r SD_DEV
fi

if [[ -z "$SD_DEV" || ! -b "$SD_DEV" || "$(lsblk -dno TYPE "$SD_DEV")" != "disk" ]]; then
    echo "❌ Périphérique cible invalide (il faut le disque entier, ex. /dev/sdb) : $SD_DEV"
    exit 1
fi

# Garde-fous : jamais le disque du système, ni celui qui porte ce script
SYS_DISK="/dev/$(lsblk -no PKNAME "$(findmnt -no SOURCE /)" | head -n1)"
SRC_DISK="/dev/$(lsblk -no PKNAME "$(findmnt -no SOURCE --target "$SRC_DIR")" 2>/dev/null | head -n1)"
if [[ "$SD_DEV" == "$SYS_DISK" || "$SD_DEV" == "$SRC_DISK" ]]; then
    echo "❌ $SD_DEV porte le système ou les fichiers SpectroBox : refus."
    exit 1
fi
SD_SIZE=$(blockdev --getsize64 "$SD_DEV")
if (( SD_SIZE < 11000000000 || SD_SIZE > 300000000000 )); then
    echo "❌ Taille inattendue pour une carte SD ($((SD_SIZE/1000000000)) Go) : refus."
    exit 1
fi
lsblk -o NAME,SIZE,MODEL,TRAN,LABEL "$SD_DEV"

echo "⚠️ ATTENTION : La carte SD cible détectée est $SD_DEV."
echo "Toutes les données sur $SD_DEV (et ses partitions) vont être ÉCRASÉES au moment du flash."
if [[ "$ASSUME_YES" = 1 ]]; then
    CONFIRM=o
else
    echo -n "Êtes-vous sûr de vouloir continuer ? (o/n) : "
    read -r CONFIRM
fi
if [[ "$CONFIRM" != "o" && "$CONFIRM" != "O" && "$CONFIRM" != "y" && "$CONFIRM" != "Y" ]]; then
    echo "❌ Opération annulée par l'utilisateur."
    exit 1
fi

# 2. Decompress (toujours depuis l'image propre : une image déjà modifiée
#    garderait les réglages et fichiers des constructions précédentes)
if [[ "$REUTILISER_IMAGE" = 1 && -f "$IMAGE_IMG" ]]; then
    echo "=== 1/7 Réutilisation de l'image existante $IMAGE_IMG ==="
else
    echo "=== 1/7 Extraction de l'image de base propre ==="
    rm -f "$IMAGE_IMG"
    xz -d -T0 -c "$IMAGE_XZ" > "$IMAGE_IMG"
fi

# 2.5 Agrandissement de l'image disque si nécessaire
IMG_SIZE=$(stat -c%s "$IMAGE_IMG")
if [ "$IMG_SIZE" -lt 10737418240 ]; then
    echo "=== 1.5/7 Agrandissement de l'image disque à 10 Go... ==="
    truncate -s 10G "$IMAGE_IMG"
    echo "✅ Image disque agrandie."
fi

# 3. Mount loop
echo "=== 2/7 Montage de l'image disque en loopback ==="
LOOP_DEV=$(losetup -P -f --show "$IMAGE_IMG")
echo "ℹ️ Périphérique loopback associé : $LOOP_DEV"
sleep 2

PART_BOOT="${LOOP_DEV}p1"
PART_ROOT="${LOOP_DEV}p2"

# Agrandir la partition 2 pour utiliser tout l'espace disponible
echo "⚙️ Redimensionnement de la partition 2 dans l'image..."
parted -s "$LOOP_DEV" resizepart 2 100%
sleep 1
partx -u "$LOOP_DEV" || true

# Redimensionner le système de fichiers ext4 de la partition 2
echo "⚙️ Redimensionnement du système de fichiers ext4..."
e2fsck -f -y "$PART_ROOT" || true
resize2fs "$PART_ROOT"

mkdir -p "$MNT_BOOT" "$MNT_ROOT"
mount "$PART_BOOT" "$MNT_BOOT"
mount "$PART_ROOT" "$MNT_ROOT"

# Nettoyage automatique en sortie
# Arrête les processus encore lancés dans le chroot (dbus, gpg-agent...)
kill_chroot_procs() {
    local root pid
    root="$(readlink -f "$MNT_ROOT")"
    for pid in $(ls /proc | grep -E '^[0-9]+$'); do
        if [[ "$(readlink "/proc/$pid/root" 2>/dev/null)" == "$root" ]]; then
            kill -9 "$pid" 2>/dev/null || true
        fi
    done
}

UMOUNT_OK=1
cleanup() {
    echo "=== Démontage et libération des ressources ==="
    kill_chroot_procs
    sleep 1
    sync
    for m in "$MNT_ROOT/run" "$MNT_ROOT/proc" "$MNT_ROOT/sys" "$MNT_ROOT/dev/pts" "$MNT_ROOT/dev"; do
        mountpoint -q "$m" && { umount "$m" || umount -l "$m"; }
    done
    if mountpoint -q "$MNT_BOOT"; then umount "$MNT_BOOT" || UMOUNT_OK=0; fi
    if mountpoint -q "$MNT_ROOT"; then umount "$MNT_ROOT" || UMOUNT_OK=0; fi
    losetup -d "$LOOP_DEV" || true
    rmdir "$MNT_BOOT" "$MNT_ROOT" 2>/dev/null || true
}
trap cleanup EXIT

# 4. Configuration QEMU static
echo "=== 3/7 Liaison de l'émulation aarch64 (chroot) ==="
# cp /usr/bin/qemu-aarch64-static "$MNT_ROOT/usr/bin/"
mount --bind /dev "$MNT_ROOT/dev"
mount --bind /dev/pts "$MNT_ROOT/dev/pts"
mount --bind /sys "$MNT_ROOT/sys"
mount --bind /proc "$MNT_ROOT/proc"
mount --bind /run "$MNT_ROOT/run"
# DNS temporaire pour apt : on garde l'original pour le remettre à la fin
# (le resolv.conf du PC pointe sur 127.0.0.53, inutilisable sur la Pi)
cp -a "$MNT_ROOT/etc/resolv.conf" "$MNT_ROOT/etc/resolv.conf.spectrobox-orig" 2>/dev/null || true
rm -f "$MNT_ROOT/etc/resolv.conf"
if grep -q '^nameserver 127\.' /etc/resolv.conf && [ -f /run/systemd/resolve/resolv.conf ]; then
    cp /run/systemd/resolve/resolv.conf "$MNT_ROOT/etc/resolv.conf"
else
    cp /etc/resolv.conf "$MNT_ROOT/etc/resolv.conf"
fi
# Interdit le démarrage des services pendant l'installation dans le chroot
printf '#!/bin/sh\nexit 101\n' > "$MNT_ROOT/usr/sbin/policy-rc.d"
chmod +x "$MNT_ROOT/usr/sbin/policy-rc.d"

# 5. Installer dépendances (chroot arm64)
echo "=== 4/7 Pré-installation des dépendances et services réseau (chroot arm64)... ==="
chroot "$MNT_ROOT" /bin/bash -c "
    set -e
    export DEBIAN_FRONTEND=noninteractive
    dpkg --configure -a
    apt-get update
    apt-get install -y -o Dpkg::Options::=--force-confold \
        xserver-xorg \
        xinit \
        unclutter \
        python3-venv \
        python3-pip \
        python3-pyqt6 \
        python3-numpy \
        python3-scipy \
        python3-astropy \
        python3-pyqtgraph \
        python3-serial \
        python3-gpiozero \
        indi-bin \
        indi-asi \
        indi-playerone \
        git \
        wget \
        python3-astroquery \
        x11vnc \
        novnc \
        websockify \
        network-manager \
        dnsmasq-base \
        avahi-daemon \
        rfkill \
        iptables \
        raspi-config \
        xserver-xorg-legacy \
        x11-xserver-utils \
        astrometry.net \
        astrometry-data-tycho2 \
        astrometry-data-2mass-06 \
        astrometry-data-2mass-05 \
        python3-skimage \
        systemd-timesyncd
    apt-get clean
    python3 -m venv --system-site-packages /opt/spectrobox-env
    /opt/spectrobox-env/bin/pip install --no-cache-dir --no-deps twirl zwoasi
    /opt/spectrobox-env/bin/python -c 'import zwoasi, twirl; print(\"twirl + zwoasi OK\")'
    /opt/spectrobox-env/bin/python -c 'import PyQt6.QtWidgets, pyqtgraph, astropy, scipy, skimage, astroquery; print(\"modules Python OK\")'
    systemctl enable systemd-timesyncd || true
    systemctl enable NetworkManager
    systemctl enable avahi-daemon
    if [ -f /etc/NetworkManager/NetworkManager.conf ]; then
        sed -i 's/managed=false/managed=true/g' /etc/NetworkManager/NetworkManager.conf
    fi
    # Configuration permanente du domaine réglementaire WiFi (France)
    raspi-config nonint do_wifi_country FR
    # Configuration de la timezone locale (Europe/Paris)
    ln -sf /usr/share/zoneinfo/Europe/Paris /etc/localtime
    echo "Europe/Paris" > /etc/timezone
    # Désactive l'assistant de configuration utilisateur au premier démarrage
    systemctl mask userconfig.service
    # Désactive cloud-init pour accélérer et sécuriser le démarrage
    mkdir -p /etc/cloud && touch /etc/cloud/cloud-init.disabled
    # Active getty@tty1 pour l'autologin (car court-circuité par le masquage de userconfig.service)
    systemctl enable getty@tty1.service
    # Active le serveur SSH
    systemctl enable ssh || systemctl enable sshd
    # Permet à n'importe quel utilisateur de démarrer le serveur X (Xorg rootless)
    echo 'allowed_users=anybody' > /etc/X11/Xwrapper.config
"

# 6. Configuration Kiosk, Utilisateur et Réseau pré-configuré
echo "=== 5/7 Configuration utilisateur, Kiosk, réseau et client web... ==="
chroot "$MNT_ROOT" /bin/bash -c "
    if ! id -u spectrobox >/dev/null 2>&1; then
        useradd -m -s /bin/bash spectrobox
        usermod -aG sudo,video,dialout,plugdev,input spectrobox
    fi
"
# Mot de passe passé par l'entrée standard : il n'apparaît ni dans la ligne de commande ni dans ce script
printf 'spectrobox:%s\n' "$SPECTROBOX_MDP" | chroot "$MNT_ROOT" chpasswd

# Configuration du nom d'hôte (Hostname)
echo "spectrobox" > "$MNT_ROOT/etc/hostname"
sed -i 's/raspberrypi/spectrobox/g' "$MNT_ROOT/etc/hosts"

# Copie des fichiers Python et de configuration
for f in spectrobox_core.py spectrobox_ui.py main.py mise_a_jour.py catalogue.json zwo_native.py VERSION; do
    cp "$SRC_DIR/$f" "$MNT_ROOT/home/spectrobox/$f"
done
chmod 644 "$MNT_ROOT"/home/spectrobox/*.py "$MNT_ROOT/home/spectrobox/catalogue.json"

# Mises à jour de Linux depuis l'appli : commande apt-get + règle sudo limitée à ses trois mots
# (le texte vient de mise_a_jour.py, comme quand l'appli les installe elle-même)
python3 - "$SRC_DIR" "$MNT_ROOT" << 'EOF'
import sys
sys.path.insert(0, sys.argv[1])
import mise_a_jour as m
racine = sys.argv[2]
open(racine + m.COMMANDE_SYSTEME, "w", encoding="utf-8").write(m.SCRIPT_SYSTEME)
open(racine + m.REGLE_SUDO, "w", encoding="utf-8").write(m.regle_sudo("spectrobox"))
EOF
chown root:root "$MNT_ROOT/usr/local/sbin/spectrobox-maj-systeme" "$MNT_ROOT/etc/sudoers.d/spectrobox-maj-systeme"
chmod 755 "$MNT_ROOT/usr/local/sbin/spectrobox-maj-systeme"
chmod 440 "$MNT_ROOT/etc/sudoers.d/spectrobox-maj-systeme"
chroot "$MNT_ROOT" visudo -cqf /etc/sudoers.d/spectrobox-maj-systeme \
    || { echo "❌ Règle sudo des mises à jour de Linux refusée par visudo"; exit 1; }

# Autologin getty@tty1
mkdir -p "$MNT_ROOT/etc/systemd/system/getty@tty1.service.d"
cat << 'EOF' > "$MNT_ROOT/etc/systemd/system/getty@tty1.service.d/autologin.conf"
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin spectrobox --noclear %I $TERM
EOF

# .bash_profile pour startx
cat << 'EOF' > "$MNT_ROOT/home/spectrobox/.bash_profile"
if [ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
    exec startx
fi
EOF

# .xinitrc mode Kiosk
cat << 'EOF' > "$MNT_ROOT/home/spectrobox/.xinitrc"
#!/bin/sh
xset s off
xset -dpms
xset s noblank
unclutter -idle 2 -root &
exec /opt/spectrobox-env/bin/python /home/spectrobox/main.py
EOF

# Écriture de la configuration du réseau (Hotspot Wi-Fi & Ethernet)
mkdir -p "$MNT_ROOT/etc/NetworkManager/system-connections"

# Profil Wi-Fi Hotspot (SSID: SpectroBox-WiFi, WPA2 : mot de passe SPECTROBOX_WIFI_MDP)
WIFI_PROFIL="$MNT_ROOT/etc/NetworkManager/system-connections/SpectroBox-WiFi.nmconnection"
( umask 077; cat << 'EOF' > "$WIFI_PROFIL"
[connection]
id=SpectroBox-WiFi
uuid=3a8a9a4b-84b2-4d2d-947b-1cb8f1e6b8f1
type=wifi
interface-name=wlan0
autoconnect=true

[wifi]
mode=ap
ssid=SpectroBox-WiFi
powersave=2
band=bg
channel=6

[wifi-security]
key-mgmt=wpa-psk
EOF
printf 'psk=%s\n\n' "$SPECTROBOX_WIFI_MDP" >> "$WIFI_PROFIL"
cat << 'EOF' >> "$WIFI_PROFIL"
[ipv4]
method=shared

[ipv6]
method=ignore
EOF
)

# S'assurer que le cmdline.txt est sur une seule ligne et configurer consoleblank/regdom
if [ -f "$MNT_BOOT/cmdline.txt" ]; then
    echo "⚙️ Configuration de consoleblank et regdom dans cmdline.txt..."
    tr -d '\r\n' < "$MNT_BOOT/cmdline.txt" > "$MNT_BOOT/cmdline.tmp"
    mv "$MNT_BOOT/cmdline.tmp" "$MNT_BOOT/cmdline.txt"
    sed -i 's/[[:space:]]*$//' "$MNT_BOOT/cmdline.txt"
    if ! grep -q "consoleblank=0" "$MNT_BOOT/cmdline.txt"; then
        echo -n " consoleblank=0" >> "$MNT_BOOT/cmdline.txt"
    fi
    if ! grep -q "cfg80211.ieee80211_regdom" "$MNT_BOOT/cmdline.txt"; then
        echo -n " cfg80211.ieee80211_regdom=FR" >> "$MNT_BOOT/cmdline.txt"
    fi
    echo "" >> "$MNT_BOOT/cmdline.txt"
fi

# Profil Ethernet (DHCP avec fallback Link-Local automatique)
cat << 'EOF' > "$MNT_ROOT/etc/NetworkManager/system-connections/SpectroBox-Ethernet.nmconnection"
[connection]
id=SpectroBox-Ethernet
uuid=5f3d8a9a-4b2d-947b-1cb8-123456789abc
type=ethernet
autoconnect=true

[ethernet]

[ipv4]
method=auto
link-local=2

[ipv6]
method=ignore
EOF

# Service systemd pour débloquer le Wi-Fi (rfkill) au démarrage
cat << 'EOF' > "$MNT_ROOT/etc/systemd/system/spectrobox-wifi-unblock.service"
[Unit]
Description=Unblock Wi-Fi on boot for SpectroBox
Before=NetworkManager.service
DefaultDependencies=no

[Service]
Type=oneshot
ExecStart=/usr/sbin/rfkill unblock wifi
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF

# Service systemd pour le serveur VNC
cat << 'EOF' > "$MNT_ROOT/etc/systemd/system/spectrobox-vnc.service"
[Unit]
Description=SpectroBox VNC Server
After=display-manager.service getty@tty1.service

[Service]
Type=simple
User=spectrobox
WorkingDirectory=/home/spectrobox
Environment=DISPLAY=:0
ExecStart=/usr/bin/x11vnc -forever -shared -nopw -display :0 -rfbport 5900
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Service systemd pour le proxy noVNC / websockify
cat << 'EOF' > "$MNT_ROOT/etc/systemd/system/spectrobox-novnc.service"
[Unit]
Description=SpectroBox noVNC Web Server
After=spectrobox-vnc.service

[Service]
Type=simple
User=spectrobox
WorkingDirectory=/usr/share/novnc
ExecStart=/usr/bin/websockify --web /usr/share/novnc 8080 localhost:5900
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Client Web transparent (sans menu VNC)
cat << 'EOF' > "$MNT_ROOT/usr/share/novnc/index.html"
<!DOCTYPE html>
<html lang="fr">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>SpectroBox</title>
    <style>
        html, body {
            margin: 0;
            padding: 0;
            background-color: #0b0f19;
            overflow: hidden;
            width: 100%;
            height: 100%;
            display: flex;
            justify-content: center;
            align-items: center;
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            color: #ffffff;
        }
        #screen {
            width: 100vw;
            height: 100vh;
            overflow: hidden;
        }
        #status-container {
            position: absolute;
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 15px;
            z-index: 10;
            pointer-events: none;
            transition: opacity 0.5s ease;
        }
        .spinner {
            width: 50px;
            height: 50px;
            border: 5px solid rgba(255, 255, 255, 0.1);
            border-top: 5px solid #3b82f6;
            border-radius: 50%;
            animation: spin 1s linear infinite;
        }
        @keyframes spin {
            0% { transform: rotate(0deg); }
            100% { transform: rotate(360deg); }
        }
        .hidden {
            opacity: 0;
        }
    </style>
    <script type="module">
        import RFB from './core/rfb.js';
        
        let rfb;
        const statusContainer = document.getElementById('status-container');
        
        function connect() {
            const host = window.location.hostname;
            const port = window.location.port;
            const protocol = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
            const url = `${protocol}${host}:${port}/websockify`;
            
            statusContainer.classList.remove('hidden');
            
            rfb = new RFB(document.getElementById('screen'), url, {
                shared: true,
                credentials: {}
            });
            
            rfb.scaleViewport = true;
            rfb.resizeSession = true;
            
            rfb.addEventListener("connect", () => {
                console.log("Connecté à SpectroBox");
                statusContainer.classList.add('hidden');
            });
            
            rfb.addEventListener("disconnect", (e) => {
                console.log("Déconnecté de SpectroBox, reconnexion...");
                statusContainer.classList.remove('hidden');
                setTimeout(connect, 1500);
            });
        }
        
        connect();
    </script>
</head>
<body>
    <div id="status-container">
        <div class="spinner"></div>
        <div>Connexion à la SpectroBox en cours...</div>
    </div>
    <div id="screen"></div>
</body>
</html>
EOF

# Droits stricts requis par NetworkManager
chmod 600 "$MNT_ROOT/etc/NetworkManager/system-connections/SpectroBox-WiFi.nmconnection"
chmod 600 "$MNT_ROOT/etc/NetworkManager/system-connections/SpectroBox-Ethernet.nmconnection"
chown root:root "$MNT_ROOT/etc/NetworkManager/system-connections/SpectroBox-WiFi.nmconnection"
chown root:root "$MNT_ROOT/etc/NetworkManager/system-connections/SpectroBox-Ethernet.nmconnection"

# Droits sur le dossier utilisateur
chroot "$MNT_ROOT" /bin/bash -c "
    chown -R spectrobox:spectrobox /home/spectrobox
    chmod 755 /home/spectrobox
    chmod +x /home/spectrobox/.xinitrc
"

# Fin du chroot : services de nouveau autorisés, DNS d'origine remis
rm -f "$MNT_ROOT/usr/sbin/policy-rc.d"
rm -f "$MNT_ROOT/etc/resolv.conf"
if [ -e "$MNT_ROOT/etc/resolv.conf.spectrobox-orig" ] || [ -L "$MNT_ROOT/etc/resolv.conf.spectrobox-orig" ]; then
    mv "$MNT_ROOT/etc/resolv.conf.spectrobox-orig" "$MNT_ROOT/etc/resolv.conf"
else
    : > "$MNT_ROOT/etc/resolv.conf"
fi
rm -f "$MNT_ROOT/usr/bin/qemu-aarch64-static"

# Activation des services systemd
mkdir -p "$MNT_ROOT/etc/systemd/system/multi-user.target.wants"
ln -sf /etc/systemd/system/spectrobox-wifi-unblock.service "$MNT_ROOT/etc/systemd/system/multi-user.target.wants/spectrobox-wifi-unblock.service"
ln -sf /etc/systemd/system/spectrobox-vnc.service "$MNT_ROOT/etc/systemd/system/multi-user.target.wants/spectrobox-vnc.service"
ln -sf /etc/systemd/system/spectrobox-novnc.service "$MNT_ROOT/etc/systemd/system/multi-user.target.wants/spectrobox-novnc.service"

echo "=== 6/7 Libération de l'image disque... ==="
# Le trap cleanup va s'exécuter après cet exit
trap - EXIT
cleanup
if [[ "$UMOUNT_OK" != 1 ]]; then
    echo "❌ L'image n'a pas pu être démontée proprement : pas d'écriture sur la carte."
    exit 1
fi
LOOP_CHK=$(losetup -P -f --show "$IMAGE_IMG")
sleep 1
if ! e2fsck -f -n "${LOOP_CHK}p2"; then
    losetup -d "$LOOP_CHK"
    echo "❌ Le système de fichiers de l'image est abîmé : pas d'écriture sur la carte."
    exit 1
fi
losetup -d "$LOOP_CHK"

# 7. Flash
echo "=== 7/7 Écriture sur la carte SD ($SD_DEV)... ==="
echo "Démontage des partitions de la carte SD existante..."
for p in $(lsblk -lnpo NAME "$SD_DEV" | tail -n +2); do
    umount "$p" 2>/dev/null || true
done
if lsblk -lnpo MOUNTPOINTS "$SD_DEV" | grep -q .; then
    echo "❌ Une partition de $SD_DEV est encore montée : arrêt."
    exit 1
fi

echo "[INFO] ÉCRITURE EN COURS SUR $SD_DEV - NE PAS RETIRER LA CARTE SD"
dd if="$IMAGE_IMG" of="$SD_DEV" bs=4M status=progress conv=fsync
sync

echo "[INFO] Vérification de l'écriture (relecture de la carte)..."
blockdev --flushbufs "$SD_DEV" || true
echo 3 > /proc/sys/vm/drop_caches || true
if ! cmp -n "$(stat -c%s "$IMAGE_IMG")" "$IMAGE_IMG" "$SD_DEV"; then
    echo "❌ La carte ne correspond pas à l'image : écriture ratée (carte ou lecteur défectueux ?)."
    exit 1
fi
echo "[OK] Carte vérifiée."

echo "[OK] SPECTROBOX EST PRÊT ! Vous pouvez insérer la carte dans votre Raspberry Pi."
