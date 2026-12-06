from __future__ import annotations

import os
import re
from pathlib import Path

from .util import ensure_dir

# Estilos disponibles: los clasicos (pop/karaoke/box) conservan su look y los
# nuevos (hormozi/neon/minimal) apuntan a un acabado tipo CapCut/Submagic.
SUBTITLE_STYLES = ("pop", "karaoke", "box", "hormozi", "neon", "minimal")

# Fuentes modernas locales: se dejan .ttf/.otf aca y libass las carga con
# fontsdir (ver render.py). Si la carpeta esta vacia se degrada a fuentes
# bold del sistema.
FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"

# Parametros de agrupacion por estilo (palabras por linea, ancho y duracion).
_GROUP_PARAMS = {
    "pop": {"max_words": 3, "max_chars": 22, "max_seconds": 2.2},
    "karaoke": {"max_words": 4, "max_chars": 30, "max_seconds": 2.6},
    "box": {"max_words": 4, "max_chars": 30, "max_seconds": 2.6},
    "hormozi": {"max_words": 3, "max_chars": 20, "max_seconds": 2.0},
    "neon": {"max_words": 4, "max_chars": 28, "max_seconds": 2.6},
    "minimal": {"max_words": 4, "max_chars": 30, "max_seconds": 2.6},
}

_SYSTEM_FONTS = (
    "arial", "arial black", "segoe ui", "impact", "verdana", "tahoma",
    "times new roman", "courier new", "dejavu sans", "liberation sans",
)


def _ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    return f"{hours}:{minutes:02d}:{secs:05.2f}"


def _clean(text: str) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace("{", "(")
        .replace("}", ")")
        .replace("\n", " ")
        .strip()
    )


def ass_color(value, default: str = "&H00FFFFFF&") -> str:
    """Acepta hex #RRGGBB (nuevo) o ASS &H00BBGGRR& (viejo) y devuelve ASS.

    Los configs viejos guardaban los colores en formato ASS: se respetan tal
    cual para no romperlos.
    """
    text = str(value or "").strip()
    if not text:
        return default
    if text.startswith("&H") or text.startswith("&h"):
        return text
    raw = text[1:] if text.startswith("#") else text
    if re.fullmatch(r"[0-9A-Fa-f]{6}", raw):
        r, g, b = raw[0:2], raw[2:4], raw[4:6]
        return f"&H00{b}{g}{r}&".upper()
    return default


def local_fonts_dir() -> Path:
    """Carpeta de fuentes locales (se crea si no existe)."""
    return ensure_dir(FONTS_DIR)


def local_font_files() -> list:
    """Archivos .ttf/.otf disponibles en coroclip/assets/fonts/."""
    if not FONTS_DIR.is_dir():
        return []
    return sorted(
        path for path in FONTS_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in (".ttf", ".otf")
    )


def resolve_font(requested: str | None) -> str:
    """Nombre de fuente para el .ass, con degradacion limpia.

    Orden: fuente del sistema pedida -> .ttf/.otf local de esa familia ->
    otra familia moderna local (Montserrat/Poppins/Anton) -> bold del sistema.
    """
    name = str(requested or "").strip() or "Montserrat"
    if name.lower() in _SYSTEM_FONTS:
        return name
    files = local_font_files()
    for path in files:
        if name.lower() in path.stem.lower():
            return name  # libass la carga desde fontsdir
    for path in files:
        stem = path.stem.lower()
        for family in ("montserrat", "poppins", "anton"):
            if family in stem:
                return family.capitalize()
    return "Arial Black" if os.name == "nt" else "Arial"


def _core_len(text: str) -> int:
    """Letras/digitos reales de una palabra (sin puntuacion)."""
    return sum(1 for ch in str(text) if ch.isalnum())


