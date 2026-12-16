"""Generador de portadas 1080x1920 de alto impacto (viral, meme, limpia o IA).

El frame se elige por nitidez/contraste y se reutiliza el mismo encuadre del
clip. El titulo jocoso viene de metadata.cover_title. La portada IA usa
Cloudflare Flux solo para el fondo y siempre puede caer al estilo viral.
"""
from __future__ import annotations

import base64
import io
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import llm, vision
from .media import ffmpeg, probe
from .metadata import output_language
from .render import WATERMARK_POSITIONS, _font_file, _layout_filter
from .util import clamp, ensure_dir, run

BADGES = {
    "es": {"mixto": "MOMENTO ÉPICO", "humor": "ME MUERO DE RISA",
           "polemica": "POLÉMICA", "viral": "NO PUEDE SER"},
    "en": {"mixto": "EPIC MOMENT", "humor": "TOO FUNNY",
           "polemica": "HEATED", "viral": "CAN'T BE REAL"},
    "pt": {"mixto": "MOMENTO ÉPICO", "humor": "MORRI DE RIR",
           "polemica": "POLÊMICA", "viral": "NÃO PODE SER"},
    "fr": {"mixto": "MOMENT ÉPIQUE", "humor": "TROP DRÔLE",
           "polemica": "ÇA CHAUFFE", "viral": "PAS POSSIBLE"},
}
YELLOW = (255, 214, 10)  # #FFD60A
WHITE = (255, 255, 255)
INK = (15, 15, 20)

CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4/accounts"
DEFAULT_AI_COVER_MODEL = "@cf/black-forest-labs/flux-1-schnell"
AI_PROMPT_SUFFIX = (
    "no text, no letters, no typography, no watermark, no logos, "
    "vertical 9:16 composition"
)


def _sharpness(cv2, path) -> float:
    image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if image is None:
        return 0.0
    image = cv2.resize(image, (480, 270))
    return float(cv2.Laplacian(image, cv2.CV_64F).var()) + float(image.std()) * 0.5


def _candidate_times(start: float, end: float) -> list:
    duration = max(0.5, end - start)
    margin = min(1.0, duration * 0.1)  # evita el primer y ultimo segundo
    low = start + margin
    high = max(low + 0.2, end - margin)
    return [low + (high - low) * index / 4 for index in range(5)]


def _best_frame(source, start, end, cfg, temp_dir, log):
    frames = []
    for index, moment in enumerate(_candidate_times(start, end)):
        out = Path(temp_dir) / f"cover_frame_{index}.png"
        proc = run([
            ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
            "-ss", f"{moment:.3f}", "-i", str(source), "-frames:v", "1", str(out),
        ], timeout=180)
        if proc.returncode == 0 and out.exists():
            frames.append((moment, out))
    if not frames:
        raise RuntimeError("no pude extraer frames para la portada")
    try:
        import cv2

        best = max(frames, key=lambda item: _sharpness(cv2, item[1]))
        log(f"[ok] portada: frame {best[0]:.1f}s (el mas nitido de {len(frames)})")
        return best
    except Exception:  # noqa: BLE001 - sin OpenCV: punto al 35%
        return frames[1]


def _base_frame(source, moment, cfg, layout, out_path):
    """Frame encuadrado a 1080x1920 con el mismo layout del clip, sin texto."""
    info = probe(source, cfg)
    width = int(cfg.render["width"])
    height = int(cfg.render["height"])
    chain = _layout_filter(info, cfg, width, height, layout)
    graph = f"{chain},fps=30,format=yuv420p[vout]"
    proc = run([
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-ss", f"{moment:.3f}", "-i", str(source), "-frames:v", "1",
        "-filter_complex", graph, "-map", "[vout]", "-q:v", "2", str(out_path),
    ], timeout=300)
    if proc.returncode != 0 or not Path(out_path).exists():
        raise RuntimeError(f"no pude encuadrar la portada:\n{(proc.stderr or '')[-800:]}")
    return Path(out_path)


