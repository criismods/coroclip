from __future__ import annotations

import os
import sys
from pathlib import Path

from .media import find_tool, extract_ffmpeg
from .util import ensure_dir, run

FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

CONFIG_TEMPLATE = """# Configuracion de CoroClip
# Los secretos conviene ponerlos en .env (ver .env.example)

[general]
language = "auto"        # idioma del audio original ("auto" = detectar automaticamente)
output_language = "original"  # original | es | en | pt | fr (traduce subtitulos y textos)
out_dir = "output"       # carpeta de clips (relativa al proyecto)
data_dir = "data"        # cache, transcripciones y estado

[analysis]
clip_min = 18            # duracion minima de un clip (segundos)
clip_max = 55            # duracion maxima
target = 30              # duracion ideal
max_clips = 5            # cuantos clips sacar por video
min_gap = 6              # separacion minima entre clips
scene_threshold = 0.32   # sensibilidad a cambios de escena
silence_db = -35         # umbral de silencio
duration_mode = "dynamic"  # dynamic (segun el momento) | fixed (ventana fija)
dynamic_min = 30           # clips con historia completa (35-65 s naturales)
dynamic_max = 85
condense_over = 80       # si el momento dura mas que esto, se condensa (jump-cuts)
condense_target = 60     # duracion objetivo tras condensar
editorial_preset = "mixto"  # mixto | humor | polemica | viral
editorial_prompt = ""    # instruccion libre, ej: "cuando discuten por dinero"
speech = true            # usar Whisper para puntuar y subtitular
asr_model = "small"      # tiny | base | small | medium | large-v3
asr_device = "cpu"       # "cuda" si tenes GPU NVIDIA
asr_compute = "int8"     # int8 (CPU) | float16 (GPU)
vision_enabled = false   # analisis visual de fotogramas con IA (requiere modelo con vision)
vision_frames = 4        # fotogramas por clip candidato (2-6)
vision_weight = 0.20     # peso del puntaje visual en el score final (0-1)

[render]
width = 1080
height = 1920
fps = 30
crf = 20
preset = "veryfast"
layout = "auto"          # auto | blur | crop | fit | face
subtitles = true
subtitle_style = "pop"   # pop | karaoke | box | hormozi | neon | minimal
subtitle_font = "Montserrat"  # deja .ttf/.otf en coroclip/assets/fonts/ (si no, bold del sistema)
subtitle_size = 78
subtitle_margin_v = 480  # zona segura para la UI de TikTok/Reels
dynamic_edit = true      # micro-zoom sutil entre jump-cuts
subtitle_color = "#FFFFFF"      # hex #RRGGBB (los configs viejos en ASS siguen funcionando)
subtitle_highlight = "#FFD60A"  # color de la palabra activa
subtitle_emojis = false  # emojis contextuales via IA (maximo 1 cada 2 lineas)
hook = false             # mostrar el gancho como texto los primeros segundos
hook_seconds = 3.0
watermark_enabled = false
watermark_mode = "text"          # text | image | both
watermark_text = "@CoroClip"
watermark_image = ""             # PNG transparente (data/assets/watermark.png)
watermark_position = "top-right" # top-left | top-right | bottom-left | bottom-right
watermark_opacity = 0.75         # 0.15 a 1.0
watermark_scale = 0.16           # proporcion respecto al ancho (1080px)
cover_style = "viral"            # viral | meme | clean | ai
cover_badge = ""                 # etiqueta arriba del titulo (vacio = segun enfoque)
cover_ai_model = "@cf/black-forest-labs/flux-1-schnell"
cover_ai_steps = 4               # Flux Schnell admite 1-8
cover_ai_timeout = 30            # plazo total para generar el fondo (segundos)

[llm]
enabled = false          # true para activar IA (titulos/hashtags)
mode = "auto"            # pool | auto | cloud | local | off
priority = "cloud"       # cloud | local (orden cuando mode = "auto")
timeout = 60
# El formato viejo (base_url/model/api_key_env sueltos aca) se sigue aceptando:
# se interpreta como [llm.cloud]. La GUI guarda sus cambios en data/llm_config.json.

[llm.cloud]
preset = "custom"        # opencode_go | openai | groq | openrouter | gemini | custom
base_url = "https://api.openai.com/v1"
model = "gpt-4o-mini"
api_key_env = "COROCLIP_LLM_KEY"

[llm.local]
base_url = "http://localhost:11434/v1"
model = ""               # ej. llama3.1, qwen2.5:14b (vacio = autodetectar)

# Pool Multi-API: 8 proveedores gratuitos compatibles con OpenAI que se reparten
# el trabajo automaticamente. Solo participan los que tengan su clave en .env
# (GEMINI_API_KEY, GROQ_API_KEY, MISTRAL_API_KEY, NVIDIA_API_KEY, SAMBANOVA_API_KEY,
#  GITHUB_MODELS_TOKEN, OPENROUTER_API_KEY, CF_API_TOKEN + CF_ACCOUNT_ID).
[llm.pool]
enabled = true
strategy = "round_robin"     # round_robin (se turnan) | cascade (orden fijo por prioridad)
timeout = 25                 # timeout corto por proveedor (segundos)
cooldown_minutes = 15        # pausa ante HTTP 429 o 5xx / error de red
daily_cooldown_minutes = 60  # pausa si el mensaje indica limite diario/cuota diaria
long_context_tokens = 6000   # umbral aproximado (chars / 4) para enrutar a ventana grande
fallback_to_local = true     # si todos los proveedores fallan, intenta [llm.local]

[llm.pool.providers.gemini]
enabled = true
label = "Gemini"
base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
model = "gemini-3.5-flash-lite"
api_key_env = "GEMINI_API_KEY"
long_context = true
priority = 1

[llm.pool.providers.groq]
enabled = true
label = "Groq"
base_url = "https://api.groq.com/openai/v1"
model = "openai/gpt-oss-120b"
api_key_env = "GROQ_API_KEY"
long_context = false
priority = 2

[llm.pool.providers.mistral]
enabled = true
label = "Mistral"
base_url = "https://api.mistral.ai/v1"
model = "mistral-small-latest"
api_key_env = "MISTRAL_API_KEY"
long_context = true
priority = 3

[llm.pool.providers.nvidia]
enabled = true
label = "NVIDIA NIM"
base_url = "https://integrate.api.nvidia.com/v1"
model = "meta/llama-3.3-70b-instruct"
api_key_env = "NVIDIA_API_KEY"
long_context = false
priority = 4

[llm.pool.providers.sambanova]
enabled = true
label = "SambaNova"
base_url = "https://api.sambanova.ai/v1"
model = "Meta-Llama-3.3-70B-Instruct"
api_key_env = "SAMBANOVA_API_KEY"
long_context = false
priority = 5

[llm.pool.providers.github]
enabled = true
label = "GitHub Models"
base_url = "https://models.github.ai/inference"
model = "openai/gpt-4o-mini"
api_key_env = "GITHUB_MODELS_TOKEN"
long_context = false
priority = 6

[llm.pool.providers.openrouter]
enabled = true
label = "OpenRouter"
base_url = "https://openrouter.ai/api/v1"
model = "openrouter/free"
api_key_env = "OPENROUTER_API_KEY"
long_context = true
priority = 7

[llm.pool.providers.cloudflare]
enabled = true
label = "Cloudflare Workers AI"
base_url = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1"
model = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
api_key_env = "CF_API_TOKEN"
account_id_env = "CF_ACCOUNT_ID"
long_context = false
priority = 8

[publish]
mode = "local"           # local | api | dry-run | none
platforms = ["tiktok", "instagram", "facebook"]
public_base_url = ""     # necesario para Instagram (ver README)
extra_hashtags = ["#clips", "#parati", "#fyp"]
open_folder = true
visibility = "draft"          # "public" | "draft" (borrador seguro por defecto)
include_cover_frame = true     # inserta la portada generada en el frame 0 al subir a TikTok

[publish.tiktok]
access_token = ""
privacy_level = "PUBLIC_TO_EVERYONE"
disable_comment = false
disable_duet = false
disable_stitch = false

[publish.instagram]
access_token = ""
user_id = ""

[publish.facebook]
access_token = ""
page_id = ""

[narrator]
style = "jocoso"              # jocoso | dramatico | informativo
voice_es = "es-MX-JorgeNeural"
voice_en = "en-US-GuyNeural"
voice_pt = "pt-BR-AntonioNeural"
voice_fr = "fr-FR-HenriNeural"
rate = "+8%"                  # velocidad de locucion (-20% a +30%)
pitch = "+2Hz"                # tono de voz
original_volume = 0.20        # volumen del video original mientras habla el locutor (auto-ducking)
target_duration = 55          # duracion objetivo del resumen en segundos

[live]
segment_seconds = 20
cooldown = 90
lookback_parts = 3
trigger_floor = 0.72
trigger_margin = 0.12
max_clips = 20
keep_minutes = 12
fallback_seconds = 120
quality = "best"
"""

