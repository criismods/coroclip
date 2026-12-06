"""Motor de IA: Pool Multi-API + API externa compatible con OpenAI + IA local.

Solo stdlib. El enrutamiento respeta `llm.mode` y `llm.priority`:
- "pool": reparte el trabajo entre los proveedores gratuitos de [llm.pool]
  (round_robin/cascade) con cooldown, descarte por clave invalida y validacion
  estricta de JSON; si todos fallan puede caer a [llm.local].
- "auto": usa el pool si esta habilitado y hay claves configuradas; si no,
  hace fallback entre nube y local segun `llm.priority`.
- "cloud"/"local": motor unico, con fallback al otro en modo "auto" ante red,
  timeout, HTTP 401/403/429/5xx o falta de modelo.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import LLM_KEY, env_value
from .util import read_json, write_json

PRESETS = {
    "opencode_go": "https://opencode.ai/inference/go/openai/v1",
    # Catalogo general de OpenCode: incluye los modelos gratuitos
    # (deepseek-v4.1-flash-free, hy4-flash-free, etc.) que no estan en Go.
    "opencode": "https://opencode.ai/inference/openai/v1",
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "custom": "",
}
MODES = ("pool", "auto", "cloud", "local", "off")
PROVIDERS = ("cloud", "local")
DEFAULT_LOCAL_URL = "http://localhost:11434/v1"
JSON_SYSTEM = "Respondes SOLO con JSON valido, sin markdown ni explicaciones."
# OpenRouter pide estos headers para identificar la app (recomendados, no secretos).
OPENROUTER_REFERER = "http://localhost:8765"
OPENROUTER_TITLE = "CoroClip"

# Algunos proveedores (Cloudflare delante de la API) rechazan el User-Agent de
# Python con un 403 "error code: 1010". Con uno de navegador responden normal.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# OpenCode Go pide este header para enrutar el pedido (error MissingSessionID).
SESSION_ID = "ses_" + secrets.token_hex(16)
SESSION_HEADERS = {"opencode_go": "x-opencode-session"}


class LLMError(RuntimeError):
    """Error controlado de un motor (red, HTTP, modelo o formato)."""


class _TotalTimeout(LLMError):
    """La llamada supero el plazo TOTAL (no el timeout por lectura de socket)."""


# Pausa corta tras agotar el tiempo total: el proveedor puede estar lento por
# un pico, no roto; se reintenta pronto en vez de quedar fuera 15 minutos.
_TOTAL_TIMEOUT_COOLDOWN_S = 90.0


def _call_with_deadline(fn, total_timeout: float, label: str):
    """Ejecuta fn() en un hilo daemon con un plazo TOTAL de pared.

    urlopen(timeout=...) corta cada lectura de socket, no la llamada completa:
    un proveedor que responde lento pero continuo (p.ej. openrouter/free) podia
    tardar minutos y frenar la cola. Este wrapper abandona la llamada si supera
    total_timeout y lanza _TotalTimeout para que el pool aplique una pausa corta
    y salte al siguiente. El hilo abandonado es daemon: no frena el cierre.
    """
    result: dict = {}

    def worker():
        try:
            result["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - se re-lanza en el hilo principal
            result["error"] = exc

    thread = threading.Thread(target=worker, daemon=True, name=f"llm-{label}")
    thread.start()
    thread.join(total_timeout)
    if thread.is_alive():
        raise _TotalTimeout(f"tiempo total agotado ({total_timeout:.0f}s)")
    if "error" in result:
        raise result["error"]
    return result.get("value")


# --------------------------------------------------------------------------
# Lectura de configuracion
# --------------------------------------------------------------------------

def _root(cfg) -> dict:
    node = getattr(cfg, "llm", {}) or {}
    return node if isinstance(node, dict) else {}


def _section(cfg, name: str) -> dict:
    section = _root(cfg).get(name) or {}
    return section if isinstance(section, dict) else {}


def _timeout(cfg, section: dict) -> float:
    try:
        return float(section.get("timeout") or _root(cfg).get("timeout") or 60)
    except (TypeError, ValueError):
        return 60.0


def _base_url(section: dict, name: str) -> str:
    url = str(section.get("base_url") or "").strip()
    if not url and name == "cloud":
        url = PRESETS.get(str(section.get("preset") or "custom"), "")
    if not url and name == "local":
        url = DEFAULT_LOCAL_URL
    return url.rstrip("/")


def _model(section: dict) -> str:
    return str(section.get("model") or "").strip()


def _api_key(cfg, section: dict) -> str:
    root = _root(cfg)
    key = str(section.get("api_key") or root.get("api_key") or "").strip()
    if key:
        return key
    env_name = str(section.get("api_key_env") or root.get("api_key_env") or LLM_KEY)
    # Respeta el api_key_env configurado (config.toml / data/llm_config.json) y
    # acepta tambien el nombre viejo VIRALCUT_LLM_KEY si el nuevo no esta definido.
    return env_value(env_name).strip() if env_name else ""


def api_key_hint(key: str) -> str:
    """Solo los ultimos 4 caracteres: nunca se expone la clave completa."""
    return f"••••{key[-4:]}" if key else ""


def status(cfg) -> dict:
    """Resumen seguro para /api/info, el doctor y la interfaz (nunca trae claves)."""
    root = _root(cfg)
    cloud = _section(cfg, "cloud")
    local = _section(cfg, "local")
    key = _api_key(cfg, cloud)
    pool = _pool_section(cfg)
    entries = pool_status(cfg)
    return {
        "enabled": bool(root.get("enabled")),
        "mode": str(root.get("mode") or "auto"),
        "priority": str(root.get("priority") or "cloud"),
        "timeout": _timeout(cfg, {}),
        "vision_available": has_vision_provider(cfg),
        "cloud": {
            "preset": str(cloud.get("preset") or "custom"),
            "base_url": _base_url(cloud, "cloud"),
            "model": _model(cloud),
            "api_key_env": str(cloud.get("api_key_env") or LLM_KEY),
            "has_api_key": bool(key),
            "api_key_hint": api_key_hint(key),
        },
        "local": {
            "base_url": _base_url(local, "local"),
            "model": _model(local),
        },
        "pool": {
            "enabled": bool(pool.get("enabled", True)),
            "strategy": str(pool.get("strategy") or "round_robin"),
            "timeout": _pool_float(pool, "timeout", 25),
            "cooldown_minutes": _pool_float(pool, "cooldown_minutes", 15),
            "daily_cooldown_minutes": _pool_float(pool, "daily_cooldown_minutes", 60),
            "long_context_tokens": _pool_float(pool, "long_context_tokens", 6000),
            "fallback_to_local": bool(pool.get("fallback_to_local", True)),
            "providers": entries,
            "configured_count": sum(1 for p in entries if p["configured"]),
            "ready_count": sum(1 for p in entries if p["state"] == "ready"),
        },
        "presets": dict(PRESETS),
    }


def _mode(cfg) -> str:
    root = _root(cfg)
    if not root.get("enabled"):
        return "off"
    mode = str(root.get("mode") or "auto").lower()
    return mode if mode in MODES else "auto"


def _priority(cfg) -> str:
    return "local" if str(_root(cfg).get("priority") or "cloud").lower() == "local" else "cloud"


def _route(cfg) -> list[str]:
    mode = _mode(cfg)
    if mode == "off":
        return []
    if mode == "pool":
        return ["pool", "local"] if _pool_fallback(cfg) else ["pool"]
    if mode in PROVIDERS:
        return [mode]
    # auto: el pool manda si esta habilitado y hay proveedores con clave.
    if _pool_active(cfg):
        return ["pool", "local"] if _pool_fallback(cfg) else ["pool"]
    return ["local", "cloud"] if _priority(cfg) == "local" else ["cloud", "local"]


def _test_route(cfg, target: str) -> list[str]:
    """Para probar motores no hace falta activar la IA: se ignora `enabled`."""
    target = str(target or "auto").lower()
    if target == "pool":
        return ["pool"]
    if target in PROVIDERS:
        return [target]
    if _pool_active(cfg):
        return ["pool", "local"] if _pool_fallback(cfg) else ["pool"]
    return ["local", "cloud"] if _priority(cfg) == "local" else ["cloud", "local"]


def _provider(cfg, name: str) -> dict:
    section = _section(cfg, name)
    return {
        "name": name,
        "base_url": _base_url(section, name),
        "model": _model(section),
        "api_key": _api_key(cfg, section) if name == "cloud" else "",
        "timeout": _timeout(cfg, section),
        "preset": str(section.get("preset") or ""),
        "headers": dict(section.get("headers") or {}),
    }


def _headers(provider: dict) -> dict:
    """User-Agent de navegador + headers del preset + los personalizados."""
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    session_header = SESSION_HEADERS.get(provider.get("preset") or "")
    if session_header:
        headers[session_header] = SESSION_ID
    for key, value in (provider.get("headers") or {}).items():
        if value:
            headers[str(key)] = str(value)
    if provider.get("api_key"):
        headers["Authorization"] = f"Bearer {provider['api_key']}"
    return headers


def is_available(cfg) -> bool:
    """True si hay al menos un motor utilizable segun el modo elegido."""
    for name in _route(cfg):
        if name == "pool":
            if any(p["state"] == "ready" for p in pool_status(cfg)):
                return True
            continue
        provider = _provider(cfg, name)
        if not provider["base_url"]:
            continue
        if provider["model"] or name == "local":  # local puede autodetectar
            return True
    return False


# --------------------------------------------------------------------------
# Vision (Visor IA): que proveedores/modelos pueden analizar imagenes
# --------------------------------------------------------------------------

# Modelo de vision de Cloudflare Workers AI: se usa cuando el modelo principal
# configurado es solo-texto (sin penalizar su estado en el pool).
CF_VISION_MODEL = "@cf/meta/llama-3.2-11b-vision-instruct"

# Marcadores de modelos multimodales (nube y local).
_VISION_MODEL_MARKERS = (
    "gemini", "gpt-4o", "gpt-4.1", "gpt-4-turbo", "claude-3", "claude-4",
    "pixtral", "gemma-3", "gemma3", "llava", "minicpm", "vision", "-vl",
    "qwen-vl", "llama-4",
)
# Modelos conocidamente solo-texto: se omiten SIN cooldown ni penalizacion.
_TEXT_ONLY_MARKERS = ("gpt-oss", "deepseek-r1", "llama-3.3", "llama-3.1")
# Indicadores amplios para IA local (Ollama/LM Studio).
_LOCAL_VISION_MARKERS = ("vl", "vision", "llava", "minicpm", "gemma3", "gemma-3")


def is_vision_capable(provider_name: str, model_name: str) -> bool:
    """True si el proveedor/modelo puede analizar imagenes (multimodal).

    Los modelos solo-texto (llama-3.3-70b, gpt-oss, deepseek-r1, etc.) se
    reconocen y se omiten: nunca se les aplica cooldown por no tener vision.
    """
    provider = str(provider_name or "").strip().lower()
    model = str(model_name or "").strip().lower()
    if not model:
        return False
    if any(marker in model for marker in _TEXT_ONLY_MARKERS):
        return False
    if provider == "local":
        return any(marker in model for marker in _LOCAL_VISION_MARKERS)
    return any(marker in model for marker in _VISION_MODEL_MARKERS)


def has_vision_provider(cfg) -> bool:
    """True si hay al menos un proveedor de vision configurado y utilizable.

    Es un chequeo de capacidad (no mira cooldowns transitorios): lo usan
    /api/info, doctor y la puerta de entrada de vision.analyze_clip_visuals.
    """
    for name in _route(cfg):
        if name == "pool":
            pool = _pool_section(cfg)
            if not pool.get("enabled", True):
                continue
            for p in _pool_providers(cfg):
                if not p["enabled"]:
                    continue
                if not (_pool_key(p) and _pool_url(p) and p["model"]):
                    continue
                # Cloudflare siempre puede: si su modelo es solo-texto se
                # sustituye por CF_VISION_MODEL al pedir vision.
                if is_vision_capable(p["id"], p["model"]) or p["id"] == "cloudflare":
                    return True
            continue
        provider = _provider(cfg, name)
        if not provider["base_url"]:
            continue
        if name == "cloud" and not provider["api_key"]:
            continue
        if provider["model"]:
            if is_vision_capable(provider.get("preset") or name, provider["model"]):
                return True
        elif name == "local":
            # Sin modelo elegido: se autodetecta si hay alguno con vision.
            if any(is_vision_capable("local", m)
                   for m in list_local_models(provider["base_url"], timeout=2.0)):
                return True
    return False


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def _post_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    headers = dict(headers)
    headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        if exc.code == 429 and "FreeUsageLimitError" in detail:
            raise LLMError(
                "HTTP 429 - cuota gratuita agotada. Los modelos gratis de OpenCode "
                "tienen un limite de uso: proba mas tarde o elegi un modelo del plan Go."
            ) from exc
        raise LLMError(f"HTTP {exc.code} {detail or exc.reason}".strip()) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LLMError(f"sin respuesta ({exc})") from exc
    except ValueError as exc:
        raise LLMError(f"la respuesta no es JSON ({exc})") from exc


def _get_json(url: str, timeout: float, headers: dict | None = None):
    base_headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    base_headers.update(headers or {})
    request = urllib.request.Request(url, headers=base_headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - autodeteccion: nunca propaga errores
        return None


def list_local_models(base_url: str, timeout: float = 5.0) -> list[str]:
    """Modelos de Ollama (/api/tags) o de un server OpenAI (/models).

    Devuelve una lista ordenada y nunca lanza excepciones.
    """
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return []
    host = base
    for suffix in ("/v1", "/v1beta", "/openai"):
        if host.endswith(suffix):
            host = host[: -len(suffix)]
            break

    names: list[str] = []
    data = _get_json(f"{host}/api/tags", timeout)
    if isinstance(data, dict):
        for item in data.get("models") or []:
            if isinstance(item, dict):
                name = item.get("name") or item.get("model")
                if name:
                    names.append(str(name))

    if not names:
        names = _model_ids(_get_json(f"{base}/models", timeout))

    return sorted(set(names), key=str.lower)


def _model_ids(data) -> list[str]:
    items = []
    if isinstance(data, dict):
        items = data.get("data") or data.get("models") or []
    elif isinstance(data, list):
        items = data
    names = []
    for item in items:
        if isinstance(item, dict):
            name = item.get("id") or item.get("name") or item.get("model")
            if name:
                names.append(str(name))
        elif isinstance(item, str):
            names.append(item)
    return names


def list_cloud_models(base_url: str, api_key: str = "", timeout: float = 8.0,
                      preset: str = "", extra_headers: dict | None = None) -> list[str]:
    """Modelos de una API compatible con OpenAI, con clave y headers del preset."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return []
    provider = {"api_key": api_key, "preset": preset, "headers": extra_headers or {}}
    data = _get_json(f"{base}/models", timeout, _headers(provider))
    return sorted(set(_model_ids(data)), key=str.lower)


