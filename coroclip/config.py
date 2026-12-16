from __future__ import annotations

import copy
import os
import sys
import tomllib
from pathlib import Path

from .util import deep_merge, ensure_dir, load_env_file, read_json, write_json

DEFAULTS = {
    "general": {
        "language": "auto",           # idioma del audio ("auto" = detectar)
        "output_language": "original",  # original | es | en | pt | fr
        "out_dir": "output",
        "data_dir": "data",
        "keep_temp": False,
    },
    "sources": {
        # Cookies para YouTube cuando pide iniciar sesion. data/cookies.txt
        # (si existe) tiene prioridad; si no, se puede usar un navegador.
        "cookies_from_browser": "",   # ej. "firefox" | "chrome" | "edge" (opcional)
    },
    "analysis": {
        "clip_min": 18,
        "clip_max": 55,
        "target": 30,
        "max_clips": 5,
        "min_gap": 6,
        "grid": 0.5,
        "silence_db": -35,
        "scene_threshold": 0.32,
        "duration_mode": "dynamic",   # dynamic | fixed
        "dynamic_min": 30,            # clips con historia completa (35-65 s naturales)
        "dynamic_max": 85,
        "condense_over": 80,          # evita jump-cuts innecesarios en clips de 35-65 s
        "condense_target": 60,
        "editorial_preset": "mixto",  # mixto | humor | polemica | viral (compatibilidad)
        "editorial_presets": ["humor", "polemica", "viral"],  # enfoques activos a la vez
        "editorial_prompt": "",
        "speech": True,
        "asr_model": "small",
        "asr_device": "cpu",
        "asr_compute": "int8",
        "asr_beam": 1,
        "vision_enabled": False,   # analisis visual de fotogramas con IA (opcional)
        "vision_frames": 4,        # fotogramas por clip (2-6)
        "vision_weight": 0.20,     # peso del visual_score en el score final
        "weights": {
            "energy": 0.40,
            "peak": 0.20,
            "dynamics": 0.10,
            "speech": 0.22,
            "scenes": 0.08,
        },
    },
    "render": {
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "crf": 20,
        "preset": "veryfast",
        "layout": "blur",
        "normalize_audio": True,
        "subtitles": True,
        "subtitle_style": "pop",      # pop | karaoke | box | hormozi | neon | minimal
        "subtitle_font": "Montserrat",  # .ttf/.otf en coroclip/assets/fonts/ (fallback: bold del sistema)
        "subtitle_size": 78,
        "subtitle_margin_v": 480,
        "subtitle_outline": 6,
        "dynamic_edit": True,
        "subtitle_uppercase": True,
        "subtitle_color": "#FFFFFF",      # hex #RRGGBB (o ASS &H00BBGGRR& de configs viejos)
        "subtitle_highlight": "#FFD60A",  # hex #RRGGBB (o ASS &H00BBGGRR&)
        "subtitle_emojis": False,         # emojis contextuales via IA (max 1 cada 2 lineas)
        "subtitle_primary": "&H00FFFFFF",  # compat: configs viejos sin subtitle_color
        "hook": False,
        "hook_seconds": 3.0,
        "watermark_enabled": False,
        "watermark_mode": "text",       # text | image | both
        "watermark_text": "@CoroClip",
        "watermark_image": "",          # PNG transparente (data/assets/watermark.png)
        "watermark_position": "top-right",  # top-left | top-right | bottom-left | bottom-right
        "watermark_opacity": 0.75,      # 0.15 a 1.0
        "watermark_scale": 0.16,        # proporcion del ancho (1080px)
        "cover_style": "viral",         # viral | meme | clean | ai
        "cover_badge": "",              # vacio = automatica segun enfoque
        "cover_ai_model": "@cf/black-forest-labs/flux-1-schnell",
        "cover_ai_steps": 4,            # Flux Schnell: 1-8
        "cover_ai_timeout": 30,         # plazo total de la generacion (segundos)
    },
    "llm": {
        "enabled": False,
        "mode": "auto",           # pool | auto | cloud | local | off
        "priority": "cloud",      # cloud | local (orden cuando mode = "auto")
        "timeout": 60,
        # Claves historicas en raiz: se aceptan y se copian a [llm.cloud].
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_env": "COROCLIP_LLM_KEY",
        "api_key": "",
        "cloud": {
            "preset": "custom",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-4o-mini",
            "api_key_env": "COROCLIP_LLM_KEY",
        },
        "local": {
            "base_url": "http://localhost:11434/v1",
            "model": "",          # vacio = autodetectar
        },
        # Pool Multi-API: 8 proveedores gratuitos compatibles con OpenAI que se
        # reparten el trabajo con cooldown y validacion estricta de JSON.
        # Solo participan los que tengan su clave configurada en .env.
        "pool": {
            "enabled": True,
            "strategy": "round_robin",     # round_robin (se turnan) | cascade (orden fijo)
            "timeout": 25,                 # timeout corto por proveedor (segundos)
            "total_timeout": 30,           # plazo TOTAL por llamada de texto (pared)
            "vision_total_timeout": 45,    # plazo TOTAL por llamada de Vision IA (pared)
            "cooldown_minutes": 15,        # pausa ante HTTP 429 o 5xx
            "daily_cooldown_minutes": 60,  # pausa si el mensaje indica limite diario
            "long_context_tokens": 6000,   # umbral (chars / 4) para ventana grande
            "fallback_to_local": True,     # si todo el pool falla, intenta [llm.local]
            "providers": {
                "gemini": {
                    "enabled": True,
                    "label": "Gemini",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                    "model": "gemini-3.5-flash-lite",
                    "api_key_env": "GEMINI_API_KEY",
                    "long_context": True,
                    "priority": 1,
                },
                "groq": {
                    "enabled": True,
                    "label": "Groq",
                    "base_url": "https://api.groq.com/openai/v1",
                    "model": "openai/gpt-oss-120b",
                    "api_key_env": "GROQ_API_KEY",
                    "long_context": False,
                    "priority": 2,
                },
                "mistral": {
                    "enabled": True,
                    "label": "Mistral",
                    "base_url": "https://api.mistral.ai/v1",
                    "model": "mistral-small-latest",
                    "api_key_env": "MISTRAL_API_KEY",
                    "long_context": True,
                    "priority": 3,
                },
                "nvidia": {
                    "enabled": True,
                    "label": "NVIDIA NIM",
                    "base_url": "https://integrate.api.nvidia.com/v1",
                    "model": "meta/llama-3.3-70b-instruct",
                    "api_key_env": "NVIDIA_API_KEY",
                    "long_context": False,
                    "priority": 4,
                },
                "sambanova": {
                    "enabled": True,
                    "label": "SambaNova",
                    "base_url": "https://api.sambanova.ai/v1",
                    "model": "Meta-Llama-3.3-70B-Instruct",
                    "api_key_env": "SAMBANOVA_API_KEY",
                    "long_context": False,
                    "priority": 5,
                },
                "github": {
                    "enabled": True,
                    "label": "GitHub Models",
                    "base_url": "https://models.github.ai/inference",
                    "model": "openai/gpt-4o-mini",
                    "api_key_env": "GITHUB_MODELS_TOKEN",
                    "long_context": False,
                    "priority": 6,
                },
                "openrouter": {
                    "enabled": True,
                    "label": "OpenRouter",
                    "base_url": "https://openrouter.ai/api/v1",
                    "model": "openrouter/free",
                    "api_key_env": "OPENROUTER_API_KEY",
                    "long_context": True,
                    "priority": 7,
                },
                "cloudflare": {
                    "enabled": True,
                    "label": "Cloudflare Workers AI",
                    "base_url": "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
                    "model": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                    "api_key_env": "CF_API_TOKEN",
                    "account_id_env": "CF_ACCOUNT_ID",
                    "long_context": False,
                    "priority": 8,
                },
            },
        },
    },
    "publish": {
        "mode": "local",
        "platforms": ["tiktok", "instagram", "facebook"],
        "public_base_url": "",
        "extra_hashtags": ["#clips", "#parati", "#fyp"],
        "open_folder": True,
        "visibility": "draft",        # "public" | "draft" (borrador seguro por defecto)
        "include_cover_frame": True,  # inserta la portada generada en el frame 0 al subir a TikTok
        "tiktok": {
            "access_token": "",
            "privacy_level": "PUBLIC_TO_EVERYONE",
            "disable_comment": False,
            "disable_duet": False,
            "disable_stitch": False,
        },
        "instagram": {
            "access_token": "",
            "user_id": "",
        },
        "facebook": {
            "access_token": "",
            "page_id": "",
            "privacy": "PUBLIC",
        },
    },
    "narrator": {
        "style": "jocoso",            # jocoso | dramatico | informativo
        "voice_es": "es-MX-JorgeNeural",
        "voice_en": "en-US-GuyNeural",
        "voice_pt": "pt-BR-AntonioNeural",
        "voice_fr": "fr-FR-HenriNeural",
        "rate": "+8%",                # velocidad de locucion (-20% a +30%)
        "pitch": "+2Hz",
        "original_volume": 0.20,      # volumen del video original con el locutor (auto-ducking)
        "target_duration": 55,        # duracion objetivo del resumen (s)
    },
    "live": {
        "segment_seconds": 20,
        "cooldown": 90,
        "lookback_parts": 3,
        "trigger_floor": 0.72,
        "trigger_margin": 0.12,
        "max_clips": 20,
        "keep_minutes": 12,
        "fallback_seconds": 120,
        "fallback_floor": 0.35,   # piso de score para el corte de respaldo (evita cortar silencio)
        "quality": "best",
    },
}