def _group_words(words, max_words=4, max_chars=30, max_seconds=2.6):
    """Agrupa de 2 a 4 palabras por linea con criterio editorial.

    Corta ante pausas reales y puntuacion fuerte, y evita dejar palabras
    cortas (1-2 letras: "y", "a", "de"...) colgadas al final de la linea:
    se trasladan al comienzo de la siguiente.
    """
    groups = []
    line = []
    carry = []
    for word in words:
        text = _clean(word["text"])
        if not text:
            continue
        item = {"start": float(word["start"]), "end": float(word["end"]), "text": text}
        if carry:
            line = carry + line
            carry = []
        if line:
            candidate = " ".join(w["text"] for w in line + [item])
            gap = item["start"] - line[-1]["end"]
            last_text = line[-1]["text"]
            ends_sentence = last_text[-1] in ".!?…;:"
            ends_clause = last_text[-1] == "," and gap >= 0.15
            too_long = len(candidate) > max_chars
            too_many = len(line) >= max_words
            too_slow = (item["end"] - line[0]["start"]) > max_seconds
            pause = gap >= 0.40
            if too_long or too_many or too_slow or pause or ends_sentence or ends_clause:
                # Las palabras cortas del final viajan a la linea siguiente.
                while len(line) > 1 and _core_len(line[-1]["text"]) <= 2:
                    carry.insert(0, line.pop())
                groups.append(line)
                line = []
        line.append(item)
    if line:
        groups.append(line)
    if carry:
        # Al final del video no hay linea siguiente: se quedan en la ultima.
        if groups:
            groups[-1].extend(carry)
        else:
            groups.append(carry)
    return [group for group in groups if group]


def _header(cfg, style: str = "pop") -> str:
    render = cfg.render
    width = int(render["width"])
    height = int(render["height"])
    size = int(render["subtitle_size"])
    margin = int(render["subtitle_margin_v"])
    outline = int(render["subtitle_outline"])
    font = resolve_font(render.get("subtitle_font"))
    primary = ass_color(render.get("subtitle_color") or render.get("subtitle_primary"))
    highlight = ass_color(render.get("subtitle_highlight"), "&H000AD6FF&")
    # "box": caja semitransparente detras del texto (BorderStyle=3).
    border_style = 3 if style == "box" else 1
    shadow = 0 if style == "box" else 3
    padding = max(outline, 10) if style == "box" else outline
    back = "&H96000000"
    safe_margin = max(margin, int(round(height * 0.28)))
    if style == "pop":
        # Blanco puro siempre visible, contorno grueso y sombra suave.
        shadow = 2
        padding = 5
        # Tercio inferior centrado: lejos de las caras y de los botones de TikTok.
        margin = safe_margin
    elif style == "box":
        # Mejora sutil: caja un poco mas suave, mismo BorderStyle=3 de siempre.
        back = "&H78000000"
    elif style == "hormozi":
        # Bloques grandes, contorno limpio y sombra difusa (el \blur va por evento).
        shadow = 3
        padding = max(4, outline - 1)
        size = int(round(size * 1.04))
        margin = safe_margin
    elif style == "neon":
        # El resplandor lo dibuja una capa extra con \blur (ver build_ass).
        shadow = 0
        padding = 3
        margin = safe_margin
    elif style == "minimal":
        # Tipografia limpia: contorno fino y sombra suave, sin caja pesada.
        shadow = 1
        padding = 2
        margin = safe_margin
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Viral,{font},{size},{primary},{highlight},&H00000000,{back},-1,0,0,0,100,100,1,0,{border_style},{padding},{shadow},2,70,70,{margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _words_condensed(transcript, segments):
    """Remapea cada palabra a la linea de tiempo continua del video concatenado.

    Devuelve (palabras, duracion_total). Las palabras fuera de los sub-rangos
    se descartan, igual que los pedazos recortados del video. Las marcadas con
    deleted=True (editor de Fase 0) se omiten.
    """
    timeline = []
    accumulated = 0.0
    for seg_start, seg_end in segments:
        seg_start, seg_end = float(seg_start), float(seg_end)
        timeline.append((seg_start, seg_end, accumulated))
        accumulated += max(0.0, seg_end - seg_start)

    words = []
    for segment in transcript.get("segments", []):
        for word in segment.get("words", []) or []:
            if word.get("deleted"):
                continue
            word_start = float(word["start"])
            word_end = float(word["end"])
            middle = (word_start + word_end) / 2
            for seg_start, seg_end, base in timeline:
                if not (seg_start <= middle <= seg_end):
                    continue
                start = base + max(0.0, word_start - seg_start)
                end = base + max(0.0, min(word_end, seg_end) - seg_start)
                words.append({
                    "start": round(start, 3),
                    "end": round(max(start + 0.02, end), 3),
                    "text": str(word["word"]),
                })
                break
    return words, accumulated


# --------------------------------------------------------------------------
# Emojis contextuales (opcionales, via IA)
# --------------------------------------------------------------------------

def _emoji_font_available() -> bool:
    """Compatibilidad basica con libass: hace falta una fuente emoji a color.

    Sin ella los emojis salen como cuadros vacios; en ese caso se omiten.
    """
    if os.name == "nt":
        folder = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        return (folder / "seguiemj.ttf").exists()
    for candidate in (
        Path("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"),
        Path("/usr/share/fonts/noto/NotoColorEmoji.ttf"),
        Path("/usr/share/fonts/google-noto-emoji/NotoColorEmoji.ttf"),
        Path("/System/Library/Fonts/Apple Color Emoji.ttc"),
    ):
        if candidate.exists():
            return True
    return False


def _looks_like_emoji(text: str) -> bool:
    text = str(text or "").strip()
    if not text or len(text) > 8:
        return False
    if any(ch.isascii() and ch.isalnum() for ch in text):
        return False
    return any(
        0x1F000 <= ord(ch) <= 0x1FAFF
        or 0x2600 <= ord(ch) <= 0x27BF
        or 0x2B00 <= ord(ch) <= 0x2BFF
        or 0x2190 <= ord(ch) <= 0x21FF
        or ord(ch) in (0x203C, 0x2049, 0x2122, 0x2139, 0xFE0F, 0x20E3)
        for ch in text
    )


def _emojis_for_groups(groups, cfg, log=None) -> dict:
    """Pide a la IA maximo 1 emoji cada 2 lineas. Sin IA (o si falla) -> {}.

    Valida que el sistema tenga una fuente emoji a color compatible con
    libass; si no, avisa y sigue sin emojis.
    """
    if not cfg.render.get("subtitle_emojis"):
        return {}
    from . import llm  # diferido: los subtitulos no dependen de la IA si esta apagada

    quiet = log if log is not None else (lambda *a, **k: None)
    if not llm.is_available(cfg):
        return {}
    if not _emoji_font_available():
        quiet("[aviso] emojis activados pero no hay fuente emoji a color; los omito para evitar cuadros vacios.")
        return {}
    numbered = "\n".join(
        f"{index}: {' '.join(word['text'] for word in group)}"
        for index, group in enumerate(groups)
    )
    system = "Sos un editor de subtitulos virales. Respondes SOLO con JSON valido."
    user = (
        "Estas son las lineas de subtitulo de un clip (numero: texto):\n"
        f"{numbered}\n\n"
        'Agrega emojis contextuales donde sumen emocion. Devolve {"emojis":[{"line":0,"emoji":"🔥"}]}. '
        "Reglas: maximo 1 emoji cada 2 lineas (nunca dos lineas seguidas con emoji); "
        "un solo emoji por linea, elegido por el contexto de ESA linea; "
        "si ninguna linea lo justifica, devolve una lista vacia."
    )
    try:
        data = llm.chat_json(system, user, cfg, temperature=0.4, log=quiet)
    except Exception:  # noqa: BLE001 - sin IA no hay emojis, pero hay subtitulos
        return {}
    if not isinstance(data, dict):
        return {}
    picked = []
    for item in data.get("emojis") or []:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("line"))
        except (TypeError, ValueError):
            continue
        emoji = str(item.get("emoji") or "").strip()
        if 0 <= index < len(groups) and _looks_like_emoji(emoji):
            picked.append((index, emoji))
    result = {}
    last = -2
    for index, emoji in sorted(picked):
        if index - last >= 2:  # como mucho 1 cada 2 lineas
            result[index] = emoji
            last = index
    return result


