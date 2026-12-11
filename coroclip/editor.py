from __future__ import annotations

import copy
import math
import os
from pathlib import Path

from . import render, subtitles
from .state import State
from .util import read_json, write_json

# CONVENCION DE TIEMPOS (la misma que escribe pipeline.py):
# - metadata.start/end y metadata.segments: segundos ABSOLUTOS del video fuente.
# - metadata.words: segundos RELATIVOS a la linea de tiempo del clip renderizado.
#   Si el clip esta condensado, esa linea es la concatenacion de sus segments.
# Las funciones publicas de bajo nivel compute_kept_segments() y
# remap_words_to_segments() trabajan con palabras en coordenadas ABSOLUTAS.
# _words_to_source_timeline() es el adaptador obligatorio para las words que
# se leen de metadata.json. El mismo `kept_segments` alimenta FFmpeg y el ASS.

EMPTY_EDIT_ERROR = "No puedes eliminar todas las palabras del clip"


def _finite_number(value, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} debe ser un numero")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} debe ser un numero finito")
    return number


def normalize_words(words) -> list[dict]:
    """Valida y normaliza palabras sin cambiar su orden ni su texto corregido.

    Se acepta `text` como alias de `word` para interoperar con subtitles.py.
    `prob`, `score` y `corrected` se conservan cuando existen; `deleted` siempre
    queda como booleano. Los tiempos deben cumplir end >= start >= 0.
    """
    if not isinstance(words, (list, tuple)):
        raise ValueError("La transcripcion debe ser una lista de palabras")
    result = []
    for index, item in enumerate(words):
        if not isinstance(item, dict):
            raise ValueError(f"La palabra {index + 1} no es un objeto valido")
        text = item.get("word", item.get("text"))
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"La palabra {index + 1} necesita texto")
        start = _finite_number(item.get("start"), f"El inicio de la palabra {index + 1}")
        end = _finite_number(item.get("end"), f"El fin de la palabra {index + 1}")
        if start < 0 or end < start:
            raise ValueError(f"Tiempos invalidos en la palabra {index + 1}: debe cumplir fin >= inicio >= 0")
        deleted = item.get("deleted", False)
        if not isinstance(deleted, bool):
            raise ValueError(f"El campo deleted de la palabra {index + 1} debe ser verdadero o falso")
        clean = {
            "word": text.strip(),
            "start": round(start, 6),
            "end": round(end, 6),
            "deleted": deleted,
        }
        for key in ("prob", "score", "corrected"):
            if key in item:
                clean[key] = copy.deepcopy(item[key])
        result.append(clean)
    return result


def _clean_segments(segments) -> list[tuple[float, float]]:
    result = []
    if not isinstance(segments, (list, tuple)):
        return result
    for pair in segments:
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            continue
        try:
            start = _finite_number(pair[0], "El inicio del segmento")
            end = _finite_number(pair[1], "El fin del segmento")
        except ValueError:
            continue
        if start >= 0 and end > start:
            result.append((start, end))
    return sorted(result)


def _base_segments(clip_start: float, clip_end: float, base_segments=None) -> list[tuple[float, float]]:
    start = _finite_number(clip_start, "El inicio del clip")
    end = _finite_number(clip_end, "El fin del clip")
    if start < 0 or end <= start:
        raise ValueError("El rango del clip es invalido")
    base = _clean_segments(base_segments)
    if not base:
        return [(start, end)]
    clipped = []
    for seg_start, seg_end in base:
        seg_start = max(start, seg_start)
        seg_end = min(end, seg_end)
        if seg_end > seg_start:
            clipped.append((seg_start, seg_end))
    if not clipped:
        raise ValueError("Los segmentos del clip estan fuera de su rango original")
    return clipped


def segments_duration(segments) -> float:
    return sum(max(0.0, float(end) - float(start)) for start, end in (segments or []))


