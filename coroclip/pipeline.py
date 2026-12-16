from __future__ import annotations

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from . import analyze, cover as cover_module, metadata, narrator, render, subtitles, transcribe, vision
from .media import probe
from .publish import publish_clip
from .state import State
from .util import clamp, ensure_dir, slugify, write_json


def _notify_clip(on_clip, clip: dict, log=print):
    """Avisa que un clip ya esta guardado y publicado. Nunca rompe el flujo."""
    if on_clip is None:
        return
    try:
        on_clip(dict(clip))
    except Exception as exc:  # noqa: BLE001 - el observador es opcional
        log(f"[aviso] el reporte de clips en vivo fallo: {exc}")


def voiceless_window(transcript) -> bool:
    """True si la ventana no tiene voz util: 0 palabras y confianza de idioma < 0.5.

    Sin transcripcion (Whisper no instalado o habla desactivada) devuelve
    False: no se puede juzgar y el flujo sigue como siempre.
    """
    if not transcript:
        return False
    segments = transcript.get("segments") or []
    words = sum(len(segment.get("words") or []) for segment in segments)
    if not words:
        # Sin marcas por palabra: se cuenta el texto de los segmentos.
        words = sum(len(str(segment.get("text") or "").split()) for segment in segments)
    if words:
        return False
    try:
        probability = float(transcript.get("language_probability") or 0.0)
    except (TypeError, ValueError):
        probability = 0.0
    return probability < 0.5


def _attach_words(payload: dict, folder: Path, words: list) -> None:
    """Guarda las palabras del clip con tiempos relativos al clip.

    Mas de 200 palabras van a words.json para mantener metadata.json liviano
    (la GUI lo lee entero al listar clips); si no, quedan inline en el JSON.
    """
    if len(words) > 200:
        write_json(Path(folder) / "words.json", words)
        payload["words_file"] = "words.json"
    else:
        payload["words"] = words


