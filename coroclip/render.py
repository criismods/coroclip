from __future__ import annotations

import os
import subprocess
import urllib.request
from pathlib import Path

from .media import ffmpeg, probe
from .util import _kill_tree, clamp, ensure_dir, filter_path, run

YUNET_URL = (
    "https://github.com/opencv/opencv_zoo/raw/main/models/"
    "face_detection_yunet/face_detection_yunet_2023mar.onnx"
)


def _layout_filter(info, cfg, width: int, height: int, layout: str) -> str:
    layout = (layout or "auto").lower()
    if layout == "auto":
        layout = "crop" if info.is_vertical else "blur"
    if layout == "face":
        layout = "crop"

    if layout == "crop":
        return (
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1"
        )
    if layout == "fit":
        return (
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1"
        )

    # "blur": fondo desenfocado + marco central grande (estilo TikTok/Reels).
    # Recortamos el centro a 4:3 para que el sujeto ocupe mas pantalla en vez de
    # quedar como una franja fina sobre el fondo borroso.
    fg_height = max(2, int(round(width * 3 / 4)))
    return (
        f"[0:v]split=2[bg][fg];"
        f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},gblur=sigma=30,eq=brightness=-0.16:saturation=1.15[bgz];"
        f"[fg]scale={width}:{fg_height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{fg_height},setsar=1[fgs];"
        f"[bgz][fgs]overlay=(W-w)/2:(H-h)/2,setsar=1"
    )


def _fonts_dir() -> Path | None:
    if os.name == "nt":
        folder = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        return folder if folder.exists() else None
    for folder in (Path("/usr/share/fonts"), Path("/Library/Fonts")):
        if folder.exists():
            return folder
    return None


def _font_file() -> Path | None:
    if os.name == "nt":
        folder = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        for name in ("arialbd.ttf", "impact.ttf", "ariblk.ttf", "segoeuib.ttf"):
            candidate = folder / name
            if candidate.exists():
                return candidate
    for candidate in (
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
        Path("/Library/Fonts/Arial Bold.ttf"),
    ):
        if candidate.exists():
            return candidate
    return None


def _wrap_text(text: str, max_chars: int = 18, max_lines: int = 3) -> str:
    words = str(text).split()
    lines, current = [], ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and len(candidate) > max_chars:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][: max_chars - 3].rstrip() + "..."
    return "\n".join(lines)


def _hook_filter(text_file: Path, cfg, width: int) -> str:
    size = max(44, int(width * 0.072))
    seconds = float(cfg.render.get("hook_seconds", 3.0))
    font = _font_file()
    font_part = f":fontfile='{filter_path(font)}'" if font else ":font=Arial"
    return (
        f"drawtext=textfile='{filter_path(text_file)}'{font_part}"
        f":fontcolor=white:fontsize={size}:borderw=9:bordercolor=black@0.92"
        f":shadowx=2:shadowy=4:shadowcolor=black@0.5"
        f":x=(w-text_w)/2:y=h*0.14:line_spacing=10"
        f":enable='lte(t,{seconds})'"
    )


def _subtitle_fontsdir(cfg, log) -> str:
    """fontsdir para libass: fuentes locales del proyecto si las hay.

    Con .ttf/.otf en coroclip/assets/fonts/ se usa esa carpeta (Montserrat,
    Poppins, Anton...). Si esta vacia, se degrada a las fuentes del sistema
    con un aviso suave cuando la fuente pedida no esta disponible.
    """
    from . import subtitles

    if subtitles.local_font_files():
        return f":fontsdir='{filter_path(subtitles.local_fonts_dir())}'"
    requested = str(cfg.render.get("subtitle_font") or "").strip()
    resolved = subtitles.resolve_font(requested)
    if requested and resolved.lower() != requested.lower():
        log(f"[aviso] fuente '{requested}' no disponible; uso '{resolved}' del sistema.")
    fonts = _fonts_dir()
    return f":fontsdir='{filter_path(fonts)}'" if fonts else ""