# --------------------------------------------------------------------------
# Utilidades con Pillow
# --------------------------------------------------------------------------

def _font(size: int):
    from PIL import ImageFont

    path = _font_file()
    if path:
        return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def _font_height(font) -> int:
    size = getattr(font, "size", None)
    return int(size * 1.18) if size else 40


def _wrap(draw, text, font, max_width, max_lines=3):
    words = str(text).split()
    lines, current = [], ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and draw.textlength(candidate, font=font) > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and draw.textlength(last + "...", font=font) > max_width:
            parts = last.rsplit(" ", 1)
            last = parts[0] if len(parts) > 1 else last[:-1]
        lines[-1] = last.strip() + "..."
    return lines


def _draw_lines(draw, lines, font, center_x, top_y, *, stroke=8):
    """Titular centrado: todas las lineas en blanco y la ultima en amarillo."""
    line_h = _font_height(font)
    for index, line in enumerate(lines):
        color = YELLOW if index == len(lines) - 1 else WHITE
        draw.text(
            (center_x, top_y + line_h * (index + 0.5)), line, font=font,
            fill=color, stroke_width=stroke, stroke_fill=(0, 0, 0), anchor="mm",
        )
    return top_y + line_h * len(lines)


def _shade(base, *, bottom_start=0.55, bottom_alpha=238, top_alpha=105, top_end=0.22):
    """Degradado elegante: leve arriba (marca de agua) y oscuro abajo (titular)."""
    from PIL import Image

    width, height = base.size
    mask = Image.new("L", (1, height))
    bottom_start_y = int(height * bottom_start)
    top_end_y = max(1, int(height * top_end))
    span = max(1, height - bottom_start_y)
    for y in range(height):
        alpha = 0
        if y < top_end_y:
            alpha = int(top_alpha * (1.0 - y / top_end_y) ** 2)
        if y >= bottom_start_y:
            t = (y - bottom_start_y) / span
            alpha = max(alpha, int(bottom_alpha * (t ** 0.65)))
        mask.putpixel((0, y), alpha)
    shade = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    shade.putalpha(mask.resize((width, height), Image.BILINEAR))
    return Image.alpha_composite(base, shade)


def _default_badge(cfg) -> str:
    language = output_language(cfg)
    badges = BADGES.get(language, BADGES["es"])
    raw = cfg.analysis.get("editorial_presets")
    presets = []
    if isinstance(raw, (list, tuple)):
        presets = [str(item).lower() for item in raw if str(item).lower() in badges]
        presets = [name for name in presets if name != "mixto"]
    if len(presets) == 1:
        return badges[presets[0]]
    preset = str(cfg.analysis.get("editorial_preset", "mixto"))
    if preset in badges and preset != "mixto":
        return badges[preset]
    return badges["mixto"]