ENV_TEMPLATE = """# Copia este archivo como .env y completa lo que uses
# Los nombres viejos VIRALCUT_* siguen funcionando: no hace falta editar un .env existente.
COROCLIP_TIKTOK_TOKEN=
COROCLIP_IG_TOKEN=
COROCLIP_IG_USER_ID=
COROCLIP_FB_TOKEN=
COROCLIP_FB_PAGE_ID=
COROCLIP_LLM_KEY=

# Pool Multi-API de IA ([llm.pool]): completa solo los proveedores que uses
GEMINI_API_KEY=
GROQ_API_KEY=
MISTRAL_API_KEY=
NVIDIA_API_KEY=
SAMBANOVA_API_KEY=
GITHUB_MODELS_TOKEN=
OPENROUTER_API_KEY=
CF_API_TOKEN=
CF_ACCOUNT_ID=
"""


def _download(url: str, dest: Path, log=print):
    import urllib.request

    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=60) as response, open(dest, "wb") as fh:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        last_pct = -10
        while True:
            chunk = response.read(1024 * 512)
            if not chunk:
                break
            fh.write(chunk)
            done += len(chunk)
            if total:
                pct = int(done * 100 / total)
                if pct >= last_pct + 5:
                    last_pct = pct
                    log(f"     descargando ffmpeg... {pct}% ({done // (1024 * 1024)} MB)")
    return dest


