"""Generador de portadas 1080x1920 de alto impacto (viral, meme o limpia).

El frame se elige por nitidez/contraste y se reutiliza el mismo encuadre del
clip. El titulo jocoso viene de metadata.cover_title.
"""
from __future__ import annotations

from pathlib import Path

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
# API publica
# --------------------------------------------------------------------------

def generate_cover(source, start, end, out_path, cfg, *, cover_title="", badge="",
                   layout=None, segments=None, preferred_timestamp=None) -> Path:
    """Genera portada.jpg en 1080x1920 con el estilo configurado.

    `preferred_timestamp` (Vision IA): si es valido y esta dentro del rango,
    se usa ese fotograma como base; si falla o es None, se mantiene la
    eleccion clasica por nitidez (OpenCV Laplacian).
    """
    out_path = Path(out_path)
    ensure_dir(out_path.parent)
    temp_dir = ensure_dir(out_path.parent / ".tmp")
    layout = str(layout or cfg.render.get("layout", "auto")).lower()
    if layout == "face":
        layout = "crop"
    style = str(cfg.render.get("cover_style", "viral") or "viral").lower()
    # Las miniaturas viral/meme siempre llenan la pantalla 9:16 (sin barras
    # borrosas arriba/abajo): se recorta el centro del frame.
    if style in ("viral", "meme"):
        layout = "crop"
    badge = (badge or "").strip() or str(cfg.render.get("cover_badge", "") or "").strip()

    base_path = None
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

    image = Image.open(base_path).convert("RGB")
    if style != "clean":
        image = ImageEnhance.Contrast(image).enhance(1.08)
        image = ImageEnhance.Color(image).enhance(1.12)

    if style == "meme":
        image = _meme_cover(image, cover_title, badge, cfg)
    elif style == "viral":
        image = _viral_cover(image, cover_title, badge, cfg)

    image = _stamp_watermark(image, cfg)
    image.convert("RGB").save(out_path, "JPEG", quality=92)
    return out_path