def _viral_cover(image, title, badge, cfg, *, meme=False):
    """Portada de pantalla completa: degradado, pildora y titular 2-3 lineas."""
    from PIL import ImageDraw

    width, height = image.size
    base = _shade(image.convert("RGBA"))
    draw = ImageDraw.Draw(base)

    label = (
        (badge or "").strip()
        or str(cfg.render.get("cover_badge", "") or "").strip()
        or _default_badge(cfg)
    ).upper()
    title_text = " ".join(str(title or "MIRA ESTO").split()).upper() or "MIRA ESTO"

    font_size = int(width * (0.104 if meme else 0.098))
    max_width = width * 0.86
    # Ajusta el tamano hasta que el titular entre completo en 2-3 lineas.
    while True:
        font = _font(font_size)
        lines = _wrap(draw, title_text, font, max_width, None)
        if len(lines) <= 3 or font_size <= 62:
            break
        font_size = max(62, int(font_size * 0.9))
    if len(lines) > 3:
        lines = _wrap(draw, title_text, font, max_width, 3)
    line_h = _font_height(font)
    total = line_h * len(lines)

    # Bloque del titular centrado en la zona media-baja de la portada.
    top = max(height * 0.42, height * 0.785 - total / 2)
    stroke = max(6, int(font_size * 0.075))
    _draw_lines(draw, lines, font, width / 2, top, stroke=stroke)

    # Pildora centrada justo encima del titular (nunca cerca de la marca de agua).
    pill_size = int(width * 0.042)
    pill_font = _font(pill_size)
    while draw.textlength(label, font=pill_font) > width * 0.80 and pill_size > 22:
        pill_size -= 2
        pill_font = _font(pill_size)
    pad_x = int(width * 0.026)
    pill_w = draw.textlength(label, font=pill_font) + pad_x * 2
    pill_h = int(_font_height(pill_font) * 1.55)
    x0 = (width - pill_w) / 2
    y0 = max(height * 0.40, top - pill_h - height * 0.024)
    draw.rounded_rectangle([x0, y0, x0 + pill_w, y0 + pill_h], radius=pill_h / 2, fill=YELLOW + (255,))
    draw.text((width / 2, y0 + pill_h / 2), label, font=pill_font, fill=INK, anchor="mm")
    return base


def _meme_cover(image, title, badge, cfg):
    """El estilo meme usa la misma portada vertical de pantalla completa."""
    return _viral_cover(image, title, badge, cfg, meme=True)


def _stamp_watermark(image, cfg):
    """Marca de agua de la pagina (texto y/o logo PNG) sobre la portada."""
    if not cfg.render.get("watermark_enabled"):
        return image
    from PIL import Image, ImageDraw

    mode = str(cfg.render.get("watermark_mode", "text")).lower()
    text = str(cfg.render.get("watermark_text", "") or "").strip()
    logo = str(cfg.render.get("watermark_image", "") or "").strip()
    opacity = clamp(float(cfg.render.get("watermark_opacity", 0.75)), 0.15, 1.0)
    scale = clamp(float(cfg.render.get("watermark_scale", 0.16)), 0.05, 0.6)
    position = str(cfg.render.get("watermark_position", "top-right"))
    width, height = image.size

    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _font(max(20, int(width * scale * 0.40)))

    def place(box_w, box_h):
        x = 44 if position.endswith("left") else width - box_w - 44
        y = 90 if position.startswith("top") else height - box_h - 260
        return int(x), int(y)

    logo_img = None
    if mode in ("image", "both") and logo and Path(logo).exists():
        logo_img = Image.open(logo).convert("RGBA")
        logo_w = max(24, int(width * scale))
        logo_h = int(logo_w * logo_img.size[1] / max(1, logo_img.size[0]))
        logo_img = logo_img.resize((logo_w, logo_h))
        logo_img.putalpha(logo_img.getchannel("A").point(lambda a: int(a * opacity)))
        overlay.alpha_composite(logo_img, place(logo_w, logo_h))

    if text and mode in ("text", "both"):
        box = draw.textbbox((0, 0), text, font=font)
        x, y = place(box[2] - box[0], box[3] - box[1])
        if logo_img is not None and position.startswith("top"):
            y = int(90 + logo_img.size[1] + 14)
        draw.text(
            (x, y), text, font=font,
            fill=(255, 255, 255, int(255 * opacity)),
            stroke_width=2, stroke_fill=(0, 0, 0, int(255 * opacity)),
        )
    return Image.alpha_composite(image.convert("RGBA"), overlay)


# --------------------------------------------------------------------------
# Portada IA: prompt y fondo Cloudflare Flux (sin secretos en logs)
# --------------------------------------------------------------------------