def _price(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def describe_model(item: dict) -> dict:
    """Normaliza un modelo de /models: precio, plan, si es gratis y si sirve para chat."""
    if not isinstance(item, dict):
        return {}
    cost = (item.get("cost") or {}).get("text") or {}
    price_in = _price((cost.get("input") or {}).get("price"))
    price_out = _price((cost.get("output") or {}).get("price"))
    go = item.get("go") or {}
    usage = go.get("monthly_usage") if isinstance(go, dict) else None
    recommended = str(item.get("recommended_api") or "")
    kind = str(item.get("type") or "")
    # Se muestran todos los modelos de chat, aunque el proveedor recomiende otra
    # API (responses/messages): muchos igual responden por /chat/completions.
    # Solo se ocultan embeddings, decision y otros tipos no conversacionales.
    is_chat = kind in ("", "chat")
    # Gratis solo si la API lo dice explicitamente (precio 0). Si no informa
    # precios, no se asume nada: se muestra "precio no informado".
    free = price_in == 0 and (price_out == 0 or price_out is None)
    return {
        "id": str(item.get("id") or ""),
        "name": str(item.get("name") or item.get("id") or ""),
        "description": str(item.get("description") or "")[:220],
        "family": str(item.get("family") or ""),
        "type": kind,
        "is_chat": is_chat,
        "recommended_api": recommended,
        "chat_completions": recommended in ("", "chat-completions"),
        "free": free,
        "price_in": price_in,
        "price_out": price_out,
        "monthly_usage": usage if isinstance(usage, dict) else None,
        "featured": bool(go.get("featured")) if isinstance(go, dict) else False,
        "context": (item.get("limit") or {}).get("context"),
        "base_url": "",
        "catalog": "",
    }


def _fetch_cloud_items(base: str, api_key: str, timeout: float, provider: dict) -> list[dict]:
    data = _get_json(f"{base}/models", timeout, _headers(provider))
    raw = data.get("data") if isinstance(data, dict) else data
    items = [describe_model(item) for item in (raw or []) if isinstance(item, dict)]
    for item in items:
        item["base_url"] = base
    return [item for item in items if item.get("id")]


def list_cloud_model_items(base_url: str, api_key: str = "", timeout: float = 8.0,
                           preset: str = "", extra_headers: dict | None = None) -> list[dict]:
    """Modelos con detalle (precio/plan) para mostrar en la interfaz.

    Con el catalogo de OpenCode Go se agregan ademas los modelos gratuitos del
    catalogo general de OpenCode. Cada modelo conserva su `base_url`, porque
    los gratuitos solo responden contra esa URL.
    """
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return []
    provider = {"api_key": api_key, "preset": preset, "headers": extra_headers or {}}
    items = _fetch_cloud_items(base, api_key, timeout, provider)

    if base == PRESETS["opencode_go"]:
        known = {item["id"] for item in items}
        free_base = PRESETS["opencode"]
        for item in _fetch_cloud_items(free_base, api_key, timeout, provider):
            if item["id"] in known or not (item["free"] and item["is_chat"]):
                continue
            item["catalog"] = "free"
            known.add(item["id"])
            items.append(item)

    items.sort(key=lambda item: (
        not item["is_chat"], not item["chat_completions"],
        not item["free"], not item["featured"], item["id"].lower(),
    ))
    return items


# --------------------------------------------------------------------------
# Chat
# --------------------------------------------------------------------------

def _content_text(data: dict) -> str:
    """Extrae el texto de una respuesta /chat/completions (o lanza LLMError)."""
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError("la respuesta no trae contenido") from exc
    if isinstance(content, list):  # algunos providers devuelven partes
        content = "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    text = str(content or "").strip()
    if not text:
        raise LLMError("respuesta vacia")
    return text


def _chat_provider(provider: dict, system_prompt: str, user_prompt: str, *,
                   temperature: float, max_tokens, log) -> str:
    if not provider["base_url"]:
        raise LLMError("falta la base_url")

    model = provider["model"]
    if not model and provider["name"] == "local":
        models = list_local_models(provider["base_url"], timeout=min(5.0, provider["timeout"]))
        if models:
            model = models[0]
            log(f"[ia] modelo local autodetectado: {model}")
    if not model:
        raise LLMError("falta el modelo (y no se pudo autodetectar)")

    payload = {
        "model": model,
        "temperature": float(temperature),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    # Modelos de razonamiento (gpt-oss): esfuerzo bajo y margen de tokens para
    # que el razonamiento interno no agote el limite ni deje content vacio.
    if "gpt-oss" in model.lower():
        payload["reasoning_effort"] = "low"
        payload["max_tokens"] = max(int(payload.get("max_tokens") or 0), 512)

    data = _post_json(
        f"{provider['base_url']}/chat/completions", payload, _headers(provider), provider["timeout"],
    )
    return _content_text(data)


def chat_text(system_prompt: str, user_prompt: str, cfg, *,
              temperature: float = 0.7, max_tokens=None, log=print) -> str | None:
    return _chat_routed(
        system_prompt, user_prompt, cfg,
        temperature=temperature, max_tokens=max_tokens, log=log, expect_json=False,
    )


def _chat_routed(system_prompt: str, user_prompt: str, cfg, *,
                 temperature: float, max_tokens, log, expect_json: bool = False) -> str | None:
    """Recorre la ruta de motores (pool -> local, o cloud/local segun priority)."""
    route = _route(cfg)
    if not route:
        return None

    errors = []
    for index, name in enumerate(route):
        if name == "pool":
            text = _call_pool(
                system_prompt, user_prompt, cfg,
                expect_json=expect_json, temperature=temperature,
                max_tokens=max_tokens, log=log,
            )
            if text:
                if index > 0:
                    log("[ia] respondio el pool Multi-API de respaldo")
                return text
            errors.append("pool: ningun proveedor disponible o todos fallaron")
            if index < len(route) - 1:
                log("[ia] el pool no respondio; intento con el otro motor...")
            continue

        provider = _provider(cfg, name)
        started = time.monotonic()
        try:
            text = _chat_provider(
                provider, system_prompt, user_prompt,
                temperature=temperature, max_tokens=max_tokens, log=log,
            )
            log(f"[llm] ok via {name} ({time.monotonic() - started:.1f}s)")
            if index > 0:
                log(f"[ia] respondio el motor de respaldo ({name}, modelo {provider['model'] or 'auto'})")
            return text
        except LLMError as exc:
            errors.append(f"{name}: {exc}")
            log(f"[aviso] IA {name} fallo: {exc}")
            if index < len(route) - 1:
                log("[ia] intento con el otro motor...")

    if errors:
        log("[aviso] IA no disponible -> " + " | ".join(errors))
    return None


def parse_json_object(text: str) -> dict | None:
    """Extrae un objeto JSON aunque venga en bloques markdown o con texto alrededor."""
    if not text:
        return None
    clean = str(text).strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", clean)
        clean = re.sub(r"\s*```\s*$", "", clean.strip())
    clean = clean.strip().strip("`").strip()
    match = re.search(r"\{.*\}", clean, re.S)
    candidate = match.group(0) if match else clean
    try:
        data = json.loads(candidate)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def chat_json(system_prompt: str, user_prompt: str, cfg, *,
              temperature: float = 0.7, max_tokens=None, log=print) -> dict | None:
    # expect_json=True: en el pool, un JSON invalido se descarta y se prueba
    # automaticamente el siguiente proveedor (proteccion 5).
    text = _chat_routed(
        system_prompt, user_prompt, cfg,
        temperature=temperature, max_tokens=max_tokens, log=log, expect_json=True,
    )
    return parse_json_object(text) if text else None


# --------------------------------------------------------------------------
# Chat multimodal (vision): imagenes base64 + texto, con JSON estricto
# --------------------------------------------------------------------------

def _vision_user_content(user: str, images_b64: list) -> list:
    """Contenido OpenAI multimodal: texto + image_url data:image/jpeg;base64."""
    content = [{"type": "text", "text": str(user or "")}]
    for b64 in images_b64 or []:
        text = str(b64 or "").strip()
        if text:
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{text}"},
            })
    return content


