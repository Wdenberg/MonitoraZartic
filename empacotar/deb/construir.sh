#!/bin/sh
# Gera dist/monitor-rede_<versao>_all.deb. Precisa so do dpkg-deb (Debian/Ubuntu).
set -eu
AQUI=$(cd "$(dirname "$0")" && pwd)
RAIZ=$(cd "$AQUI/../.." && pwd)
VERSAO=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$RAIZ/monitor/__init__.py")
MANTENEDOR=${MANTENEDOR:-Zartic}
P=$(mktemp -d)
trap 'rm -rf "$P"' EXIT
chmod 755 "$P"
LIB=$P/usr/lib/monitor-rede

mkdir -p "$P/DEBIAN" "$LIB/monitor" "$LIB/dashboard" "$LIB/pacote" "$P/usr/bin" \
    "$P/usr/lib/systemd/system" "$P/usr/share/monitor-rede" "$P/usr/share/doc/monitor-rede"
# Lista explicita: .env, bancos e arquivos "Zone.Identifier" nunca entram no pacote
cp "$RAIZ/agente_rede.py" "$RAIZ/rede_cli.py" "$RAIZ/exportar.py" "$LIB/"
cp "$RAIZ"/monitor/*.py "$LIB/monitor/"
cp "$RAIZ/dashboard/api.py" "$RAIZ/dashboard/app.js" "$RAIZ/dashboard/index.html" \
    "$RAIZ/dashboard/style.css" "$LIB/dashboard/"
cp -R "$RAIZ/dashboard/vendor" "$LIB/dashboard/"
cp "$AQUI/migrar.py" "$LIB/pacote/"
cp "$AQUI/monitor-rede" "$P/usr/bin/"
cp "$AQUI"/*.service "$P/usr/lib/systemd/system/"
cp "$RAIZ/.env.example" "$P/usr/share/monitor-rede/monitor-rede.env.modelo"
cp "$RAIZ/README.md" "$P/usr/share/doc/monitor-rede/"
cp "$AQUI/postinst" "$AQUI/prerm" "$AQUI/postrm" "$P/DEBIAN/"

find "$P" -type d -exec chmod 755 {} +
find "$P" -type f -exec chmod 644 {} +
chmod 755 "$P/usr/bin/monitor-rede" "$P/DEBIAN/postinst" "$P/DEBIAN/prerm" "$P/DEBIAN/postrm"

cat > "$P/DEBIAN/control" <<FIM
Package: monitor-rede
Version: $VERSAO
Section: net
Priority: optional
Architecture: all
Maintainer: $MANTENEDOR
Installed-Size: $(du -sk "$P/usr" | cut -f1)
Depends: python3 (>= 3.8), iputils-ping, iproute2, adduser
Recommends: smartmontools
Description: Monitor de rede local com painel web e alertas no Telegram
 Varre redes por ping, TCP e ARP, acompanha a saude dos discos (S.M.A.R.T.),
 mostra cameras e equipamentos em mapas e avisa quedas pelo Telegram.
FIM
(cd "$P" && find usr -type f -exec md5sum {} + > DEBIAN/md5sums)
chmod 644 "$P/DEBIAN/control" "$P/DEBIAN/md5sums"
mkdir -p "$RAIZ/dist"
dpkg-deb --root-owner-group -Zxz --build "$P" "$RAIZ/dist/monitor-rede_${VERSAO}_all.deb"