ENV_SECRETS = {
    "COROCLIP_TIKTOK_TOKEN": ("publish", "tiktok", "access_token"),
    "COROCLIP_IG_TOKEN": ("publish", "instagram", "access_token"),
    "COROCLIP_IG_USER_ID": ("publish", "instagram", "user_id"),
    "COROCLIP_FB_TOKEN": ("publish", "facebook", "access_token"),
    "COROCLIP_FB_PAGE_ID": ("publish", "facebook", "page_id"),
    "COROCLIP_LLM_KEY": ("llm", "api_key"),
}

LLM_KEY = "COROCLIP_LLM_KEY"
# Nombres viejos (ViralCut) que siguen funcionando sin editar el .env del usuario.
ENV_ALIASES = {
    "COROCLIP_LLM_KEY": "VIRALCUT_LLM_KEY",
    "COROCLIP_TIKTOK_TOKEN": "VIRALCUT_TIKTOK_TOKEN",
    "COROCLIP_IG_TOKEN": "VIRALCUT_IG_TOKEN",
    "COROCLIP_IG_USER_ID": "VIRALCUT_IG_USER_ID",
    "COROCLIP_FB_TOKEN": "VIRALCUT_FB_TOKEN",
    "COROCLIP_FB_PAGE_ID": "VIRALCUT_FB_PAGE_ID",
    "COROCLIP_HOME": "VIRALCUT_HOME",
}
# "account_id" (Cloudflare) tambien es sensible: nunca se guarda en los JSON.
SECRET_NAMES = {"api_key", "apikey", "key", "token", "access_token", "password", "secret", "account_id"}


