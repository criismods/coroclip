from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .media import ffmpeg_dir
from .util import (
    ensure_dir,
    format_timecode,
    normalize_range,
    parse_timecode,
    range_suffix,
    run,
)

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v")

# ID de video de YouTube (11 caracteres url-safe).
_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


# --------------------------------------------------------------------------
# Cookies y runtime JS para yt-dlp (YouTube a veces pide iniciar sesion)
# --------------------------------------------------------------------------

def cookies_file(cfg) -> Path | None:
    """Ruta de `data/cookies.txt` si existe y no esta vacio; si no, None.

    Nunca se lee ni se registra el contenido: solo se usa la ruta para que
    yt-dlp/streamlink la carguen.
    """
    try:
        path = Path(cfg.data) / "cookies.txt"
        if path.is_file() and path.stat().st_size > 0:
            return path
    except (OSError, AttributeError, TypeError):
        pass
    return None


def cookies_from_browser(cfg) -> str:
    """Navegador configurado en [sources] cookies_from_browser (opcional)."""
    section = getattr(cfg, "sources", None) or {}
    if not isinstance(section, dict):
        return ""
    return str(section.get("cookies_from_browser") or "").strip()


def cookie_opts(cfg) -> dict:
    """Parametros de YoutubeDL para cookies: archivo primero, navegador despues."""
    path = cookies_file(cfg)
    if path is not None:
        return {"cookiefile": str(path)}
    browser = cookies_from_browser(cfg)
    if browser:
        return {"cookiesfrombrowser": (browser,)}
    return {}


def cookie_args(cfg) -> list:
    """Flags equivalentes a cookie_opts para yt-dlp por linea de comandos."""
    opts = cookie_opts(cfg)
    if "cookiefile" in opts:
        return ["--cookies", opts["cookiefile"]]
    if "cookiesfrombrowser" in opts:
        return ["--cookies-from-browser", opts["cookiesfrombrowser"][0]]
    return []


def js_runtime_args() -> list:
    """Runtime JS para yt-dlp (EJS): deno ya es el default; si no esta, node.

    Sin ninguno devuelve [] (yt-dlp avisa pero sigue). No instala nada.
    """
    if shutil.which("deno"):
        return []
    if shutil.which("node"):
        return ["--js-runtimes", "node"]
    return []


def js_runtime_opts() -> dict:
    """Version para la API de Python de yt-dlp: dict {runtime: {config}}.

    Ojo: el CLI usa `--js-runtimes node` (lista), pero YoutubeDL(opts) exige
    un diccionario; una lista lanza "Invalid js_runtimes format". deno ya es
    el default: si esta, no se toca nada. Si solo hay node, se habilita con
    la ruta detectada por shutil.which.
    """
    if shutil.which("deno"):
        return {}
    node = shutil.which("node")
    if node:
        return {"js_runtimes": {"node": {"path": node}}}
    return {}


# Marcas de los bloqueos de login / anti-bots de YouTube.
_LOGIN_MARKERS = (
    "sign in to confirm", "not a bot", "confirm you're not a bot",
    "sign in required", "login required", "cookies-from-browser", "use --cookies",
)


def translate_yt_error(text: str) -> str:
    """Mensaje claro en espanol para el bloqueo anti-bots; "" si no aplica."""
    low = str(text or "").lower()
    if any(marker in low for marker in _LOGIN_MARKERS):
        return (
            "YouTube pidio iniciar sesion para este video (bloqueo anti-bots). "
            "Solucion: entra a youtube.com con tu cuenta en el navegador, exporta "
            "las cookies con la extension 'Get cookies.txt LOCALLY' y guarda el "
            "archivo como data/cookies.txt dentro del proyecto. CoroClip lo usa "
            "solo; despues reintentá."
        )
    return ""


def _needs_login(text: str) -> bool:
    """True si el error de yt-dlp es un bloqueo de login/anti-bots de YouTube."""
    low = str(text or "").lower()
    return any(marker in low for marker in _LOGIN_MARKERS)


