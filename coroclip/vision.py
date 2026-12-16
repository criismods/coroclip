"""Vision IA: analisis visual opcional de fotogramas de cada clip candidato.

Extrae keyframes a memoria con ffmpeg (sin archivos temporales), los envia a
un modelo multimodal via llm.chat_vision_json() y devuelve un contexto visual
para enriquecer titulos/resumenes y elegir el mejor frame de portada.

Todo es opcional: con vision_enabled=False o sin proveedor de vision, las
funciones devuelven None rapido y el pipeline sigue exactamente igual.
"""
from __future__ import annotations

import base64
import io
import subprocess
from pathlib import Path

from . import llm
from .media import ffmpeg
from .util import clamp

VISION_SYSTEM = (
    "Sos un analista visual de clips virales para TikTok/Reels/Shorts. "
    "Respondes SOLO con JSON valido, sin markdown ni explicaciones."
)


def _spread_times(start: float, end: float, count: int, segments=None) -> list:
    """Timestamps bien distribuidos dentro del tramo (o de los sub-rangos).

    Con `segments` (clip condensado con jump-cuts) los puntos se reparten
    proporcionalmente al largo de cada sub-rango. Sin segments se evita el
    primer y ultimo medio segundo cuando el tramo dura mas de 3 s.
    """
    start, end = float(start), float(end)
    count = max(1, int(count))
    ranges = []
    for seg in segments or []:
        try:
            a, b = float(seg[0]), float(seg[1])
        except (TypeError, ValueError, IndexError):
            continue
        if b > a:
            ranges.append((a, b))
    if not ranges:
        duration = max(0.0, end - start)
        margin = 0.5 if duration > 3.0 else 0.0
        low = start + margin
        high = max(low, end - margin)
        ranges = [(low, high)]
    total = sum(b - a for a, b in ranges)
    if total <= 0:
        return [round(start, 3)]
    times = []
    for index in range(count):
        pos = total * (index + 0.5) / count
        acc = 0.0
        for a, b in ranges:
            length = b - a
            if pos <= acc + length or (a, b) == ranges[-1]:
                times.append(round(a + min(length, max(0.0, pos - acc)), 3))
                break
            acc += length
    return times


def extract_keyframes(video_path, start, end, cfg, *, count: int = 4,
                      width: int = 512, segments=None) -> list:
    """Extrae `count` fotogramas JPEG a memoria (sin archivos temporales).

    Devuelve [{"timestamp": float, "jpeg_bytes": bytes, "b64": str}, ...];
    los frames vacios o invalidos se descartan sin romper.
    """
    frames = []
    for moment in _spread_times(start, end, count, segments):
        try:
            proc = subprocess.run(
                [
                    ffmpeg(cfg), "-hide_banner", "-v", "error",
                    "-ss", f"{moment:.3f}", "-i", str(video_path),
                    "-frames:v", "1",
                    "-vf", f"scale={int(width)}:-2",
                    "-q:v", "5",
                    "-f", "image2pipe", "-vcodec", "mjpeg",
                    "pipe:1",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        data = proc.stdout or b""
        if proc.returncode != 0 or not data.startswith(b"\xff\xd8"):
            continue
        frames.append({
            "timestamp": float(moment),
            "jpeg_bytes": data,
            "b64": base64.b64encode(data).decode("ascii"),
        })
    return frames


def analyze_clip_visuals(video_path, start, end, transcript_text, cfg, *,
                         segments=None, log=print) -> dict | None:
    """Analisis visual de un clip candidato (opcional, nunca rompe el flujo).

    Devuelve {"scene_summary", "visual_hook", "visual_score" (0-1),
    "best_frame_index", "best_frame_time"} o None si esta desactivado, no
    hay proveedor de vision o algo falla.
    """
    if not cfg.analysis.get("vision_enabled", False):
        return None
    try:
        if not llm.has_vision_provider(cfg):
            return None
        try:
            count = min(max(int(cfg.analysis.get("vision_frames", 4)), 2), 6)
        except (TypeError, ValueError):
            count = 4
        frames = extract_keyframes(video_path, start, end, cfg, count=count, segments=segments)
        if not frames:
            log("[aviso] vision: no pude extraer fotogramas del clip")
            return None

        excerpt = " ".join(str(transcript_text or "").split())[:600]
        user = (
            "Estos son fotogramas de un clip de video, en orden cronologico "
            f"(fotograma 0 = t={frames[0]['timestamp']:.2f}s, "
            f"fotograma {len(frames) - 1} = t={frames[-1]['timestamp']:.2f}s).\n"
            f"TRANSCRIPCION (extracto): {excerpt or '(sin transcripcion)'}\n\n"
            "Devolve JSON estricto con las claves: "
            'scene_summary (1-2 frases: que pasa visualmente en el clip), '
            'visual_hook (frase corta de 3-6 palabras sobre lo que se ve), '
            'visual_score (float de 0 a 1: potencial visual del clip), '
            'best_frame_index (int: indice del fotograma mas nitido y '
            "expresivo para usar como portada)."
        )
        data = llm.chat_vision_json(
            VISION_SYSTEM, user, [frame["b64"] for frame in frames], cfg, log=log,
        )
        if not isinstance(data, dict):
            return None

        try:
            score = clamp(float(data.get("visual_score", 0.5)), 0.0, 1.0)
        except (TypeError, ValueError):
            score = 0.5
        try:
            index = int(data.get("best_frame_index", 0))
        except (TypeError, ValueError):
            index = 0
        index = max(0, min(index, len(frames) - 1))
        return {
            "scene_summary": str(data.get("scene_summary") or "").strip()[:400],
            "visual_hook": str(data.get("visual_hook") or "").strip()[:80],
            "visual_score": round(score, 3),
            "best_frame_index": index,
            "best_frame_time": frames[index]["timestamp"],
        }
    except Exception as exc:  # noqa: BLE001 - la vision es opcional
        log(f"[aviso] vision: {exc}")
        return None


def describe_cover_frame(frame_path, cfg, *, log=print, timeout: float = 10.0) -> str:
    """1-2 frases en ingles del fotograma clave, para el prompt de portada IA.

    Reutiliza el motor visual existente (llm.chat_vision_json) con un plazo
    corto. Sin proveedor con vision, sin Pillow o ante cualquier fallo
    devuelve "" en silencio: la portada sigue con titulo/resumen.
    """
    try:
        if not llm.has_vision_provider(cfg):
            return ""
        from PIL import Image

        # El cliente multimodal envia data:image/jpeg: el frame PNG de la
        # portada se convierte a JPEG antes de mandarlo.
        with Image.open(frame_path) as image:
            image.load()
            buffer = io.BytesIO()
            image.convert("RGB").save(buffer, "JPEG", quality=85)
        b64 = base64.b64encode(buffer.getvalue()).decode("ascii")
        user = (
            "Describe this single video frame in 1-2 short English sentences for an image "
            "generator. State only what is really visible: the number and gender of people, "
            "their actual action, and the setting/objects. Do not invent anything. "
            'Reply with strict JSON: {"description": "..."}'
        )
        data = llm._call_with_deadline(
            lambda: llm.chat_vision_json(
                VISION_SYSTEM, user, [b64], cfg,
                temperature=0.2, max_tokens=120, log=log,
            ),
            max(1.0, float(timeout)), "cover-frame",
        )
        if isinstance(data, dict):
            return " ".join(str(data.get("description") or "").split())[:400]
        return ""
    except Exception as exc:  # noqa: BLE001 - describir el frame es opcional
        log(f"[aviso] vision portada: {exc}")
        return ""