def env_value(name: str) -> str:
    """Lee una variable de entorno aceptando el nombre nuevo y el viejo.

    El nombre pedido manda; si esta vacio se prueba su alias (en cualquier
    direccion), asi un .env con VIRALCUT_* sigue funcionando tal cual.
    """
    name = str(name or "").strip()
    if not name:
        return ""
    value = os.environ.get(name)
    if value:
        return value
    alias = ENV_ALIASES.get(name)
    if alias and os.environ.get(alias):
        return os.environ[alias]
    for new, old in ENV_ALIASES.items():
        if old == name and os.environ.get(new):
            return os.environ[new]
    return ""


def normalize_llm_section(data: dict) -> dict:
    """Acepta el [llm] viejo (base_url/model en raiz) y lo vuelca en [llm.cloud]."""
    if not isinstance(data, dict):
        return {}
    llm = dict(data)
    cloud = dict(llm.get("cloud") or {})
    for key in ("preset", "base_url", "model", "api_key_env"):
        if key in llm and key not in cloud:
            cloud[key] = llm[key]
    if cloud:
        llm["cloud"] = cloud
    if isinstance(llm.get("local"), dict):
        llm["local"] = dict(llm["local"])
    if isinstance(llm.get("pool"), dict):
        llm["pool"] = dict(llm["pool"])
    return llm


def llm_overrides_path(home: Path) -> Path:
    """Archivo donde la GUI guarda la config de IA (nunca pisa config.toml)."""
    return Path(home) / "data" / "llm_config.json"


def render_overrides_path(home: Path) -> Path:
    """Preferencias de render/marca de agua guardadas desde la GUI."""
    return Path(home) / "data" / "render_config.json"


def save_render_overrides(home: Path, render_config: dict) -> Path:
    """Guarda las preferencias de render sin secretos (igual que la IA)."""
    path = render_overrides_path(home)
    write_json(path, {"render": _without_secrets(render_config)})
    return path


def _without_secrets(value):
    if isinstance(value, dict):
        return {
            key: _without_secrets(item)
            for key, item in value.items()
            if str(key).lower() not in SECRET_NAMES
        }
    if isinstance(value, list):
        return [_without_secrets(item) for item in value]
    return value


def save_llm_overrides(home: Path, llm_config: dict) -> Path:
    """Guarda la config de IA sin secretos: las claves van solo al .env."""
    path = llm_overrides_path(home)
    write_json(path, {"llm": _without_secrets(llm_config)})
    return path


