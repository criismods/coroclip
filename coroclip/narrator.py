"""Modo Resumen Narrado Jocoso: guion con IA + voz humanizada (edge-tts).

Devuelve beats con tiempos finales y palabras con timestamps continuos para
subtitles.build_ass(). Si la IA o el TTS fallan, siempre hay respaldo.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import threading
from pathlib import Path

from . import llm, metadata
from .media import probe
from .util import clamp, ensure_dir

CURATED_VOICES = {
    "es": [
        ("es-MX-JorgeNeural", "Jorge - Locutor dinámico"),
        ("es-DO-EmilioNeural", "Emilio - Cercano y expresivo"),
        ("es-CO-GonzaloNeural", "Gonzalo - Narrador intenso"),
        ("es-ES-AlvaroNeural", "Álvaro - Locutor clásico"),
        ("es-MX-DaliaNeural", "Dalia - Voz femenina ágil"),
        ("es-CO-SalomeNeural", "Salomé - Expresiva"),
    ],
    "en": [
        ("en-US-GuyNeural", "Guy - Dynamic narrator"),
        ("en-US-ChristopherNeural", "Christopher - Warm and clear"),
        ("en-GB-RyanNeural", "Ryan - British storyteller"),
        ("en-US-JennyNeural", "Jenny - Friendly and quick"),
    ],
    "pt": [
        ("pt-BR-AntonioNeural", "Antonio - Narrador dinâmico"),
        ("pt-BR-FranciscaNeural", "Francisca - Expressiva"),
        ("pt-PT-DuarteNeural", "Duarte - Locutor clássico"),
    ],
    "fr": [
        ("fr-FR-HenriNeural", "Henri - Narrateur dynamique"),
        ("fr-FR-DeniseNeural", "Denise - Expressive"),
        ("fr-CA-AntoineNeural", "Antoine - Chaleureux"),
    ],
}

STYLES = ("jocoso", "dramatico", "informativo")


def list_voices(language: str = ""):
    """Voces curadas: una lista para un idioma o el mapa completo."""
    if language:
        return [{"id": voice, "name": name} for voice, name in CURATED_VOICES.get(language, [])]
    return {lang: [{"id": v, "name": n} for v, n in voices] for lang, voices in CURATED_VOICES.items()}


def default_voice(language: str, cfg) -> str:
    language = (language or "es").split("-")[0]
    configured = str(cfg.narrator.get(f"voice_{language}", "") or "")
    if configured:
        return configured
    voices = CURATED_VOICES.get(language) or CURATED_VOICES["es"]
    return voices[0][0]


# --------------------------------------------------------------------------
# Guion
# --------------------------------------------------------------------------

def _compressed_transcript(transcript, max_chars: int = 14000) -> str:
    """Transcripcion con marcas de tiempo, muestreada si el video es muy largo."""
    segments = transcript.get("segments", []) or []
    lines = [
        f"[{float(s['start']):.1f} -> {float(s['end']):.1f}] {s.get('text', '').strip()}"
        for s in segments
    ]
    full = "\n".join(lines)
    if len(full) <= max_chars:
        return full

    # Muestreo cronologico conservando inicio, desarrollo y desenlace.
    head = lines[:3]
    tail = lines[-3:]
    middle = lines[3:-3]
    step = max(1, len(middle) // 40)
    sampled = head + middle[::step] + tail
    text = "\n".join(sampled)
    return text[:max_chars]


def _style_instruction(style: str) -> str:
    if style == "dramatico":
        return "tono dramatico e intenso, con pausas para generar tension"
    if style == "informativo":
        return "tono informativo claro y ordenado, sin perder ritmo"
    return (
        "tono de locutor profesional pero JOCOSO, cercano y divertido, con remates "
        "graciosos, ritmo agil y naturalidad humana (nada robotico)"
    )


def _fallback_script(transcript, video_duration, cfg, language, style, target_duration, log):
    """Guion automatico sin IA: 5-6 momentos distribuidos con narracion breve."""
    log("[aviso] guion sin IA: armo un resumen automatico con los momentos clave.")
    segments = transcript.get("segments", []) or []
    text = transcript.get("text", "")
    title = metadata._fallback_title(text)
    beats = []
    duration = max(0.5, float(video_duration or 0.5))
    count = 5 if duration < 30 else 6
    language = (language or "es").split("-")[0]
    intros = {
        "es": "Prestá atención a esto",
        "en": "Watch what happens here",
        "pt": "Olha só o que acontece",
        "fr": "Regardez bien ce qui se passe",
    }
    empty_lines = {
        "es": "Mira lo que pasa aquí, esto no tiene desperdicio.",
        "en": "Look at what happens here; this is worth watching.",
        "pt": "Olha o que acontece aqui; vale a pena assistir.",
        "fr": "Regardez ce qui se passe; ça vaut le détour.",
    }
    for index in range(count):
        center = (index + 0.5) * duration / count
        start = max(0.0, min(duration - 0.5, center - min(2.0, duration / (2 * count))))
        end = min(duration, max(start + 0.5, center + min(2.0, duration / (2 * count))))
        segment = None
        if segments:
            segment = min(
                segments,
                key=lambda item: abs(
                    (float(item.get("start", 0)) + float(item.get("end", item.get("start", 0)))) / 2
                    - center
                ),
            )
        let_play = index == count - 1
        segment_text = str((segment or {}).get("text") or "").strip()
        narration = ""
        if not let_play:
            narration = (
                f"{intros.get(language, intros['es'])}: {segment_text[:110]}"
                if segment_text else empty_lines.get(language, empty_lines["es"])
            )
        beats.append({
            "narration": narration,
            "source_start": round(start, 2),
            "source_end": round(end, 2),
            "let_play": let_play,
        })
    return {
        "title": title,
        "cover_title": metadata._fallback_cover_title(text, "mixto", language),
        "hook": title[:42],
        "summary": f"Resumen narrado: {title}",
        "hashtags": ["#resumen", "#viral", "#parati"],
        "beats": beats,
    }


def build_summary_script(transcript, video_duration, cfg, *, language="es", style="jocoso",
                         custom_prompt="", target_duration=55, log=print) -> dict:
    """Guion cronologico con beats narrados y beats de reaccion (let_play)."""
    if not transcript:
        raise RuntimeError("Necesito la transcripcion para armar el resumen narrado.")
    if not llm.is_available(cfg):
        return _fallback_script(transcript, video_duration, cfg, language, style, target_duration, log)

    language_name = metadata.LANG_NAMES.get(language, language)
    system = (
        "Sos un director creativo y locutor profesional de videos virales. "
        "Respondes SOLO con JSON valido, sin markdown."
    )
    user = (
        f"Quiero un RESUMEN NARRADO de un video de {video_duration:.0f} segundos, "
        f"en {language_name}, con {_style_instruction(style)} y una duracion total aproximada de "
        f"{target_duration} segundos.\n"
        f"Instruccion extra del usuario: {custom_prompt or '(ninguna)'}\n\n"
        "Transcripcion con marcas [inicio -> fin] en segundos:\n"
        f"{_compressed_transcript(transcript)}\n\n"
        "Devolve este JSON:\n"
        "{\n"
        '  "title": "titulo atractivo",\n'
        '  "cover_title": "frase jocosa de 3 a 6 palabras para la portada",\n'
        '  "hook": "frase corta para el inicio",\n'
        '  "summary": "resumen de 1 o 2 frases para publicar",\n'
        '  "hashtags": ["#uno", "#dos"],\n'
        '  "beats": [\n'
        '    {"narration": "texto a narrar", "source_start": 0.0, "source_end": 4.0, "let_play": false}\n'
        "  ]\n"
        "}\n"
        "Reglas: entre 5 y 9 beats cronologicos que cuenten inicio, desarrollo y desenlace; "
        "narracion de 1 o 2 frases cortas con buena puntuacion para pausas naturales; "
        "evita frases roboticas como 'En este video veremos'; "
        "en 1 o 2 beats clave o graciosos usa let_play=true y narration vacia para dejar "
        "sonar el audio original como remate; usa solo tiempos que existan en el video."
    )
    try:
        data = llm.chat_json(system, user, cfg, temperature=0.75, log=log)
    except Exception as exc:  # noqa: BLE001
        log(f"[aviso] no pude generar el guion con IA ({exc}); uso el respaldo automatico.")
        return _fallback_script(transcript, video_duration, cfg, language, style, target_duration, log)
    if not isinstance(data, dict) or not data.get("beats"):
        return _fallback_script(transcript, video_duration, cfg, language, style, target_duration, log)

    beats = []
    for item in data.get("beats") or []:
        if not isinstance(item, dict):
            continue
        try:
            start = clamp(float(item.get("source_start", 0)), 0.0, max(0.0, video_duration - 0.5))
            end = clamp(float(item.get("source_end", start + 3)), start + 0.5, video_duration)
        except (TypeError, ValueError):
            continue
        beats.append({
            "narration": str(item.get("narration") or "").strip(),
            "source_start": round(start, 2),
            "source_end": round(end, 2),
            "let_play": bool(item.get("let_play")),
        })
    beats.sort(key=lambda beat: beat["source_start"])
    beats = beats[:9]
    if len(beats) < 5:
        return _fallback_script(transcript, video_duration, cfg, language, style, target_duration, log)

    # Limita las reacciones a dos y garantiza al menos una.
    let_play_count = 0
    for beat in beats:
        if beat["let_play"]:
            let_play_count += 1
            if let_play_count > 2:
                beat["let_play"] = False
    # Garantiza al menos un beat de reaccion con el audio original al 100%.
    if not any(beat["let_play"] for beat in beats):
        beats[-1]["let_play"] = True
    for beat in beats:
        if beat["let_play"]:
            beat["narration"] = ""

    log(f"[ok] guion con IA: {len(beats)} beats ({sum(1 for b in beats if b['let_play'])} de reaccion)")
    return {
        "title": str(data.get("title") or metadata._fallback_title(transcript.get("text", ""))),
        "cover_title": str(data.get("cover_title") or metadata._fallback_cover_title(
            transcript.get("text", ""), "mixto", language)),
        "hook": str(data.get("hook") or ""),
        "summary": str(data.get("summary") or ""),
        "hashtags": [str(tag) for tag in (data.get("hashtags") or [])],
        "beats": beats,
    }


# --------------------------------------------------------------------------
# Sintesis de voz
# --------------------------------------------------------------------------

def _run_coro(factory):
    """asyncio.run en un hilo limpio (no choca con otros event loops)."""
    result = {}

    def runner():
        try:
            result["value"] = asyncio.run(factory())
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _edge_tts(text: str, audio_path: Path, voice: str, rate: str, pitch: str):
    import edge_tts

    async def synth():
        communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
        boundaries = []
        with open(audio_path, "wb") as fh:
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    fh.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    boundaries.append({
                        "text": str(chunk.get("text", "")),
                        "offset": float(chunk.get("offset", 0)) / 1e7,
                        "duration": float(chunk.get("duration", 0)) / 1e7,
                    })
        return boundaries

    return _run_coro(synth)


def _windows_tts(text: str, audio_path: Path, log) -> bool:
    """Respaldo offline en Windows: System.Speech generando WAV."""
    if os.name != "nt":
        return False
    safe = text.replace("'", "''")
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"$s.SetOutputToWaveFile('{audio_path}'); "
        f"$s.Speak('{safe}'); $s.Dispose();"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True, timeout=240,
        )
        ok = proc.returncode == 0 and audio_path.exists() and audio_path.stat().st_size > 1000
        if ok:
            log("[aviso] use la voz local de Windows (edge-tts no disponible).")
        return ok
    except Exception:  # noqa: BLE001
        return False


def _silence(audio_path: Path, seconds: float, cfg) -> bool:
    from .media import ffmpeg

    proc = subprocess.run([
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=24000",
        "-t", f"{max(0.5, seconds):.2f}", str(audio_path),
    ], capture_output=True)
    return audio_path.exists()


def _even_words(text: str, duration: float) -> list:
    """Palabras repartidas parejo cuando no hay WordBoundary del TTS."""
    words = [word for word in text.split() if word.strip()]
    if not words:
        return []
    step = max(0.08, duration / len(words))
    return [
        {"text": word, "offset": index * step, "duration": step * 0.9}
        for index, word in enumerate(words)
    ]


def beat_duration(beat: dict) -> float:
    """Duracion final del beat en el video montado."""
    if beat.get("audio_duration") and beat.get("narration"):
        return max(float(beat["audio_duration"]) + 0.25, 1.8)
    source_len = float(beat["source_end"]) - float(beat["source_start"])
    return clamp(source_len, 2.0, 5.5)


def synthesize_beats(beats, work_dir, cfg, *, language="es", voice="", rate="", log=print):
    """Genera el audio del locutor y los timestamps continuos de las palabras.

    Devuelve (beats_enriquecidos, palabras_con_tiempos_absolutos).
    """
    work_dir = ensure_dir(Path(work_dir))
    voice = voice or default_voice(language, cfg)
    rate = rate or str(cfg.narrator.get("rate", "+8%"))
    pitch = str(cfg.narrator.get("pitch", "+2Hz"))

    enriched = []
    words = []
    timeline = 0.0

    for index, original in enumerate(beats):
        beat = dict(original)
        text = str(beat.get("narration") or "").strip()
        if text:
            audio_path = work_dir / f"beat_{index:02d}.mp3"
            boundaries = None
            try:
                boundaries = _edge_tts(text, audio_path, voice, rate, pitch)
                log(f"[ok] voz del beat {index + 1} ({voice})")
            except Exception as exc:  # noqa: BLE001
                log(f"[aviso] edge-tts fallo ({exc}); pruebo el respaldo local.")
                audio_path = work_dir / f"beat_{index:02d}.wav"
                if not _windows_tts(text, audio_path, log):
                    estimated = max(1.5, len(text.split()) * 0.42)
                    if _silence(audio_path, estimated, cfg):
                        log("[aviso] sin TTS: uso silencio cronometrado para no frenar el resumen.")
                    else:
                        beat["narration"] = ""
            if beat.get("narration") and audio_path.exists():
                info = probe(audio_path, cfg)
                beat["audio_path"] = str(audio_path)
                beat["audio_duration"] = float(info.duration)
                if not boundaries:
                    boundaries = _even_words(text, float(info.duration))
            else:
                beat["narration"] = ""

        beat["final_duration"] = round(beat_duration(beat), 3)
        beat["timeline_start"] = round(timeline, 3)

        for item in boundaries or []:
            start = timeline + float(item["offset"])
            words.append({
                "start": round(start, 3),
                "end": round(start + max(0.05, float(item["duration"])), 3),
                "text": str(item["text"]),
            })

        enriched.append(beat)
        timeline += beat["final_duration"]

    return enriched, words


def narration_transcript(beats, words, language="es") -> dict:
    """Transcript listo para subtitles.build_ass() con la voz del locutor."""
    total = max((float(b["timeline_start"]) + float(b["final_duration"]) for b in beats), default=0.0)
    text = " ".join(str(b.get("narration") or "").strip() for b in beats if b.get("narration")).strip()
    return {
        "language": language,
        "segments": [{
            "start": 0.0,
            "end": round(total, 3),
            "text": text,
            "words": [
                {"start": w["start"], "end": w["end"], "word": w["text"]} for w in words
            ],
        }],
        "text": text,
    }