def _post_chain(cfg, width: int, ass_path, hook_text: str, temp_dir: Path, stem: str, start_label: str,
                log=print):
    """Subtitulos + gancho. Devuelve (partes, etiqueta_de_salida)."""
    parts = []
    current = start_label
    index = 1
    if ass_path and Path(ass_path).exists():
        fonts_part = _subtitle_fontsdir(cfg, log)
        parts.append(
            f"[{current}]subtitles=filename='{filter_path(ass_path)}'{fonts_part}[v{index}]"
        )
        current = f"v{index}"
        index += 1
    if hook_text.strip():
        text_file = temp_dir / f"{stem}.hook.txt"
        text_file.write_text(_wrap_text(hook_text), encoding="utf-8")
        parts.append(f"[{current}]{_hook_filter(text_file, cfg, width)}[v{index}]")
        current = f"v{index}"
        index += 1
    return parts, current


WATERMARK_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right")


def _wm_xy(position: str, *, text: bool) -> tuple[str, str]:
    """Margenes seguros: 44px lateral, 90px arriba, 260px abajo (botones de TikTok)."""
    left, right = ("44", "w-text_w-44") if text else ("44", "W-w-44")
    top = "90"
    bottom = "h-text_h-260" if text else "H-h-260"
    if position == "top-left":
        return left, top
    if position == "bottom-left":
        return left, bottom
    if position == "bottom-right":
        return right, bottom
    return right, top


def _image_dimensions(path: Path):
    try:
        from PIL import Image

        with Image.open(path) as img:
            return img.size
    except Exception:  # noqa: BLE001
        return None


def _watermark_text_filter(cfg, width, position, text_file: Path, opacity: float,
                           scale: float, y_override=None) -> str:
    size = max(20, int(width * scale * 0.40))
    font = _font_file()
    font_part = f":fontfile='{filter_path(font)}'" if font else ":font=Arial"
    x, y = _wm_xy(position, text=True)
    if y_override:
        y = y_override
    return (
        f"drawtext=textfile='{filter_path(text_file)}'{font_part}"
        f":fontsize={size}:fontcolor=white@{opacity:.2f}"
        f":borderw=2:bordercolor=black@0.85:shadowx=1:shadowy=2:shadowcolor=black@0.5"
        f":x={x}:y={y}"
    )


def _watermark(cfg, width, parts, current, temp_dir, stem, image_index, log):
    """Agrega la marca de agua al grafo de filtros.

    Devuelve (parts, etiqueta_salida, ruta_del_logo_usada_o_None). El logo se
    agrega como entrada extra en la posicion `image_index`.
    """
    if not cfg.render.get("watermark_enabled"):
        return parts, current, None

    mode = str(cfg.render.get("watermark_mode", "text")).lower()
    text = str(cfg.render.get("watermark_text", "") or "").strip()
    image = str(cfg.render.get("watermark_image", "") or "").strip()
    opacity = clamp(float(cfg.render.get("watermark_opacity", 0.75)), 0.15, 1.0)
    scale = clamp(float(cfg.render.get("watermark_scale", 0.16)), 0.05, 0.6)
    position = str(cfg.render.get("watermark_position", "top-right"))
    if position not in WATERMARK_POSITIONS:
        position = "top-right"

    use_image = mode in ("image", "both") and bool(image)
    if use_image and not Path(image).exists():
        log(f"[aviso] no encontre el logo ({image}); sigo solo con texto.")
        use_image = False
    if mode == "image" and not use_image and not text:
        log("[aviso] marca de agua sin imagen ni texto: no estampo nada.")
        return parts, current, None

    label = current
    used_image = None
    logo_height = 0
    if use_image:
        logo_width = max(24, int(width * scale))
        dimensions = _image_dimensions(Path(image))
        if dimensions:
            logo_height = int(logo_width * dimensions[1] / max(1, dimensions[0]))
        x, y = _wm_xy(position, text=False)
        parts.append(
            f"[{image_index}:v]scale={logo_width}:-1,format=rgba,"
            f"colorchannelmixer=aa={opacity:.2f}[wm]"
        )
        parts.append(f"[{label}][wm]overlay={x}:{y}[wmv]")
        label = "wmv"
        used_image = image

    if text and mode in ("text", "both"):
        text_file = ensure_dir(Path(temp_dir)) / f"{stem}.watermark.txt"
        text_file.write_text(text, encoding="utf-8")
        y_override = None
        if use_image and logo_height and position.startswith("top"):
            # "both": el texto de la pagina queda justo debajo del logo.
            y_override = str(90 + logo_height + 14)
        parts.append(
            f"[{label}]"
            + _watermark_text_filter(cfg, width, position, text_file, opacity, scale, y_override)
            + "[wmt]"
        )
        label = "wmt"

    return parts, label, used_image


