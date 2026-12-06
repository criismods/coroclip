from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from .media import ffmpeg
from .util import ensure_dir, run

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v")

# ID de video de YouTube (11 caracteres url-safe).
_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def preview_url(url: str, cfg, *, timeout: int = 18) -> dict:
    """Metadatos de un link SIN descargar nada (Visor 1.0).

    Ejecuta `yt-dlp --dump-single-json --no-download --no-playlist` y devuelve
    un dict normalizado y seguro para la interfaz. `cfg` se reserva para
    opciones futuras (cookies, etc.). Los errores se traducen a mensajes
    cortos en español: nunca se vuelcan trazas internas al cliente.
    """
    text = str(url or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        raise ValueError("La URL tiene que empezar con http:// o https://")

    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--dump-single-json", "--no-download", "--no-playlist",
        "--socket-timeout", "10",
        "--", text,  # el "--" evita que la URL se interprete como flags
    ]
    try:
        proc = run(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("La consulta al link tardo demasiado. Proba de nuevo.") from exc
    except OSError as exc:
        raise RuntimeError("No pude ejecutar yt-dlp para consultar el link.") from exc
    if proc.returncode != 0:
        raise RuntimeError("No pude consultar el link. Verifica que sea valido y publico.")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise RuntimeError("yt-dlp devolvio datos inesperados del link.") from exc
    if not isinstance(data, dict):
        raise RuntimeError("No pude leer la informacion del link.")

    is_live = bool(data.get("is_live"))
    duration = None
    if not is_live:
        try:
            value = float(data.get("duration"))
            if value > 0:
                duration = value
        except (TypeError, ValueError):
            duration = None

    thumbnail = str(data.get("thumbnail") or "")
    if not thumbnail:
        best = None
        for item in data.get("thumbnails") or []:
            if isinstance(item, dict) and item.get("url"):
                rank = (item.get("preference") or 0, item.get("width") or 0, item.get("height") or 0)
                if best is None or rank > best[0]:
                    best = (rank, str(item["url"]))
        thumbnail = best[1] if best else ""

    extractor = str(data.get("extractor_key") or data.get("extractor") or "").lower()
    video_id = str(data.get("id") or "")
    # Solo YouTube se puede embeber en localhost; el resto bloquea los iframes.
    can_embed = extractor == "youtube" and bool(_YT_ID.match(video_id))
    embed_url = f"https://www.youtube-nocookie.com/embed/{video_id}" if can_embed else ""

    return {
        "title": str(data.get("title") or ""),
        "channel": str(data.get("uploader") or data.get("channel") or ""),
        "duration": duration,
        "thumbnail": thumbnail,
        "webpage_url": str(data.get("webpage_url") or text),
        "extractor": extractor,
        "is_live": is_live,
        "can_embed": can_embed,
        "embed_url": embed_url,
    }


def _newest(outdir: Path, video_id: str = "") -> Path | None:
    files = [p for p in outdir.glob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
    if video_id:
        matching = [p for p in files if video_id in p.name]
        if matching:
            files = matching
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def download(url: str, cfg, log=print) -> Path:
    outdir = ensure_dir(Path(cfg.data) / "downloads")
    template = str(outdir / "%(title).70s-%(id)s.%(ext)s")

    try:
        from yt_dlp import YoutubeDL
    except ImportError:
        YoutubeDL = None  # type: ignore[assignment]

    if YoutubeDL is not None:
        state = {"pct": -10}

        def hook(data):
            if data.get("status") == "downloading":
                total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                done = data.get("downloaded_bytes") or 0
                if total:
                    pct = int(done * 100 / total)
                    if pct >= state["pct"] + 5:
                        state["pct"] = pct
                        log(f"     descargando... {pct}%")
            elif data.get("status") == "finished":
                log("[ok] descarga completa, uniendo pistas...")

        opts = {
            "outtmpl": template,
            "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "progress_hooks": [hook],
        }
        try:
            opts["ffmpeg_location"] = str(Path(ffmpeg(cfg)).parent)
        except Exception:  # noqa: BLE001 - sin ffmpeg yt-dlp intenta igual
            pass

        log(f"[..] descargando {url}")
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"yt-dlp fallo:\n{exc}") from exc

        found = _newest(outdir, str((info or {}).get("id") or ""))
        if found:
            log(f"[ok] descargado: {found}")
            return found
        raise RuntimeError("La descarga termino pero no encontre el archivo.")

    # Respaldo por linea de comandos (proyecto sin empaquetar)
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--no-warnings", "--newline",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
        "--merge-output-format", "mp4",
        "--print", "after_move:filepath",
        "-o", template,
        url,
    ]
    try:
        cmd[3:3] = ["--ffmpeg-location", str(Path(ffmpeg(cfg)).parent)]
    except Exception:  # noqa: BLE001
        pass
    log(f"[..] descargando {url}")
    proc = run(cmd, timeout=10800)
    if proc.returncode != 0:
        raise RuntimeError(f"yt-dlp fallo:\n{(proc.stderr or '')[-2000:]}")

    for line in reversed((proc.stdout or "").splitlines()):
        candidate = Path(line.strip())
        if line.strip() and candidate.exists():
            log(f"[ok] descargado: {candidate}")
            return candidate

    found = _newest(outdir)
    if found:
        log(f"[ok] descargado: {found}")
        return found
    raise RuntimeError("yt-dlp termino pero no encontre el archivo descargado.")
