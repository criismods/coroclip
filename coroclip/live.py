from __future__ import annotations

import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import transcribe
from .analyze import audio_envelope
from .media import ffmpeg
from .pipeline import process_video, voiceless_window
from .sources import cookie_args, cookie_opts, cookies_file, js_runtime_args, js_runtime_opts, translate_yt_error
from .util import clamp, ensure_dir, percentile, run

# Techo del umbral adaptativo: por mas alto que suba el percentil, nunca
# supera 0.88 (asi un pico de ruido no bloquea los cortes para siempre).
THRESHOLD_CAP = 0.88


def _live_threshold(scores: list, floor: float, margin: float) -> float:
    """Umbral adaptativo con techo: min(max(floor, p80 + margin), 0.88)."""
    if len(scores) >= 6:
        value = max(floor, percentile(scores, 80) + margin)
    else:
        value = floor
    return min(value, THRESHOLD_CAP)


def _streamlink_cookies(session, cfg):
    """Carga data/cookies.txt en la sesion de streamlink (sin loguear contenido)."""
    if cfg is None:
        return
    path = cookies_file(cfg)
    if path is None:
        return
    try:
        import http.cookiejar

        jar = http.cookiejar.MozillaCookieJar()
        jar.load(str(path), ignore_discard=True, ignore_expires=True)
        for cookie in jar:
            session.http.cookies.set_cookie(cookie)
    except Exception:  # noqa: BLE001 - las cookies son opcionales
        pass


def resolve_stream(url: str, quality: str = "best", cfg=None, use_cookies: bool = False) -> list:
    """Devuelve una o dos URLs (video, audio) del directo.

    Cookies solo si `use_cookies=True` (respaldo ante pedido de login): logueado,
    YouTube exige PO token y no entrega formatos, rompiendo directos que andan
    bien anonimos.
    """
    errors = []
    ck_cfg = cfg if use_cookies else None

    # 1) streamlink como libreria (funciona tambien dentro del .exe)
    try:
        from streamlink import Streamlink

        session = Streamlink()
        _streamlink_cookies(session, ck_cfg)
        streams = session.streams(url)
        if streams:
            stream = streams.get(quality) or streams.get("best") or next(iter(streams.values()))
            target = stream.to_url()
            if target:
                return [target]
    except Exception as exc:  # noqa: BLE001
        errors.append(f"streamlink: {exc}")

    # 2) yt-dlp como libreria
    try:
        from yt_dlp import YoutubeDL

        opts = {"quiet": True, "no_warnings": True, "format": "b[height<=720]/b"}
        if use_cookies:
            opts.update(cookie_opts(cfg))
        opts.update(js_runtime_opts())
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        formats = info.get("requested_formats") or []
        if formats:
            urls = [f.get("url") for f in formats if f.get("url")]
            if urls:
                return urls[:2]
        if info.get("url"):
            return [info["url"]]
    except Exception as exc:  # noqa: BLE001
        errors.append(f"yt-dlp: {exc}")

    # 3) respaldo por linea de comandos (proyecto sin empaquetar)
    if not getattr(sys, "frozen", False):
        proc = run(
            [sys.executable, "-m", "streamlink", "--stream-url", url, quality],
            timeout=180,
        )
        if proc.returncode == 0:
            lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip().startswith("http")]
            if lines:
                return [lines[0]]
        errors.append((proc.stderr or "").strip()[-500:])

        for fmt in ("b[height<=720]/b", "bv*+ba/b"):
            proc = run(
                [sys.executable, "-m", "yt_dlp", "-g", "-f", fmt, "--no-warnings",
                 *(cookie_args(cfg) if use_cookies else []), *js_runtime_args(), url],
                timeout=180,
            )
            if proc.returncode == 0:
                lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip().startswith("http")]
                if lines:
                    return lines[:2]
            errors.append((proc.stderr or "").strip()[-500:])

    raise RuntimeError(
        "No pude resolver el directo. Verifica el link o si el streamer esta en vivo.\n"
        "Si YouTube pide iniciar sesion, exporta las cookies del navegador y guarda "
        "el archivo como data/cookies.txt dentro del proyecto.\n"
        + "\n".join(errors)
    )


def _part_score(values) -> float:
    if not values:
        return 0.0
    top = percentile(values, 80)
    base = percentile(values, 20)
    loud = clamp((top + 45.0) / 30.0, 0.0, 1.0)
    dynamic = clamp((top - base) / 18.0, 0.0, 1.0)
    return round(0.65 * loud + 0.35 * dynamic, 3)