def prepend_cover_frame(video_path, cover_image_path, out_path, cfg, seconds: float = 0.12):
    """Inserta la portada al inicio del video (frame 0 para TikTok/Reels)."""
    info = probe(video_path, cfg)
    width, height = info.width, info.height
    fps = info.fps or 30.0
    seconds = max(0.04, float(seconds))
    parts = [
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1,fps={fps},format=yuv420p[cf]",
        f"[1:v]fps={fps},format=yuv420p,setsar=1[base]",
        "[cf][base]concat=n=2:v=1:a=0[vout]",
    ]
    if info.has_audio:
        parts.append(f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={seconds:.3f}[sil]")
        parts.append("[1:a]aresample=48000[a0]")
        parts.append("[sil][a0]concat=n=2:v=0:a=1[aout]")

    cmd = [
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-loop", "1", "-t", f"{seconds:.3f}", "-i", str(cover_image_path),
        "-i", str(video_path),
        "-filter_complex", ";".join(parts),
        "-map", "[vout]",
    ]
    if info.has_audio:
        cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    else:
        cmd += ["-an"]
    cmd += [
        "-c:v", "libx264", "-preset", str(cfg.render["preset"]),
        "-crf", str(cfg.render["crf"]), "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(out_path),
    ]
    proc = run(cmd, timeout=1800)
    if proc.returncode != 0 or not Path(out_path).exists():
        raise RuntimeError(f"No pude insertar la portada al inicio:\n{(proc.stderr or '')[-1500:]}")
    return Path(out_path)


def _audio_args(info, cfg):
    if not info.has_audio:
        return ["-an"]
    args = []
    if cfg.render.get("normalize_audio", True):
        args += ["-af", "loudnorm=I=-14:TP=-1.5:LRA=11"]
    args += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    return args


def _atempo_chain(speed: float) -> str:
    """Construye filtros atempo en cascada para cualquier velocidad positiva."""
    speed = max(0.01, float(speed))
    filters = []
    while speed > 2.0:
        filters.append("atempo=2.0")
        speed /= 2.0
    while speed < 0.5:
        filters.append("atempo=0.5")
        speed /= 0.5
    filters.append(f"atempo={speed:.6f}")
    return ",".join(filters)


def _normalize_segments(segments, start: float, end: float) -> list:
    """Sub-rangos validos; un unico recorte parcial tambien exige concat.

    El editor por texto puede dejar una sola isla util dentro del clip. Si se
    ignorara por tener len()==1, el render comun volveria a incluir todo el
    rango original y las palabras borradas reaparecerian.
    """
    result = []
    for pair in segments or []:
        try:
            seg_start, seg_end = float(pair[0]), float(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
        seg_start = max(float(start), seg_start)
        seg_end = min(float(end), seg_end)
        if seg_end - seg_start >= 0.25:
            result.append((seg_start, seg_end))
    result.sort()
    if len(result) == 1:
        only = result[0]
        if (abs(only[0] - float(start)) < 0.001
                and abs(only[1] - float(end)) < 0.001):
            return []
    return result


def _render_condensed(source: Path, segments, out_path: Path, cfg, info, *,
                      ass_path, hook_text: str, layout: str, log, stop_event=None) -> Path:
    """Une sub-segmentos con trim/atrim + concat (jump-cuts)."""
    width = int(cfg.render["width"])
    height = int(cfg.render["height"])
    fps = float(cfg.render["fps"])
    temp_dir = ensure_dir(Path(out_path).parent / ".tmp")
    dynamic = bool(cfg.render.get("dynamic_edit", True))

    parts = []
    labels = []
    for index, (seg_start, seg_end) in enumerate(segments):
        zoom = ""
        if dynamic and index % 2 == 1:
            # Micro-zoom 1.05x en cortes alternos, conservando el tamaño original.
            zoom = ",scale=iw*1.05:ih*1.05,crop=iw/1.05:ih/1.05"
        parts.append(
            f"[0:v]trim=start={seg_start:.3f}:end={seg_end:.3f},setpts=PTS-STARTPTS{zoom},"
            f"scale={info.width}:{info.height},setsar=1[sv{index}]"
        )
        labels.append(f"[sv{index}]")
        if info.has_audio:
            # aresample=async=1 rellena los huecos de muestras para que cada
            # sub-rango conserve exactamente la duracion del video y no se
            # desincronice al concatenar.
            parts.append(
                f"[0:a]atrim=start={seg_start:.3f}:end={seg_end:.3f},asetpts=PTS-STARTPTS,"
                f"aresample=async=1:first_pts=0[sa{index}]"
            )
            labels.append(f"[sa{index}]")

    audio_streams = 1 if info.has_audio else 0
    concat_out = "[vcat][acat]" if info.has_audio else "[vcat]"
    parts.append(
        "".join(labels) + f"concat=n={len(segments)}:v=1:a={audio_streams}{concat_out}"
    )

    chain = _layout_filter(info, cfg, width, height, layout).replace("[0:v]", "[vcat]", 1)
    parts.append(f"{chain},fps={fps},format=yuv420p[v0]")
    post, current = _post_chain(cfg, width, ass_path, hook_text, temp_dir, Path(out_path).stem, "v0", log=log)
    parts += post
    parts, current, wm_image = _watermark(
        cfg, width, parts, current, temp_dir, Path(out_path).stem, 1, log,
    )
    if current != "vout":
        parts.append(f"[{current}]null[vout]")
    if info.has_audio:
        if cfg.render.get("normalize_audio", True):
            parts.append(
                "[acat]aresample=async=1:first_pts=0,"
                "loudnorm=I=-14:TP=-1.5:LRA=11[aout]"
            )
        else:
            parts.append("[acat]aresample=async=1:first_pts=0,anull[aout]")

    cmd = [
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-i", str(source),
    ]
    if wm_image:
        cmd += ["-i", wm_image]
    cmd += [
        "-filter_complex", ";".join(parts),
        "-map", "[vout]",
    ]
    if info.has_audio:
        cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    else:
        cmd += ["-an"]
    cmd += [
        "-c:v", "libx264",
        "-preset", str(cfg.render["preset"]),
        "-crf", str(cfg.render["crf"]),
        "-pix_fmt", "yuv420p",
        "-r", str(fps),
        "-movflags", "+faststart",
        str(out_path),
    ]
    log(f"[..] renderizando {Path(out_path).name} (condensado en {len(segments)} partes)")
    proc = run(cmd, timeout=7200, stop_event=stop_event)
    if proc.returncode != 0 or not Path(out_path).exists():
        raise RuntimeError(f"ffmpeg fallo al renderizar el clip condensado:\n{(proc.stderr or '')[-2500:]}")
    return out_path


def render_narrated_summary(source, beats, out_path, cfg, *, ass_path=None, hook_text="", log=print) -> Path:
    """Monta el resumen narrado: beats con voz en off, auto-ducking y reacciones."""
    info = probe(source, cfg)
    width = int(cfg.render["width"])
    height = int(cfg.render["height"])
    fps = float(cfg.render["fps"])
    layout = str(cfg.render.get("layout", "auto")).lower()
    if layout == "face":
        layout = "crop"
    original_volume = clamp(float(cfg.narrator.get("original_volume", 0.20)), 0.0, 1.0)

    ensure_dir(Path(out_path).parent)
    temp_dir = ensure_dir(Path(out_path).parent / ".tmp")

    parts = []
    labels = []
    inputs = [str(source)]  # entrada 0: el video original

    for index, beat in enumerate(beats):
        start = float(beat["source_start"])
        end = float(beat["source_end"])
        final = max(0.4, float(beat["final_duration"]))
        source_len = max(0.2, end - start)
        # setpts multiplica los timestamps: para que el tramo dure `final`,
        # el factor es final/duracion_original (<1 acelera, >1 hace mas lento).
        speed = final / source_len
        zoom = ""
        if index % 2 == 1:
            zoom = ",scale=iw*1.06:ih*1.06,crop=iw/1.06:ih/1.06"
        parts.append(
            f"[0:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS,"
            f"setpts=PTS*{speed:.5f}{zoom},"
            f"scale={info.width}:{info.height},setsar=1,fps={fps}[sv{index}]"
        )
        labels.append(f"[sv{index}]")

        narration_path = beat.get("audio_path") if beat.get("narration") else None
        audio_label = f"a{index}"
        if narration_path:
            inputs.append(str(narration_path))
            narrator_index = len(inputs) - 1
            if info.has_audio:
                # Auto-ducking: el original baja a narrator.original_volume.
                parts.append(
                    f"[0:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS,"
                    f"{_atempo_chain(source_len / final)},volume={original_volume:.2f},"
                    f"atrim=duration={final:.3f}[bg{index}]"
                )
                parts.append(f"[{narrator_index}:a]atrim=duration={final:.3f},asetpts=PTS-STARTPTS[nar{index}]")
                parts.append(
                    f"[bg{index}][nar{index}]amix=inputs=2:duration=longest:dropout_transition=0,"
                    f"atrim=duration={final:.3f},asetpts=PTS-STARTPTS[{audio_label}]"
                )
            else:
                parts.append(f"[{narrator_index}:a]atrim=duration={final:.3f},asetpts=PTS-STARTPTS[{audio_label}]")
        elif info.has_audio:
            # Beat de reaccion (let_play): el audio original suena al 100%.
            parts.append(
                f"[0:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS,"
                f"{_atempo_chain(source_len / final)},atrim=duration={final:.3f}[{audio_label}]"
            )
        else:
            parts.append(
                f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={final:.3f},"
                f"asetpts=PTS-STARTPTS[{audio_label}]"
            )
        labels.append(f"[{audio_label}]")

    parts.append("".join(labels) + f"concat=n={len(beats)}:v=1:a=1[vcat][acat]")
    chain = _layout_filter(info, cfg, width, height, layout).replace("[0:v]", "[vcat]", 1)
    parts.append(f"{chain},fps={fps},format=yuv420p[v0]")
    post, current = _post_chain(cfg, width, ass_path, hook_text, temp_dir, Path(out_path).stem, "v0", log=log)
    parts += post
    parts, current, wm_image = _watermark(cfg, width, parts, current, temp_dir, Path(out_path).stem, len(inputs), log)
    if current != "vout":
        parts.append(f"[{current}]null[vout]")
    if cfg.render.get("normalize_audio", True):
        parts.append("[acat]loudnorm=I=-14:TP=-1.5:LRA=11[aout]")
    else:
        parts.append("[acat]anull[aout]")

    cmd = [ffmpeg(cfg), "-y", "-hide_banner", "-v", "error"]
    for item in inputs:
        cmd += ["-i", item]
    if wm_image:
        cmd += ["-i", wm_image]
    cmd += [
        "-filter_complex", ";".join(parts),
        "-map", "[vout]", "-map", "[aout]",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-c:v", "libx264",
        "-preset", str(cfg.render["preset"]),
        "-crf", str(cfg.render["crf"]),
        "-pix_fmt", "yuv420p",
        "-r", str(fps),
        "-movflags", "+faststart",
        str(out_path),
    ]
    total = sum(float(beat["final_duration"]) for beat in beats)
    log(f"[..] montando resumen narrado ({len(beats)} beats, ~{total:.1f}s)")
    proc = run(cmd, timeout=7200)
    if proc.returncode != 0 or not Path(out_path).exists():
        raise RuntimeError(f"ffmpeg fallo al montar el resumen narrado:\n{(proc.stderr or '')[-2500:]}")
    return Path(out_path)


def render_clip(
    source: Path,
    start: float,
    end: float,
    out_path: Path,
    cfg,
    *,
    ass_path: Path | None = None,
    hook_text: str = "",
    segments: list | None = None,
    stop_event=None,
    log=print,
) -> Path:
    info = probe(source, cfg)
    if stop_event is not None and stop_event.is_set():
        raise RuntimeError("Trabajo detenido por el usuario.")
    width = int(cfg.render["width"])
    height = int(cfg.render["height"])
    fps = float(cfg.render["fps"])
    duration = max(0.5, float(end) - float(start))
    layout = str(cfg.render.get("layout", "blur")).lower()
    condensed = _normalize_segments(segments, start, end)

    ensure_dir(Path(out_path).parent)
    temp_dir = ensure_dir(Path(out_path).parent / ".tmp")

    if condensed:
        if layout == "face":
            # Degrada limpio: el seguimiento de cara no admite jump-cuts.
            log("[aviso] el modo cara no admite jump-cuts; uso recorte centrado.")
            layout = "crop"
        return _render_condensed(
            source, condensed, out_path, cfg, info,
            ass_path=ass_path, hook_text=hook_text, layout=layout, log=log,
            stop_event=stop_event,
        )

    if layout == "face":
        try:
            return _render_face(
                source, start, end, out_path, cfg, info,
                ass_path=ass_path, hook_text=hook_text, log=log, stop_event=stop_event,
            )
        except Exception as exc:  # noqa: BLE001
            log(f"[aviso] no pude seguir la cara ({exc}); recorto centrado.")
            layout = "crop"

    chain = _layout_filter(info, cfg, width, height, layout)
    parts = [f"{chain},fps={fps},format=yuv420p[v0]"]
    post, current = _post_chain(
        cfg, width, ass_path, hook_text, temp_dir, Path(out_path).stem, "v0", log=log
    )
    parts += post
    parts, current, wm_image = _watermark(
        cfg, width, parts, current, temp_dir, Path(out_path).stem, 1, log,
    )
    if current != "vout":
        parts.append(f"[{current}]null[vout]")

    cmd = [
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-ss", f"{float(start):.3f}", "-i", str(source),
    ]
    if wm_image:
        cmd += ["-i", wm_image]
    cmd += [
        "-t", f"{duration:.3f}",
        "-filter_complex", ";".join(parts),
        "-map", "[vout]",
    ]
    if info.has_audio:
        cmd += ["-map", "0:a:0"]
    cmd += _audio_args(info, cfg)
    cmd += [
        "-c:v", "libx264",
        "-preset", str(cfg.render["preset"]),
        "-crf", str(cfg.render["crf"]),
        "-pix_fmt", "yuv420p",
        "-r", str(fps),
        "-movflags", "+faststart",
        "-shortest",
        str(out_path),
    ]
    log(f"[..] renderizando {Path(out_path).name} ({duration:.1f}s)")
    proc = run(cmd, timeout=7200, stop_event=stop_event)
    if proc.returncode != 0 or not Path(out_path).exists():
        raise RuntimeError(f"ffmpeg fallo al renderizar:\n{(proc.stderr or '')[-2500:]}")
    return out_path


# --------------------------------------------------------------------------
# Seguimiento de caras (YuNet + recorte dinamico)
# --------------------------------------------------------------------------

def _face_model(cfg, log) -> str:
    path = Path(cfg.data) / "models" / "yunet.onnx"
    if not path.exists():
        ensure_dir(path.parent)
        log("[..] descargando detector de caras YuNet (~230 KB, una sola vez)")
        urllib.request.urlretrieve(YUNET_URL, path)
    return str(path)


def _detect_faces(source: Path, start: float, end: float, cfg, log) -> list:
    import cv2

    model = _face_model(cfg, log)
    cap = cv2.VideoCapture(str(source))
    if not cap.isOpened():
        raise RuntimeError("no pude abrir el video con OpenCV")

    src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, float(start) - 0.8) * 1000.0)
    step = max(1, int(round(src_fps / 5.0)))  # ~5 muestras por segundo
    detector = None
    samples = []
    index = 0

    while True:
        ok, frame = cap.read()
        if not ok:
            break
        moment = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
        if moment > end + 0.2:
            break
        if moment < start - 0.06:
            index += 1
            continue
        if index % step == 0:
            height, width = frame.shape[:2]
            target_w = 640
            scale = target_w / float(width)
            small = cv2.resize(frame, (target_w, max(2, int(height * scale))))
            if detector is None:
                detector = cv2.FaceDetectorYN.create(
                    model, "", (small.shape[1], small.shape[0]), 0.6, 0.3, 5000
                )
            else:
                detector.setInputSize((small.shape[1], small.shape[0]))
            try:
                _, faces = detector.detect(small)
            except Exception:  # noqa: BLE001
                faces = None
            if faces is not None and len(faces):
                face = max(faces, key=lambda f: float(f[2]) * float(f[3]))
                cx = (float(face[0]) + float(face[2]) / 2.0) / small.shape[1]
                cy = (float(face[1]) + float(face[3]) / 2.0) / small.shape[0]
                samples.append((moment, clamp(cx, 0.0, 1.0), clamp(cy, 0.0, 1.0)))
        index += 1

    cap.release()
    return samples