# --------------------------------------------------------------------------
# Generacion del .ass
# --------------------------------------------------------------------------

def _word_parts(group, idx, style, primary, highlight, uppercase):
    """Texto ASS de un evento: toda la linea visible, palabra activa resaltada."""
    parts = []
    for j, other in enumerate(group):
        text = other["text"].upper() if uppercase else other["text"]
        text = _clean(text)
        if j == idx:
            if style == "pop":
                # Solo la palabra activa: color y micro-escala 110% -> 100%.
                parts.append(
                    f"{{\\c{highlight}\\fscx110\\fscy110"
                    "\\t(0,75,\\fscx100\\fscy100)}"
                    f"{text}{{\\c{primary}\\fscx100\\fscy100}}"
                )
            elif style == "hormozi":
                # Rebote de escala 100% -> 115% -> 100% en la palabra activa.
                parts.append(
                    f"{{\\c{highlight}\\fscx100\\fscy100"
                    "\\t(0,90,\\fscx115\\fscy115)"
                    "\\t(90,220,\\fscx100\\fscy100)}"
                    f"{text}{{\\c{primary}\\fscx100\\fscy100}}"
                )
            else:
                parts.append(f"{{\\c{highlight}}}{text}{{\\c{primary}}}")
        else:
            if style in ("pop", "hormozi"):
                parts.append(f"{{\\c{primary}}}{text}")
            else:
                parts.append(text)
    return " ".join(parts)


