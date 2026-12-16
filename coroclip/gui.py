from __future__ import annotations

import http.client
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from types import SimpleNamespace

from . import __version__, cover as cover_module, llm, narrator, subtitles
from .analyze import editorial_presets as resolve_presets
from .clips import (
    delete_clip,
    get_clip_transcript,
    list_clips,
    load_clip,
    reset_clip_transcript,
    save_clip_transcript,
    update_clip_metadata,
)
from .config import LLM_KEY, llm_overrides_path, load_config, save_llm_overrides, save_render_overrides, update_env_key
from .editor import rerender_clip
from .live import extract_live_frame_jpeg, latest_live_segment, watch
from .media import find_tool, trim_local_range
from .pipeline import process_summary, process_video
from .publish import publish_clip
from .setup import run_setup
from .sources import download, preview_url
from .state import State
from .taskqueue import TaskContext, TaskQueue
from .util import (
    deep_merge,
    ensure_dir,
    format_timecode,
    normalize_range,
    open_folder,
    range_suffix,
    read_json,
    write_json,
)

TOKEN = secrets.token_urlsafe(24)
PLATFORMS = ("tiktok", "instagram", "facebook")

# Prioridades de la cola: los trabajos manuales (archivo/link/resumen) van
# antes que las ventanas automaticas de un directo.
PRIORITY_MANUAL = 10
PRIORITY_LIVE = 0

# Cache del fotograma del directo (GET /media/live-frame): un solo ffmpeg
# cada 2.5 segundos como maximo, aunque la interfaz pida mas seguido.
LIVE_FRAME_TTL = 2.5


# --------------------------------------------------------------------------
# Trabajos en segundo plano
# --------------------------------------------------------------------------

class Job:
    def __init__(self, kind: str, label: str, data_dir=None, job_id: str | None = None):
        # job_id permite reconstruir un trabajo recuperado de la cola tras un
        # reinicio, conservando su id y su archivo de log.
        self.id = job_id or f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        self.kind = kind
        self.label = label
        self.clip_id = ""
        self.status = "running"
        self.error = ""
        self.clips = []
        # Rango Desde/Hasta (segundos) si el trabajo es un recorte; None = completo.
        self.range: tuple | None = None
        self.started = time.time()
        self.finished = None
        self.stop_event = threading.Event()
        # Tarea de cola asociada (trabajos pesados) y ventana de directo en curso.
        self.task_id: str | None = None
        self.window_task_id: str | None = None
        self.logs = deque(maxlen=4000)
        self._clips_lock = threading.Lock()
        # Log persistente en disco: data/logs/<job_id>.log (flush inmediato).
        self._log_file = None
        if data_dir:
            try:
                logs_dir = ensure_dir(Path(data_dir) / "logs")
                self._log_file = open(logs_dir / f"{self.id}.log", "a", encoding="utf-8")
            except OSError:
                self._log_file = None

    def log(self, message):
        text = str(message)
        for line in text.splitlines() or [""]:
            self.logs.append(line)
        if self._log_file is not None:
            try:
                self._log_file.write(text + "\n")
                self._log_file.flush()
            except OSError:
                pass
        try:
            print(text, flush=True)
        except Exception:  # noqa: BLE001 - ventana sin consola
            pass

    def close_log(self):
        if self._log_file is not None:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None

    def add_clip(self, summary: dict):
        """Registra un clip en tiempo real (thread-safe)."""
        with self._clips_lock:
            self.clips.append(summary)

    def snapshot(self, tail: int = 800) -> dict:
        elapsed = (self.finished or time.time()) - self.started
        with self._clips_lock:
            clips = list(self.clips)
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "status": self.status,
            "error": self.error,
            "elapsed": round(elapsed, 1),
            "clips": clips,
            "range": list(self.range) if self.range else None,
            "logs": list(self.logs)[-tail:],
        }


def _clip_summary(clip: dict) -> dict:
    """Resumen de un clip recien generado, listo para el feed de la interfaz."""
    try:
        duration = float(
            clip.get("render_duration")
            or clip.get("duration")
            or (float(clip.get("end", 0)) - float(clip.get("start", 0)))
        )
    except (TypeError, ValueError):
        duration = 0.0
    try:
        score = float(clip.get("score") or 0)
    except (TypeError, ValueError):
        score = 0.0
    return {
        "id": clip.get("id", ""),
        "title": clip.get("title", ""),
        "cover_title": clip.get("cover_title", ""),
        "summary": clip.get("summary", ""),
        "caption": clip.get("caption", ""),
        "hashtags": list(clip.get("hashtags") or []),
        "path": clip.get("path", ""),
        "cover": clip.get("cover", ""),
        "duration": round(duration, 1),
        "score": round(score, 2),
        "kind": clip.get("kind", "clip"),
        "source": clip.get("source", ""),
        "folder": clip.get("folder", ""),
        "created": clip.get("created") or datetime.now().isoformat(timespec="seconds"),
        # Vision IA: campos opcionales; clips viejos devuelven "" y None.
        "visual_context": str(clip.get("visual_context") or ""),
        "visual_score": clip.get("visual_score"),
    }