def _chat_provider_vision(provider: dict, system: str, user_content: list, *,
                          temperature: float, max_tokens, log) -> str:
    """Igual que _chat_provider pero con contenido multimodal (texto+imagenes)."""
    if not provider["base_url"]:
        raise LLMError("falta la base_url")
    model = provider["model"]
    if not model and provider["name"] == "local":
        models = list_local_models(provider["base_url"], timeout=min(5.0, provider["timeout"]))
        model = next((m for m in models if is_vision_capable("local", m)), "")
        if model:
            log(f"[ia] modelo local con vision autodetectado: {model}")
    if not model:
        raise LLMError("no hay modelo con vision (y no se pudo autodetectar)")
    payload = {
        "model": model,
        "temperature": float(temperature),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ],
    }
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    data = _post_json(
        f"{provider['base_url']}/chat/completions", payload, _headers(provider), provider["timeout"],
    )
    return _content_text(data)


def chat_vision_json(system: str, user: str, images_b64: list, cfg, *,
                     temperature: float = 0.35, max_tokens: int = 450, log=print) -> dict | None:
    """Pide un JSON estricto a un modelo con vision (pool -> cloud/local).

    Reutiliza el cliente HTTP, timeouts, User-Agent y el estado persistente
    del pool. Los proveedores solo-texto se omiten sin penalizar su estado.
    Sin proveedor de vision activo (o si todos fallan) devuelve None con un
    aviso corto: nunca rompe el pipeline.
    """
    images = [str(b64 or "").strip() for b64 in (images_b64 or []) if str(b64 or "").strip()]
    if not images:
        return None
    route = _route(cfg)
    if not route:
        log("[aviso] vision: la IA esta apagada")
        return None
    user_content = _vision_user_content(user, images)
    errors = []
    for name in route:
        if name == "pool":
            result = _call_pool_vision(
                system, user_content, cfg,
                temperature=temperature, max_tokens=max_tokens, log=log,
            )
            if result is not None:
                return result
            errors.append("pool: sin proveedores de vision disponibles")
            continue
        provider = _provider(cfg, name)
        if not provider["base_url"]:
            continue
        if provider["model"] and not is_vision_capable(provider.get("preset") or name, provider["model"]):
            continue  # motor solo-texto: se omite sin cooldown
        if name == "cloud" and not provider["api_key"]:
            continue
        started = time.monotonic()
        try:
            text = _chat_provider_vision(
                provider, system, user_content,
                temperature=temperature, max_tokens=max_tokens, log=log,
            )
        except LLMError as exc:
            errors.append(f"{name}: {exc}")
            log(f"[aviso] vision {name} fallo: {exc}")
            continue
        parsed = parse_json_object(text)
        if parsed:
            log(f"[llm-vision] ok via {name} ({time.monotonic() - started:.1f}s)")
            return parsed
        errors.append(f"{name}: JSON invalido")
    if errors:
        log("[aviso] vision IA no disponible -> " + " | ".join(errors))
    else:
        log("[aviso] vision: no hay ningun proveedor con vision activo")
    return None


