from __future__ import annotations

import sys
from pathlib import Path

from .media import ffmpeg
from .util import ensure_dir, run

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v")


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