def is_ai_cover_available(cfg=None) -> bool:
    """True solo si estan las dos credenciales Cloudflare en el entorno."""
    _ = cfg  # load_config ya fusiono .env en os.environ; nunca leemos el archivo.
    return bool(os.environ.get("CF_ACCOUNT_ID", "").strip()
                and os.environ.get("CF_API_TOKEN", "").strip())


def _cover_ai_timeout(cfg) -> float:
    try:
        value = float((getattr(cfg, "render", {}) or {}).get("cover_ai_timeout", 30))
    except (TypeError, ValueError):
        value = 30.0
    return clamp(value, 1.0, 120.0)


def _cover_ai_steps(cfg) -> int:
    try:
        value = int((getattr(cfg, "render", {}) or {}).get("cover_ai_steps", 4))
    except (TypeError, ValueError):
        value = 4
    return int(clamp(value, 1, 8))


def _complete_ai_prompt(prompt: str) -> str:
    clean = " ".join(str(prompt or "").split()).strip().strip('"')
    required = (
        "no text", "no letters", "no typography", "no watermark", "no logos",
        "vertical 9:16 composition",
    )
    lowered = clean.lower()
    if clean and not all(item in lowered for item in required):
        clean = f"{clean}. {AI_PROMPT_SUFFIX}"
    return clean[:2000].strip()


def build_ai_cover_prompt(cover_title, *, title="", summary="", editorial_preset="mixto",
                          cfg=None, log=print, visual_context="", transcript_excerpt="") -> str:
    """Prompt visual breve en ingles, siempre con composicion anti-texto.

    `visual_context` (lo que realmente se ve en pantalla) manda sobre el titulo:
    evita que Flux dibuje literalmente un modismo o un sarcasmo del titular.
    `transcript_excerpt` aporta contexto sin interpretarse de forma literal.
    """
    presets = {
        "humor": "a joyful expressive reaction and playful energy",
        "polemica": "an intense debate with dramatic expressive gestures",
        "viral": "an unexpected must-watch moment with bold visual energy",
        "mixto": "an engaging real-life social media moment",
    }
    preset = str(editorial_preset or "mixto").lower()
    visual = " ".join(str(visual_context or "").split())[:400]
    excerpt = " ".join(str(transcript_excerpt or "").split())[:400]
    subject = " ".join(str(title or cover_title or summary or "").split())[:260]
    if not subject:
        subject = "an unexpected viral moment"
    if visual:
        concept = (
            f"Cinematic vertical viral thumbnail depicting the real on-screen scene: {visual}. "
            f"{presets.get(preset, presets['mixto'])}. "
        )
    else:
        concept = (
            f"Cinematic vertical viral thumbnail about {subject}. {presets.get(preset, presets['mixto'])}. "
        )
    base = _complete_ai_prompt(
        concept +
        "One clear centered subject, dramatic cinematic lighting, vivid colors, high contrast, "
        "sharp detail, uncluttered background, generous clean dark space in the lower third "
        "for later typography"
    )
    if cfg is None or not llm.is_available(cfg):
        return base

    system = (
        "You create concise English visual prompts for cinematic vertical thumbnails. "
        "Return only one prompt, maximum 85 words, with no explanations."
    )
    user = (
        "Enrich this visual concept into one image-generation prompt. Strict rules:\n"
        "1. Prioritize what is ACTUALLY visible on screen: the real number and gender of "
        "people, their real action, the setting and objects. The on-screen scene outranks "
        "the title and the transcript.\n"
        "2. NEVER depict idioms, metaphors, slang, jokes or sarcasm literally. Example: "
        "'they turned him into a princess' joked about a man getting a massage is a comedic "
        "scene of a pampered man, NOT a fairy-tale princess with a crown or a gown.\n"
        "3. Keep one clear centered subject, vertical 9:16 framing, high contrast, cinematic "
        "light and clean dark space in the lower third for typography.\n"
        f"4. Keep these exact restrictions: {AI_PROMPT_SUFFIX}.\n"
        f"On-screen scene (ground truth): {visual or '(not available)'}\n"
        f"Transcript excerpt (may contain jokes or sarcasm; never depict it literally): "
        f"{excerpt or '(none)'}\n"
        f"Clip title: {subject}\n"
        f"Cover title: {' '.join(str(cover_title or '').split())[:200]}\n"
        f"Additional content summary: {' '.join(str(summary or '').split())[:400]}\n"
        f"Concept: {base}"
    )
    try:
        enriched = llm._call_with_deadline(
            lambda: llm.chat_text(system, user, cfg, temperature=0.6, max_tokens=170, log=log),
            min(8.0, _cover_ai_timeout(cfg)), "cover-prompt",
        )
        return _complete_ai_prompt(enriched) if enriched else base
    except Exception as exc:  # noqa: BLE001 - enriquecer es opcional
        log(f"[aviso] no pude enriquecer el prompt de portada; uso el prompt base ({exc}).")
        return base