def _words_to_source_timeline(words, clip_start: float, clip_end: float,
                              base_segments=None) -> list[dict]:
    """Convierte words relativas al clip a coordenadas absolutas de la fuente.

    Para un clip condensado, cada sub-rango de `base_segments` ocupa en la
    linea relativa la duracion acumulada de los sub-rangos anteriores. Se usa
    el punto medio de cada palabra, igual que transcribe.words_between() y
    subtitles._words_condensed(), para no duplicar palabras en un corte.
    """
    relative = normalize_words(words)
    base = _base_segments(clip_start, clip_end, base_segments)
    timeline = []
    accumulated = 0.0
    for seg_start, seg_end in base:
        duration = seg_end - seg_start
        timeline.append((seg_start, seg_end, accumulated, accumulated + duration))
        accumulated += duration

    converted = []
    for word in relative:
        middle = (word["start"] + word["end"]) / 2.0
        for seg_start, seg_end, rel_start, rel_end in timeline:
            if not (rel_start - 1e-6 <= middle <= rel_end + 1e-6):
                continue
            source_start = seg_start + max(0.0, word["start"] - rel_start)
            source_end = seg_start + min(seg_end - seg_start, word["end"] - rel_start)
            item = dict(word)
            item["start"] = round(max(seg_start, source_start), 6)
            item["end"] = round(max(item["start"], min(seg_end, source_end)), 6)
            converted.append(item)
            break
    if len(converted) != len(relative):
        raise ValueError("Hay palabras con tiempos fuera de la duracion del clip")
    return converted


def compute_kept_segments(words, clip_start, clip_end, *, pad=0.06, merge_gap=0.22,
                          base_segments=None) -> list[tuple[float, float]]:
    """Calcula los sub-rangos fuente que conservan las palabras no eliminadas.

    `words` debe estar en coordenadas del video fuente. Sin deleted=True se
    devuelve intacto el rango original (o `base_segments`): corregir ortografia
    no genera cortes. Con eliminaciones, el padding queda limitado por las
    palabras borradas vecinas y por los bordes del clip/base condensado.
    """
    normalized = normalize_words(words)
    start = _finite_number(clip_start, "El inicio del clip")
    end = _finite_number(clip_end, "El fin del clip")
    original = _base_segments(start, end, base_segments)
    if not any(word["deleted"] for word in normalized):
        # Importante: no reconstruir ni fusionar este camino. Asi una correccion
        # de texto conserva exactamente el video y sus jump-cuts anteriores.
        return original

    pad = max(0.0, _finite_number(pad, "El padding"))
    merge_gap = max(0.0, _finite_number(merge_gap, "La union de segmentos"))
    ordered = sorted(enumerate(normalized), key=lambda pair: (pair[1]["start"], pair[1]["end"], pair[0]))
    if not any(not word["deleted"] for _, word in ordered):
        raise ValueError(EMPTY_EDIT_ERROR)

    def base_index_for(word) -> int | None:
        middle = (word["start"] + word["end"]) / 2.0
        for index, (seg_start, seg_end) in enumerate(original):
            if seg_start - 1e-6 <= middle <= seg_end + 1e-6:
                return index
        return None

    base_indices = [base_index_for(word) for _, word in ordered]
    intervals = []
    for position, (original_index, word) in enumerate(ordered):
        if word["deleted"]:
            continue
        base_index = base_indices[position]
        if base_index is None:
            continue
        base_start, base_end = original[base_index]
        left = max(start, base_start, word["start"] - pad)
        right = min(end, base_end, word["end"] + pad)

        # El respiro nunca se come una palabra eliminada vecina del mismo tramo.
        for previous in range(position - 1, -1, -1):
            candidate = ordered[previous][1]
            if not candidate["deleted"]:
                continue
            if base_indices[previous] == base_index and candidate["end"] <= word["start"] + 1e-6:
                left = max(left, candidate["end"])
                break
        for following in range(position + 1, len(ordered)):
            candidate = ordered[following][1]
            if not candidate["deleted"]:
                continue
            if base_indices[following] == base_index and candidate["start"] >= word["end"] - 1e-6:
                right = min(right, candidate["start"])
                break
        if right <= left:
            continue
        intervals.append({
            "start": left, "end": right, "base": base_index,
            "first": position, "last": position, "source_index": original_index,
        })

    merged = []
    for interval in intervals:
        if merged:
            previous = merged[-1]
            gap = interval["start"] - previous["end"]
            between = ordered[previous["last"] + 1:interval["first"]]
            deleted_between = any(word["deleted"] for _, word in between)
            if (previous["base"] == interval["base"] and not deleted_between
                    and gap < merge_gap + 1e-9):
                previous["end"] = max(previous["end"], interval["end"])
                previous["last"] = interval["last"]
                continue
        merged.append(interval)

    kept = [(round(item["start"], 3), round(item["end"], 3)) for item in merged]
    kept = [(seg_start, seg_end) for seg_start, seg_end in kept if seg_end > seg_start]
    if not kept or segments_duration(kept) + 1e-9 < 1.0:
        raise ValueError(EMPTY_EDIT_ERROR)
    return kept


