from __future__ import annotations

import json
import os
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .util import ensure_dir, format_timecode, normalize_range, run


@dataclass
class MediaInfo:
    path: Path
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    vcodec: str
    acodec: str

    @property
    def aspect(self) -> float:
        return (self.width / self.height) if self.height else 1.0

    @property
    def is_vertical(self) -> bool:
        return self.aspect < 0.85


def _candidate_dirs(cfg=None):
    dirs = []
    if cfg is not None:
        dirs.append(Path(cfg.tools) / "ffmpeg" / "bin")
    dirs.append(Path(__file__).resolve().parent.parent / "tools" / "ffmpeg" / "bin")
    return dirs


def find_tool(name: str, cfg=None) -> str | None:
    suffix = name.upper().replace("-", "_")
    # Nombre nuevo primero; el viejo (VIRALCUT_FFMPEG, etc.) sigue valiendo.
    env_val = os.environ.get("COROCLIP_" + suffix) or os.environ.get("VIRALCUT_" + suffix)
    if env_val and Path(env_val).exists():
        return env_val
    exe = name if name.lower().endswith(".exe") else name + (".exe" if os.name == "nt" else "")
    for folder in _candidate_dirs(cfg):
        candidate = folder / exe
        if candidate.exists():
            return str(candidate)
    found = shutil.which(name) or shutil.which(exe)
    return found


def ffmpeg(cfg=None) -> str:
    path = find_tool("ffmpeg", cfg)
    if not path:
        raise RuntimeError(
            "No encontre ffmpeg. Ejecuta:  python -m coroclip setup"
        )
    return path


def ffmpeg_bin(cfg=None) -> str | None:
    """Ruta ABSOLUTA del ffmpeg real en disco, o None si no existe en ningun lado.

    Orden: find_tool (env COROCLIP_FFMPEG/VIRALCUT_FFMPEG, cfg.tools, tools del
    proyecto, PATH). Si devuelve un nombre simple ("ffmpeg"), se resuelve con
    shutil.which. Fallback automatico a <raiz del proyecto>/tools/ffmpeg/bin,
    aunque cfg.tools apunte a otra carpeta (p. ej. el fallback de AppData tras
    el renombre viralcut -> coroclip).
    """
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    candidates: list[str] = []
    try:
        found = find_tool("ffmpeg", cfg)
    except Exception:  # noqa: BLE001 - sin cfg valido se prueba el fallback
        found = None
    if found:
        candidates.append(found)
        if not Path(found).is_absolute():
            resolved = shutil.which(found)
            if resolved:
                candidates.append(resolved)
    candidates.append(str(Path(__file__).resolve().parent.parent / "tools" / "ffmpeg" / "bin" / exe_name))
    on_path = shutil.which("ffmpeg")
    if on_path:
        candidates.append(on_path)
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            return str(path.resolve())
    return None


def ffmpeg_dir(cfg=None) -> str:
    """Carpeta ABSOLUTA (str) que contiene ffmpeg.exe y ffprobe.exe; "" si no hay.

    Pensado para opts['ffmpeg_location'] de yt-dlp: siempre str absoluto de una
    carpeta existente, nunca None, Path ni '.'.
    """
    exe = ffmpeg_bin(cfg)
    return str(Path(exe).resolve().parent) if exe else ""


def ffprobe(cfg=None) -> str:
    path = find_tool("ffprobe", cfg)
    if not path:
        raise RuntimeError(
            "No encontre ffprobe. Ejecuta:  python -m coroclip setup"
        )
    return path


def extract_ffmpeg(zip_path: Path, dest: Path) -> Path:
    """Extrae el zip oficial y deja los binarios en dest/bin."""
    dest = ensure_dir(dest)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(dest)
    bins = list(dest.rglob("ffmpeg.exe"))
    if not bins:
        raise RuntimeError("El zip de ffmpeg no contiene ffmpeg.exe")
    src_bin = bins[0].parent
    target = ensure_dir(dest / "bin")
    for item in src_bin.iterdir():
        if item.is_file():
            shutil.copy2(item, target / item.name)
    return target


def probe(path: Path, cfg=None) -> MediaInfo:
    proc = run(
        [
            ffprobe(cfg),
            "-v", "error",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"No pude leer el video: {proc.stderr[-800:]}")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})

    duration = 0.0
    for source in (data.get("format", {}), video, audio):
        try:
            duration = float(source.get("duration"))
            if duration > 0:
                break
        except (TypeError, ValueError):
            continue

    fps = 0.0
    rate = video.get("r_frame_rate") or video.get("avg_frame_rate") or "0/1"
    try:
        num, den = rate.split("/")
        fps = float(num) / float(den) if float(den) else 0.0
    except (ValueError, ZeroDivisionError):
        fps = 0.0

    return MediaInfo(
        path=Path(path),
        duration=duration,
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=fps or 30.0,
        has_audio=bool(audio),
        vcodec=video.get("codec_name") or "",
        acodec=audio.get("codec_name") or "",
    )


def trim_local_range(src_path, out_path, start, end, cfg, *, log=print, stop_event=None) -> Path:
    """Recorta el tramo [Desde, Hasta) de un video local SIN recomprimir.

    `-ss` antes de `-i` (busqueda rapida) + `-t` (duracion del tramo) +
    `-c copy -avoid_negative_ts make_zero`: extrae en segundos, sin tocar el
    original del usuario. Si el contenedor/codec no se deja copiar, degrada
    con aviso a un re-encode ligero (libx264 veryfast + aac).

    start/end aceptan segundos, MM:SS o HH:MM:SS; solo 'Hasta' asume Desde=0.
    El corte por copia se ajusta al keyframe anterior (rapido, sin re-codificar);
    el render final del clip vertical ya re-codifica con precision.
    """
    start, end = normalize_range(start, end)
    if start is None and end is None:
        raise ValueError("Falta el rango: indica Desde y/o Hasta")
    src = Path(src_path)
    if not src.is_file():
        raise RuntimeError(f"No existe el archivo: {src}")
    out = Path(out_path)
    ensure_dir(out.parent)

    s = float(start or 0.0)
    base = [ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
            "-ss", f"{s:.3f}", "-i", str(src)]
    if end is not None:
        base += ["-t", f"{float(end) - s:.3f}"]

    attempts = [
        ("copia directa", ["-c", "copy", "-avoid_negative_ts", "make_zero"]),
        ("recodificado ligero", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                                 "-c:a", "aac", "-avoid_negative_ts", "make_zero"]),
    ]
    last_error = ""
    for label, codec_args in attempts:
        if out.exists():
            try:
                out.unlink()
            except OSError:
                pass
        proc = run([*base, *codec_args, str(out)], timeout=1800, stop_event=stop_event)
        if proc.returncode == 0 and out.exists() and out.stat().st_size > 0:
            if label != "copia directa":
                log(f"[aviso] la copia directa fallo; tramo recortado con {label}.")
            log(f"[ok] tramo local listo: {out.name} "
                f"({format_timecode(s)} -> {format_timecode(end) if end is not None else 'final'})")
            return out
        last_error = proc.stderr or ""
    raise RuntimeError(f"No pude recortar el tramo del video:\n{last_error[-800:]}")