def _valid_image_bytes(data: bytes) -> bool:
    return bool(
        isinstance(data, bytes)
        and len(data) > 32
        and (data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff"))
    )


def _decode_cloudflare_image(content_type: str, raw: bytes) -> bytes:
    if "image/" in content_type.lower():
        if _valid_image_bytes(raw):
            return raw
        raise RuntimeError("Cloudflare devolvio una imagen binaria invalida.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RuntimeError("Cloudflare devolvio una respuesta de imagen invalida.") from None
    if not isinstance(payload, dict) or payload.get("success") is False:
        detail = "respuesta sin imagen"
        if isinstance(payload, dict):
            errors = payload.get("errors") or []
            if errors and isinstance(errors[0], dict):
                detail = str(errors[0].get("message") or detail)[:240]
        raise RuntimeError(f"Cloudflare rechazo la portada IA: {detail}.")
    result = payload.get("result") or {}
    encoded = result.get("image") if isinstance(result, dict) else None
    if not isinstance(encoded, str) or not encoded.strip():
        raise RuntimeError("Cloudflare respondio sin la imagen de la portada.")
    encoded = encoded.strip()
    if encoded.lower().startswith("data:") and "," in encoded:
        encoded = encoded.split(",", 1)[1]
    try:
        raw_image = base64.b64decode("".join(encoded.split()), validate=True)
    except (ValueError, TypeError):
        raise RuntimeError("Cloudflare devolvio una imagen base64 invalida.") from None
    if not _valid_image_bytes(raw_image):
        raise RuntimeError("La imagen de Cloudflare no es PNG o JPEG valido.")
    return raw_image


def generate_ai_background(prompt, cfg, *, log=print) -> bytes:
    """Genera fondo con Flux Schnell usando stdlib y un plazo total acotado.

    Documentacion oficial: el modelo acepta `prompt` y `steps` (1-8), no width/
    height. El recorte 9:16 se hace localmente en _ai_image_from_bytes().
    """
    if not is_ai_cover_available(cfg):
        raise RuntimeError("Faltan CF_ACCOUNT_ID o CF_API_TOKEN para generar la portada IA.")
    clean_prompt = _complete_ai_prompt(prompt)
    if not clean_prompt:
        raise ValueError("El prompt de la portada IA no puede estar vacio.")
    account_id = os.environ["CF_ACCOUNT_ID"].strip()
    token = os.environ["CF_API_TOKEN"].strip()
    model = str((getattr(cfg, "render", {}) or {}).get("cover_ai_model") or DEFAULT_AI_COVER_MODEL).strip()
    if not model.startswith("@cf/") or ".." in model:
        raise ValueError("El modelo de portada IA no es valido.")
    url = (
        f"{CLOUDFLARE_API_BASE}/{urllib.parse.quote(account_id, safe='')}"
        f"/ai/run/{urllib.parse.quote(model, safe='/@')}"
    )
    payload = json.dumps({"prompt": clean_prompt, "steps": _cover_ai_steps(cfg)}).encode("utf-8")
    request = urllib.request.Request(
        url, data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, image/png, image/jpeg",
            "User-Agent": llm.USER_AGENT,
        },
    )
    timeout = _cover_ai_timeout(cfg)

    def request_image():
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.headers.get("Content-Type", ""), response.read()

    try:
        content_type, raw = llm._call_with_deadline(request_image, timeout, "cover-ai")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise RuntimeError(f"Cloudflare rechazo las credenciales de portada IA (HTTP {exc.code}).") from None
        if exc.code == 429:
            raise RuntimeError("Cloudflare limito temporalmente la portada IA (HTTP 429).") from None
        if exc.code >= 500:
            raise RuntimeError(f"Cloudflare no esta disponible para la portada IA (HTTP {exc.code}).") from None
        raise RuntimeError(f"Cloudflare devolvio HTTP {exc.code} al generar la portada.") from None
    except llm._TotalTimeout:
        raise TimeoutError(f"Cloudflare tardo mas de {timeout:g}s al generar la portada IA.") from None
    except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, socket.timeout):
            raise TimeoutError(f"Cloudflare tardo mas de {timeout:g}s al generar la portada IA.") from None
        raise RuntimeError(f"No pude conectar con Cloudflare para la portada IA: {reason}.") from None
    except OSError as exc:
        raise RuntimeError(f"Error de red al generar la portada IA: {exc}.") from None
    image = _decode_cloudflare_image(content_type, raw)
    log(f"[ok] portada IA: fondo recibido ({len(image) // 1024} KB).")
    return image