def remap_words_to_segments(words, kept_segments) -> list[dict]:
    """Remapea words absolutas a la linea continua de `kept_segments`.

    Las eliminadas y las que quedaron fuera de los cortes se omiten. El resultado
    es directamente el formato relativo que se guarda en metadata.words y el que
    se entrega a subtitles.build_ass(), evitando dos calculos de tiempo distintos.
    """
    normalized = normalize_words(words)
    timeline = []
    accumulated = 0.0
    for seg_start, seg_end in _clean_segments(kept_segments):
        timeline.append((seg_start, seg_end, accumulated))
        accumulated += seg_end - seg_start

    remapped = []
    for word in normalized:
        if word["deleted"]:
            continue
        middle = (word["start"] + word["end"]) / 2.0
        for seg_start, seg_end, base in timeline:
            if not (seg_start - 1e-6 <= middle <= seg_end + 1e-6):
                continue
            start = base + max(0.0, word["start"] - seg_start)
            end = base + max(0.0, min(word["end"], seg_end) - seg_start)
            item = {
                "word": word["word"],
                "start": round(max(0.0, start), 3),
                "end": round(max(start + 0.02, end), 3),
                "deleted": False,
            }
            for key in ("prob", "score", "corrected"):
                if key in word:
                    item[key] = copy.deepcopy(word[key])
            remapped.append(item)
            break
    return remapped


def _canonical_segments(kept, clip_start: float, clip_end: float) -> list[list[float]]:
    segments = [[round(float(start), 3), round(float(end), 3)] for start, end in kept]
    if len(segments) == 1:
        start, end = segments[0]
        if abs(start - float(clip_start)) <= 0.001 and abs(end - float(clip_end)) <= 0.001:
            return []
    return segments


def _commit_outputs(tmp_video: Path, video_path: Path, tmp_ass: Path, ass_path: Path) -> None:
    """Reemplazo atomico; si falla el video, restaura tambien el ASS previo."""
    had_ass = ass_path.exists()
    previous_ass = ass_path.read_bytes() if had_ass else None
    ass_replaced = False
    if tmp_ass.exists():
        os.replace(tmp_ass, ass_path)
        ass_replaced = True
    try:
        os.replace(tmp_video, video_path)
    except Exception:
        if ass_replaced:
            try:
                if had_ass:
                    rollback = ass_path.with_name(ass_path.name + ".rollback.tmp")
                    rollback.write_bytes(previous_ass or b"")
                    os.replace(rollback, ass_path)
                else:
                    ass_path.unlink(missing_ok=True)
            except OSError:
                # El video viejo sigue intacto; el error original conserva prioridad.
                pass
        raise


