#!/usr/bin/env bash
# Empaqueta ViralCut como binario de Linux (dist/ViralCut/ViralCut)
# Uso: bash build/build_linux.sh
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== ViralCut build (Linux) =="
python3 -m pip install --upgrade pyinstaller
python3 build/make_icon.py || echo "Sin icono (opcional): instala Pillow"

ADD=(--add-data "viralcut/web:viralcut/web")
if [ -d tools/ffmpeg ]; then
  ADD+=(--add-data "tools/ffmpeg:tools/ffmpeg")
fi
ICON=()
if [ -f build/icon.png ]; then
  ICON=(--icon build/icon.png)
fi

python3 -m PyInstaller --noconfirm --clean --windowed --name ViralCut \
  --collect-all faster_whisper \
  --collect-all ctranslate2 \
  --collect-all tokenizers \
  --collect-all huggingface_hub \
  --collect-all av \
  --collect-all yt_dlp \
  --collect-all streamlink \
  --collect-data cv2 \
  --hidden-import cv2 \
  --hidden-import numpy \
  --hidden-import tkinter \
  --hidden-import tkinter.filedialog \
  "${ICON[@]}" \
  "${ADD[@]}" \
  launcher.py

cp config.toml README.md dist/ViralCut/
mkdir -p dist/ViralCut/tools

echo ""
echo "Listo: dist/ViralCut/ViralCut"
echo "Si falta ffmpeg: sudo apt install ffmpeg"
