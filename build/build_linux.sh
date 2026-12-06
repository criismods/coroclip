#!/usr/bin/env bash
# Empaqueta CoroClip como binario de Linux (dist/CoroClip/CoroClip)
# Uso: bash build/build_linux.sh
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== CoroClip build (Linux) =="
python3 -m pip install --upgrade pyinstaller
python3 build/make_icon.py || echo "Sin icono (opcional): instala Pillow"

ADD=(--add-data "coroclip/web:coroclip/web")
if [ -d tools/ffmpeg ]; then
  ADD+=(--add-data "tools/ffmpeg:tools/ffmpeg")
fi
ICON=()
if [ -f build/icon.png ]; then
  ICON=(--icon build/icon.png)
fi

python3 -m PyInstaller --noconfirm --clean --windowed --name CoroClip \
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

cp config.toml README.md dist/CoroClip/
mkdir -p dist/CoroClip/tools

echo ""
echo "Listo: dist/CoroClip/CoroClip"
echo "Si falta ffmpeg: sudo apt install ffmpeg"