def _ai_image_from_bytes(data: bytes):
    """Abre PNG/JPEG y recorta al centro 1080x1920 sin deformar."""
    from PIL import Image, ImageOps

    if not _valid_image_bytes(data):
        raise RuntimeError("El fondo IA no tiene un formato PNG o JPEG valido.")
    with Image.open(io.BytesIO(data)) as source:
        source.load()
        image = source.convert("RGB")
    resampling = getattr(Image, "Resampling", Image)
    return ImageOps.fit(
        image, (1080, 1920), method=resampling.LANCZOS, centering=(0.5, 0.5),
    )


# --------------------------------------------------------------------------
# API publica
# --------------------------------------------------------------------------

def generate_cover(source, start, end, out_path, cfg, *, cover_title="", badge="",
                   layout=None, segments=None, preferred_timestamp=None, ai_prompt="",
                   summary="", title="", editorial_preset="mixto", log=print,
                   ai_status=None, visual_context="", transcript_excerpt="") -> Path:
    """Genera portada.jpg en 1080x1920 con el estilo configurado.

    `preferred_timestamp` (Vision IA): si es valido y esta dentro del rango,
    se usa ese fotograma como base; si falla o es None, se mantiene la
    eleccion clasica por nitidez (OpenCV Laplacian).

    Con cover_style="ai", solo el fondo viene de Cloudflare. El titular, la
    pildora, el degradado y la marca se componen localmente con el mismo pipeline
    viral. Cualquier fallo de credenciales/red/API/Pillow cae a viral sin dejar
    el clip sin portada. `ai_status` opcional recibe prompt/fallback para la GUI.

    `visual_context` (descripcion real de la escena) y `transcript_excerpt`
    alimentan el prompt IA para no dibujar literalmente sarcasmo o modismos.
    Sin visual_context y con proveedor de vision, se describe el fotograma
    clave con vision.describe_cover_frame (plazo corto, fallo silencioso).
    """
    out_path = Path(out_path)
    ensure_dir(out_path.parent)
    temp_dir = ensure_dir(out_path.parent / ".tmp")
    layout = str(layout or cfg.render.get("layout", "auto")).lower()
    if layout == "face":
        layout = "crop"
    style = str(cfg.render.get("cover_style", "viral") or "viral").lower()
    status = {
        "requested_style": style,
        "used_fallback": False,
        "note": "",
        "cover_ai_prompt": "",
    }
    if ai_status is not None:
        ai_status.clear()
        ai_status.update(status)

    def fallback(note):
        nonlocal style, layout
        style = "viral"
        layout = "crop"
        status["used_fallback"] = True
        status["note"] = note
        if ai_status is not None:
            ai_status.update(status)
        log(f"[aviso] {note}")

    image = None
    if style == "ai":
        if not is_ai_cover_available(cfg):
            fallback("Portada IA sin configurar; uso una portada viral del video.")
        else:
            try:
                if str(ai_prompt or "").strip():
                    prompt = _complete_ai_prompt(ai_prompt)
                else:
                    scene = " ".join(str(visual_context or "").split())
                    if not scene and llm.has_vision_provider(cfg):
                        # Sin contexto visual guardado: describir el fotograma
                        # clave con el motor de vision (plazo corto, opcional).
                        try:
                            _, frame_path = _best_frame(
                                source, float(start), float(end), cfg, temp_dir,
                                lambda *a: None,
                            )
                            scene = vision.describe_cover_frame(frame_path, cfg, log=log)
                        except Exception as exc:  # noqa: BLE001 - la vision es opcional
                            log(f"[aviso] portada IA: no pude describir el fotograma ({exc}).")
                            scene = ""
                    prompt = build_ai_cover_prompt(
                        cover_title, title=title, summary=summary,
                        editorial_preset=editorial_preset, cfg=cfg, log=log,
                        visual_context=scene, transcript_excerpt=transcript_excerpt,
                    )
                status["cover_ai_prompt"] = prompt
                if ai_status is not None:
                    ai_status.update(status)
                image = _ai_image_from_bytes(generate_ai_background(prompt, cfg, log=log))
                log("[ok] portada IA: fondo 9:16 compuesto con el acabado viral.")
            except Exception as exc:  # noqa: BLE001 - nunca dejar el clip sin portada
                fallback(f"No pude generar el fondo IA ({exc}); uso una portada viral del video.")

    # Las miniaturas viral/meme siempre llenan la pantalla 9:16 (sin barras
    # borrosas arriba/abajo): se recorta el centro del frame.
    if style in ("viral", "meme"):
        layout = "crop"
    badge = (badge or "").strip() or str(cfg.render.get("cover_badge", "") or "").strip()

    base_path = None
    if image is None:
        if preferred_timestamp is not None:
            try:
                preferred = float(preferred_timestamp)
            except (TypeError, ValueError):
                preferred = None
            if preferred is not None and float(start) <= preferred <= float(end):
                try:
                    base_path = _base_frame(source, preferred, cfg, layout, temp_dir / "cover_base.jpg")
                except Exception:  # noqa: BLE001 - frame preferido fallido: nitidez clasica
                    base_path = None
        if base_path is None:
            moment, _ = _best_frame(source, float(start), float(end), cfg, temp_dir, lambda *a: None)
            base_path = _base_frame(source, moment, cfg, layout, temp_dir / "cover_base.jpg")

    try:
        from PIL import Image, ImageEnhance
    except Exception:  # noqa: BLE001 - sin Pillow: portada limpia con el encuadre
        base_path.replace(out_path)
        return out_path

    if image is None:
        image = Image.open(base_path).convert("RGB")
    if style != "clean":
        image = ImageEnhance.Contrast(image).enhance(1.08)
        image = ImageEnhance.Color(image).enhance(1.12)

    if style == "meme":
        image = _meme_cover(image, cover_title, badge, cfg)
    elif style in ("viral", "ai"):
        image = _viral_cover(image, cover_title, badge, cfg)

    image = _stamp_watermark(image, cfg)
    image.convert("RGB").save(out_path, "JPEG", quality=92)
    if ai_status is not None:
        ai_status.update(status)
    return out_path