def rerender_clip(clip_id, cfg, *, subtitle_style=None, stop_event=None, log=print) -> dict:
    """Re-renderiza desde la fuente con corte por texto y reemplazo atomico."""
    # Import diferido: clips.py usa las funciones de tiempo de este modulo.
    from .clips import (
        _ensure_original_snapshot,
        _source_path,
        _store_words,
        _transcript_context,
        load_clip,
    )

    context = _transcript_context(cfg, str(clip_id))
    raw = context["raw"]
    words = context["words"]
    if not words:
        raise ValueError("Este clip no tiene transcripcion palabra por palabra; no se puede re-renderizar desde texto.")
    source = _source_path(context["clip"], raw, cfg)
    if not source or not source.is_file():
        detail = f": {source}" if source else "."
        raise FileNotFoundError(f"No se encontro el video fuente original{detail}")

    if stop_event is not None and stop_event.is_set():
        raise RuntimeError("Trabajo detenido por el usuario.")

    style = str(subtitle_style or raw.get("subtitle_style") or cfg.render.get("subtitle_style", "pop")).lower()
    if style not in subtitles.SUBTITLE_STYLES:
        raise ValueError(f"Estilo de subtitulo desconocido: {style}")

    clip_start, clip_end = context["clip_start"], context["clip_end"]
    base_segments = context["base_segments"]
    source_words = _words_to_source_timeline(words, clip_start, clip_end, base_segments)
    kept = compute_kept_segments(
        source_words, clip_start, clip_end, base_segments=base_segments,
    )
    remapped = remap_words_to_segments(source_words, kept)
    if not remapped:
        raise ValueError(EMPTY_EDIT_ERROR)
    duration = segments_duration(kept)

    render_cfg = copy.deepcopy(cfg)
    render_cfg.render["subtitle_style"] = style
    folder = context["folder"]
    video_path = Path(context["clip"]["path"])
    tmp_video = video_path.with_name(f"{video_path.stem}.rerender.tmp.mp4")
    ass_path = folder / "subtitles.ass"
    tmp_ass = folder / "subtitles.rerender.tmp.ass"
    tmp_video.unlink(missing_ok=True)
    tmp_ass.unlink(missing_ok=True)

    try:
        transcript = {"segments": [{"words": remapped}]}
        subtitles.build_ass(transcript, tmp_ass, render_cfg, limit=duration, log=log)
        hook_text = str(raw.get("hook") or "") if render_cfg.render.get("hook") else ""
        render.render_clip(
            source, clip_start, clip_end, tmp_video, render_cfg,
            ass_path=tmp_ass if tmp_ass.exists() else None,
            hook_text=hook_text,
            segments=kept,
            stop_event=stop_event,
            log=log,
        )
        if stop_event is not None and stop_event.is_set():
            raise RuntimeError("Trabajo detenido por el usuario.")
        if not tmp_video.is_file() or tmp_video.stat().st_size <= 0:
            raise RuntimeError("FFmpeg termino sin generar un video valido; el clip original no fue modificado.")
        _commit_outputs(tmp_video, video_path, tmp_ass, ass_path)
    finally:
        # Nunca dejar un temporal que pueda confundirse con un render exitoso.
        tmp_video.unlink(missing_ok=True)
        tmp_ass.unlink(missing_ok=True)
        ass_path.with_name(ass_path.name + ".rollback.tmp").unlink(missing_ok=True)

    _ensure_original_snapshot(
        raw, words, raw.get("segments") or [], context["duration"],
    )
    _store_words(raw, folder, remapped)
    raw["segments"] = _canonical_segments(kept, clip_start, clip_end)
    raw["duration"] = round(duration, 3)
    raw["render_duration"] = round(duration, 3)
    raw["transcript"] = " ".join(word["word"] for word in remapped).strip()
    raw["edited"] = True
    raw["subtitle_style"] = style
    write_json(folder / "metadata.json", raw)

    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        state.update_clip(
            context["clip"]["id"], duration=duration, transcript=raw["transcript"],
            edited=True, subtitle_style=style,
        )
    finally:
        state.close()
    log(f"[ok] clip re-renderizado desde el texto ({duration:.2f}s): {video_path}")
    return load_clip(cfg, context["clip"]["id"])