def _concat(parts: list, out_path: Path, cfg, log=None):
    listing = out_path.with_suffix(".txt")
    with open(listing, "w", encoding="utf-8") as fh:
        for part in parts:
            fh.write("file '" + str(Path(part).resolve()).replace("\\", "/") + "'\n")

    # +genpts regenera los timestamps de los .ts: evita audio desfasado o
    # frames congelados al principio del clip. +faststart deja el moov al inicio
    # para que el reproductor arranque sin esperar a cargar todo el archivo.
    base = [
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-fflags", "+genpts",
        "-f", "concat", "-safe", "0", "-i", str(listing),
    ]
    attempts = [
        ("copia directa", ["-c", "copy"]),
        # Si el bitstream del stream no se deja copiar (tipico en .ts con AAC
        # mal empaquetado), se reempaqueta el audio en lugar de fallar.
        ("reempaquetado con audio AAC", [
            "-c:v", "copy", "-c:a", "aac", "-bsf:a", "aac_adtstoasc",
        ]),
        # Ultimo recurso ante timestamps/bitstream danados: resincroniza el
        # audio con el video en vez de copiar los paquetes tal cual.
        ("audio AAC con resample async", [
            "-c:v", "copy", "-c:a", "aac", "-af", "aresample=async=1",
        ]),
    ]

    last_error = ""
    for label, codec_args in attempts:
        if out_path.exists():
            try:
                out_path.unlink()
            except OSError:
                pass
        proc = run([*base, *codec_args, "-avoid_negative_ts", "make_zero",
                    "-movflags", "+faststart", str(out_path)], timeout=1200)
        if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
            if label != "copia directa" and log:
                log(f"[aviso] la copia directa fallo; uni las partes con {label}.")
            return out_path
        last_error = proc.stderr or ""
        if log:
            log(f"[aviso] concat ({label}) fallo, pruebo la siguiente opcion.")

    raise RuntimeError(f"No pude unir las partes:\n{last_error[-1500:]}")


def _cleanup(parts_dir: Path, keep_minutes: float, seg: int):
    limit = int((keep_minutes * 60) / max(1, seg))
    parts = sorted(parts_dir.glob("part_*.ts"))
    for part in parts[:-limit] if limit > 0 else []:
        try:
            part.unlink()
        except OSError:
            pass


# --------------------------------------------------------------------------
# Monitor visual del directo (Visor 1.0)
# --------------------------------------------------------------------------

def latest_live_segment(live_dir) -> Path | None:
    """Segmento .ts cerrado y completo mas reciente de la sesion live.

    Estrategia segura en Windows: con 2+ segmentos se elige el penultimo
    (el ultimo puede estar escribiendose por ffmpeg); con 1 solo se usa ese.
    Los archivos vacios (0 bytes) se ignoran. Sin carpeta o sin segmentos
    devuelve None, nunca lanza.
    """
    folder = Path(live_dir)
    if not folder.is_dir():
        return None
    parts = []
    for path in folder.glob("*.ts"):
        try:
            stat = path.stat()
        except OSError:
            continue  # el archivo pudo borrarse durante el listado
        if path.is_file() and stat.st_size > 0:
            parts.append((stat.st_mtime, path.name, path))
    if not parts:
        return None
    parts.sort(key=lambda item: (item[0], item[1]))
    return parts[-2][2] if len(parts) >= 2 else parts[-1][2]


