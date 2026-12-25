#!/bin/sh
# aiocool installer: curl -fsSL https://raw.githubusercontent.com/lavluda/aiocool/main/install.sh | sh
# Re-run to upgrade. AIOCOOL_REF=<branch or tag> installs another version.
set -eu

REPO=lavluda/aiocool
REF=${AIOCOOL_REF:-main}
PREFIX=/opt/aiocool
BIN=/usr/local/bin

say() { printf '\033[1m>>> %s\033[0m\n' "$*"; }
warn() { printf '\033[33mWARNING: %s\033[0m\n' "$*" >&2; }
die() { printf '\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
has() { command -v "$1" >/dev/null 2>&1; }

if [ "$(id -u)" -eq 0 ]; then
    SUDO=
    ME=${SUDO_USER:-${DOAS_USER:-}}
elif has sudo; then
    SUDO=sudo
    ME=$(id -un)
elif has doas; then
    SUDO=doas
    ME=$(id -un)
else
    die "run as root, or install sudo or doas"
fi

OS=$(uname -s)
case $OS in
    Linux | OpenBSD) ETC=/etc/aiocool ;;
    FreeBSD) ETC=/usr/local/etc/aiocool ;;
    *) die "unsupported system: $OS (aiocool runs on Linux and the BSDs)" ;;
esac
PY=python3

say "Installing system packages"
if has apt-get; then
    $SUDO apt-get update -qq
    $SUDO apt-get install -y -qq python3 python3-venv python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 liquidctl curl
elif has dnf; then
    $SUDO dnf install -y -q python3 python3-gobject gtk4 libadwaita liquidctl curl
elif has pacman; then
    $SUDO pacman -S --needed --noconfirm python python-gobject gtk4 libadwaita liquidctl curl
elif [ "$OS" = FreeBSD ]; then
    $SUDO pkg install -y python311 py311-gobject3 gtk4 libadwaita
    $SUDO pkg install -y py311-liquidctl || true  # falls back to pip below
    PY=python3.11
else
    warn "unknown package manager: install Python 3.9+, and GTK 4 + libadwaita + PyGObject for the app, yourself"
fi
has "$PY" || die "$PY not found"

say "Downloading aiocool ($REF)"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
URL="https://github.com/$REPO/archive/$REF.tar.gz"
if has curl; then
    curl -fsSL "$URL" -o "$TMP/src.tar.gz"
elif has fetch; then
    fetch -qo "$TMP/src.tar.gz" "$URL"
elif has wget; then
    wget -qO "$TMP/src.tar.gz" "$URL"
else
    die "need curl, fetch or wget"
fi
mkdir "$TMP/src"
tar -xzf "$TMP/src.tar.gz" -C "$TMP/src"
SRC=$(echo "$TMP"/src/*)

say "Installing into $PREFIX"
# --system-site-packages: the GUI uses the distro's PyGObject
[ -x "$PREFIX/venv/bin/python" ] || $SUDO "$PY" -m venv --system-site-packages "$PREFIX/venv"
$SUDO "$PREFIX/venv/bin/pip" install -q --upgrade pip
$SUDO "$PREFIX/venv/bin/pip" install -q --upgrade "$SRC"
# liquidctl comes from the distro (pip has to compile its smbus dependency); pip is the fallback
if ! "$PREFIX/venv/bin/python" -c 'import liquidctl' 2>/dev/null &&
    ! $SUDO "$PREFIX/venv/bin/pip" install -q liquidctl; then
    warn "liquidctl failed to install: AIO coolers will not work, motherboard fans still will"
fi
for b in aiocool aiocoold aiocool-gui; do
    $SUDO ln -sf "$PREFIX/venv/bin/$b" "$BIN/$b"
done

if [ -d /usr/local/share ]; then
    $SUDO mkdir -p /usr/local/share/applications /usr/local/share/icons/hicolor/scalable/apps
    $SUDO cp "$SRC/packaging/desktop/io.github.aiocool.Aiocool.desktop" /usr/local/share/applications/
    $SUDO cp "$SRC/packaging/desktop/io.github.aiocool.Aiocool.svg" /usr/local/share/icons/hicolor/scalable/apps/
fi

say "Setting up the aiocool group"
if [ "$OS" = Linux ]; then
    getent group aiocool >/dev/null || $SUDO groupadd --system aiocool
    [ -z "$ME" ] || [ "$ME" = root ] || $SUDO usermod -aG aiocool "$ME"
elif [ "$OS" = FreeBSD ]; then
    pw groupshow aiocool >/dev/null 2>&1 || $SUDO pw groupadd aiocool
    [ -z "$ME" ] || [ "$ME" = root ] || $SUDO pw groupmod aiocool -m "$ME"
else
    getent group aiocool >/dev/null || $SUDO groupadd aiocool
    [ -z "$ME" ] || [ "$ME" = root ] || $SUDO usermod -G aiocool "$ME"
fi

CONF=$ETC/config.toml
FRESH=
if [ ! -f "$CONF" ]; then
    say "Writing a starter config to $CONF"
    $SUDO mkdir -p "$ETC"
    # detect lists the hardware only: profiles still have to be written before the daemon can run
    $SUDO "$BIN/aiocool" detect | $SUDO tee "$CONF" >/dev/null
    FRESH=1
fi
# never start the daemon on a config it would reject
if $SUDO "$PREFIX/venv/bin/python" -c 'import sys; from aiocool.config import load; load(sys.argv[1])' "$CONF" 2>/dev/null; then
    CONF_OK=1
else
    CONF_OK=
fi

say "Installing the service"
if has systemctl && [ -d /run/systemd/system ]; then
    $SUDO cp "$SRC/packaging/systemd/aiocoold.service" /etc/systemd/system/
    $SUDO systemctl daemon-reload
    $SUDO systemctl enable -q aiocoold
    [ -z "$CONF_OK" ] || $SUDO systemctl restart aiocoold
elif has rc-update; then
    $SUDO cp "$SRC/packaging/openrc/aiocoold" /etc/init.d/aiocoold
    $SUDO chmod 755 /etc/init.d/aiocoold
    $SUDO rc-update add aiocoold default >/dev/null
    [ -z "$CONF_OK" ] || $SUDO rc-service aiocoold restart
elif [ "$OS" = FreeBSD ]; then
    $SUDO cp "$SRC/packaging/freebsd/aiocoold" /usr/local/etc/rc.d/aiocoold
    $SUDO chmod 755 /usr/local/etc/rc.d/aiocoold
    $SUDO sysrc -q aiocoold_enable=YES >/dev/null
    [ -z "$CONF_OK" ] || $SUDO service aiocoold restart
else
    warn "no systemd, OpenRC or FreeBSD rc found: start '$BIN/aiocoold -c $CONF' yourself"
fi

echo
say "aiocool is installed"
if [ -n "$CONF_OK" ]; then
    echo "The daemon is running. Try: aiocool status"
else
    [ -n "$FRESH" ] && echo "$CONF lists your hardware but has no profiles yet."
    echo "Edit $CONF (examples: https://github.com/$REPO/tree/$REF/examples),"
    echo "then start the service (systemctl restart aiocoold, rc-service aiocoold restart or service aiocoold restart)."
fi
[ -z "$ME" ] || [ "$ME" = root ] || echo "Log out and back in so '$ME' can switch profiles without root."
