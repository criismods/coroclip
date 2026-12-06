#!/usr/bin/env bash
# Crea un AppImage a partir de dist/ViralCut (requiere appimagetool)
# Uso: bash build/appimage.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if [ ! -x dist/ViralCut/ViralCut ]; then
  echo "Primero ejecuta: bash build/build_linux.sh"
  exit 1
fi

APPDIR="build/AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/applications" \
         "$APPDIR/usr/share/icons/hicolor/256x256/apps"

cp -r dist/ViralCut/. "$APPDIR/usr/bin/"

cat > "$APPDIR/usr/share/applications/viralcut.desktop" <<'EOF'
[Desktop Entry]
Name=ViralCut
Comment=Clips verticales con subtitulos
Exec=ViralCut
Icon=viralcut
Type=Application
Categories=AudioVideo;Video;
Terminal=false
EOF

if [ -f build/icon.png ]; then
  cp build/icon.png "$APPDIR/usr/share/icons/hicolor/256x256/apps/viralcut.png"
fi

cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/bin/ViralCut" "$@"
EOF
chmod +x "$APPDIR/AppRun"

if command -v appimagetool >/dev/null 2>&1; then
  ARCH=x86_64 appimagetool "$APPDIR" "dist/ViralCut-x86_64.AppImage"
  echo "Listo: dist/ViralCut-x86_64.AppImage"
else
  echo "appimagetool no esta instalado."
  echo "La app ya funciona desde: dist/ViralCut/ViralCut"
  echo "Instalalo desde https://github.com/AppImage/AppImageKit/releases y repeti."
fi