def process_video(
    source: Path,
    cfg,
    *,
    mode: str | None = None,
    platforms: list | None = None,
    max_clips: int | None = None,
    target: float | None = None,
    layout: str | None = None,
    subtitles_on: bool | None = None,
    hook: bool | None = None,
    stop_event=None,
    on_clip=None,
    log=print,
) -> list:
    source = Path(source).resolve()
    if not source.exists():
        raise FileNotFoundError(f"No existe el archivo: {source}")

    if max_clips:
        cfg.analysis["max_clips"] = int(max_clips)
    if target:
        cfg.analysis["target"] = float(target)
    if layout:
        cfg.render["layout"] = str(layout)
    if subtitles_on is not None:
        cfg.render["subtitles"] = bool(subtitles_on)
    if hook is not None:
        cfg.render["hook"] = bool(hook)

    log(f"\n=== {source.name} ===")
    info = probe(source, cfg)
    log(f"[ok] {info.width}x{info.height} @ {info.fps:.1f}fps, {info.duration:.1f}s, audio={info.has_audio}")

    transcript = None
    if info.has_audio and (cfg.render.get("subtitles", True) or cfg.analysis.get("speech", True)):
        transcript = transcribe.transcribe(source, cfg, log=log, stop_event=stop_event)
    elif not info.has_audio:
        log("[aviso] el video no tiene audio: detecto momentos por cambios de escena.")

    if stop_event is not None and stop_event.is_set():
        log("[..] detenido por el usuario.")
        return []
    source_language = str((transcript or {}).get("language") or cfg.general.get("language", "auto"))
    output_lang = str(cfg.general.get("output_language", "original") or "original").lower()
    if transcript and output_lang not in ("", "original", "auto"):
        transcript = transcribe.translate_transcript(transcript, output_lang, cfg, log=log)
    effective_language = metadata.output_language(cfg, source_language)
    if transcript:
        probability = (transcript or {}).get("language_probability")
        detail = f" (confianza {probability})" if probability else ""
        log(f"[ok] idioma del audio: {source_language}{detail} | idioma de salida: {effective_language}")

    log("[..] buscando momentos virales (audio + escenas)...")
    candidates = analyze.find_candidates(source, cfg, transcript, info.duration, log=log)
    if not candidates:
        log("[x] no encontre momentos con suficiente senal. Proba con otro video o subi --clips.")
        return []
    log(f"[ok] {len(candidates)} candidatos:")
    for candidate in candidates:
        log(f"     {candidate}  ({analyze.describe(candidate)})")

    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    produced = []

    try:
        for index, candidate in enumerate(candidates, start=1):
            if stop_event is not None and stop_event.is_set():
                log(f"\n[..] detenido por el usuario: {len(produced)} clip(s) listos, no genero mas.")
                break

            clip_text = transcribe.text_between(transcript, candidate.start, candidate.end)
            segments = list(getattr(candidate, "segments", None) or [])

            # Vision IA (opcional): solo sobre candidatos ya seleccionados,
            # justo antes de metadatos/portada. Sin vision o sin proveedor,
            # visual queda None y el flujo sigue exactamente igual.
            visual = None
            if cfg.analysis.get("vision_enabled", False):
                visual = vision.analyze_clip_visuals(
                    source, candidate.start, candidate.end, clip_text, cfg,
                    segments=segments or None, log=log,
                )
            visual_context = ""
            if visual:
                visual_context = " ".join(
                    part for part in (visual.get("scene_summary", ""), visual.get("visual_hook", ""))
                    if part
                )
                log(f"[vision] {visual.get('scene_summary', '')[:90]} "
                    f"(visual_score={visual.get('visual_score')})")

            meta = metadata.build_metadata(
                clip_text, cfg, source_name=source.name,
                editorial_preset=str(cfg.analysis.get("editorial_preset", "mixto")),
                language=effective_language,
                visual_context=visual_context,
            )
            reason = str(getattr(candidate, "reason", "") or "")
            if reason and not meta.get("summary"):
                # El motivo editorial sirve como resumen si no hay uno mejor.
                meta["summary"] = reason

            # Score final: el visual_score se combina suave segun vision_weight.
            score = float(candidate.score)
            if visual:
                try:
                    weight = clamp(float(cfg.analysis.get("vision_weight", 0.20)), 0.0, 1.0)
                except (TypeError, ValueError):
                    weight = 0.20
                score = clamp(score * (1.0 - weight) + float(visual["visual_score"]) * weight, 0.0, 1.0)

            clip_id = f"{stamp}_{slugify(meta['title'], 36)}_{index:02d}"
            folder = ensure_dir(Path(cfg.out) / "clips" / clip_id)
            video_path = folder / "video.mp4"

            ass_path = None
            if cfg.render.get("subtitles", True) and transcript:
                ass_path = subtitles.build_ass(
                    transcript,
                    folder / "subtitles.ass",
                    cfg,
                    offset=candidate.start,
                    limit=candidate.duration,
                    segments=segments or None,
                    log=log,
                )

            hook_text = meta["hook"] if cfg.render.get("hook") else ""
            log(f"\n[{index}/{len(candidates)}] {meta['title']}")
            render.render_clip(
                source, candidate.start, candidate.end, video_path, cfg,
                ass_path=ass_path, hook_text=hook_text, segments=segments or None, log=log,
            )
            cover_status = {}
            cover = cover_module.generate_cover(
                source, candidate.start, candidate.end, folder / "portada.jpg", cfg,
                cover_title=meta.get("cover_title", ""),
                layout=str(cfg.render.get("layout", "auto")),
                segments=segments or None,
                preferred_timestamp=visual["best_frame_time"] if visual else None,
                title=meta.get("title", ""),
                summary=meta.get("summary", ""),
                editorial_preset=str(cfg.analysis.get("editorial_preset", "mixto")),
                visual_context=visual_context,
                transcript_excerpt=" ".join(str(clip_text or "").split())[:400],
                log=log,
                ai_status=cover_status,
            )
            payload = metadata.clip_metadata_payload(
                meta,
                start=candidate.start,
                end=candidate.end,
                score=score,
                source=source.name,
                clip_id=clip_id,
            )
            payload["reason"] = reason
            payload["source_language"] = source_language
            payload["output_language"] = effective_language
            payload["segments"] = segments
            if cover_status.get("cover_ai_prompt"):
                payload["cover_ai_prompt"] = cover_status["cover_ai_prompt"]
            if visual:
                payload["visual_context"] = visual_context
                payload["visual_score"] = visual["visual_score"]
            if segments:
                payload["render_duration"] = analyze.segments_duration(segments)
            # Palabras con timestamps relativos al clip (incluye condensados:
            # con segments se remapean a la linea de tiempo concatenada).
            _attach_words(payload, folder, transcribe.words_between(
                transcript, candidate.start, candidate.end, segments=segments or None,
            ))
            breakdown = analyze.viral_breakdown(getattr(candidate, "reasons", {}) or {})
            if breakdown:
                if visual:
                    breakdown["visual"] = visual["visual_score"]
                payload["viral_breakdown"] = breakdown
            write_json(folder / "metadata.json", payload)

            clip = {
                "id": clip_id,
                "path": str(video_path),
                "cover": str(cover),
                "ass": str(ass_path) if ass_path else "",
                "title": meta["title"],
                "cover_title": meta.get("cover_title", ""),
                "hook": meta["hook"],
                "summary": meta.get("summary", ""),
                "reason": reason,
                "segments": segments,
                "caption": meta["caption"],
                "hashtags": meta["hashtags"],
                "start": candidate.start,
                "end": candidate.end,
                "score": score,
                "source": str(source),
                "folder": str(folder),
            }
            if visual:
                # El feed en vivo (_clip_summary) tambien recibe el contexto visual.
                clip["visual_context"] = visual_context
                clip["visual_score"] = visual["visual_score"]
            state.add_clip(
                clip_id, source, candidate.start, candidate.end, score,
                video_path, cover, meta["title"], meta["caption"],
                summary=meta.get("summary", ""), hashtags=meta.get("hashtags", []),
            )
            log(f"[ok] clip: {video_path}")

            publish_clip(clip, cfg, platforms=platforms, mode=mode, state=state, log=log)
            produced.append(clip)
            # Reporte en tiempo real: este clip ya esta listo y publicado.
            _notify_clip(on_clip, clip, log=log)
    finally:
        state.close()

    log(f"\n[ok] listo: {len(produced)} clips en {Path(cfg.out) / 'clips'}")
    return produced