def run_setup(cfg, *, ffmpeg: bool = True, asr: bool = False, force: bool = False, log=print):
    home = Path(cfg.home)
    ensure_dir(home)

    config_path = home / "config.toml"
    if not config_path.exists() or force:
        config_path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        log(f"[ok] configuracion creada: {config_path}")
    else:
        log(f"[ok] configuracion existente: {config_path}")

    env_example = home / ".env.example"
    if not env_example.exists():
        env_example.write_text(ENV_TEMPLATE, encoding="utf-8")

    if ffmpeg:
        current = find_tool("ffmpeg", cfg)
        if current and not force:
            log(f"[ok] ffmpeg ya disponible: {current}")
        elif os.name != "nt":
            log("[aviso] en este sistema instala ffmpeg con tu gestor de paquetes:")
            log("        Linux:  sudo apt install ffmpeg")
            log("        macOS:  brew install ffmpeg")
        else:
            zip_path = Path(cfg.tools) / "ffmpeg.zip"
            if not zip_path.exists() or force:
                log(f"[..] descargando ffmpeg desde {FFMPEG_URL}")
                _download(FFMPEG_URL, zip_path, log=log)
            log("[..] extrayendo ffmpeg")
            bin_dir = extract_ffmpeg(zip_path, Path(cfg.tools) / "ffmpeg")
            log(f"[ok] ffmpeg instalado en {bin_dir}")
            try:
                zip_path.unlink()
            except OSError:
                pass

    if asr:
        log("[..] instalando faster-whisper (transcripcion)")
        proc = run([sys.executable, "-m", "pip", "install", "faster-whisper"], timeout=1800)
        log("[ok] faster-whisper instalado" if proc.returncode == 0 else proc.stderr[-1000:])

    log("")
    log("Siguiente paso:")
    log("  python -m coroclip doctor")
    log("  python -m coroclip file C:\\ruta\\a\\tu\\video.mp4")
