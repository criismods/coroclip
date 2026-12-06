from __future__ import annotations

from pathlib import Path

from .util import ensure_dir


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


def _group_words(words, max_words=4, max_chars=30, max_seconds=2.6):
    line = []
    for word in words:
        text = _clean(word["text"])
        if not text:
            continue
        candidate = " ".join([w["text"] for w in line] + [text])
        too_long = len(candidate) > max_chars
        too_many = len(line) >= max_words
        too_slow = bool(line) and (word["end"] - line[0]["start"]) > max_seconds
        if line and (too_long or too_many or too_slow):
            yield line
            line = []
        line.append({"start": word["start"], "end": word["end"], "text": text})
    if line:
        yield line


def _header(cfg, style: str = "pop") -> str:
    render = cfg.render
    width = int(render["width"])
    height = int(render["height"])
    size = int(render["subtitle_size"])
    margin = int(render["subtitle_margin_v"])
    outline = int(render["subtitle_outline"])
    font = str(render["subtitle_font"])
    primary = str(render["subtitle_primary"])
    highlight = str(render["subtitle_highlight"])
    # "box": caja semitransparente detras del texto (BorderStyle=3).
    border_style = 3 if style == "box" else 1
    shadow = 0 if style == "box" else 3
    padding = max(outline, 10) if style == "box" else outline
    if style == "pop":
        # Blanco puro siempre visible, contorno grueso y sombra suave.
        primary = "&H00FFFFFF"
        shadow = 2
        padding = 5
        # Tercio inferior centrado: lejos de las caras y de los botones de TikTok.
        margin = max(margin, int(round(height * 0.28)))
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Viral,{font},{size},{primary},{highlight},&H00000000,&H96000000,-1,0,0,0,100,100,1,0,{border_style},{padding},{shadow},2,70,70,{margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _words_condensed(transcript, segments):
    """Remapea cada palabra a la linea de tiempo continua del video concatenado.

    Devuelve (palabras, duracion_total). Las palabras fuera de los sub-rangos
    se descartan, igual que los pedazos recortados del video.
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


def build_ass(transcript, out_path: Path, cfg, offset: float = 0.0, limit: float | None = None,
              segments=None) -> Path | None:
    """Genera subtitulos. `offset` es el inicio del clip dentro del video.

    Con `segments` (jump-cuts) los tiempos se remapean al video concatenado.
    Estilos: pop (2-3 palabras con escala animada), karaoke (clasico) y box (caja).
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
    uppercase = bool(cfg.render.get("subtitle_uppercase", True))
    primary = str(cfg.render["subtitle_primary"])
    highlight = str(cfg.render["subtitle_highlight"])

    if style == "pop":
        groups = _group_words(words, max_words=3, max_chars=22, max_seconds=2.2)
    else:
        groups = _group_words(words)

    lines = []
    for group in groups:
        events = []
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
            parts = []
            for j, other in enumerate(group):
                text = other["text"].upper() if uppercase else other["text"]
                text = _clean(text)
                if j == idx:
                    if style == "pop":
                        # Solo la palabra activa: naranja y micro-escala 110% -> 100%.
                        parts.append(
                            "{\\c&H0000EAFF&\\fscx110\\fscy110"
                            "\\t(0,75,\\fscx100\\fscy100)}"
                            f"{text}{{\\c&H00FFFFFF&\\fscx100\\fscy100}}"
                        )
                    else:
                        parts.append(f"{{\\c{highlight}}}{text}{{\\c{primary}}}")
                else:
                    if style == "pop":
                        parts.append(f"{{\\c&H00FFFFFF&}}{text}")
                    else:
                        parts.append(text)
            events.append((start, end, " ".join(parts)))
        if events:
            lines.extend(events)

    if not lines:
        return None

    # Cero solapamientos: redondeamos a centesimas, ordenamos y recortamos cada
    # evento contra el siguiente antes de escribir el ASS.
    lines = [(round(max(0.0, start), 2), round(end, 2), text) for start, end, text in lines]
    lines.sort(key=lambda item: (item[0], item[1]))
    clean = []
    for idx, (start, end, text) in enumerate(lines):
        if idx + 1 < len(lines):
            end = min(end, lines[idx + 1][0])
        if end - start >= 0.04:
            clean.append((start, end, text))
    lines = clean
    if not lines:
        return None

    ensure_dir(Path(out_path).parent)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(_header(cfg, style))
        for start, end, text in lines:
            fh.write(
                f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Viral,,0,0,0,,"
                f"{text}\n"
            )
    return out_path
