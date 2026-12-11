from __future__ import annotations

import json
import subprocess
from pathlib import Path

from . import llm
from .media import ffmpeg
from .util import file_hash, read_json, write_json

_MODEL_CACHE = {}

LANG_NAMES = {
    "es": "espanol neutro",
    "en": "ingles",
    "pt": "portugues",
    "fr": "frances",
}


def _load_audio(path: Path, cfg):
    """Decodifica a PCM mono 16 kHz con ffmpeg (evita el bug de PyAV 19 + faster-whisper)."""
    import numpy as np

    proc = subprocess.run(
        [
            ffmpeg(cfg), "-v", "error", "-i", str(path),
            "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"No pude decodificar el audio:\n{proc.stderr.decode('utf-8', 'replace')[-1200:]}")
    samples = np.frombuffer(proc.stdout, dtype=np.int16)
    return samples.astype("float32") / 32768.0


def available() -> bool:
    try:
        import faster_whisper  # noqa: F401

        return True
    except Exception:
        return False


def _load_model(size: str, device: str, compute: str, download_root: Path):
    from faster_whisper import WhisperModel

    key = (size, device, compute, str(download_root))
    if key not in _MODEL_CACHE:
        _MODEL_CACHE[key] = WhisperModel(
            size,
            device=device,
            compute_type=compute,
            download_root=str(download_root),
        )
    return _MODEL_CACHE[key]


def transcribe(path: Path, cfg, log=print, stop_event=None):
    """Transcribe con faster-whisper. Devuelve dict o None si no esta disponible.

    Con stop_event, corta entre segmentos (Whisper genera de a uno): el
    'Detener' de la GUI hace efecto en segundos, no al final del video.
    Una transcripcion parcial NUNCA se guarda en cache.
    """
    if not cfg.analysis.get("speech", True):
        return None
    if stop_event is not None and stop_event.is_set():
        return None
    if not available():
        log("[aviso] faster-whisper no esta instalado: sigo sin subtitulos ni analisis de habla.")
        return None

    model_size = str(cfg.analysis["asr_model"])
    language = str(cfg.general.get("language", "es"))
    cache_dir = Path(cfg.data) / "transcripts"
    cache_file = cache_dir / f"{file_hash(path, model_size + language)}.json"
    cached = read_json(cache_file)
    if cached:
        log(f"[ok] transcripcion en cache ({len(cached.get('segments', []))} segmentos)")
        return cached

    log(f"[..] transcribiendo con Whisper '{model_size}' (la primera vez descarga el modelo)...")
    model = _load_model(
        model_size,
        str(cfg.analysis["asr_device"]),
        str(cfg.analysis["asr_compute"]),
        Path(cfg.data) / "models",
    )
    audio = _load_audio(path, cfg)
    if stop_event is not None and stop_event.is_set():
        log("[..] transcripcion detenida por el usuario.")
        return None
    options = {
        "language": None if language in ("auto", "") else language,
        "word_timestamps": True,
        "vad_filter": True,
        "beam_size": int(cfg.analysis.get("asr_beam", 1)),
        "condition_on_previous_text": False,
    }
    try:
        segments_iter, info = model.transcribe(audio, **options)
    except TypeError:
        # Version vieja de faster-whisper sin vad_filter/condition_on_previous_text.
        options.pop("vad_filter", None)
        options.pop("condition_on_previous_text", None)
        segments_iter, info = model.transcribe(audio, **options)

    segments = []
    for segment in segments_iter:
        if stop_event is not None and stop_event.is_set():
            log("[..] transcripcion detenida por el usuario.")
            return None
        words = [
            {"start": round(float(w.start), 3), "end": round(float(w.end), 3), "word": w.word}
            for w in (segment.words or [])
        ]
        segments.append(
            {
                "start": round(float(segment.start), 3),
                "end": round(float(segment.end), 3),
                "text": segment.text.strip(),
                "words": words,
            }
        )
        log(f"     {segment.end:7.1f}s  {segment.text.strip()[:90]}")

    detected = str(getattr(info, "language", language) or language)
    probability = float(getattr(info, "language_probability", 0.0) or 0.0)
    if language in ("auto", ""):
        log(f"[ok] idioma detectado: {detected} (confianza {probability:.3f})")

    result = {
        "language": detected,
        "language_probability": round(probability, 3),
        "duration": round(float(getattr(info, "duration", 0.0)), 3),
        "segments": segments,
        "text": " ".join(s["text"] for s in segments).strip(),
    }
    write_json(cache_file, result)
    return result


def _redistribute_words(segment: dict, new_text: str) -> list:
    """Reparte las palabras traducidas en el tiempo EXACTO del segmento original.

    Asi los subtitulos karaoke/pop siguen sincronizados aunque la traduccion
    tenga otra cantidad de palabras.
    """
    start = float(segment["start"])
    end = float(segment["end"])
    duration = max(0.05, end - start)
    words = [word for word in str(new_text).split() if word.strip()]
    count = len(words)
    if not count:
        return []
    result = []
    for index, text in enumerate(words):
        word_start = start + duration * index / count
        word_end = min(end, start + duration * (index + 1) / count)
        result.append({
            "start": round(word_start, 3),
            "end": round(max(word_start + 0.02, word_end), 3),
            "word": text,
        })
    return result


def translate_transcript(transcript, target_lang: str, cfg, log=print) -> dict:
    """Traduce la transcripcion con el motor dual, sin tocar los tiempos.

    Si no hace falta traducir, o la IA no esta disponible/falla, devuelve la
    transcripcion original sin interrumpir el proceso.
    """
    if not transcript:
        return transcript
    target = str(target_lang or "original").strip().lower()
    if target in ("", "original", "auto"):
        return transcript
    source = str(transcript.get("language") or "").strip().lower()
    if source and source.split("-")[0] == target:
        return transcript
    segments = transcript.get("segments") or []
    if not segments:
        return transcript
    if not llm.is_available(cfg):
        log("[aviso] pediste traducir pero la IA no esta disponible: conservo el idioma original.")
        return transcript

    log(f"[..] traduciendo {len(segments)} segmentos a '{target}' (de '{source or 'auto'}')...")
    batch_size = 10
    new_segments = []
    translated_count = 0

    for base in range(0, len(segments), batch_size):
        chunk = segments[base: base + batch_size]
        payload = [
            {"i": base + offset, "text": segment.get("text", "")}
            for offset, segment in enumerate(chunk)
        ]
        system = "Sos un traductor profesional de subtitulos. Respondes SOLO con JSON valido."
        user = (
            f"Traduci estos textos al {LANG_NAMES.get(target, target)} manteniendo tono y sentido. "
            'Devolve {"translations":[{"i":numero,"text":"traduccion"}]} con TODOS los items, '
            "sin comentarios ni texto extra.\n" + json.dumps(payload, ensure_ascii=False)
        )
        data = llm.chat_json(system, user, cfg, temperature=0.2, log=log)

        mapping = {}
        if isinstance(data, dict):
            for item in data.get("translations") or []:
                try:
                    text = str(item["text"]).strip()
                    if text:
                        mapping[int(item["i"])] = text
                except (KeyError, TypeError, ValueError):
                    continue
        if not mapping:
            log("[aviso] ese bloque no se pudo traducir; queda en el idioma original.")

        for offset, segment in enumerate(chunk):
            index = base + offset
            new_segment = dict(segment)
            text = mapping.get(index)
            if text:
                new_segment["original_text"] = segment.get("text", "")
                new_segment["text"] = text
                new_segment["words"] = _redistribute_words(segment, text)
                translated_count += 1
            new_segments.append(new_segment)

    if not translated_count:
        log("[aviso] no se pudo traducir nada; sigo con el idioma original.")
        return transcript

    result = dict(transcript)
    result["segments"] = new_segments
    result["text"] = " ".join(segment["text"] for segment in new_segments).strip()
    result["source_language"] = source
    result["output_language"] = target
    log(f"[ok] traduccion lista: {translated_count}/{len(segments)} segmentos en '{target}'")
    return result


def text_between(transcript, start: float, end: float) -> str:
    if not transcript:
        return ""
    parts = []
    for segment in transcript.get("segments", []):
        seg_start, seg_end = float(segment["start"]), float(segment["end"])
        if seg_end < start or seg_start > end:
            continue
        parts.append(segment.get("text", "").strip())
    return " ".join(parts).strip()


def words_between(transcript, start: float, end: float, segments=None) -> list[dict]:
    """Palabras del clip con tiempos RELATIVOS al clip (no al video original).

    Esquema del editor: {word, start, end, deleted, corrected}. Con `segments`
    (jump-cuts/condensado) los tiempos se remapean a la linea concatenada,
    igual que hacen los subtitulos. `deleted`/`corrected` arrancan en False:
    las fases de edicion los usaran para marcar cambios sobre el texto.
    """
    if not transcript:
        return []
    start, end = float(start), float(end)
    picked: list[tuple[float, float, str]] = []
    if segments:
        # Linea de tiempo continua del video condensado (mismo remapeo que ASS).
        timeline = []
        accumulated = 0.0
        for seg_start, seg_end in segments:
            seg_start, seg_end = float(seg_start), float(seg_end)
            timeline.append((seg_start, seg_end, accumulated))
            accumulated += max(0.0, seg_end - seg_start)
        for segment in transcript.get("segments", []):
            for word in segment.get("words", []) or []:
                word_start, word_end = float(word["start"]), float(word["end"])
                middle = (word_start + word_end) / 2
                for seg_start, seg_end, base in timeline:
                    if not (seg_start <= middle <= seg_end):
                        continue
                    rel_start = base + max(0.0, word_start - seg_start)
                    rel_end = base + max(0.0, min(word_end, seg_end) - seg_start)
                    picked.append((rel_start, rel_end, str(word.get("word", ""))))
                    break
    else:
        for segment in transcript.get("segments", []):
            for word in segment.get("words", []) or []:
                word_start, word_end = float(word["start"]), float(word["end"])
                if word_end < start or word_start > end:
                    continue
                rel_start = max(0.0, word_start - start)
                rel_end = min(end, word_end) - start
                if rel_end <= 0:
                    continue
                picked.append((rel_start, rel_end, str(word.get("word", ""))))
    result = []
    for rel_start, rel_end, text in picked:
        text = text.strip()
        if not text:
            continue
        result.append({
            "word": text,
            "start": round(rel_start, 3),
            "end": round(max(rel_start + 0.02, rel_end), 3),
            "deleted": False,
            "corrected": False,
        })
    return result