def extract_live_frame_jpeg(segment_path, cfg, *, width: int = 640) -> bytes:
    """Extrae 1 fotograma JPEG a memoria desde un segmento .ts del directo.

    Intenta cerca del final (-sseof -1) para ver lo ultimo que paso; si el
    segmento es muy corto y eso falla, reintenta desde el principio.
    """
    tail = [
        "-frames:v", "1",
        "-vf", f"scale={int(width)}:-2",
        "-q:v", "5",
        "-f", "image2pipe", "-vcodec", "mjpeg",
        "pipe:1",
    ]
    source = str(segment_path)
    attempts = [
        ["-hide_banner", "-v", "error", "-sseof", "-1", "-i", source, *tail],
        ["-hide_banner", "-v", "error", "-i", source, *tail],
    ]
    for args in attempts:
        try:
            proc = subprocess.run(
                [ffmpeg(cfg), *args],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0 and proc.stdout.startswith(b"\xff\xd8"):
            return proc.stdout
    raise RuntimeError("No pude extraer un fotograma del directo.")


def _apply_live_presets(cfg, value):
    """Aplica los enfoques elegidos en la pestaña Directo (uno o varios)."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return
    names = []
    for item in value:
        name = str(item or "").strip().lower()
        if name in ("humor", "polemica", "viral") and name not in names:
            names.append(name)
    if not names:
        return
    cfg.analysis["editorial_presets"] = names
    cfg.analysis["editorial_preset"] = names[0] if len(names) == 1 else "mixto"


def watch(url: str, cfg, *, max_clips: int | None = None, minutes: float | None = None,
          editorial_presets=None, editorial_prompt=None, duration_mode=None,
          subtitle_style=None, layout=None, stop_event=None, on_clip=None, log=print,
          window_runner=None, on_session=None) -> list:
    """Graba un directo y corta sus mejores momentos.

    `window_runner` (opcional, lo usa la GUI): procesa cada ventana a traves
    de la cola persistente en vez de hacerlo inline. La captura sigue grabando
    mientras la ventana espera turno. Sin runner (CLI), se procesa inline.
    `on_session` (opcional): recibe la carpeta de segmentos .ts apenas se
    crea, para el monitor visual del directo (GET /media/live-frame).
    """
    # Opciones editoriales/técnicas del directo: se aplican a cada ventana que
    # procesa process_video() (enfoques multiples, subtitulos y encuadre).
    if layout:
        cfg.render["layout"] = str(layout)
    if subtitle_style:
        cfg.render["subtitle_style"] = str(subtitle_style)
    if duration_mode:
        cfg.analysis["duration_mode"] = str(duration_mode)
    if editorial_prompt is not None:
        cfg.analysis["editorial_prompt"] = str(editorial_prompt)
    if editorial_presets is not None:
        _apply_live_presets(cfg, editorial_presets)

    settings = cfg.live
    if max_clips is None:
        max_clips = int(settings.get("max_clips", 20))
    seg = int(settings["segment_seconds"])
    cooldown = float(settings["cooldown"])
    lookback = int(settings["lookback_parts"])
    floor = float(settings["trigger_floor"])
    margin = float(settings["trigger_margin"])

    session = ensure_dir(Path(cfg.data) / "live" / datetime.now().strftime("%Y%m%d-%H%M%S"))
    parts_dir = ensure_dir(session / "parts")
    windows_dir = ensure_dir(session / "windows")

    if on_session is not None:
        try:
            on_session(parts_dir)
        except Exception:  # noqa: BLE001 - el monitor visual es opcional
            pass

    log(f"[..] resolviendo directo: {url}")
    quality = str(settings.get("quality", "best"))
    try:
        # Primero SIN cookies: logueado YouTube exige PO token y rompe el directo.
        stream_urls = resolve_stream(url, quality, cfg)
    except RuntimeError as exc:
        # Solo si YouTube pide login se reintenta con las cookies guardadas.
        if translate_yt_error(str(exc)) and cookies_file(cfg):
            log("[aviso] YouTube pidio login; reintento el directo con cookies guardadas")
            stream_urls = resolve_stream(url, quality, cfg, use_cookies=True)
        else:
            raise
    log(f"[ok] stream resuelto ({len(stream_urls)} pista/s), empiezo a grabar en segmentos")

    recorder_log = open(session / "ffmpeg.log", "w", encoding="utf-8")
    inputs = []
    for stream in stream_urls:
        inputs += ["-i", stream]
    maps = ["-map", "0:v:0?"]
    maps += ["-map", "1:a:0?"] if len(stream_urls) > 1 else ["-map", "0:a:0?"]
    recorder = subprocess.Popen(
        [
            ffmpeg(cfg), "-hide_banner", "-loglevel", "warning",
            "-live_start_index", "-1",
            "-fflags", "+discardcorrupt+genpts",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            *inputs,
            *maps,
            "-c", "copy",
            "-f", "segment",
            "-segment_time", str(seg),
            "-reset_timestamps", "1",
            "-segment_format", "mpegts",
            "-avoid_negative_ts", "make_zero",
            str(parts_dir / "part_%05d.ts"),
        ],
        stdout=recorder_log,
        stderr=recorder_log,
    )

    produced = []
    analyzed = set()
    scores = []
    best_since = None
    last_window_end = -1
    last_trigger = time.time()
    started = time.time()
    fallback = float(settings.get("fallback_seconds", 120))
    fallback_floor = float(settings.get("fallback_floor", 0.35))
    mudo_warned = False
    low_streak = 0

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                log("[ok] captura detenida desde la interfaz")
                break
            parts = sorted(parts_dir.glob("part_*.ts"))
            completed = parts[:-1]  # la ultima puede estar escribiendose
            for part in completed:
                if part.name in analyzed:
                    continue
                if part.stat().st_size < 2048:
                    analyzed.add(part.name)
                    continue
                index = int(part.stem.split("_")[1])

                _, values = audio_envelope(part, cfg)
                score = _part_score(values)
                analyzed.add(part.name)
                scores.append(score)
                threshold = _live_threshold(scores, floor, margin)
                if best_since is None or score > best_since[0]:
                    best_since = (score, index)
                log(f"[live] {part.name}  score={score:.2f}  umbral={threshold:.2f}")

                # Aviso unico de "directo mudo": si el score se mantiene bajo el
                # piso durante un periodo de respaldo entero, el stream esta en
                # silencio o solo musica. Se registra una sola vez por sesion.
                if score < fallback_floor:
                    low_streak += 1
                else:
                    low_streak = 0
                if not mudo_warned and low_streak > 0 and low_streak * seg >= fallback:
                    log("[aviso] el directo esta en silencio o solo musica; esperando voz para generar clips")
                    mudo_warned = True

                now = time.time()
                cooled = (now - last_trigger) >= cooldown
                is_peak = score >= threshold and cooled
                is_fallback = (
                    not is_peak
                    and cooled
                    and best_since is not None
                    and best_since[0] >= fallback_floor
                    and (now - last_trigger) >= fallback
                )
                if not (is_peak or is_fallback):
                    continue

                # Un pico se centra en su momento; el respaldo avanza sin repetir
                # partes que ya entraron en el clip anterior.
                if is_peak:
                    cut_index = index
                else:
                    cut_index = max(best_since[1], last_window_end + 1)
                low = max(cut_index - lookback, last_window_end + 1)
                safe_parts = parts[:-1]
                window_parts = [
                    p for p in safe_parts
                    if low <= int(p.stem.split("_")[1]) <= cut_index + 1
                ]
                if len(window_parts) < 2:
                    continue

                concat = windows_dir / f"ventana_{cut_index:05d}.mp4"
                motivo = "pico" if is_peak else "respaldo"
                log(f"[!!] corte por {motivo} en part_{cut_index:05d} (score={best_since[0]:.2f})")
                try:
                    _concat(window_parts, concat, cfg, log=log)
                    # Ventana sin voz util (0 palabras y confianza de idioma
                    # baja): se omite en vez de renderizar silencio/musica.
                    if voiceless_window(transcribe.transcribe(concat, cfg, log=log)):
                        log("[aviso] ventana sin voz; omitida")
                        last_window_end = max(last_window_end, cut_index + 1)
                        last_trigger = time.time()
                        best_since = None
                        continue
                    if window_runner is not None:
                        # GUI: la ventana se procesa en la cola persistente
                        # (prioridad menor que los trabajos manuales).
                        clips = window_runner(concat, options={"max_clips": 1})
                        if not clips:
                            window_s = len(window_parts) * seg
                            target = float(cfg.analysis.get("target", 45) or 45)
                            retry_s = max(5.0, min(target, window_s - 1))
                            log(f"[aviso] la ventana no produjo clips (sin candidatos validos); "
                                f"reintento una vez con duracion fija de {retry_s:.0f}s")
                            clips = window_runner(concat, options={
                                "max_clips": 1, "target": retry_s, "duration_mode": "fixed",
                            })
                    else:
                        clips = process_video(concat, cfg, max_clips=1, log=log, on_clip=on_clip)
                        if not clips:
                            # Ventana disparada sin clips: reintento una vez en
                            # duracion fija que entre segura dentro de la ventana.
                            window_s = len(window_parts) * seg
                            target = float(cfg.analysis.get("target", 45) or 45)
                            retry_s = max(5.0, min(target, window_s - 1))
                            log(f"[aviso] la ventana no produjo clips (sin candidatos validos); "
                                f"reintento una vez con duracion fija de {retry_s:.0f}s")
                            prev_mode = cfg.analysis.get("duration_mode")
                            prev_target = cfg.analysis.get("target")
                            cfg.analysis["duration_mode"] = "fixed"
                            try:
                                clips = process_video(concat, cfg, max_clips=1, target=retry_s,
                                                      log=log, on_clip=on_clip)
                            finally:
                                cfg.analysis["duration_mode"] = prev_mode
                                cfg.analysis["target"] = prev_target
                    produced.extend(clips)
                except Exception as exc:  # noqa: BLE001
                    log(f"[x] no pude generar el clip: {exc}")

                last_window_end = max(last_window_end, cut_index + 1)
                last_trigger = time.time()
                best_since = None
                if max_clips and len(produced) >= max_clips:
                    log(f"[ok] alcanzado el maximo de {max_clips} clips")
                    return produced

            _cleanup(parts_dir, float(settings.get("keep_minutes", 12)), seg)

            if recorder.poll() is not None:
                log("[x] el directo termino o se corto la grabacion")
                break
            if minutes and (time.time() - started) / 60.0 >= minutes:
                log("[ok] tiempo de captura cumplido")
                break
            time.sleep(2)
    except KeyboardInterrupt:
        log("\n[ok] captura detenida por el usuario")
    finally:
        if recorder.poll() is None:
            recorder.terminate()
            try:
                recorder.wait(timeout=10)
            except subprocess.TimeoutExpired:
                recorder.kill()
        recorder_log.close()

    log(f"[ok] clips generados: {len(produced)}")
    return produced