# --------------------------------------------------------------------------
# Pool Multi-API: 8 proveedores gratuitos compatibles con OpenAI
# --------------------------------------------------------------------------

_DAILY_LIMIT_MARKERS = (
    "daily", "per day", "rpd", "quota exceeded", "current quota",
    "limit reached for day",
)


def _merge_dicts(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge_dicts(out[key], value)
        else:
            out[key] = value
    return out


def _pool_section(cfg) -> dict:
    """[llm.pool] fusionado sobre el catalogo por defecto de config.DEFAULTS."""
    from .config import DEFAULTS  # diferido: llm no depende de config al importarse
    defaults = (DEFAULTS.get("llm") or {}).get("pool") or {}
    return _merge_dicts(defaults, _section(cfg, "pool"))


def _pool_float(pool: dict, name: str, default: float) -> float:
    try:
        value = float(pool.get(name))
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


def _pool_providers(cfg) -> list[dict]:
    """Catalogo del pool ordenado por prioridad (cascade usa este orden)."""
    providers = _pool_section(cfg).get("providers") or {}
    out = []
    for pid, raw in providers.items():
        if not isinstance(raw, dict):
            continue
        try:
            priority = int(raw.get("priority") or 99)
        except (TypeError, ValueError):
            priority = 99
        out.append({
            "id": str(pid),
            "label": str(raw.get("label") or pid),
            "enabled": bool(raw.get("enabled", True)),
            "base_url": str(raw.get("base_url") or "").strip().rstrip("/"),
            "model": str(raw.get("model") or "").strip(),
            "api_key_env": str(raw.get("api_key_env") or "").strip(),
            "account_id_env": str(raw.get("account_id_env") or "").strip(),
            "long_context": bool(raw.get("long_context", False)),
            "priority": priority,
        })
    out.sort(key=lambda p: (p["priority"], p["id"]))
    return out


def _pool_key(provider: dict) -> str:
    env_name = provider.get("api_key_env") or ""
    return os.environ.get(env_name, "").strip() if env_name else ""


def _pool_account_id(provider: dict) -> str:
    env_name = provider.get("account_id_env") or ""
    return os.environ.get(env_name, "").strip() if env_name else ""


def _pool_url(provider: dict) -> str:
    """URL lista: sustituye {account_id} (Cloudflare); sin account_id no hay URL."""
    url = provider.get("base_url") or ""
    if "{account_id}" in url:
        account = _pool_account_id(provider)
        if not account:
            return ""
        url = url.replace("{account_id}", account)
    return url


def _pool_configured(provider: dict) -> bool:
    return bool(provider.get("base_url") and provider.get("model")
                and _pool_key(provider) and _pool_url(provider))


def _pool_active(cfg) -> bool:
    """True si el pool esta habilitado y hay al menos un proveedor con clave."""
    pool = _pool_section(cfg)
    if not pool.get("enabled", True):
        return False
    return any(p["enabled"] and _pool_configured(p) for p in _pool_providers(cfg))


def _pool_fallback(cfg) -> bool:
    return bool(_pool_section(cfg).get("fallback_to_local", True))


class _PoolState:
    """Estado del pool en memoria, protegido con threading.Lock().

    Por proveedor: cooldown_until (monotonic), cooldown_reason,
    disabled_for_session, disabled_reason, ok_count, fail_count,
    consecutive_bad_json, last_error y last_latency_ms. Ademas lleva el
    cursor de rotacion round_robin_index.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}
        self.round_robin_index = 0
        # Ruta de persistencia (data/pool_state.json); None = solo memoria.
        self.persist_path: Path | None = None

    def _persist_locked(self) -> None:
        """Guarda pausas/descartes en disco. NUNCA guarda claves ni last_error
        (puede traer detalles sensibles de la respuesta del proveedor)."""
        if self.persist_path is None:
            return
        now_wall = time.time()
        now_mono = time.monotonic()
        providers = {}
        for pid, entry in self._entries.items():
            remaining = max(0.0, entry["cooldown_until"] - now_mono)
            providers[pid] = {
                # Expiracion en tiempo de reloj: monotonic no sobrevive reinicios.
                "cooldown_until_wall": round(now_wall + remaining, 3),
                "cooldown_reason": entry["cooldown_reason"],
                "disabled_for_session": bool(entry["disabled_for_session"]),
                "disabled_reason": entry["disabled_reason"],
                "ok_count": entry["ok_count"],
                "fail_count": entry["fail_count"],
                "consecutive_bad_json": entry["consecutive_bad_json"],
                "last_latency_ms": entry["last_latency_ms"],
            }
        try:
            write_json(self.persist_path, {
                "version": 1,
                "saved_at": round(now_wall, 3),
                "round_robin_index": self.round_robin_index,
                "providers": providers,
            })
        except OSError:
            pass  # sin disco/permisos: el pool sigue funcionando en memoria

    def _entry(self, pid: str) -> dict:
        entry = self._entries.get(pid)
        if entry is None:
            entry = {
                "cooldown_until": 0.0,
                "cooldown_reason": "",
                "disabled_for_session": False,
                "disabled_reason": "",
                "ok_count": 0,
                "fail_count": 0,
                "consecutive_bad_json": 0,
                "last_error": "",
                "last_latency_ms": 0,
            }
            self._entries[pid] = entry
        return entry

    def get(self, pid: str) -> dict:
        with self._lock:
            return dict(self._entry(str(pid)))

    def snapshot(self) -> dict:
        with self._lock:
            return {pid: dict(entry) for pid, entry in self._entries.items()}

    def mark_ok(self, pid: str, latency_ms: int):
        with self._lock:
            entry = self._entry(pid)
            entry["ok_count"] += 1
            entry["consecutive_bad_json"] = 0
            entry["last_latency_ms"] = int(latency_ms)
            entry["last_error"] = ""
            self._persist_locked()

    def mark_fail(self, pid: str, error: str):
        with self._lock:
            entry = self._entry(pid)
            entry["fail_count"] += 1
            entry["last_error"] = str(error)[:300]
            self._persist_locked()

    def cooldown(self, pid: str, seconds: float, reason: str):
        with self._lock:
            entry = self._entry(pid)
            until = time.monotonic() + max(0.0, float(seconds))
            # una pausa diaria no se acorta por un 429 normal posterior
            entry["cooldown_until"] = max(entry["cooldown_until"], until)
            entry["cooldown_reason"] = str(reason)
            self._persist_locked()

    def disable(self, pid: str, reason: str):
        with self._lock:
            entry = self._entry(pid)
            entry["disabled_for_session"] = True
            entry["disabled_reason"] = str(reason)
            self._persist_locked()

    def bad_json(self, pid: str) -> int:
        with self._lock:
            entry = self._entry(pid)
            entry["consecutive_bad_json"] += 1
            self._persist_locked()
            return entry["consecutive_bad_json"]

    def take_turn(self, count: int) -> int:
        """Cursor round-robin: punto de inicio de esta llamada (rota siempre)."""
        with self._lock:
            index = self.round_robin_index % max(1, int(count))
            self.round_robin_index += 1
            return index

    def reset(self, pid: str | None = None) -> dict:
        with self._lock:
            if pid is None:
                ids = sorted(self._entries)
                self._entries.clear()
                self.round_robin_index = 0
            else:
                ids = [str(pid)]
                self._entries.pop(str(pid), None)
            self._persist_locked()
            return {"reset": ids, "round_robin_index": self.round_robin_index}


_POOL_STATE = _PoolState()


def configure_pool_persistence(data_dir) -> int:
    """Activa data/pool_state.json y recarga pausas/descartes al arrancar.

    Con data_dir None se desactiva la persistencia. Devuelve cuantos
    proveedores se restauraron. Los cooldowns persisten con expiracion en
    tiempo de reloj y se reconvierten a monotonic al cargar (los vencidos
    quedan listos otra vez). Nunca se guardan API keys.
    """
    if data_dir is None:
        _POOL_STATE.persist_path = None
        return 0
    path = Path(data_dir) / "pool_state.json"
    _POOL_STATE.persist_path = path
    data = read_json(path, {}) or {}
    providers = data.get("providers") if isinstance(data, dict) else None
    if not isinstance(providers, dict):
        return 0
    now_wall = time.time()
    now_mono = time.monotonic()
    restored = 0
    with _POOL_STATE._lock:
        for pid, raw in providers.items():
            if not isinstance(raw, dict):
                continue
            entry = _POOL_STATE._entry(str(pid))
            try:
                remaining = max(0.0, float(raw.get("cooldown_until_wall") or 0.0) - now_wall)
            except (TypeError, ValueError):
                remaining = 0.0
            entry["cooldown_until"] = now_mono + remaining
            entry["cooldown_reason"] = str(raw.get("cooldown_reason") or "")
            entry["disabled_for_session"] = bool(raw.get("disabled_for_session"))
            entry["disabled_reason"] = str(raw.get("disabled_reason") or "")
            for key in ("ok_count", "fail_count", "consecutive_bad_json", "last_latency_ms"):
                try:
                    entry[key] = int(raw.get(key) or 0)
                except (TypeError, ValueError):
                    entry[key] = 0
            restored += 1
        try:
            _POOL_STATE.round_robin_index = int(data.get("round_robin_index") or 0)
        except (TypeError, ValueError):
            pass
    return restored


def reset_pool_state(provider_id: str | None = None) -> dict:
    """Limpia pausas (cooldown) y descartes de sesion: todo el pool o un proveedor."""
    return _POOL_STATE.reset(provider_id)


def pool_status(cfg) -> list[dict]:
    """Estado seguro de los proveedores del pool (nunca expone claves completas)."""
    root_on = bool(_root(cfg).get("enabled"))
    pool = _pool_section(cfg)
    pool_on = bool(pool.get("enabled", True))
    now = time.monotonic()
    out = []
    for p in _pool_providers(cfg):
        st = _POOL_STATE.get(p["id"])
        key = _pool_key(p)
        url = _pool_url(p)
        configured = bool(p["base_url"] and p["model"] and key and url)
        remaining = max(0, int(round(st["cooldown_until"] - now)))
        if not (root_on and pool_on and p["enabled"]):
            state = "off"
        elif not configured:
            state = "unconfigured"
        elif st["disabled_for_session"]:
            state = "disabled"
        elif remaining > 0:
            state = "cooldown"
        else:
            state = "ready"
        reason = ""
        if state == "disabled":
            reason = st["disabled_reason"]
        elif state == "cooldown":
            reason = st["cooldown_reason"]
        entry = {
            "id": p["id"],
            "label": p["label"],
            "enabled": p["enabled"],
            "configured": configured,
            "has_key": bool(key),
            "key_hint": api_key_hint(key),
            "model": p["model"],
            "base_url": p["base_url"],
            "long_context": p["long_context"],
            "priority": p["priority"],
            "state": state,
            "cooldown_remaining_s": remaining if state == "cooldown" else 0,
            "reason": reason,
            "ok_count": st["ok_count"],
            "fail_count": st["fail_count"],
            "last_latency_ms": st["last_latency_ms"],
        }
        if p["account_id_env"] or "{account_id}" in p["base_url"]:
            entry["has_account_id"] = bool(_pool_account_id(p))
        out.append(entry)
    return out


class _PoolHTTPError(LLMError):
    """HTTP del pool con codigo, cuerpo y Retry-After para decidir la pausa."""

    def __init__(self, code: int, detail: str = "", retry_after=None):
        super().__init__(f"HTTP {code} {detail}".strip())
        self.code = int(code)
        self.detail = detail or ""
        self.retry_after = retry_after


def _pool_post_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    headers = dict(headers)
    headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:500]
        except Exception:  # noqa: BLE001
            pass
        retry_after = None
        try:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
        except Exception:  # noqa: BLE001
            pass
        raise _PoolHTTPError(exc.code, detail, retry_after) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LLMError(f"sin respuesta ({exc})") from exc
    except ValueError as exc:
        raise LLMError(f"la respuesta no es JSON ({exc})") from exc


def _retry_after_seconds(value) -> float | None:
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _pool_headers(provider: dict, api_key: str) -> dict:
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {api_key}",
    }
    if provider.get("id") == "openrouter":
        headers["HTTP-Referer"] = OPENROUTER_REFERER
        headers["X-Title"] = OPENROUTER_TITLE
    return headers


def _chat_pool_provider(provider: dict, system: str, user: str, *,
                        temperature: float, max_tokens, timeout: float) -> str:
    payload = {
        "model": provider["model"],
        "temperature": float(temperature),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if "gpt-oss" in str(provider["model"]).lower():
        payload["reasoning_effort"] = "low"
        payload["max_tokens"] = max(int(payload.get("max_tokens") or 0), 512)
    data = _pool_post_json(
        f"{provider['base_url']}/chat/completions", payload,
        _pool_headers(provider, provider["api_key"]), timeout,
    )
    return _content_text(data)


def _pool_handle_http_error(pid: str, exc: _PoolHTTPError,
                            cooldown_s: float, daily_s: float, log):
    """Proteccion 4: 401/402/403 descarta la sesion; 429/5xx pausa y salta."""
    code = exc.code
    if code in (401, 403):
        _POOL_STATE.disable(pid, f"HTTP {code} (clave/permisos)")
        log(f"[llm] {pid} desactivado por error de clave/permisos (401/403)")
        return
    if code == 402:
        _POOL_STATE.disable(pid, "HTTP 402 (requiere plan de pago)")
        log(f"[llm] {pid} desactivado: requiere plan de pago o presupuesto (402)")
        return
    if code == 429:
        body = (exc.detail or "").lower()
        daily = any(marker in body for marker in _DAILY_LIMIT_MARKERS)
        seconds = daily_s if daily else cooldown_s
        retry = _retry_after_seconds(exc.retry_after)
        if retry and retry > seconds:
            seconds = retry
        reason = "limite diario de cuota" if daily else "HTTP 429 (limite de uso)"
        _POOL_STATE.cooldown(pid, seconds, reason)
        log(f"[llm] {pid} en pausa {int(round(seconds / 60))} min: {reason}")
        return
    if code in (500, 502, 503, 504):
        _POOL_STATE.cooldown(pid, cooldown_s, f"HTTP {code}")
        log(f"[llm] {pid} en pausa {int(cooldown_s // 60)} min por HTTP {code}")
        return
    log(f"[llm] {pid} fallo: HTTP {code}")


def _call_pool(system: str, user: str, cfg, *, expect_json: bool = False,
               temperature: float = 0.7, max_tokens=None, log=print) -> str | None:
    """Reparte la llamada entre los proveedores del pool con las 5 protecciones."""
    pool = _pool_section(cfg)
    if not pool.get("enabled", True):
        return None
    timeout = _pool_float(pool, "timeout", 25)
    total_timeout = _pool_float(pool, "total_timeout", 30)
    cooldown_s = _pool_float(pool, "cooldown_minutes", 15) * 60
    daily_s = _pool_float(pool, "daily_cooldown_minutes", 60) * 60
    long_threshold = _pool_float(pool, "long_context_tokens", 6000)
    strategy = "cascade" if str(pool.get("strategy") or "").strip().lower() == "cascade" else "round_robin"

    # Proteccion 1: filtrado previo (descartes de sesion, cooldown activo,
    # desactivados, sin clave o sin account_id en Cloudflare).
    now = time.monotonic()
    eligible = []
    for p in _pool_providers(cfg):
        if not p["enabled"]:
            continue
        st = _POOL_STATE.get(p["id"])
        if st["disabled_for_session"] or now < st["cooldown_until"]:
            continue
        key = _pool_key(p)
        url = _pool_url(p)
        if not key or not url or not p["model"]:
            continue
        eligible.append({**p, "api_key": key, "base_url": url})
    if not eligible:
        return None

    # Proteccion 2: texto largo -> primero ventana grande (gemini/mistral y
    # luego openrouter); los de limite bajo por minuto quedan fuera salvo que
    # no haya ningun proveedor long_context disponible.
    tokens = (len(system or "") + len(user or "")) // 4
    if tokens >= long_threshold:
        long_ones = [p for p in eligible if p["long_context"]]
        if long_ones:
            preferred = {"gemini": 0, "mistral": 1, "openrouter": 2}
            long_ones.sort(key=lambda p: (preferred.get(p["id"], 3), p["priority"]))
            eligible = long_ones

    # Proteccion 3: round_robin rota el punto de inicio en cada llamada;
    # cascade mantiene el orden fijo por prioridad.
    if strategy == "round_robin" and tokens < long_threshold and len(eligible) > 1:
        start = _POOL_STATE.take_turn(len(eligible))
        eligible = eligible[start:] + eligible[:start]

    errors = []
    for p in eligible:
        pid = p["id"]
        started = time.monotonic()
        try:
            text = _call_with_deadline(
                lambda p=p: _chat_pool_provider(
                    p, system, user,
                    temperature=temperature, max_tokens=max_tokens, timeout=timeout,
                ),
                total_timeout, f"pool-{pid}",
            )
        except _PoolHTTPError as exc:
            _POOL_STATE.mark_fail(pid, str(exc))
            errors.append(f"{pid}: {exc}")
            _pool_handle_http_error(pid, exc, cooldown_s, daily_s, log)
            continue
        except _TotalTimeout as exc:
            # Plazo total agotado: pausa corta (no 15 min) y siguiente proveedor.
            _POOL_STATE.mark_fail(pid, str(exc))
            _POOL_STATE.cooldown(pid, _TOTAL_TIMEOUT_COOLDOWN_S, f"tiempo total: {exc}")
            errors.append(f"{pid}: {exc}")
            log(f"[llm] {pid} supero el tiempo total; pausa corta y sigo con otro")
            continue
        except LLMError as exc:
            # Proteccion 4: timeout corto o error de red -> pausa y siguiente.
            _POOL_STATE.mark_fail(pid, str(exc))
            _POOL_STATE.cooldown(pid, cooldown_s, f"red/timeout: {exc}")
            errors.append(f"{pid}: {exc}")
            log(f"[llm] {pid} sin respuesta ({exc}); pausa {int(cooldown_s // 60)} min y sigo con otro")
            continue

        latency_ms = int((time.monotonic() - started) * 1000)
        # Proteccion 5: JSON estricto; si no parsea a un dict no vacio se
        # descarta la respuesta y se prueba el siguiente proveedor.
        if expect_json and not parse_json_object(text):
            bad = _POOL_STATE.bad_json(pid)
            _POOL_STATE.mark_fail(pid, "JSON invalido o vacio")
            errors.append(f"{pid}: JSON invalido")
            log(f"[llm] {pid} devolvio JSON invalido ({bad}/3); pruebo otro proveedor")
            if bad >= 3:
                _POOL_STATE.cooldown(pid, 300, "3 respuestas JSON invalidas seguidas")
                log(f"[llm] {pid} en pausa 5 min por JSON invalido repetido")
            continue
        _POOL_STATE.mark_ok(pid, latency_ms)
        log(f"[llm] ok via {pid} ({latency_ms / 1000:.1f}s)")
        return text

    if errors:
        log("[aviso] pool IA agotado -> " + " | ".join(errors))
    return None


def _call_pool_vision(system: str, user_content: list, cfg, *,
                      temperature: float = 0.35, max_tokens: int = 450, log=print) -> dict | None:
    """Como _call_pool pero multimodal: solo proveedores con vision.

    Los proveedores solo-texto se saltan SIN tocar su estado (ni cooldown ni
    fail_count). Cloudflare, si esta configurado con cuenta y token, usa su
    modelo de vision aunque el principal sea solo-texto.
    """
    pool = _pool_section(cfg)
    if not pool.get("enabled", True):
        return None
    timeout = _pool_float(pool, "timeout", 25)
    vision_total_timeout = _pool_float(pool, "vision_total_timeout", 45)
    cooldown_s = _pool_float(pool, "cooldown_minutes", 15) * 60
    daily_s = _pool_float(pool, "daily_cooldown_minutes", 60) * 60
    strategy = "cascade" if str(pool.get("strategy") or "").strip().lower() == "cascade" else "round_robin"

    now = time.monotonic()
    eligible = []
    for p in _pool_providers(cfg):
        if not p["enabled"]:
            continue
        st = _POOL_STATE.get(p["id"])
        if st["disabled_for_session"] or now < st["cooldown_until"]:
            continue
        key = _pool_key(p)
        url = _pool_url(p)
        if not key or not url or not p["model"]:
            continue
        model = p["model"]
        if not is_vision_capable(p["id"], model):
            if p["id"] == "cloudflare":
                model = CF_VISION_MODEL  # sustitucion solo para esta llamada
            else:
                continue  # solo-texto: omitido sin penalizar su estado
        eligible.append({**p, "api_key": key, "base_url": url, "model": model})
    if not eligible:
        return None

    if strategy == "round_robin" and len(eligible) > 1:
        start = _POOL_STATE.take_turn(len(eligible))
        eligible = eligible[start:] + eligible[:start]

    errors = []
    for p in eligible:
        pid = p["id"]
        started = time.monotonic()
        payload = {
            "model": p["model"],
            "temperature": float(temperature),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_content},
            ],
        }
        if max_tokens:
            payload["max_tokens"] = int(max_tokens)
        try:
            data = _call_with_deadline(
                lambda p=p, payload=payload: _pool_post_json(
                    f"{p['base_url']}/chat/completions", payload,
                    _pool_headers(p, p["api_key"]), timeout,
                ),
                vision_total_timeout, f"vision-{pid}",
            )
            text = _content_text(data)
        except _PoolHTTPError as exc:
            _POOL_STATE.mark_fail(pid, str(exc))
            errors.append(f"{pid}: {exc}")
            _pool_handle_http_error(pid, exc, cooldown_s, daily_s, log)
            continue
        except _TotalTimeout as exc:
            _POOL_STATE.mark_fail(pid, str(exc))
            _POOL_STATE.cooldown(pid, _TOTAL_TIMEOUT_COOLDOWN_S, f"tiempo total: {exc}")
            errors.append(f"{pid}: {exc}")
            log(f"[llm-vision] {pid} supero el tiempo total; pausa corta y sigo con otro")
            continue
        except LLMError as exc:
            _POOL_STATE.mark_fail(pid, str(exc))
            _POOL_STATE.cooldown(pid, cooldown_s, f"red/timeout: {exc}")
            errors.append(f"{pid}: {exc}")
            log(f"[llm-vision] {pid} sin respuesta ({exc}); pausa y sigo con otro")
            continue

        latency_ms = int((time.monotonic() - started) * 1000)
        parsed = parse_json_object(text)
        if not parsed:
            bad = _POOL_STATE.bad_json(pid)
            _POOL_STATE.mark_fail(pid, "JSON invalido o vacio (vision)")
            errors.append(f"{pid}: JSON invalido")
            log(f"[llm-vision] {pid} devolvio JSON invalido ({bad}/3); pruebo otro")
            if bad >= 3:
                _POOL_STATE.cooldown(pid, 300, "3 respuestas JSON invalidas seguidas")
            continue
        _POOL_STATE.mark_ok(pid, latency_ms)
        log(f"[llm-vision] ok via {pid} ({latency_ms / 1000:.1f}s)")
        return parsed

    if errors:
        log("[aviso] pool de vision agotado -> " + " | ".join(errors))
    return None


def test_pool_provider(cfg, provider_id: str, overrides: dict | None = None) -> dict:
    """Prueba un proveedor concreto del pool pidiendo {"ok": true}.

    Acepta overrides (base_url/model/api_key/account_id/timeout) para probar
    antes de guardar. Es una prueba manual: no aplica cooldown ni descartes.
    """
    started = time.monotonic()
    pid = str(provider_id or "")
    pool = _pool_section(cfg)
    known = {p["id"]: p for p in _pool_providers(cfg)}
    base = known.get(pid)

    def fail(detail: str, model: str = "") -> dict:
        return {
            "ok": False, "provider": pid, "model": model,
            "latency_ms": int((time.monotonic() - started) * 1000), "detail": detail,
        }

    if base is None:
        return fail(f"proveedor desconocido: {pid}")

    ov = overrides if isinstance(overrides, dict) else {}
    provider = dict(base)
    provider["base_url"] = str(ov.get("base_url") or base["base_url"]).strip().rstrip("/")
    provider["model"] = str(ov.get("model") or base["model"]).strip()
    if ov.get("account_id_env"):
        provider["account_id_env"] = str(ov["account_id_env"])
    key = str(ov.get("api_key") or "").strip() or _pool_key(provider)
    account = str(ov.get("account_id") or "").strip() or _pool_account_id(provider)
    url = provider["base_url"]
    if "{account_id}" in url:
        if not account:
            return fail(f"falta {provider['account_id_env'] or 'CF_ACCOUNT_ID'} en .env", provider["model"])
        url = url.replace("{account_id}", account)
    if not key:
        return fail(f"falta la clave {provider['api_key_env']} en .env", provider["model"])
    if not url or not provider["model"]:
        return fail("falta base_url o modelo", provider["model"])

    timeout = _pool_float(ov, "timeout", _pool_float(pool, "timeout", 25))
    payload = {
        "model": provider["model"],
        "temperature": 0.0,
        "max_tokens": 256,
        "messages": [
            {"role": "system", "content": JSON_SYSTEM},
            {"role": "user", "content": 'Devuelve exactamente {"ok": true}'},
        ],
    }
    if "gpt-oss" in provider["model"].lower():
        payload["reasoning_effort"] = "low"
    try:
        data = _pool_post_json(
            f"{url}/chat/completions", payload, _pool_headers(provider, key), timeout,
        )
        text = _content_text(data)
    except LLMError as exc:
        _POOL_STATE.mark_fail(pid, str(exc))
        return fail(str(exc), provider["model"])

    latency = int((time.monotonic() - started) * 1000)
    parsed = parse_json_object(text)
    ok = bool(parsed and parsed.get("ok") is True) or '"ok"' in text.lower()
    if ok:
        _POOL_STATE.mark_ok(pid, latency)
    else:
        _POOL_STATE.mark_fail(pid, "JSON inesperado en la prueba")
    return {
        "ok": ok,
        "provider": pid,
        "model": provider["model"],
        "latency_ms": latency,
        "detail": "respuesta correcta" if ok else f"respondio, pero no con el JSON esperado: {text[:90]}",
    }


# --------------------------------------------------------------------------
# Prueba de conexion
# --------------------------------------------------------------------------

def test_connection(cfg, target: str = "auto") -> dict:
    started = time.time()
    route = _test_route(cfg, target)
    errors = []

    for name in route:
        if name == "pool":
            for entry in pool_status(cfg):
                if entry["state"] != "ready":
                    continue
                result = test_pool_provider(cfg, entry["id"])
                if result.get("ok"):
                    return result
                errors.append(f"{entry['id']}: {result.get('detail')}")
            continue
        provider = _provider(cfg, name)
        if not provider["base_url"]:
            errors.append(f"{name}: falta la base_url")
            continue
        if name == "local" and not provider["model"]:
            models = list_local_models(provider["base_url"], timeout=5.0)
            if models:
                provider["model"] = models[0]
        if not provider["model"]:
            errors.append(f"{name}: falta el modelo")
            continue

        try:
            text = _chat_provider(
                provider, JSON_SYSTEM, 'Devuelve exactamente {"ok": true}',
                temperature=0.0, max_tokens=256, log=lambda *args: None,
            )
        except LLMError as exc:
            errors.append(f"{name}: {exc}")
            continue

        latency = int((time.time() - started) * 1000)
        parsed = parse_json_object(text)
        ok = bool(parsed and parsed.get("ok") is True) or '"ok"' in text.lower()
        return {
            "ok": ok,
            "provider": name,
            "model": provider["model"],
            "latency_ms": latency,
            "detail": "respuesta correcta" if ok else f"respondio, pero no con el JSON esperado: {text[:90]}",
        }

    return {
        "ok": False,
        "provider": route[-1] if route else str(target),
        "model": "",
        "latency_ms": int((time.time() - started) * 1000),
        "detail": " | ".join(errors) or "no hay motores configurados",
    }
