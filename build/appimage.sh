#!/usr/bin/env bash
# Crea un AppImage a partir de dist/CoroClip (requiere appimagetool)
# Uso: bash build/appimage.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if [ ! -x dist/CoroClip/CoroClip ]; then
  echo "Primero ejecuta: bash build/build_linux.sh"
  exit 1
fi

APPDIR="build/AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/applications" \
         "$APPDIR/usr/share/icons/hicolor/256x256/apps"

cp -r dist/CoroClip/. "$APPDIR/usr/bin/"

cat > "$APPDIR/usr/share/applications/coroclip.desktop" <<'EOF'
[Desktop Entry]
Name=CoroClip
Comment=Clips verticales con subtitulos
Exec=CoroClip
Icon=coroclip
Type=Application
Categories=AudioVideo;Video;
Terminal=false
EOF

if [ -f build/icon.png ]; then
  cp build/icon.png "$APPDIR/usr/share/icons/hicolor/256x256/apps/coroclip.png"
fi

cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/bin/CoroClip" "$@"
EOF
chmod +x "$APPDIR/AppRun"

if command -v appimagetool >/dev/null 2>&1; then
  ARCH=x86_64 appimagetool "$APPDIR" "dist/CoroClip-x86_64.AppImage"
  echo "Listo: dist/CoroClip-x86_64.AppImage"
else
  echo "appimagetool no esta instalado."
  echo "La app ya funciona desde: dist/CoroClip/CoroClip"
  echo "Instalalo desde https://github.com/AppImage/AppImageKit/releases y repeti."
fi