# --------------------------------------------------------------------------
# Modo Resumen Narrado Jocoso
# --------------------------------------------------------------------------

def process_summary(source, cfg, *, mode=None, platforms=None, target_duration=None, style=None,
                    voice=None, prompt="", layout=None, subtitles_on=None, hook=None,
                    stop_event=None, on_clip=None, log=print) -> list[dict]:
    """Convierte un video largo en un resumen vertical narrado por un locutor."""
    if stop_event is not None and stop_event.is_set():
        return []

    source = Path(source).resolve()
    if not source.exists():
        raise FileNotFoundError(f"No existe el archivo: {source}")

    if target_duration is not None:
        cfg.narrator["target_duration"] = float(target_duration)
    if style:
        cfg.narrator["style"] = str(style)
    if layout:
        cfg.render["layout"] = str(layout)
    if subtitles_on is not None:
        cfg.render["subtitles"] = bool(subtitles_on)
    if hook is not None:
        cfg.render["hook"] = bool(hook)

    log(f"\n=== Resumen narrado de {source.name} ===")
    info = probe(source, cfg)
    transcript = transcribe.transcribe(source, cfg, log=log, stop_event=stop_event) if info.has_audio else None
    if stop_event is not None and stop_event.is_set():
        log("[..] detenido por el usuario.")
        return []
    if not transcript:
        raise RuntimeError("Necesito audio con transcripcion para armar el resumen narrado.")

    source_language = str(transcript.get("language") or cfg.general.get("language", "auto"))
    output_lang = str(cfg.general.get("output_language", "original") or "original").lower()
    if output_lang not in ("", "original", "auto"):
        transcript = transcribe.translate_transcript(transcript, output_lang, cfg, log=log)
    eff_lang = metadata.output_language(cfg, source_language)
    eff_style = str(cfg.narrator.get("style", "jocoso") or "jocoso")
    eff_target = float(cfg.narrator.get("target_duration", 55) or 55)
    eff_voice = str(voice or narrator.default_voice(eff_lang, cfg))

    if stop_event is not None and stop_event.is_set():
        log("[..] detenido antes de generar el guion.")
        return []

    script = narrator.build_summary_script(
        transcript, info.duration, cfg,
        language=eff_lang,
        style=eff_style,
        custom_prompt=prompt,
        target_duration=eff_target,
        log=log,
    )
    if stop_event is not None and stop_event.is_set():
        log("[..] detenido antes de sintetizar la voz.")
        return []

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    clip_id = f"{stamp}_resumen_{slugify(script['title'], 30)}"
    folder = ensure_dir(Path(cfg.out) / "clips" / clip_id)
    video_path = folder / "video.mp4"
    hook_text = str(script.get("hook") or "") if cfg.render.get("hook") else ""

    # El render necesita los audios hasta terminar; el directorio temporal se
    # elimina incluso si falla la síntesis, los subtítulos o ffmpeg.
    with TemporaryDirectory(prefix="coroclip-summary-audio-") as temp_audio_dir:
        beats, narrator_words = narrator.synthesize_beats(
            script["beats"], temp_audio_dir, cfg,
            language=eff_lang, voice=eff_voice, log=log,
        )
        # Palabras del locutor: sus tiempos ya son relativos al video final.
        summary_words = [
            {
                "word": str(word.get("word") or word.get("text") or "").strip(),
                "start": round(float(word["start"]), 3),
                "end": round(float(word["end"]), 3),
                "deleted": False,
                "corrected": False,
            }
            for word in (narrator_words or [])
            if str(word.get("word") or word.get("text") or "").strip()
        ]

        ass_path = None
        if cfg.render.get("subtitles", True) and narrator_words:
            subtitle_words = [
                {
                    "start": float(word["start"]),
                    "end": float(word["end"]),
                    "word": str(word.get("word") or word.get("text") or ""),
                }
                for word in narrator_words
            ]
            narration = {"segments": [{"words": subtitle_words}]}
            ass_path = subtitles.build_ass(narration, folder / "subtitles.ass", cfg, log=log)

        render.render_narrated_summary(
            source, beats, video_path, cfg,
            ass_path=ass_path, hook_text=hook_text, log=log,
        )

    cover = cover_module.generate_cover(
        source, beats[0]["source_start"], beats[-1]["source_end"], folder / "portada.jpg", cfg,
        cover_title=script["cover_title"],
        layout=str(cfg.render.get("layout", "auto")),
        title=script.get("title", ""),
        summary=script.get("summary", ""),
        editorial_preset=str(cfg.analysis.get("editorial_preset", "mixto")),
        visual_context="",
        transcript_excerpt=" ".join(str(transcribe.text_between(
            transcript, beats[0]["source_start"], beats[-1]["source_end"],
        ) or "").split())[:400],
        log=log,
    )

    total_duration = sum(float(beat["final_duration"]) for beat in beats)
    tags = [str(tag) for tag in (script.get("hashtags") or [])]
    caption = (script.get("summary") or script["title"]) + "\n\n" + " ".join(tags)
    payload = metadata.clip_metadata_payload(
        {
            "title": script["title"],
            "hook": script.get("hook", ""),
            "summary": script.get("summary", ""),
            "cover_title": script.get("cover_title", ""),
            "caption": caption.strip(),
            "hashtags": tags,
        },
        start=0.0, end=total_duration, score=1.0, source=source.name, clip_id=clip_id,
    )
    payload["kind"] = "summary"
    payload["narrator_voice"] = eff_voice
    payload["narrator_style"] = eff_style
    payload["source_language"] = source_language
    payload["output_language"] = eff_lang
    payload["beats"] = [
        {
            "narration": beat.get("narration", ""),
            "source_start": beat["source_start"],
            "source_end": beat["source_end"],
            "let_play": beat["let_play"],
            "final_duration": beat["final_duration"],
            "timeline_start": beat["timeline_start"],
        }
        for beat in beats
    ]
    _attach_words(payload, folder, summary_words)
    write_json(folder / "metadata.json", payload)

    clip = {
        "id": clip_id,
        "path": str(video_path),
        "cover": str(cover),
        "ass": str(ass_path) if ass_path else "",
        "title": script["title"],
        "cover_title": script.get("cover_title", ""),
        "hook": script.get("hook", ""),
        "summary": script.get("summary", ""),
        "caption": caption.strip(),
        "hashtags": tags,
        "start": 0.0,
        "end": total_duration,
        "score": 1.0,
        "source": str(source),
        "folder": str(folder),
        "kind": "summary",
    }

    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        state.add_clip(
            clip_id, source, 0.0, total_duration, 1.0, video_path, cover,
            script["title"], caption.strip(),
            summary=script.get("summary", ""), hashtags=tags,
        )
        publish_clip(clip, cfg, platforms=platforms, mode=mode, state=state, log=log)
        _notify_clip(on_clip, clip, log=log)
    finally:
        state.close()

    log(f"[ok] resumen narrado listo ({total_duration:.1f}s): {video_path}")
    return [clip]