def build_ass(transcript, out_path: Path, cfg, offset: float = 0.0, limit: float | None = None,
              segments=None, log=None) -> Path | None:
    """Genera subtitulos. `offset` es el inicio del clip dentro del video.

    Con `segments` (jump-cuts) los tiempos se remapean al video concatenado.
    Estilos: pop, karaoke y box (clasicos) + hormozi, neon y minimal (nuevos).
    Las palabras con deleted=True se omiten. Los emojis son opcionales
    (subtitle_emojis) y solo aparecen con IA disponible y fuente compatible.
    """
    if not transcript:
        return None

    if segments:
        words, total = _words_condensed(transcript, segments)
        limit = total
    else:
        words = []
        for segment in transcript.get("segments", []):
            for word in segment.get("words", []) or []:
                if word.get("deleted"):
                    continue
                start = float(word["start"]) - offset
                end = float(word["end"]) - offset
                if end <= 0:
                    continue
                if limit is not None and start > limit:
                    continue
                words.append(
                    {
                        "start": max(0.0, start),
                        "end": max(0.0, min(end, limit or end)),
                        "text": str(word["word"]),
                    }
                )
    if not words:
        return None

    style = str(cfg.render.get("subtitle_style", "pop") or "pop").lower()
    if style not in SUBTITLE_STYLES:
        style = "pop"
    uppercase = bool(cfg.render.get("subtitle_uppercase", True)) or style == "hormozi"
    primary = ass_color(cfg.render.get("subtitle_color") or cfg.render.get("subtitle_primary"))
    highlight = ass_color(cfg.render.get("subtitle_highlight"), "&H000AD6FF&")

    groups = _group_words(words, **_GROUP_PARAMS.get(style, _GROUP_PARAMS["karaoke"]))
    emojis = _emojis_for_groups(groups, cfg, log)

    lines = []  # (capa, inicio, fin, texto)
    for group_index, group in enumerate(groups):
        suffix = f" {emojis[group_index]}" if group_index in emojis else ""
        for idx, word in enumerate(group):
            start = word["start"]
            if idx + 1 < len(group):
                end = max(start + 0.05, group[idx + 1]["start"])
            else:
                end = max(start + 0.15, word["end"] + 0.18)
            if limit is not None:
                end = min(end, limit)
            if end <= start:
                continue
            text = _word_parts(group, idx, style, primary, highlight, uppercase) + suffix
            if style == "neon":
                # Capa 0: resplandor de color (texto difuso escalado).
                glow_text = " ".join(
                    _clean(w["text"].upper() if uppercase else w["text"]) for w in group
                )
                lines.append((
                    0, start, end,
                    f"{{\\c{highlight}\\blur6\\fscx104\\fscy104}}{glow_text}",
                ))
                # Capa 1: texto nitido encima, con resalte por palabra.
                lines.append((1, start, end, "{\\blur0}" + text))
            elif style == "hormozi":
                # Sombra/contorno difuso muy suave en todo el bloque.
                lines.append((0, start, end, "{\\blur0.6}" + text))
            else:
                lines.append((0, start, end, text))

    if not lines:
        return None

    # Cero solapamientos por capa: redondeamos a centesimas, ordenamos y
    # recortamos cada evento contra el siguiente de su misma capa.
    lines = [(layer, round(max(0.0, start), 2), round(end, 2), text)
             for layer, start, end, text in lines]
    clean = []
    for layer in sorted({item[0] for item in lines}):
        seq = sorted(
            ((start, end, text) for ly, start, end, text in lines if ly == layer),
            key=lambda item: (item[0], item[1]),
        )
        for idx, (start, end, text) in enumerate(seq):
            if idx + 1 < len(seq):
                end = min(end, seq[idx + 1][0])
            if end - start >= 0.04:
                clean.append((layer, start, end, text))
    clean.sort(key=lambda item: (item[1], item[0]))
    if not clean:
        return None

    ensure_dir(Path(out_path).parent)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(_header(cfg, style))
        for layer, start, end, text in clean:
            fh.write(
                f"Dialogue: {layer},{_ass_time(start)},{_ass_time(end)},Viral,,0,0,0,,"
                f"{text}\n"
            )
    return out_path