def preview_url(url: str, cfg, *, timeout: int = 18) -> dict:
    """Metadatos de un link SIN descargar nada (Visor 1.0).

    Ejecuta `yt-dlp --dump-single-json --no-download --no-playlist` y devuelve
    un dict normalizado y seguro para la interfaz. Los errores se traducen a
    mensajes cortos en español: nunca se vuelcan trazas internas al cliente.

    Cookies: se intenta PRIMERO sin cookies (logueado, YouTube exige un PO
    token y no entrega formatos, rompiendo videos que andan bien anonimos).
    Solo si YouTube pide login se reintenta con data/cookies.txt.
    """
    text = str(url or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        raise ValueError("La URL tiene que empezar con http:// o https://")

    def _cmd(use_cookies: bool) -> list:
        base = [
            sys.executable, "-m", "yt_dlp",
            "--dump-single-json", "--no-download", "--no-playlist",
            "--socket-timeout", "10",
            *js_runtime_args(),
        ]
        if use_cookies:
            base += cookie_args(cfg)
        base += ["--", text]  # el "--" evita que la URL se interprete como flags
        return base

    def _run(cmd):
        try:
            return run(cmd, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("La consulta al link tardo demasiado. Proba de nuevo.") from exc
        except OSError as exc:
            raise RuntimeError("No pude ejecutar yt-dlp para consultar el link.") from exc

    proc = _run(_cmd(False))
    if proc.returncode != 0 and _needs_login(proc.stderr) and cookie_args(cfg):
        proc = _run(_cmd(True))
    if proc.returncode != 0:
        friendly = translate_yt_error(proc.stderr)
        raise RuntimeError(friendly or "No pude consultar el link. Verifica que sea valido y publico.")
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


def _download_opts(cfg, template: str, hook=None, start=None, end=None) -> dict:
    """Opciones reales de YoutubeDL para la descarga (sin cookies por defecto).

    Separado de download() para poder probarlas offline: yt_dlp.YoutubeDL(opts)
    valida js_runtimes en el constructor (dict {runtime: {config}}, nunca lista).

    Con rango activo (start/end ya normalizados) se usa download_range_func de
    la API de Python: yt-dlp baja SOLO ese tramo (ahorra ancho de banda).
    force_keyframes_at_cuts=False evita re-codificar durante la bajada; el
    render final del clip vertical ya re-codifica. ffmpeg_location es necesario
    para que yt-dlp aplique los cortes en Windows.
    """
    opts = {
        "outtmpl": template,
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    if hook is not None:
        opts["progress_hooks"] = [hook]
    if start is not None or end is not None:
        from yt_dlp.utils import download_range_func

        s = float(start or 0.0)
        e = float(end) if end is not None else float("inf")
        opts["download_ranges"] = download_range_func(None, [(s, e)])
        opts["force_keyframes_at_cuts"] = False
    opts.update(js_runtime_opts())
    # SIEMPRE que se resuelva una carpeta valida (no solo con rango: yt-dlp
    # tambien necesita ffmpeg para mezclar video+audio). str absoluto, nunca
    # None/Path/'.': si falta, yt-dlp aborta con "ffmpeg is not installed".
    location = ffmpeg_dir(cfg)
    if location:
        opts["ffmpeg_location"] = location
    return opts


def download(url: str, cfg, *, start=None, end=None, log=print, stop_event=None) -> Path:
    """Descarga un video (o SOLO un tramo si start/end estan definidos).

    start/end aceptan segundos, MM:SS o HH:MM:SS (normalize_range). Sin rango
    (None, None) el comportamiento es identico al de siempre. Con stop_event,
    el 'Detener' de la GUI aborta la descarga en curso (yt-dlp lo soporta
    nativamente con DownloadCancelled desde el progress hook).
    """
    if stop_event is not None and stop_event.is_set():
        raise RuntimeError("Trabajo detenido por el usuario.")
    start, end = normalize_range(start, end)
    has_range = start is not None or end is not None
    if has_range and not ffmpeg_dir(cfg):
        expected = Path(__file__).resolve().parent.parent / "tools" / "ffmpeg" / "bin"
        raise RuntimeError(
            "Para descargar por rango hace falta FFmpeg y no lo encontre ni en el "
            f"proyecto ni en el PATH. Ruta esperada: {expected} "
            "(ffmpeg.exe dentro de esa carpeta). Instalalo con: python -m coroclip setup"
        )
    outdir = ensure_dir(Path(cfg.data) / "downloads")
    # Sufijo del tramo en el nombre: no pisar la descarga completa u otro tramo.
    suffix = range_suffix(start, end) if has_range else ""
    template = str(outdir / f"%(title).70s-%(id)s{suffix}.%(ext)s")

    try:
        from yt_dlp import YoutubeDL
        from yt_dlp.utils import DownloadCancelled
    except ImportError:
        YoutubeDL = None  # type: ignore[assignment]
        DownloadCancelled = None  # type: ignore[assignment]

    if YoutubeDL is not None:
        state = {"pct": -10}

        def hook(data):
            if stop_event is not None and stop_event.is_set():
                if DownloadCancelled is not None:
                    raise DownloadCancelled("detenido por el usuario")
                raise RuntimeError("Trabajo detenido por el usuario.")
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

        opts = _download_opts(cfg, template, hook, start, end)

        if has_range:
            log(f"[sources] descargando tramo {format_timecode(start)} -> "
                f"{format_timecode(end) if end is not None else 'final'}")
        log(f"[..] descargando {url}")
        # Cookies solo como respaldo: logueado, YouTube exige PO token y rompe
        # videos que andan bien anonimos. Se reintenta con cookies SOLO si pide login.
        cookie_extra = cookie_opts(cfg)
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as exc:  # noqa: BLE001
            if DownloadCancelled is not None and isinstance(exc, DownloadCancelled):
                raise RuntimeError("Descarga detenida por el usuario.") from exc
            if cookie_extra and _needs_login(str(exc)) and not (stop_event is not None and stop_event.is_set()):
                log("[aviso] YouTube pidio login; reintento con cookies guardadas")
                try:
                    with YoutubeDL({**opts, **cookie_extra}) as ydl:
                        info = ydl.extract_info(url, download=True)
                except Exception as exc2:  # noqa: BLE001
                    if DownloadCancelled is not None and isinstance(exc2, DownloadCancelled):
                        raise RuntimeError("Descarga detenida por el usuario.") from exc2
                    friendly = translate_yt_error(str(exc2))
                    raise RuntimeError(friendly or f"yt-dlp fallo:\n{exc2}") from exc2
            else:
                friendly = translate_yt_error(str(exc))
                raise RuntimeError(friendly or f"yt-dlp fallo:\n{exc}") from exc

        found = _newest(outdir, str((info or {}).get("id") or ""))
        if found:
            log(f"[ok] descargado: {found}")
            return found
        raise RuntimeError("La descarga termino pero no encontre el archivo.")

    # Respaldo por linea de comandos (proyecto sin empaquetar)
    range_flags = []
    if has_range:
        s = float(start or 0.0)
        e = float(end) if end is not None else float("inf")
        # Equivalente CLI de download_ranges; sin --force-keyframes-at-cuts
        # para bajar rapido sin re-codificar (el render final ya re-codifica).
        range_flags = ["--download-sections", f"*{s}-{e}"]
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--no-warnings", "--newline",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
        "--merge-output-format", "mp4",
        "--print", "after_move:filepath",
        "-o", template,
        *range_flags,
        *js_runtime_args(),
        url,
    ]
    location = ffmpeg_dir(cfg)
    if location:
        cmd[3:3] = ["--ffmpeg-location", location]
    if has_range:
        log(f"[sources] descargando tramo {format_timecode(start)} -> "
            f"{format_timecode(end) if end is not None else 'final'}")
    log(f"[..] descargando {url}")
    proc = run(cmd, timeout=10800, stop_event=stop_event)
    if proc.returncode != 0 and _needs_login(proc.stderr) and cookie_args(cfg):
        log("[aviso] YouTube pidio login; reintento con cookies guardadas")
        proc = run(cmd[:-1] + cookie_args(cfg) + [cmd[-1]], timeout=10800, stop_event=stop_event)
    if proc.returncode != 0:
        friendly = translate_yt_error(proc.stderr)
        raise RuntimeError(friendly or f"yt-dlp fallo:\n{(proc.stderr or '')[-2000:]}")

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