def update_env_key(home: Path, value: str, key: str = LLM_KEY) -> Path:
    """Actualiza solo CLAVE=valor en .env conservando el resto del archivo.

    Con value vacio se borra la linea. Tambien actualiza os.environ para que
    el cambio se use sin reiniciar la app.
    """
    path = Path(home) / ".env"
    lines = []
    if path.exists():
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()

    result = []
    written = False
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            result.append(line)
            continue
        name = stripped.split("=", 1)[0].strip()
        if name != key:
            result.append(line)
            continue
        if value and not written:
            result.append(f"{key}={value}")
            written = True
        # si value esta vacio, la linea se descarta (borrado de la clave)

    if value and not written:
        if result and result[-1].strip():
            result.append("")
        result.append(f"{key}={value}")

    text = "\n".join(result).rstrip("\n")
    path.write_text((text + "\n") if text else "", encoding="utf-8")
    if value:
        os.environ[key] = value
    else:
        os.environ.pop(key, None)
    return path


def _is_writable(folder: Path) -> bool:
    try:
        ensure_dir(folder)
        probe = folder / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def appdata_dir() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    base = Path(root) if root else (Path.home() / ".local" / "share")
    # Si ya existen datos con el nombre viejo, se siguen usando (no se migran solos).
    legacy = base / "ViralCut"
    if legacy.exists():
        return legacy
    return base / "CoroClip"


def _pick_dir(home: Path, configured: str, fallback_name: str, fallback_root: Path) -> Path:
    base = Path(configured).expanduser()
    if not base.is_absolute():
        base = home / base
    if _is_writable(base):
        return base
    alt = fallback_root / fallback_name
    ensure_dir(alt)
    return alt


class Config:
    def __init__(self, data: dict, home: Path):
        self._data = data
        self.home = Path(home)
        for key, value in data.items():
            setattr(self, key, value)

        fallback = appdata_dir()
        self.out = _pick_dir(self.home, data["general"]["out_dir"], "output", fallback)
        self.data = _pick_dir(self.home, data["general"]["data_dir"], "data", fallback)
        self.tools = _pick_dir(self.home, "tools", "tools", fallback)
        self.ensure_dirs()

    def ensure_dirs(self):
        for folder in (self.out, self.data, self.tools):
            ensure_dir(folder)

    def get(self, dotted: str, default=None):
        node = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, dotted: str, value):
        parts = dotted.split(".")
        node = self._data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
        setattr(self, parts[0], self._data[parts[0]])

    @property
    def dict(self) -> dict:
        return self._data


def find_home(start: Path | None = None) -> Path:
    env_home = env_value("COROCLIP_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    if getattr(sys, "frozen", False):
        # Empaquetado con PyInstaller: la config vive junto al .exe.
        current = Path(sys.executable).resolve().parent
    else:
        current = Path(start or Path.cwd()).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / "config.toml").exists():
            return candidate
    return current


def load_config(home: Path | None = None) -> Config:
    home = Path(home) if home else find_home()
    data = copy.deepcopy(DEFAULTS)
    config_path = home / "config.toml"
    if config_path.exists():
        with open(config_path, "rb") as fh:
            user_data = tomllib.load(fh)
        if "llm" in user_data:
            user_data["llm"] = normalize_llm_section(user_data["llm"])
        data = deep_merge(data, user_data)
        # Retrocompatibilidad: un unico editorial_preset (no "mixto") sigue
        # mandando si la config vieja no trae la lista nueva de enfoques.
        analysis_user = user_data.get("analysis")
        if isinstance(analysis_user, dict) and "editorial_presets" not in analysis_user:
            legacy = str(analysis_user.get("editorial_preset") or "").strip().lower()
            if legacy in ("humor", "polemica", "viral"):
                data["analysis"]["editorial_presets"] = [legacy]

    # Cambios guardados desde la interfaz: se fusionan ENCIMA de config.toml
    # sin modificarlo (asi no se pierden sus comentarios).
    overrides = read_json(llm_overrides_path(home), {}) or {}
    if isinstance(overrides, dict) and overrides:
        if "llm" in overrides:
            overrides = dict(overrides)
            overrides["llm"] = normalize_llm_section(overrides["llm"])
        data = deep_merge(data, overrides)

    # Preferencias de render/marca de agua guardadas desde la interfaz.
    render_overrides = read_json(render_overrides_path(home), {}) or {}
    if isinstance(render_overrides, dict) and render_overrides:
        data = deep_merge(data, render_overrides)

    secrets = {}
    for env_file in (home / ".env", home / "secrets.env"):
        secrets.update(load_env_file(env_file))
    for key, value in secrets.items():
        os.environ.setdefault(key, value)
    for env_key, path in ENV_SECRETS.items():
        value = env_value(env_key)
        if value:
            parts = list(path)
            node = data
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = value

    return Config(data, home)