def _build_path(samples: list, start: float, end: float, fps: float):
    total = max(1, int(round((float(end) - float(start)) * fps)))
    times = [s[0] for s in samples]
    xs = [s[1] for s in samples]
    ys = [s[2] for s in samples]

    # Suavizado sobre las muestras (5 Hz)
    alpha = 0.35
    sx, sy = [], []
    last_x = last_y = None
    for x, y in zip(xs, ys):
        last_x = x if last_x is None else last_x + alpha * (x - last_x)
        last_y = y if last_y is None else last_y + alpha * (y - last_y)
        sx.append(last_x)
        sy.append(last_y)

    out_x, out_y = [], []
    j = 0
    for i in range(total):
        moment = start + i / fps
        if moment <= times[0]:
            x, y = sx[0], sy[0]
        elif moment >= times[-1]:
            x, y = sx[-1], sy[-1]
        else:
            while j + 1 < len(times) and times[j + 1] < moment:
                j += 1
            span = times[j + 1] - times[j]
            frac = (moment - times[j]) / span if span > 0 else 0.0
            x = sx[j] * (1 - frac) + sx[j + 1] * frac
            y = sy[j] * (1 - frac) + sy[j + 1] * frac
        out_x.append(x)
        out_y.append(y)

    # Segundo suavizado, ahora por frame, para que el paneo no tiemble
    alpha2 = 0.10
    for i in range(1, total):
        out_x[i] = out_x[i - 1] + alpha2 * (out_x[i] - out_x[i - 1])
        out_y[i] = out_y[i - 1] + alpha2 * (out_y[i] - out_y[i - 1])
    return out_x, out_y