class Hub:
    def __init__(self, cfg):
        self.cfg = cfg
        self.home = Path(cfg.home)
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()
        self.active: Job | None = None
        self._env_cache: dict | None = None
        # Monitor visual del directo: carpeta de segmentos .ts de la sesion
        # live en curso y cache del ultimo fotograma JPEG extraido.
        self.live_parts_dir: Path | None = None
        self._live_frame_lock = threading.Lock()
        self._live_frame_cache: dict = {"jpeg": b"", "at": 0.0}
        # Cola persistente: los trabajos pesados se serializan ahi; la captura
        # del directo corre fuera de la cola (solo sus ventanas se encolan).
        # Los workers arrancan despues de registrar los handlers para que las
        # tareas recuperadas de otra sesion no fallen por falta de ejecutor.
        self.queue = TaskQueue(Path(cfg.data) / "state.db", start_workers=False)
        for kind in ("render", "transcribe", "summary", "rerender"):
            self.queue.register(kind, self._task_handler)
        self.queue.register("publish", self._publish_task)
        self.queue.start_workers()

    # -- entorno ----------------------------------------------------------
    def env(self) -> dict:
        if self._env_cache is None:
            def has(module: str) -> bool:
                try:
                    __import__(module)
                    return True
                except Exception:  # noqa: BLE001
                    return False

            self._env_cache = {
                "ytdlp": has("yt_dlp"),
                "streamlink": has("streamlink"),
                "whisper": has("faster_whisper"),
                "opencv": has("cv2"),
                "edge_tts": has("edge_tts"),
            }
        cfg = self.cfg
        info = dict(self._env_cache)
        info.update({
            "version": __version__,
            "home": str(cfg.home),
            "out": str(cfg.out),
            "data": str(cfg.data),
            "config_path": str(Path(cfg.home) / "config.toml"),
            "ffmpeg": bool(find_tool("ffmpeg", cfg)),
            "ffprobe": bool(find_tool("ffprobe", cfg)),
            "asr_model": cfg.analysis.get("asr_model"),
            "temp": temp_stats(cfg),
            "llm": llm.status(cfg),
            "render": render_status(cfg),
            "narrator": {
                "style": cfg.narrator.get("style"),
                "voice_es": narrator.default_voice("es", cfg),
                "voice_en": narrator.default_voice("en", cfg),
                "voice_pt": narrator.default_voice("pt", cfg),
                "voice_fr": narrator.default_voice("fr", cfg),
                "target_duration": cfg.narrator.get("target_duration"),
                "original_volume": cfg.narrator.get("original_volume"),
                "rate": cfg.narrator.get("rate"),
                "voices": narrator.list_voices(),
                "default_voice": narrator.default_voice("es", cfg),
            },
            "defaults": {
                "clips": cfg.analysis.get("max_clips"),
                "target": cfg.analysis.get("target"),
                "layout": cfg.render.get("layout"),
                "language": cfg.general.get("language"),
                "output_language": cfg.general.get("output_language"),
                "editorial": cfg.analysis.get("editorial_preset"),
                "editorial_presets": resolve_presets(cfg),
                "editorial_prompt": cfg.analysis.get("editorial_prompt"),
                "duration_mode": cfg.analysis.get("duration_mode"),
                "vision_enabled": bool(cfg.analysis.get("vision_enabled", False)),
                "subtitle_style": cfg.render.get("subtitle_style"),
                "subtitle_font": cfg.render.get("subtitle_font"),
                "subtitle_color": cfg.render.get("subtitle_color"),
                "subtitle_highlight": cfg.render.get("subtitle_highlight"),
                "subtitle_emojis": bool(cfg.render.get("subtitle_emojis", False)),
                "mode": cfg.publish.get("mode"),
                "visibility": cfg.publish.get("visibility", "draft"),
                "include_cover_frame": bool(cfg.publish.get("include_cover_frame", True)),
                "platforms": cfg.publish.get("platforms") or [],
                "live": {
                    "cooldown": cfg.live.get("cooldown"),
                    "trigger_floor": cfg.live.get("trigger_floor"),
                    "fallback_seconds": cfg.live.get("fallback_seconds"),
                },
            },
        })
        return info

    # -- trabajos ---------------------------------------------------------
    @staticmethod
    def _job_label(kind: str, source: str) -> str:
        labels = {"file": "Video local", "url": "Link", "live": "Directo",
                  "setup": "Instalando ffmpeg", "summary": "Resumen narrado",
                  "rerender": "Re-render por texto"}
        label = labels.get(kind, kind)
        if source:
            label += f": {Path(source).name if kind == 'file' else source[:70]}"
        return label

    def _refresh_active_locked(self) -> None:
        """'active' = el trabajo en curso mas reciente (la GUI reconecta con el)."""
        running = [j for j in self.jobs.values() if j.status == "running"]
        self.active = max(running, key=lambda j: j.started) if running else None

    def busy(self) -> bool:
        """True si hay cualquier trabajo en curso (incluida la espera en cola)."""
        with self.lock:
            return any(j.status == "running" for j in self.jobs.values())

    # -- monitor visual del directo ---------------------------------------
    def set_live_session(self, parts_dir):
        """Registra la carpeta de segmentos del directo (None = limpiar)."""
        with self._live_frame_lock:
            self.live_parts_dir = Path(parts_dir) if parts_dir else None
            self._live_frame_cache = {"jpeg": b"", "at": 0.0}

    def clear_live_session(self):
        self.set_live_session(None)

    def live_frame(self) -> bytes | None:
        """JPEG del directo activo, con cache de 2.5 s (thread-safe).

        El candado se mantiene durante la extraccion: ante varias peticiones
        simultaneas se lanza un solo ffmpeg y el resto recibe la cache.
        Sin directo activo o sin segmentos .ts devuelve None (404 limpio).
        """
        with self._live_frame_lock:
            if self.live_parts_dir is None:
                return None
            cache = self._live_frame_cache
            now = time.monotonic()
            if cache["jpeg"] and now - cache["at"] < LIVE_FRAME_TTL:
                return cache["jpeg"]
            segment = latest_live_segment(self.live_parts_dir)
            if segment is None:
                return None
            try:
                jpeg = extract_live_frame_jpeg(segment, self.cfg)
            except Exception:  # noqa: BLE001 - sin fotograma se responde 404
                return None
            if not jpeg:
                return None
            self._live_frame_cache = {"jpeg": jpeg, "at": time.monotonic()}
            return jpeg

    def start(self, payload: dict) -> Job:
        kind = str(payload.get("kind") or "file")
        source = str(payload.get("source") or "").strip()
        # Rango Desde/Hasta (Crear url/file): validar ANTES de crear el job.
        # ValueError -> /api/process responde 400 sin encolar. No afecta a live.
        range_start = range_end = None
        if kind in ("url", "file"):
            range_start, range_end = normalize_range(
                payload.get("range_start"), payload.get("range_end"))
        with self.lock:
            running = [j for j in self.jobs.values() if j.status == "running"]
            if kind == "live" and any(j.kind == "live" for j in running):
                raise RuntimeError("Ya hay un directo en curso. Espera a que termine o detenlo.")
            clip_id = str(payload.get("clip_id") or "").strip()
            if kind == "rerender" and any(
                    j.kind == "rerender" and j.clip_id == clip_id for j in running):
                raise RuntimeError("Ya hay un re-render en curso para este clip.")
            job = Job(kind, self._job_label(kind, source), data_dir=Path(self.cfg.data))
            job.clip_id = clip_id
            if range_start is not None or range_end is not None:
                job.range = (range_start, range_end)
            self.jobs[job.id] = job
            self._refresh_active_locked()
        if job.range:
            job.log(f"[..] tramo solicitado: {format_timecode(job.range[0])} -> "
                    f"{format_timecode(job.range[1]) if job.range[1] is not None else 'final'}")
        if kind == "live":
            # La captura NO entra a la cola: graba sin bloquearse. Solo el
            # procesamiento de sus ventanas se encola (prioridad baja).
            threading.Thread(target=self._run, args=(job, payload), daemon=True).start()
        else:
            # Archivo/link/resumen/setup: trabajo pesado serializado por la cola.
            # Puede coexistir con un directo; entre pesados, el candado decide.
            queue_kind = (
                "summary" if kind == "summary"
                else "rerender" if kind == "rerender" else "render"
            )
            job.task_id = self.queue.submit(
                queue_kind, {"job_id": job.id, "payload": payload}, priority=PRIORITY_MANUAL,
            )
            job.log(f"[cola] trabajo en espera (tarea {job.task_id}, {self.queue.queued_count()} en cola)")
        return job

    def stop(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job:
            return False
        job.stop_event.set()
        job.log("[..] deteniendo...")
        if job.task_id:
            task = self.queue.get(job.task_id)
            if task and task["status"] == "queued":
                # Aun no empezo: se cancela y el trabajo se cierra como detenido.
                self.queue.cancel(job.task_id)
                job.status = "stopped"
                job.finished = time.time()
                job.log("[ok] trabajo cancelado en la cola")
                job.close_log()
                with self.lock:
                    self._refresh_active_locked()
            elif task and task["status"] == "running":
                self.queue.cancel(job.task_id)
        if job.window_task_id:
            self.queue.cancel(job.window_task_id)
        return True

    def cancel_task(self, task_id: str) -> bool:
        """Cancela por id de tarea de la cola (POST /api/queue/cancel)."""
        for job in list(self.jobs.values()):
            if job.task_id == task_id:
                return self.stop(job.id)
            if job.window_task_id == task_id:
                # Solo la ventana: la captura del directo sigue grabando.
                return self.queue.cancel(task_id)
        return self.queue.cancel(task_id)

    # -- ejecutores de la cola ---------------------------------------------
    def _task_handler(self, payload: dict, ctx: TaskContext):
        """Handler de render/transcribe/summary: trabajo de GUI o ventana live."""
        if "live_window" in payload:
            return self._run_window_task(payload.get("live_window") or {}, ctx)
        return self._run_job_task(payload, ctx)

    def _run_job_task(self, payload: dict, ctx: TaskContext):
        inner = payload.get("payload") or {}
        job_id = str(payload.get("job_id") or "")
        job = self.jobs.get(job_id)
        if job is None:
            # Recuperacion tras reinicio: se reconstruye el trabajo con su id
            # original (mismo log en data/logs) y se vuelve a procesar entero.
            kind = str(inner.get("kind") or "file")
            source = str(inner.get("source") or "").strip()
            job = Job(kind, self._job_label(kind, source),
                      data_dir=Path(self.cfg.data), job_id=job_id or None)
            # Sin task_id el boton Detener no podia cancelar la tarea de cola:
            # el trabajo recuperado quedaba "running" para siempre en la base.
            job.task_id = ctx.id
            job.clip_id = str(inner.get("clip_id") or "").strip()
            if kind in ("url", "file"):
                try:
                    r_start, r_end = normalize_range(inner.get("range_start"), inner.get("range_end"))
                    if r_start is not None or r_end is not None:
                        job.range = (r_start, r_end)
                except ValueError:
                    pass  # payload viejo invalido: _run lo rechazara con error limpio
            with self.lock:
                self.jobs[job.id] = job
                self._refresh_active_locked()
            job.log("[cola] trabajo recuperado de la sesion anterior")
        if job.status != "running":
            return None
        if job.stop_event.is_set() or ctx.stop_event.is_set():
            job.stop_event.set()
            ctx.stop_event.set()
            job.status = "stopped"
            job.finished = time.time()
            job.log("[ok] trabajo cancelado antes de empezar")
            job.close_log()
            with self.lock:
                self._refresh_active_locked()
            return None
        job.log("[cola] turno de procesamiento")
        self._run(job, inner)
        return None

    def _run_window_task(self, window: dict, ctx: TaskContext) -> list:
        """Procesa una ventana de directo con la config capturada al enviarla."""
        parent = self.jobs.get(str(window.get("job_id") or ""))
        log = parent.log if parent is not None else print
        if parent is not None and parent.stop_event.is_set():
            ctx.stop_event.set()
            return []
        cfg = load_config(self.home)
        snapshot = window.get("cfg") or {}
        for section in ("analysis", "render", "general"):
            if isinstance(snapshot.get(section), dict):
                getattr(cfg, section).update(snapshot[section])
        if isinstance(snapshot.get("publish"), dict):
            cfg.publish.update(snapshot["publish"])
        options = window.get("options") or {}
        if options.get("duration_mode"):
            cfg.analysis["duration_mode"] = str(options["duration_mode"])
        on_clip = (lambda c: parent.add_clip(_clip_summary(c))) if parent is not None else None
        return process_video(
            Path(str(window.get("path") or "")), cfg,
            max_clips=_int(options.get("max_clips")) or 1,
            target=_float(options.get("target")),
            stop_event=ctx.stop_event,
            on_clip=on_clip,
            log=log,
        )

    def _window_runner(self, job: Job, cfg):
        """Runner para live.watch: encola la ventana y espera su resultado.

        Mientras espera, el ffmpeg de captura sigue grabando partes sin
        bloquearse; los trabajos manuales (prioridad mayor) pasan antes.
        """
        def run(path, options=None) -> list:
            payload = {"live_window": {
                "path": str(path),
                "job_id": job.id,
                "options": dict(options or {}),
                "cfg": _safe_cfg_snapshot(cfg),
            }}
            task_id = self.queue.submit("render", payload, priority=PRIORITY_LIVE)
            job.window_task_id = task_id
            job.log(f"[cola] ventana del directo en espera (tarea {task_id})")
            try:
                outcome = self.queue.wait(task_id)
            finally:
                job.window_task_id = None
            if outcome["status"] == "cancelled":
                raise RuntimeError("ventana cancelada")
            if outcome["status"] == "failed":
                raise RuntimeError(outcome["error"] or "fallo el procesamiento de la ventana")
            return list(outcome.get("result") or [])
        return run

    def _publish_task(self, payload: dict, ctx: TaskContext) -> dict:
        """Worker liviano: publica un clip sin ocupar el candado pesado."""
        clip = load_clip(self.cfg, str(payload.get("clip_id") or ""))
        if not clip:
            raise RuntimeError("No encontre el clip.")
        state = State(Path(self.cfg.data) / "state.db", home=self.cfg.home)
        try:
            return publish_clip(
                clip, self.cfg,
                platforms=payload.get("platforms"),
                mode=payload.get("mode"),
                state=state,
                visibility=payload.get("visibility"),
                include_cover_frame=payload.get("include_cover_frame"),
            )
        finally:
            state.close()

    def _run(self, job: Job, payload: dict):
        try:
            cfg = load_config(self.home)
            _apply_options(cfg, payload)
            mode = payload.get("mode") or None
            platforms = payload.get("platforms") or None
            if platforms:
                platforms = [p for p in platforms if p in PLATFORMS]
            kind = job.kind
            on_clip = lambda c: job.add_clip(_clip_summary(c))  # noqa: E731 - reporte en tiempo real

            if kind == "setup":
                run_setup(cfg, ffmpeg=True, asr=False, force=False, log=job.log)
                self._env_cache = None
            elif kind == "file":
                source = Path(str(payload.get("source") or "")).expanduser()
                if not source.is_absolute():
                    source = (self.home / source).resolve()
                if not source.exists():
                    raise FileNotFoundError(f"No existe el archivo: {source}")
                r_start, r_end = normalize_range(payload.get("range_start"), payload.get("range_end"))
                if r_start is not None or r_end is not None:
                    # Recorte por rango: el tramo va a un temporal de trabajo bajo
                    # data/trims; Whisper y el analisis solo ven ese fragmento.
                    # El original del usuario no se modifica.
                    trims = ensure_dir(Path(cfg.data) / "trims")
                    target = trims / f"{source.stem}{range_suffix(r_start, r_end)}{source.suffix or '.mp4'}"
                    source = trim_local_range(source, target, r_start, r_end, cfg,
                                              log=job.log, stop_event=job.stop_event)
                clips = process_video(
                    source, cfg, mode=mode, platforms=platforms,
                    max_clips=_int(payload.get("clips")),
                    target=_float(payload.get("target")),
                    layout=payload.get("layout") or None,
                    subtitles_on=False if payload.get("no_subs") else None,
                    hook=True if payload.get("hook") else None,
                    stop_event=job.stop_event,
                    on_clip=on_clip,
                    log=job.log,
                )
            elif kind == "url":
                url = str(payload.get("source") or "").strip()
                if not url:
                    raise RuntimeError("Falta el link.")
                path = download(url, cfg, start=payload.get("range_start"),
                                end=payload.get("range_end"), log=job.log,
                                stop_event=job.stop_event)
                clips = process_video(
                    path, cfg, mode=mode, platforms=platforms,
                    max_clips=_int(payload.get("clips")),
                    target=_float(payload.get("target")),
                    layout=payload.get("layout") or None,
                    subtitles_on=False if payload.get("no_subs") else None,
                    hook=True if payload.get("hook") else None,
                    stop_event=job.stop_event,
                    on_clip=on_clip,
                    log=job.log,
                )
            elif kind == "summary":
                raw = str(payload.get("source") or "").strip()
                if not raw:
                    raise RuntimeError("Falta el video o el link para el resumen.")
                if raw.lower().startswith(("http://", "https://")):
                    path = download(raw, cfg, log=job.log, stop_event=job.stop_event)
                else:
                    path = Path(raw).expanduser()
                    if not path.is_absolute():
                        path = (self.home / path).resolve()
                    if not path.exists():
                        raise FileNotFoundError(f"No existe el archivo: {path}")
                clips = process_summary(
                    path, cfg, mode=mode, platforms=platforms,
                    target_duration=_float(payload.get("target_duration", payload.get("target"))),
                    style=payload.get("style") or payload.get("narrator_style") or None,
                    voice=payload.get("voice") or None,
                    prompt=str(payload.get("prompt") or ""),
                    layout=payload.get("layout") or None,
                    subtitles_on=False if payload.get("no_subs") else None,
                    hook=True if payload.get("hook") else None,
                    stop_event=job.stop_event,
                    on_clip=on_clip,
                    log=job.log,
                )
            elif kind == "rerender":
                clip_id = str(payload.get("clip_id") or job.clip_id or "").strip()
                if not clip_id:
                    raise ValueError("Falta el clip para re-renderizar.")
                updated = rerender_clip(
                    clip_id, cfg,
                    subtitle_style=payload.get("subtitle_style") or None,
                    stop_event=job.stop_event,
                    log=job.log,
                )
                clips = [updated]
                job.add_clip(_clip_summary(updated))
            elif kind == "live":
                url = str(payload.get("source") or "").strip()
                if not url:
                    raise RuntimeError("Falta el link del directo.")
                clips = watch(
                    url, cfg,
                    max_clips=_int(payload.get("clips")),
                    minutes=_float(payload.get("minutes")),
                    editorial_presets=payload.get("editorial_presets"),
                    editorial_prompt=payload.get("prompt"),
                    duration_mode=payload.get("duration_mode"),
                    subtitle_style=payload.get("sub_style"),
                    layout=payload.get("layout") or None,
                    stop_event=job.stop_event,
                    on_clip=on_clip,
                    log=job.log,
                    window_runner=self._window_runner(job, cfg),
                    on_session=self.set_live_session,
                )
            else:
                raise ValueError(f"Tipo de trabajo desconocido: {kind}")

            job.status = "stopped" if job.stop_event.is_set() else "done"
            job.log("[ok] trabajo terminado")
        except Exception as exc:  # noqa: BLE001
            if job.stop_event.is_set():
                # Detenido por el usuario (p. ej. corte de ffmpeg/yt-dlp/Whisper):
                # se cierra como 'stopped', no como error con traza.
                job.status = "stopped"
                job.log(f"[..] trabajo detenido: {exc}")
            else:
                job.status = "error"
                job.error = str(exc)
                job.log(f"[x] {exc}")
                job.log(traceback.format_exc()[-2500:])
        finally:
            if job.kind == "live":
                # El directo termino o se detuvo: fuera la referencia y la cache.
                self.clear_live_session()
            job.finished = time.time()
            job.close_log()
            with self.lock:
                self._refresh_active_locked()


def _int(value):
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _float(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _preset_list(value):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return []
    names = []
    for item in value:
        name = str(item or "").strip().lower()
        if name in ("humor", "polemica", "viral") and name not in names:
            names.append(name)
    return names


def _safe_cfg_snapshot(cfg) -> dict:
    """Copia de la config para persistir en la cola, SIN secretos (van en .env)."""
    publish_keys = ("mode", "platforms", "visibility", "include_cover_frame",
                    "extra_hashtags", "public_base_url", "open_folder")
    return {
        "analysis": dict(cfg.analysis),
        "render": dict(cfg.render),
        "general": dict(cfg.general),
        "publish": {key: cfg.publish[key] for key in publish_keys if key in cfg.publish},
    }


def _apply_options(cfg, payload: dict):
    if _int(payload.get("clips")):
        cfg.analysis["max_clips"] = _int(payload.get("clips"))
    if _float(payload.get("target")):
        cfg.analysis["target"] = _float(payload.get("target"))
    if payload.get("layout"):
        cfg.render["layout"] = str(payload["layout"])
    if payload.get("language"):
        cfg.general["language"] = str(payload["language"])
    if payload.get("output_language"):
        cfg.general["output_language"] = str(payload["output_language"])
    if payload.get("editorial"):
        cfg.analysis["editorial_preset"] = str(payload["editorial"])
    presets = _preset_list(payload.get("editorial_presets"))
    if presets:
        cfg.analysis["editorial_presets"] = presets
        cfg.analysis["editorial_preset"] = presets[0] if len(presets) == 1 else "mixto"
    if payload.get("prompt") is not None:
        cfg.analysis["editorial_prompt"] = str(payload["prompt"])
    if payload.get("duration_mode"):
        cfg.analysis["duration_mode"] = str(payload["duration_mode"])
    if payload.get("vision_enabled") is not None:
        cfg.analysis["vision_enabled"] = bool(payload["vision_enabled"])
    if payload.get("sub_style"):
        cfg.render["subtitle_style"] = str(payload["sub_style"])
    if payload.get("mode"):
        cfg.publish["mode"] = str(payload["mode"])
    if payload.get("visibility"):
        visibility = str(payload["visibility"]).strip().lower()
        if visibility not in ("public", "draft"):
            raise ValueError("La visibilidad tiene que ser 'public' o 'draft'.")
        cfg.publish["visibility"] = visibility
    if payload.get("include_cover_frame") is not None:
        cfg.publish["include_cover_frame"] = bool(payload["include_cover_frame"])
    if payload.get("platforms"):
        chosen = [p for p in payload["platforms"] if p in PLATFORMS]
        if chosen:
            cfg.publish["platforms"] = chosen
    if payload.get("hook") is not None:
        cfg.render["hook"] = bool(payload["hook"])
    if payload.get("no_subs"):
        cfg.render["subtitles"] = False
    if _float(payload.get("sensitivity")) is not None:
        cfg.live["trigger_floor"] = _float(payload.get("sensitivity"))
    if _float(payload.get("cooldown")) is not None:
        cfg.live["cooldown"] = _float(payload.get("cooldown"))
    if _float(payload.get("fallback")) is not None:
        cfg.live["fallback_seconds"] = _float(payload.get("fallback"))


# --------------------------------------------------------------------------
# Motor de IA (nube + local)
# --------------------------------------------------------------------------

def _clean_url(value) -> str:
    url = str(value or "").strip()
    if url and not url.lower().startswith(("http://", "https://")):
        raise ValueError(f"URL invalida: {url}")
    return url.rstrip("/")


def save_llm_settings(hub: Hub, payload: dict) -> dict:
    """Valida y guarda: JSON sin secretos + clave en .env. No toca config.toml."""
    if not isinstance(payload, dict):
        raise ValueError("Configuracion invalida")

    mode = str(payload.get("mode") or "auto").lower()
    if mode not in llm.MODES:
        raise ValueError(f"Modo desconocido: {mode}")
    priority = str(payload.get("priority") or "cloud").lower()
    if priority not in ("cloud", "local"):
        raise ValueError("La prioridad tiene que ser cloud o local")

    cloud_in = payload.get("cloud") or {}
    local_in = payload.get("local") or {}
    preset = str(cloud_in.get("preset") or "custom")
    if preset not in llm.PRESETS:
        raise ValueError(f"Preset desconocido: {preset}")
    timeout = max(5.0, min(600.0, _float(payload.get("timeout")) or 60.0))

    # La clave del .env se escribe con el nombre ya configurado (config.toml o
    # data/llm_config.json); si no hay ninguno, se usa el nombre nuevo de CoroClip.
    current_llm = hub.cfg.llm if isinstance(getattr(hub.cfg, "llm", None), dict) else {}
    current_cloud = current_llm.get("cloud") or {}
    env_name = (
        str(cloud_in.get("api_key_env") or "").strip()
        or str(current_cloud.get("api_key_env") or current_llm.get("api_key_env") or "").strip()
        or LLM_KEY
    )

    llm_config = {
        "enabled": bool(payload.get("enabled")),
        "mode": mode,
        "priority": priority,
        "timeout": timeout,
        "cloud": {
            "preset": preset,
            "base_url": _clean_url(cloud_in.get("base_url")),
            "model": str(cloud_in.get("model") or "").strip(),
            "api_key_env": env_name,
        },
        "local": {
            "base_url": _clean_url(local_in.get("base_url")) or llm.DEFAULT_LOCAL_URL,
            "model": str(local_in.get("model") or "").strip(),
        },
    }
    # Se fusiona con lo ya guardado (p. ej. el Pool Multi-API) para no perderlo.
    existing = read_json(llm_overrides_path(hub.home), {}) or {}
    merged = deep_merge(existing.get("llm") or {}, llm_config)
    path = save_llm_overrides(hub.home, merged)

    api_key = str(payload.get("api_key") or "").strip()
    if payload.get("clear_api_key"):
        update_env_key(hub.home, "", key=env_name)
    elif api_key:
        update_env_key(hub.home, api_key, key=env_name)

    hub.cfg = load_config(hub.home)
    return {"ok": True, "path": str(path), "llm": llm.status(hub.cfg)}


def list_models_settings(hub: Hub, payload: dict) -> dict:
    """Modelos de Ollama/LM Studio o de la API en la nube (target=cloud)."""
    target = str(payload.get("target") or "local").lower()
    base = str(payload.get("base_url") or "").strip()
    temp = payload.get("config") if isinstance(payload.get("config"), dict) else {}

    if target == "cloud":
        cloud_in = temp.get("cloud") if isinstance(temp.get("cloud"), dict) else {}
        current = llm.status(hub.cfg)["cloud"]
        base = base or str(cloud_in.get("base_url") or current["base_url"])
        preset = str(cloud_in.get("preset") or current["preset"])
        api_key = str(payload.get("api_key") or temp.get("api_key") or "").strip()
        if not api_key:
            api_key = llm._api_key(hub.cfg, hub.cfg.llm.get("cloud") or {})
        items = llm.list_cloud_model_items(base, api_key, timeout=12.0, preset=preset)
        return {"models": [item["id"] for item in items], "items": items}

    base = base or llm.status(hub.cfg)["local"]["base_url"]
    return {"models": llm.list_local_models(base, timeout=6.0)}


def test_llm_settings(hub: Hub, payload: dict) -> dict:
    """Prueba un motor; acepta valores temporales para probar antes de guardar."""
    target = str(payload.get("target") or "auto")
    temp = payload.get("config")
    cfg = hub.cfg
    if isinstance(temp, dict) and temp:
        merged = deep_merge(hub.cfg.dict.get("llm") or {}, temp)
        merged["enabled"] = True  # probar no exige activar la IA
        cfg = SimpleNamespace(llm=merged)
    return llm.test_connection(cfg, target)


# --------------------------------------------------------------------------
# Pool Multi-API (rotacion gratuita de 8 proveedores)
# --------------------------------------------------------------------------

def _pool_env_names(cfg) -> set[str]:
    """Variables de entorno permitidas para el pool: salen del catalogo, no del usuario."""
    names = set()
    for provider in llm._pool_providers(cfg):
        if provider.get("api_key_env"):
            names.add(provider["api_key_env"])
        if provider.get("account_id_env"):
            names.add(provider["account_id_env"])
    return names


def save_pool_settings(hub: Hub, payload: dict) -> dict:
    """Guarda ajustes del pool en data/llm_config.json y las claves solo en .env.

    No toca config.toml ni guarda secretos en el JSON. Fusiona con lo ya
    guardado (nube/local/modo) para no perder la configuracion existente.
    """
    if not isinstance(payload, dict):
        raise ValueError("Configuracion invalida")
    pool_in = payload.get("pool") if isinstance(payload.get("pool"), dict) else {}
    current = hub.cfg.llm.get("pool") or {}

    strategy = str(pool_in.get("strategy") or current.get("strategy") or "round_robin").lower()
    if strategy not in ("round_robin", "cascade"):
        raise ValueError("La estrategia tiene que ser round_robin o cascade")

    def bounded(name, default, low, high, cast=float):
        value = pool_in.get(name, current.get(name, default))
        try:
            value = cast(value)
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    globals_cfg = {
        "enabled": bool(pool_in.get("enabled", current.get("enabled", True))),
        "strategy": strategy,
        "timeout": bounded("timeout", 25, 3, 120),
        "cooldown_minutes": bounded("cooldown_minutes", 15, 1, 1440),
        "daily_cooldown_minutes": bounded("daily_cooldown_minutes", 60, 1, 2880),
        "long_context_tokens": bounded("long_context_tokens", 6000, 500, 200000, int),
        "fallback_to_local": bool(pool_in.get("fallback_to_local", current.get("fallback_to_local", True))),
    }

    known = {p["id"] for p in llm._pool_providers(hub.cfg)}
    providers_in = payload.get("providers") if isinstance(payload.get("providers"), dict) else {}
    existing = read_json(llm_overrides_path(hub.home), {}) or {}
    llm_config = dict(existing.get("llm") or {})
    pool_cfg = dict(llm_config.get("pool") or {})
    providers_cfg = dict(pool_cfg.get("providers") or {})
    for pid, pin in providers_in.items():
        pid = str(pid)
        if pid not in known:
            raise ValueError(f"Proveedor desconocido: {pid}")
        if not isinstance(pin, dict):
            continue
        entry = dict(providers_cfg.get(pid) or {})
        if "enabled" in pin:
            entry["enabled"] = bool(pin["enabled"])
        if "model" in pin:
            entry["model"] = str(pin["model"] or "").strip()
        if "base_url" in pin:
            entry["base_url"] = _clean_url(pin["base_url"])
        providers_cfg[pid] = entry
    pool_cfg.update(globals_cfg)
    if providers_cfg:
        pool_cfg["providers"] = providers_cfg
    llm_config["pool"] = pool_cfg
    path = save_llm_overrides(hub.home, llm_config)

    allowed = _pool_env_names(hub.cfg)
    keys = payload.get("keys") if isinstance(payload.get("keys"), dict) else {}
    for name, value in keys.items():
        name = str(name).strip()
        value = str(value or "").strip()
        if not value:
            continue
        if name not in allowed:
            raise ValueError(f"Variable no permitida para el pool: {name}")
        update_env_key(hub.home, value, key=name)
    clear = payload.get("clear_keys") or []
    if isinstance(clear, str):
        clear = [clear]
    for name in clear:
        name = str(name).strip()
        if not name:
            continue
        if name not in allowed:
            raise ValueError(f"Variable no permitida para el pool: {name}")
        update_env_key(hub.home, "", key=name)

    hub.cfg = load_config(hub.home)
    return {"ok": True, "path": str(path), "llm": llm.status(hub.cfg)}


def test_pool_settings(hub: Hub, payload: dict) -> dict:
    """Prueba un proveedor del pool (o todos los que tengan clave configurada).

    Acepta valores temporales del formulario (overrides por proveedor) para
    probar antes de guardar.
    """
    if not isinstance(payload, dict):
        raise ValueError("Configuracion invalida")
    pid = str(payload.get("provider_id") or "").strip()
    temp = payload.get("config")
    cfg = hub.cfg
    if isinstance(temp, dict) and temp:
        merged = deep_merge(hub.cfg.dict.get("llm") or {}, temp)
        merged["enabled"] = True  # probar no exige activar la IA
        cfg = SimpleNamespace(llm=merged)

    if pid == "all":
        temp_providers = payload.get("providers") if isinstance(payload.get("providers"), dict) else {}
        results = []
        for entry in llm.pool_status(cfg):
            if not entry["enabled"]:
                continue
            ov = dict(temp_providers.get(entry["id"]) or {})
            has_key = bool(str(ov.get("api_key") or "").strip()) or entry["has_key"]
            needs_account = "has_account_id" in entry
            has_account = bool(str(ov.get("account_id") or "").strip()) or entry.get("has_account_id", False)
            if not has_key or (needs_account and not has_account):
                continue
            results.append(llm.test_pool_provider(cfg, entry["id"], ov or None))
        return {"ok": any(r.get("ok") for r in results), "results": results}

    if not pid:
        raise ValueError("Falta provider_id")
    overrides = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else None
    return llm.test_pool_provider(cfg, pid, overrides)


def reset_pool_settings(hub: Hub, payload: dict) -> dict:
    """Quita pausas/cooldowns y descartes de sesion (todo el pool o un proveedor)."""
    pid = str((payload or {}).get("provider_id") or "").strip() or None
    llm.reset_pool_state(pid)
    return {"ok": True, "providers": llm.pool_status(hub.cfg)}


# --------------------------------------------------------------------------
# Marca de agua y portadas
# --------------------------------------------------------------------------

def render_status(cfg) -> dict:
    r = cfg.render
    image = str(r.get("watermark_image", "") or "")
    return {
        "watermark_enabled": bool(r.get("watermark_enabled")),
        "watermark_mode": str(r.get("watermark_mode", "text")),
        "watermark_text": str(r.get("watermark_text", "")),
        "watermark_image": image,
        "has_watermark_image": bool(image and Path(image).exists()),
        "watermark_position": str(r.get("watermark_position", "top-right")),
        "watermark_opacity": float(r.get("watermark_opacity", 0.75)),
        "watermark_scale": float(r.get("watermark_scale", 0.16)),
        "cover_style": str(r.get("cover_style", "viral")),
        "cover_badge": str(r.get("cover_badge", "")),
        "ai_cover_available": cover_module.is_ai_cover_available(cfg),
        "cover_ai_model": str(r.get("cover_ai_model", cover_module.DEFAULT_AI_COVER_MODEL)),
        "subtitle_style": str(r.get("subtitle_style", "pop")),
        "subtitle_font": str(r.get("subtitle_font", "Montserrat")),
        "subtitle_color": str(r.get("subtitle_color", "#FFFFFF")),
        "subtitle_highlight": str(r.get("subtitle_highlight", "#FFD60A")),
        "subtitle_emojis": bool(r.get("subtitle_emojis", False)),
        "subtitle_styles": list(subtitles.SUBTITLE_STYLES),
        "has_local_fonts": bool(subtitles.local_font_files()),
    }


def _valid_color(value) -> bool:
    """Hex #RRGGBB (nuevo) o ASS &H00BBGGRR& (configs viejos)."""
    text = str(value or "").strip()
    return bool(
        re.fullmatch(r"#?[0-9A-Fa-f]{6}", text)
        or re.fullmatch(r"&H[0-9A-Fa-f]{6,8}&?", text)
    )


def save_render_settings(hub: Hub, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Configuracion invalida")
    current = hub.cfg.render

    mode = str(payload.get("watermark_mode") or current.get("watermark_mode", "text")).lower()
    if mode not in ("text", "image", "both"):
        raise ValueError("Modo de marca de agua desconocido")
    position = str(payload.get("watermark_position") or current.get("watermark_position", "top-right"))
    if position not in cover_module.WATERMARK_POSITIONS:
        raise ValueError("Posicion de marca de agua desconocida")
    style = str(payload.get("cover_style") or current.get("cover_style", "viral")).lower()
    if style not in ("viral", "meme", "clean", "ai"):
        raise ValueError("Estilo de portada desconocido")

    # Subtitulos: los campos que no llegan en el payload conservan su valor
    # actual (la interfaz vieja solo manda marca de agua/portada).
    sub_style = str(payload.get("subtitle_style") or current.get("subtitle_style", "pop")).lower()
    if sub_style not in subtitles.SUBTITLE_STYLES:
        raise ValueError(f"Estilo de subtitulo desconocido: {sub_style}")
    sub_font = str(payload.get("subtitle_font") or current.get("subtitle_font", "Montserrat")).strip() or "Montserrat"
    sub_color = str(payload.get("subtitle_color") or current.get("subtitle_color", "#FFFFFF")).strip()
    sub_highlight = str(payload.get("subtitle_highlight") or current.get("subtitle_highlight", "#FFD60A")).strip()
    if not _valid_color(sub_color) or not _valid_color(sub_highlight):
        raise ValueError("Color invalido: usa hex #RRGGBB (ej. #FFD60A)")
    sub_emojis = bool(payload.get("subtitle_emojis", current.get("subtitle_emojis", False)))

    opacity = _float(payload.get("watermark_opacity"))
    scale = _float(payload.get("watermark_scale"))
    ai_steps = _int(payload.get("cover_ai_steps"))
    if ai_steps is None:
        ai_steps = _int(current.get("cover_ai_steps")) or 4
    ai_timeout = _float(payload.get("cover_ai_timeout"))
    if ai_timeout is None:
        ai_timeout = _float(current.get("cover_ai_timeout")) or 30.0
    ai_model = str(
        payload.get("cover_ai_model") or current.get("cover_ai_model")
        or cover_module.DEFAULT_AI_COVER_MODEL
    ).strip()
    render_config = {
        "watermark_enabled": bool(payload.get("watermark_enabled")),
        "watermark_mode": mode,
        "watermark_text": str(payload.get("watermark_text") or "").strip(),
        "watermark_image": str(payload.get("watermark_image") or "").strip(),
        "watermark_position": position,
        "watermark_opacity": max(0.15, min(1.0, opacity if opacity is not None else 0.75)),
        "watermark_scale": max(0.05, min(0.6, scale if scale is not None else 0.16)),
        "cover_style": style,
        "cover_badge": str(payload.get("cover_badge") or "").strip(),
        "cover_ai_model": ai_model,
        "cover_ai_steps": max(1, min(8, ai_steps)),
        "cover_ai_timeout": max(1.0, min(120.0, ai_timeout)),
        "subtitle_style": sub_style,
        "subtitle_font": sub_font,
        "subtitle_color": sub_color,
        "subtitle_highlight": sub_highlight,
        "subtitle_emojis": sub_emojis,
    }
    path = save_render_overrides(hub.home, render_config)
    hub.cfg = load_config(hub.home)
    return {"ok": True, "path": str(path), "render": render_status(hub.cfg)}


def regenerate_cover(hub: Hub, payload: dict) -> dict:
    clip = load_clip(hub.cfg, str(payload.get("clip_id") or ""))
    if not clip:
        raise RuntimeError("No encontre el clip.")
    folder = Path(clip["folder"])
    title = str(payload.get("cover_title") or "").strip() or clip.get("cover_title") or clip.get("title") or ""
    style = str(payload.get("cover_style") or "").strip().lower()
    if style and style not in ("viral", "meme", "clean", "ai"):
        raise ValueError("Estilo de portada desconocido")

    meta_path = folder / "metadata.json"
    data = read_json(meta_path, {}) or {}

    # Contexto real del clip para la portada IA: descripcion visual guardada
    # (visual_description/visual_context) y extracto corto de la transcripcion.
    visual_context = str(data.get("visual_description") or data.get("visual_context") or "")
    transcript_excerpt = str(data.get("transcript") or "")
    if not transcript_excerpt.strip():
        words = data.get("words")
        if not isinstance(words, list):
            words = []
            name = str(data.get("words_file") or "").strip()
            if name:
                candidate = (folder / name).resolve()
                root = folder.resolve()
                if candidate != root and root in candidate.parents and candidate.is_file():
                    loaded = read_json(candidate, [])
                    words = loaded if isinstance(loaded, list) else []
        if isinstance(words, list):
            transcript_excerpt = " ".join(
                str(word.get("word") or "") for word in words if isinstance(word, dict)
            )
    transcript_excerpt = " ".join(transcript_excerpt.split())[:400]

    source = Path(str(clip.get("source") or ""))
    start = float(clip.get("start") or 0.0)
    end = float(clip.get("end") or 0.0)
    if not source.exists():
        # Si el video original ya no esta, se usa el propio clip como fuente.
        source = Path(clip["path"])
        start = 0.0
        end = max(0.5, float(clip.get("duration") or 1.0))

    previous_style = hub.cfg.render.get("cover_style")
    ai_status = {}
    try:
        if style:
            hub.cfg.render["cover_style"] = style
        out = cover_module.generate_cover(
            source, start, end, folder / "portada.jpg", hub.cfg,
            cover_title=title,
            layout=str(hub.cfg.render.get("layout", "auto")),
            segments=data.get("segments") or None,
            ai_prompt=str(payload.get("ai_prompt") or ""),
            title=clip.get("title") or data.get("title") or "",
            summary=clip.get("summary") or data.get("summary") or "",
            editorial_preset=str(
                data.get("editorial_preset")
                or hub.cfg.analysis.get("editorial_preset", "mixto")
            ),
            visual_context=visual_context,
            transcript_excerpt=transcript_excerpt,
            ai_status=ai_status,
        )
    finally:
        hub.cfg.render["cover_style"] = previous_style

    data["cover_title"] = title
    data["titulo_portada"] = title
    if style:
        data["cover_style"] = style
    if ai_status.get("cover_ai_prompt"):
        data["cover_ai_prompt"] = ai_status["cover_ai_prompt"]
    write_json(meta_path, data)
    return {
        "ok": True, "cover": str(out), "cover_title": title,
        "used_fallback": bool(ai_status.get("used_fallback", False)),
        "note": str(ai_status.get("note") or ""),
        "clip": load_clip(hub.cfg, clip["id"]),
    }


# --------------------------------------------------------------------------
# Archivos temporales
# --------------------------------------------------------------------------

TEMP_FOLDERS = (
    ("uploads", "Subidas"),
    ("downloads", "Descargas"),
    ("live", "Fragmentos de directos"),
)


def _temp_dirs(cfg) -> list:
    """Solo carpetas hijas directas de data/: nada fuera de ahi se toca."""
    base = Path(cfg.data).resolve()
    folders = []
    for key, label in TEMP_FOLDERS:
        folder = (base / key).resolve()
        if folder != base and base in folder.parents:
            folders.append((key, label, folder))
    return folders


def temp_stats(cfg) -> dict:
    folders = []
    total = 0
    for key, label, folder in _temp_dirs(cfg):
        size = 0
        files = 0
        if folder.is_dir():
            for path in folder.rglob("*"):
                try:
                    if path.is_file() and not path.is_symlink():
                        size += path.stat().st_size
                        files += 1
                except OSError:
                    continue
        folders.append({
            "key": key, "label": label, "path": str(folder),
            "bytes": size, "files": files,
        })
        total += size
    return {
        "folders": folders,
        "total_bytes": total,
        "total_files": sum(item["files"] for item in folders),
    }


def cleanup_temp(cfg) -> dict:
    """Vacia las carpetas temporales conservando las carpetas en si."""
    before = temp_stats(cfg)
    errors = []
    for item in before["folders"]:
        root = Path(item["path"])
        if not root.is_dir():
            continue
        for path in root.iterdir():
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except OSError as exc:
                errors.append(f"{path.name}: {exc}")
    after = temp_stats(cfg)
    return {
        "freed_bytes": max(0, before["total_bytes"] - after["total_bytes"]),
        "remaining_bytes": after["total_bytes"],
        "errors": errors,
        "temp": after,
    }


# --------------------------------------------------------------------------
# Acciones del sistema
# --------------------------------------------------------------------------

def pick_file_dialog() -> str:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:  # noqa: BLE001
            pass
        path = filedialog.askopenfilename(
            title="Elegi un video",
            filetypes=[
                ("Videos", "*.mp4 *.mkv *.mov *.webm *.avi *.m4v"),
                ("Todos los archivos", "*.*"),
            ],
        )
        root.destroy()
        return path or ""
    except Exception:  # noqa: BLE001 - sin entorno grafico
        return ""


def _pick_file() -> str:
    if getattr(sys, "frozen", False):
        return pick_file_dialog()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "coroclip", "--pick-file"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        )
        lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        return lines[-1] if lines else ""
    except Exception:  # noqa: BLE001
        return pick_file_dialog()


def _open_path(path: Path):
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"No existe: {path}")
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


# --------------------------------------------------------------------------
# Servidor HTTP
# --------------------------------------------------------------------------

def _log_internal(hub: Hub, text: str) -> None:
    """Detalle de errores del servidor: solo al log interno, nunca al cliente."""
    try:
        logs_dir = ensure_dir(Path(hub.cfg.data) / "logs")
        with open(logs_dir / "gui.log", "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().isoformat(timespec='seconds')} {text}\n")
    except OSError:
        pass


class _Server(ThreadingHTTPServer):
    """Servidor tolerante: ignora cortes de conexion normales del navegador.

    Sin reuso de direccion y con SO_EXCLUSIVEADDRUSE en Windows: dos GUIs no
    pueden escuchar el mismo puerto con tokens distintos (la segunda falla
    al arrancar en vez de robar las peticiones de la primera).
    """

    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def make_handler(hub: Hub, index_html: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "CoroClipGUI/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # silencioso
            pass

        # -- helpers -----------------------------------------------------
        def _json(self, code: int, payload):
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _bytes(self, code: int, data: bytes, content_type: str):
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_json(self) -> dict:
            raw = getattr(self, "_body", None)
            if raw is None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8", "replace"))

        def _check_token(self) -> bool:
            if self.headers.get("X-Token") != TOKEN:
                self._json(403, {"error": "Token invalido. Recarga la pagina."})
                return False
            return True

        def _check_host(self) -> bool:
            """Solo se aceptan Host locales: evita DNS rebinding desde otra web."""
            port = self.server.server_address[1]
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                self.close_connection = True
                self._json(403, {"error": "Host no permitido"})
                return False
            return True

        def _check_media_token(self, query: dict) -> bool:
            """<video>/<img> no mandan headers: se acepta el token por ?t=."""
            supplied = self.headers.get("X-Token") or (query.get("t") or [""])[0]
            if supplied != TOKEN:
                self._json(403, {"error": "Token invalido. Recarga la pagina."})
                return False
            return True

        def _serve_file(self, path: Path, download: bool = False):
            path = Path(path)
            if not path.exists() or not path.is_file():
                self._json(404, {"error": "Archivo no encontrado"})
                return
            size = path.stat().st_size
            ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            if path.suffix.lower() == ".ass":
                ctype = "text/plain; charset=utf-8"
            start, end = 0, max(0, size - 1)
            status = 200
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                try:
                    spec = rng[6:].split(",")[0].strip()
                    first, _, last = spec.partition("-")
                    if first:
                        start = int(first)
                        if last:
                            end = min(int(last), size - 1)
                    elif last:
                        start = max(0, size - int(last))
                    if start > end or start >= size:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    status = 206
                except ValueError:
                    pass
            try:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                if download:
                    self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with open(path, "rb") as fh:
                    fh.seek(start)
                    remaining = end - start + 1
                    while remaining > 0:
                        chunk = fh.read(min(262144, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        # -- GET ---------------------------------------------------------
        def do_GET(self):
            if not self._check_host():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)
            try:
                if path in ("/", "/index.html"):
                    self._bytes(200, index_html.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if path == "/favicon.ico":
                    self._bytes(204, b"", "image/x-icon")
                    return
                transcript_route = re.fullmatch(r"/api/clips/([^/]+)/transcript", path)
                if (path in ("/api/info", "/api/clips", "/api/jobs", "/api/queue")
                        or path.startswith("/api/jobs/") or transcript_route):
                    if not self._check_token():
                        return
                if path == "/api/info":
                    self._json(200, hub.env())
                    return
                if path == "/api/clips":
                    self._json(200, {"clips": list_clips(hub.cfg)})
                    return
                if transcript_route:
                    try:
                        result = get_clip_transcript(transcript_route.group(1), hub.cfg)
                    except LookupError as exc:
                        self._json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                    else:
                        self._json(200, result)
                    return
                if path == "/api/jobs":
                    jobs = sorted(hub.jobs.values(), key=lambda j: j.started, reverse=True)
                    self._json(200, {
                        "jobs": [j.snapshot(20) for j in jobs[:20]],
                        "active": hub.active.id if hub.active else None,
                    })
                    return
                if path.startswith("/api/jobs/"):
                    job_id = path[len("/api/jobs/"):].strip("/")
                    job = hub.jobs.get(job_id)
                    if not job:
                        self._json(404, {"error": "Trabajo no encontrado"})
                        return
                    self._json(200, job.snapshot())
                    return
                if path == "/api/queue":
                    self._json(200, {"tasks": hub.queue.list_tasks(200)})
                    return
                if path.startswith("/media/"):
                    if not self._check_media_token(query):
                        return
                if path == "/media/live-frame":
                    try:
                        jpeg = hub.live_frame()
                    except Exception as exc:  # noqa: BLE001 - nunca un 500 aca
                        _log_internal(hub, f"live-frame -> {exc}")
                        jpeg = None
                    if not jpeg:
                        self._json(404, {"error": "Sin fotograma de directo disponible"})
                        return
                    self._bytes(200, jpeg, "image/jpeg")
                    return
                if path.startswith("/media/video/"):
                    clip = load_clip(hub.cfg, path[len("/media/video/"):].strip("/"))
                    if not clip:
                        self._json(404, {"error": "Clip no encontrado"})
                        return
                    self._serve_file(Path(clip["path"]), download=bool(query.get("download")))
                    return
                if path.startswith("/media/cover/"):
                    clip = load_clip(hub.cfg, path[len("/media/cover/"):].strip("/"))
                    if not clip or not clip.get("cover"):
                        self._json(404, {"error": "Portada no encontrada"})
                        return
                    self._serve_file(Path(clip["cover"]))
                    return
                if path.startswith("/media/subtitles/"):
                    clip = load_clip(hub.cfg, path[len("/media/subtitles/"):].strip("/"))
                    if not clip or not clip.get("ass"):
                        self._json(404, {"error": "Subtitulos no encontrados"})
                        return
                    self._serve_file(Path(clip["ass"]))
                    return
                self._json(404, {"error": "Ruta no encontrada"})
            except Exception as exc:  # noqa: BLE001
                # El detalle y la ruta quedan solo en el log interno.
                _log_internal(hub, f"GET {self.path} -> {exc}\n{traceback.format_exc()[-2000:]}")
                self._json(500, {"error": "Error interno"})

        # -- PUT ---------------------------------------------------------
        def do_PUT(self):
            if not self._check_host():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            self._body = b""
            length = int(self.headers.get("Content-Length") or 0)
            if length > 8 * 1024 * 1024:
                self.close_connection = True
                self._json(413, {"error": "Cuerpo de la peticion demasiado grande"})
                return
            if length:
                self._body = self.rfile.read(length)
            if not self._check_token():
                return
            route = re.fullmatch(r"/api/clips/([^/]+)/transcript", path)
            if not route:
                self._json(404, {"error": "Ruta no encontrada"})
                return
            try:
                payload = self._read_json()
                if not isinstance(payload, dict) or "words" not in payload:
                    raise ValueError("Falta la lista 'words'.")
                result = save_clip_transcript(route.group(1), payload["words"], hub.cfg)
                self._json(200, result)
            except LookupError as exc:
                self._json(404, {"error": str(exc)})
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                _log_internal(hub, f"PUT {self.path} -> {exc}\n{traceback.format_exc()[-2000:]}")
                self._json(500, {"error": "Error interno"})

        # -- POST --------------------------------------------------------
        def do_POST(self):
            if not self._check_host():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)
            # Hay que consumir siempre el cuerpo del POST: si queda "{}"
            # sin leer, la siguiente peticion de la misma conexion llega
            # corrupta ("{}GET") y el servidor responde 501.
            self._body = b""
            if path != "/api/upload":
                length = int(self.headers.get("Content-Length") or 0)
                if length > 8 * 1024 * 1024:
                    self.close_connection = True
                    self._json(413, {"error": "Cuerpo de la peticion demasiado grande"})
                    return
                if length:
                    self._body = self.rfile.read(length)
            if not self._check_token():
                return
            try:
                if path == "/api/process":
                    payload = self._read_json()
                    try:
                        job = hub.start(payload)
                    except ValueError as exc:
                        # Rango Desde/Hasta invalido: 400 limpio, sin crear job.
                        self._json(400, {"error": str(exc)})
                        return
                    self._json(200, {"job": job.snapshot(5)})
                    return
                if path == "/api/setup":
                    job = hub.start({"kind": "setup"})
                    self._json(200, {"job": job.snapshot(5)})
                    return
                if path.startswith("/api/jobs/") and path.endswith("/stop"):
                    job_id = path[len("/api/jobs/"):-len("/stop")].strip("/")
                    self._json(200, {"ok": hub.stop(job_id)})
                    return
                if path == "/api/queue/cancel":
                    payload = self._read_json()
                    self._json(200, {"ok": hub.cancel_task(str(payload.get("id") or ""))})
                    return
                if path == "/api/pick-file":
                    self._json(200, {"path": _pick_file()})
                    return
                if path == "/api/upload":
                    self._upload(query)
                    return
                if path == "/api/publish":
                    self._json(200, self._publish(self._read_json()))
                    return
                reset_route = re.fullmatch(r"/api/clips/([^/]+)/transcript/reset", path)
                if reset_route:
                    try:
                        result = reset_clip_transcript(reset_route.group(1), hub.cfg)
                    except LookupError as exc:
                        self._json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                    else:
                        self._json(200, result)
                    return
                rerender_route = re.fullmatch(r"/api/clips/([^/]+)/rerender", path)
                if rerender_route:
                    try:
                        payload = self._read_json()
                        if not isinstance(payload, dict):
                            raise ValueError("El cuerpo debe ser un objeto JSON.")
                        style = payload.get("subtitle_style")
                        if style is not None:
                            style = str(style).strip().lower()
                            if style not in subtitles.SUBTITLE_STYLES:
                                raise ValueError(f"Estilo de subtitulo desconocido: {style}")
                        if "words" in payload:
                            save_clip_transcript(rerender_route.group(1), payload["words"], hub.cfg)
                        current = get_clip_transcript(rerender_route.group(1), hub.cfg)
                        if not current["can_rerender"]:
                            self._json(409, {
                                "ok": False,
                                "error": current["rerender_blocked_reason"],
                            })
                            return
                        job = hub.start({
                            "kind": "rerender",
                            "clip_id": current["clip_id"],
                            "subtitle_style": style,
                        })
                    except LookupError as exc:
                        self._json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                    except RuntimeError as exc:
                        # Tambien cubre el chequeo atomico de duplicados en Hub.
                        self._json(409, {"ok": False, "error": str(exc)})
                    else:
                        self._json(202, {"ok": True, "job_id": job.id})
                    return
                if path == "/api/clips/update":
                    self._json(200, self._update_clip(self._read_json()))
                    return
                if path == "/api/open":
                    self._open(self._read_json())
                    self._json(200, {"ok": True})
                    return
                if path == "/api/delete-clip":
                    payload = self._read_json()
                    self._json(200, {"ok": delete_clip(hub.cfg, str(payload.get("clip_id") or ""))})
                    return
                if path == "/api/cleanup":
                    if hub.busy():
                        self._json(409, {
                            "error": "Hay un trabajo en curso. Detenlo o espera a que termine para limpiar.",
                        })
                        return
                    self._json(200, {"ok": True, **cleanup_temp(hub.cfg)})
                    return
                if path == "/api/llm/config":
                    self._json(200, save_llm_settings(hub, self._read_json()))
                    return
                if path == "/api/llm/local-models":
                    self._json(200, list_models_settings(hub, self._read_json()))
                    return
                if path == "/api/llm/test":
                    self._json(200, test_llm_settings(hub, self._read_json()))
                    return
                if path == "/api/llm/pool/config":
                    self._json(200, save_pool_settings(hub, self._read_json()))
                    return
                if path == "/api/llm/pool/test":
                    self._json(200, test_pool_settings(hub, self._read_json()))
                    return
                if path == "/api/llm/pool/reset":
                    self._json(200, reset_pool_settings(hub, self._read_json()))
                    return
                if path == "/api/sources/preview":
                    payload = self._read_json()
                    url = str(payload.get("url") or "").strip()
                    try:
                        preview = preview_url(url, hub.cfg)
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                        return
                    except Exception as exc:  # noqa: BLE001 - mensaje corto, sin trazas
                        _log_internal(hub, f"sources/preview {url} -> {exc}")
                        self._json(502, {"error": str(exc) or "No pude consultar el link."})
                        return
                    self._json(200, {"ok": True, "preview": preview})
                    return
                if path == "/api/render/config":
                    self._json(200, save_render_settings(hub, self._read_json()))
                    return
                if path == "/api/clips/regenerate-cover":
                    self._json(200, regenerate_cover(hub, self._read_json()))
                    return
                if path == "/api/watermark/upload":
                    raw = self._body or b""
                    is_png = raw.startswith(b"\x89PNG")
                    is_webp = raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
                    if len(raw) < 32 or not (is_png or is_webp):
                        self._json(400, {"error": "Subi un archivo PNG o WEBP valido"})
                        return
                    folder = ensure_dir(Path(hub.cfg.data) / "assets")
                    dest = folder / "watermark.png"
                    dest.write_bytes(raw)
                    self._json(200, {"ok": True, "path": str(dest), "bytes": len(raw)})
                    return
                if path == "/api/shutdown":
                    self._json(200, {"ok": True})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return
                self._json(404, {"error": "Ruta no encontrada"})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": str(exc)})

        # -- acciones ----------------------------------------------------
        def _upload(self, query):
            name = (query.get("name") or ["video.mp4"])[0]
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name)[-120:] or "video.mp4"
            folder = ensure_dir(Path(hub.cfg.data) / "uploads")
            dest = folder / f"{datetime.now():%Y%m%d-%H%M%S}_{safe}"
            length = int(self.headers.get("Content-Length") or 0)
            remaining = length
            with open(dest, "wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            if length and dest.stat().st_size != length:
                self._json(400, {"error": "La subida quedo incompleta"})
                return
            self._json(200, {"path": str(dest), "name": dest.name})

        def _publish(self, payload):
            clip = load_clip(hub.cfg, str(payload.get("clip_id") or ""))
            if not clip:
                raise RuntimeError("No encontre el clip.")
            mode = payload.get("mode") or hub.cfg.publish.get("mode", "local")
            platforms = payload.get("platforms") or hub.cfg.publish.get("platforms")
            visibility = payload.get("visibility") or hub.cfg.publish.get("visibility", "draft")
            visibility = str(visibility).strip().lower()
            if visibility not in ("public", "draft"):
                raise RuntimeError("La visibilidad tiene que ser 'public' o 'draft'.")
            include_cover_frame = payload.get("include_cover_frame")
            if include_cover_frame is None:
                include_cover_frame = hub.cfg.publish.get("include_cover_frame", True)
            include_cover_frame = bool(include_cover_frame)
            state = State(Path(hub.cfg.data) / "state.db", home=hub.cfg.home)
            try:
                result = publish_clip(
                    clip, hub.cfg, platforms=platforms, mode=mode, state=state,
                    visibility=visibility, include_cover_frame=include_cover_frame,
                )
            finally:
                state.close()
            return {"ok": True, "visibility": visibility, "result": result}

        def _update_clip(self, payload):
            clip_id = str(payload.get("clip_id") or "").strip()
            if not clip_id:
                raise RuntimeError("Falta el clip.")
            updated = update_clip_metadata(
                hub.cfg, clip_id,
                title=payload.get("title"),
                cover_title=payload.get("cover_title"),
                summary=payload.get("summary"),
                hashtags=payload.get("hashtags"),
                caption=payload.get("caption"),
            )
            return {"ok": True, "clip": updated}

        def _open(self, payload):
            kind = str(payload.get("kind") or "")
            if kind == "clip":
                clip = load_clip(hub.cfg, str(payload.get("clip_id") or ""))
                if not clip:
                    raise RuntimeError("No encontre el clip.")
                _open_path(Path(clip["folder"]))
            elif kind == "out":
                open_folder(hub.cfg.out)
            elif kind == "data":
                open_folder(hub.cfg.data)
            elif kind == "config":
                _open_path(Path(hub.cfg.home) / "config.toml")
            elif kind == "uploads":
                open_folder(Path(hub.cfg.data) / "uploads")
            else:
                raise RuntimeError("Destino desconocido.")

    return Handler


# --------------------------------------------------------------------------
# Arranque
# --------------------------------------------------------------------------

def _open_window(url: str):
    candidates: list[Path] = []
    if os.name == "nt":
        roots = [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ]
        for root in roots:
            if not root:
                continue
            base = Path(root)
            candidates += [
                base / "Google/Chrome/Application/chrome.exe",
                base / "Microsoft/Edge/Application/msedge.exe",
                base / "BraveSoftware/Brave-Browser/Application/brave.exe",
                base / "Vivaldi/Application/vivaldi.exe",
            ]
    elif sys.platform == "darwin":
        for app in ("Google Chrome", "Microsoft Edge", "Brave Browser"):
            if Path(f"/Applications/{app}.app").exists():
                try:
                    subprocess.Popen(["open", "-na", app, "--args", f"--app={url}", "--window-size=1440,960"])
                    return
                except OSError:
                    pass
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    for exe in candidates:
        if exe.exists():
            try:
                subprocess.Popen([str(exe), f"--app={url}", "--window-size=1440,960"])
                return
            except OSError:
                continue
    webbrowser.open(url)


def _probe_existing_gui(port: int) -> bool:
    """True si ya hay un CoroClip respondiendo en ese puerto (timeout corto).

    Se pide la portada (no exige token) y se mira el header Server: asi un
    programa ajeno ocupando el puerto no dispara el aviso de instancia unica.
    """
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=1.5)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            server = response.getheader("Server") or ""
            response.read()
            return server.startswith("CoroClipGUI")
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return False


def run_gui(cfg, port: int = 8765, open_browser: bool = True, log=print):
    # Instancia unica: si ya hay un CoroClip activo en el puerto, avisamos y
    # salimos limpio (sin traceback ni un segundo servidor con otro token).
    if _probe_existing_gui(int(port)):
        log(f"[aviso] ya hay un CoroClip activo en http://127.0.0.1:{int(port)}/")
        log("        usa esa ventana, o cerrala antes de abrir otra instancia.")
        return

    web_dir = Path(__file__).resolve().parent / "web"
    index_file = web_dir / "index.html"
    if not index_file.exists():
        raise RuntimeError(f"Falta la interfaz web: {index_file}")
    index_html = index_file.read_text(encoding="utf-8").replace("__TOKEN__", TOKEN)

    hub = Hub(cfg)
    # Estado del Pool IA persistente entre sesiones (sin secretos).
    llm.configure_pool_persistence(Path(cfg.data))
    handler = make_handler(hub, index_html)
    server = None
    for offset in range(20):
        try:
            server = _Server(("127.0.0.1", int(port) + offset), handler)
            break
        except OSError:
            continue
    if server is None:
        raise RuntimeError("No encontre un puerto libre para la interfaz.")

    url = f"http://127.0.0.1:{server.server_address[1]}/"
    log(f"[ok] interfaz lista en {url}")
    log("     deja esta ventana abierta; Ctrl+C para salir")
    if open_browser:
        _open_window(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("\n[ok] interfaz cerrada")
    finally:
        server.server_close()
        hub.queue.close()