def _crop_resize(cv2, frame, cx: float, cy: float, width: int, height: int):
    frame_h, frame_w = frame.shape[:2]
    target = width / float(height)
    if frame_w / float(frame_h) > target:
        crop_h = frame_h
        crop_w = int(round(crop_h * target))
    else:
        crop_w = frame_w
        crop_h = int(round(crop_w / target))
    crop_w = min(crop_w, frame_w)
    crop_h = min(crop_h, frame_h)
    x = int(round(clamp(cx * frame_w - crop_w / 2.0, 0, frame_w - crop_w)))
    y = int(round(clamp(cy * frame_h - crop_h / 2.0, 0, frame_h - crop_h)))
    cropped = frame[y:y + crop_h, x:x + crop_w]
    return cv2.resize(cropped, (width, height), interpolation=cv2.INTER_LINEAR)


def _render_face(source, start, end, out_path, cfg, info, *, ass_path, hook_text, log, stop_event=None):
    import cv2

    width = int(cfg.render["width"])
    height = int(cfg.render["height"])
    fps = float(cfg.render["fps"])
    duration = max(0.5, float(end) - float(start))

    log("[..] detectando caras para centrar el encuadre...")
    samples = _detect_faces(source, start, end, cfg, log)
    if len(samples) < 2:
        raise RuntimeError("no se detectaron caras suficientes")
    log(f"[ok] cara detectada en {len(samples)} muestras")

    path_x, path_y = _build_path(samples, start, end, fps)
    total = max(1, int(round(duration * fps)))

    temp_dir = ensure_dir(Path(out_path).parent / ".tmp")
    post, current = _post_chain(
        cfg, width, ass_path, hook_text, temp_dir, Path(out_path).stem, "v0", log=log
    )
    parts = ["[0:v]null[v0]"] + post
    parts, current, wm_image = _watermark(
        cfg, width, parts, current, temp_dir, Path(out_path).stem, 2, log,
    )
    if current != "vout":
        parts.append(f"[{current}]null[vout]")

    cmd = [
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{width}x{height}", "-r", str(fps), "-i", "pipe:0",
        "-ss", f"{float(start):.3f}", "-t", f"{duration:.3f}", "-i", str(source),
    ]
    if wm_image:
        cmd += ["-i", wm_image]
    cmd += [
        "-filter_complex", ";".join(parts),
        "-map", "[vout]",
    ]
    if info.has_audio:
        cmd += ["-map", "1:a:0"]
    cmd += _audio_args(info, cfg)
    cmd += [
        "-c:v", "libx264",
        "-preset", str(cfg.render["preset"]),
        "-crf", str(cfg.render["crf"]),
        "-pix_fmt", "yuv420p",
        "-r", str(fps),
        "-t", f"{duration:.3f}",
        "-movflags", "+faststart",
        str(out_path),
    ]

    error_path = temp_dir / f"{Path(out_path).stem}.ffmpeg.log"
    error_file = open(error_path, "wb")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=error_file)
    cap = cv2.VideoCapture(str(source))
    src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, float(start) - 0.8) * 1000.0)

    written = 0
    last_frame = None
    next_report = 0.25
    log(f"[..] renderizando {Path(out_path).name} con encuadre facial ({duration:.1f}s)")

    try:
        while written < total:
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError("Trabajo detenido por el usuario.")
            ok, frame = cap.read()
            if not ok:
                break
            moment = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
            if moment < start - 0.06:
                continue
            last_frame = frame
            tolerance = 0.5 / max(1.0, src_fps)
            while written < total and (start + written / fps) <= moment + tolerance:
                image = _crop_resize(cv2, frame, path_x[written], path_y[written], width, height)
                proc.stdin.write(image.tobytes())
                written += 1
                progress = written / total
                if progress >= next_report:
                    log(f"     {int(progress * 100)}%")
                    next_report += 0.25
            if proc.poll() is not None:
                break

        while written < total and last_frame is not None:
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError("Trabajo detenido por el usuario.")
            image = _crop_resize(cv2, last_frame, path_x[written], path_y[written], width, height)
            proc.stdin.write(image.tobytes())
            written += 1
    finally:
        cap.release()
        try:
            proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        if stop_event is not None and stop_event.is_set() and proc.poll() is None:
            _kill_tree(proc)
        code = proc.wait()
        error_file.close()

    if code != 0 or not Path(out_path).exists():
        detail = error_path.read_text(encoding="utf-8", errors="replace")[-2500:]
        raise RuntimeError(f"ffmpeg fallo en el modo cara:\n{detail}")
    return out_path


def render_cover(source: Path, start: float, end: float, out_path: Path, cfg) -> Path:
    info = probe(source, cfg)
    width = int(cfg.render["width"])
    height = int(cfg.render["height"])
    fps = float(cfg.render["fps"])
    layout = str(cfg.render.get("layout", "blur")).lower()
    moment = float(start) + max(0.4, (float(end) - float(start)) * 0.3)
    ensure_dir(Path(out_path).parent)

    # Mismo encuadre que el clip (blur/crop/fit/auto) y sin subtitulos quemados:
    # la portada tiene que coincidir con el video final.
    chain = _layout_filter(info, cfg, width, height, layout)
    graph = f"{chain},fps={fps},format=yuv420p[vout]"
    cmd = [
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-ss", f"{moment:.3f}", "-i", str(source),
        "-frames:v", "1",
        "-filter_complex", graph,
        "-map", "[vout]",
        "-q:v", "3",
        str(out_path),
    ]
    proc = run(cmd, timeout=300)
    if proc.returncode != 0 or not Path(out_path).exists():
        raise RuntimeError(f"No pude generar la portada:\n{(proc.stderr or '')[-1200:]}")
    return out_path
