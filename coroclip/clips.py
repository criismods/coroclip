from __future__ import annotations

import copy
import re
import shutil
from pathlib import Path

from .editor import (
    EMPTY_EDIT_ERROR,
    _base_segments,
    _words_to_source_timeline,
    compute_kept_segments,
    normalize_words,
    segments_duration,
)
from .metadata import normalize_metadata
from .state import State
from .util import read_json, rebase_under_home, write_json


def _rebase(value, cfg) -> str:
    """Ruta vieja de la carpeta renombrada -> ruta actual, solo si existe.

    Red de seguridad en runtime ademas de la migracion de state.py: si la base
    todavia guarda la raiz vieja, se devuelve la ruta equivalente bajo cfg.home
    unicamente cuando el archivo esta ahi. Si no, se deja el valor original.
    """
    candidate = rebase_under_home(value, getattr(cfg, "home", None))
    return str(candidate) if candidate is not None else str(value or "")


def _payload(row: dict, cfg=None) -> dict:
    path = _rebase(row["path"], cfg)
    folder = Path(path).parent
    meta = normalize_metadata(read_json(folder / "metadata.json", {}) or {})
    ass_path = folder / "subtitles.ass"
    start = float(row.get("start") or meta["start"] or 0)
    end = float(row.get("end") or meta["end"] or 0)
    title = row.get("title") or meta["title"] or ""
    hashtags = normalize_metadata({"hashtags": row.get("hashtags")})["hashtags"]
    if not hashtags:
        hashtags = meta["hashtags"]
    return {
        "id": row["id"],
        "path": path,
        "cover": _rebase(row.get("cover"), cfg),
        "ass": str(ass_path) if ass_path.exists() else "",
        "title": title,
        "cover_title": meta.get("cover_title", ""),
        "hook": meta["hook"],
        "summary": (row.get("summary") or meta["summary"] or "").strip(),
        "caption": row.get("caption") or meta["caption"] or title,
        "hashtags": hashtags,
        "start": start,
        "end": end,
        "duration": float(
            meta.get("render_duration") or meta.get("duration")
            or row.get("duration") or max(0.0, end - start)
        ),
        "score": float(row.get("score") or meta["score"] or 0),
        "source": _rebase(row.get("source"), cfg) or meta["source"] or "",
        "folder": str(folder),
        "created": row.get("created") or "",
        "transcript": str(meta.get("transcript") or ""),
        "segments": copy.deepcopy(meta.get("segments") or []),
        "edited": bool(meta.get("edited", row.get("edited", False))),
        "subtitle_style": str(meta.get("subtitle_style") or row.get("subtitle_style") or ""),
        # Vision IA: campos opcionales; clips viejos devuelven "" y None.
        "visual_context": meta.get("visual_context", ""),
        "visual_score": meta.get("visual_score"),
    }


def load_clip(cfg, ref: str) -> dict | None:
    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        row = state.get_clip(ref)
    finally:
        state.close()
    return _payload(row, cfg) if row else None


def _read_word_list(folder: Path, meta: dict) -> list:
    """Lee words inline o words.json sin permitir rutas fuera del clip."""
    if isinstance(meta.get("words"), list):
        return meta["words"]
    name = str(meta.get("words_file") or "").strip()
    if not name:
        return []
    candidate = (folder / name).resolve()
    root = folder.resolve()
    if candidate != root and root in candidate.parents and candidate.is_file():
        data = read_json(candidate, [])
        return data if isinstance(data, list) else []
    return []


def _source_path(clip: dict, raw: dict, cfg) -> Path | None:
    """Resuelve la fuente absoluta, incluidas rutas viejas y nombres relativos."""
    value = str(clip.get("source") or raw.get("source") or raw.get("origen") or "").strip()
    if not value:
        return None
    rebased = _rebase(value, cfg)
    source = Path(rebased).expanduser()
    if source.is_absolute():
        return source
    candidates = [
        source,
        Path(cfg.home) / source,
        Path(cfg.data) / "downloads" / source,
        Path(cfg.data) / "live" / source,
        Path(cfg.out) / source,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return (Path(cfg.home) / source).resolve()


def _transcript_context(cfg, clip_id: str) -> dict:
    """Carga una unica vez clip, metadata, words y coordenadas de tiempo."""
    clip = load_clip(cfg, str(clip_id))
    if not clip:
        raise LookupError(f"No encontre el clip '{clip_id}'.")
    folder = Path(clip["folder"])
    raw = read_json(folder / "metadata.json", {}) or {}
    meta = normalize_metadata(raw)
    words = normalize_words(_read_word_list(folder, meta))
    clip_start = float(clip.get("start") or meta.get("start") or 0.0)
    clip_end = float(clip.get("end") or meta.get("end") or 0.0)
    stored_segments = copy.deepcopy(meta.get("segments") or [])
    base_segments = _base_segments(clip_start, clip_end, stored_segments)
    try:
        duration = float(
            meta.get("render_duration") or meta.get("duration")
            or clip.get("duration") or segments_duration(base_segments)
        )
    except (TypeError, ValueError):
        duration = segments_duration(base_segments)
    return {
        "clip": clip,
        "raw": raw,
        "folder": folder,
        "words": words,
        "clip_start": clip_start,
        "clip_end": clip_end,
        "stored_segments": stored_segments,
        "base_segments": base_segments,
        "duration": max(0.0, duration),
    }


def _ensure_original_snapshot(raw: dict, words: list, segments, duration: float) -> None:
    """Crea el snapshot una sola vez; las ediciones siguientes nunca lo pisan."""
    if not isinstance(raw.get("original_words"), list):
        raw["original_words"] = copy.deepcopy(words)
    if not isinstance(raw.get("original_segments"), list):
        raw["original_segments"] = copy.deepcopy(list(segments or []))
    if raw.get("original_duration") in (None, ""):
        raw["original_duration"] = round(max(0.0, float(duration)), 3)


def _store_words(raw: dict, folder: Path, words: list) -> None:
    """Mantiene la convencion del pipeline: >200 palabras van a words.json."""
    clean = copy.deepcopy(words)
    if len(clean) > 200:
        write_json(folder / "words.json", clean)
        raw["words_file"] = "words.json"
        raw.pop("words", None)
    else:
        raw["words"] = clean
        raw.pop("words_file", None)


def _sync_transcript_state(cfg, clip_id: str, raw: dict, duration: float) -> None:
    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        state.update_clip(
            clip_id,
            duration=duration,
            transcript=str(raw.get("transcript") or ""),
            edited=bool(raw.get("edited", False)),
            subtitle_style=str(raw.get("subtitle_style") or ""),
        )
    finally:
        state.close()


def get_clip_transcript(clip_id, cfg) -> dict:
    """Estado del editor, duracion estimada y motivo de bloqueo si corresponde."""
    context = _transcript_context(cfg, str(clip_id))
    raw, words = context["raw"], context["words"]
    original_words = raw.get("original_words")
    has_original = isinstance(original_words, list) and bool(original_words)
    original_duration = float(raw.get("original_duration") or context["duration"])

    blocked = ""
    estimated = context["duration"]
    if not words:
        blocked = "Este clip no tiene transcripcion palabra por palabra; no se puede re-renderizar desde texto."
        estimated = 0.0
    else:
        try:
            source_words = _words_to_source_timeline(
                words, context["clip_start"], context["clip_end"], context["base_segments"],
            )
            kept = compute_kept_segments(
                source_words, context["clip_start"], context["clip_end"],
                base_segments=context["base_segments"],
            )
            estimated = segments_duration(kept)
        except ValueError as exc:
            blocked = str(exc)
            estimated = 0.0

    source = _source_path(context["clip"], raw, cfg)
    if not blocked and (source is None or not source.is_file()):
        blocked = (
            f"No se encontro el video fuente original: {source}"
            if source is not None else "No se conoce el video fuente original de este clip."
        )
    style = str(raw.get("subtitle_style") or cfg.render.get("subtitle_style", "pop"))
    return {
        "clip_id": context["clip"]["id"],
        "words": copy.deepcopy(words),
        "has_original": has_original,
        "edited": bool(raw.get("edited", False)),
        "can_rerender": not blocked,
        "rerender_blocked_reason": blocked,
        "original_duration": round(original_duration, 3),
        "estimated_duration": round(max(0.0, estimated), 3),
        "subtitle_style": style,
    }


def save_clip_transcript(clip_id, words, cfg) -> dict:
    """Valida y guarda texto/marcas de borrado sin tocar todavia el video."""
    context = _transcript_context(cfg, str(clip_id))
    normalized = normalize_words(words)
    if not normalized or all(word["deleted"] for word in normalized):
        raise ValueError(EMPTY_EDIT_ERROR)

    # Validar los cortes antes de crear el snapshot o escribir nada: una
    # peticion invalida (HTTP 400) no debe alterar el historial original.
    source_words = _words_to_source_timeline(
        normalized, context["clip_start"], context["clip_end"], context["base_segments"],
    )
    compute_kept_segments(
        source_words, context["clip_start"], context["clip_end"],
        base_segments=context["base_segments"],
    )

    raw = context["raw"]
    previous = context["words"]
    for index, word in enumerate(normalized):
        changed = index < len(previous) and word["word"] != previous[index]["word"]
        word["corrected"] = bool(word.get("corrected", False) or changed)
    _ensure_original_snapshot(
        raw, previous, context["stored_segments"], context["duration"],
    )
    _store_words(raw, context["folder"], normalized)
    raw["transcript"] = " ".join(word["word"] for word in normalized if not word["deleted"]).strip()
    write_json(context["folder"] / "metadata.json", raw)
    _sync_transcript_state(cfg, context["clip"]["id"], raw, context["duration"])
    return get_clip_transcript(context["clip"]["id"], cfg)


def reset_clip_transcript(clip_id, cfg) -> dict:
    """Recupera texto y segmentos originales; el video se restaura al re-renderizar."""
    context = _transcript_context(cfg, str(clip_id))
    raw = context["raw"]
    if not isinstance(raw.get("original_words"), list) or not raw["original_words"]:
        raise ValueError("Este clip no tiene una transcripcion original guardada.")
    restored = normalize_words(raw["original_words"])
    for word in restored:
        word["deleted"] = False
    _store_words(raw, context["folder"], restored)
    if isinstance(raw.get("original_segments"), list):
        raw["segments"] = copy.deepcopy(raw["original_segments"])
    raw["transcript"] = " ".join(word["word"] for word in restored).strip()
    write_json(context["folder"] / "metadata.json", raw)
    _sync_transcript_state(cfg, context["clip"]["id"], raw, context["duration"])
    return get_clip_transcript(context["clip"]["id"], cfg)


def list_clips(cfg, limit: int = 500) -> list[dict]:
    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        rows = state.list_clips(limit)
    finally:
        state.close()
    return [_payload(row, cfg) for row in rows]


def delete_clip(cfg, ref: str) -> bool:
    """Borra el clip de la base y su carpeta, solo si esta dentro de output/clips."""
    clip = load_clip(cfg, ref)
    if not clip:
        return False
    folder = Path(clip["folder"]).resolve()
    clips_root = (Path(cfg.out) / "clips").resolve()
    if clips_root == folder or clips_root in folder.parents:
        shutil.rmtree(folder, ignore_errors=True)
    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        state.delete_clip(clip["id"])
    finally:
        state.close()
    return True


def _clean_caption(text: str) -> str:
    caption = re.sub(r"\n{3,}", "\n\n", str(text or "").strip())
    return caption[:2200]


def _rebuild_caption(title: str, summary: str, hashtags: list) -> str:
    """Caption automatico: titulo + resumen + hashtags."""
    tag_line = " ".join(str(tag) for tag in (hashtags or [])).strip()
    parts = [str(title or "").strip(), str(summary or "").strip(), tag_line]
    return _clean_caption("\n\n".join(part for part in parts if part))


def update_clip_metadata(cfg, clip_id: str, *, title=None, cover_title=None,
                         summary=None, hashtags=None, caption=None) -> dict:
    """Edita los metadatos del clip en state.db y metadata.json.

    Solo cambian los campos recibidos (None = no tocar). El caption se
    recalcula a partir de titulo + resumen + hashtags cuando se edita alguno
    de esos textos y no llega un caption manual. Devuelve el clip actualizado
    o lanza RuntimeError si el clip no existe.
    """
    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        row = state.get_clip(str(clip_id))
    finally:
        state.close()
    if not row:
        raise RuntimeError(f"No encontre el clip '{clip_id}'.")

    folder = Path(_rebase(row["path"], cfg)).parent
    raw = read_json(folder / "metadata.json", {}) or {}
    current = normalize_metadata(raw)

    new_title = str(title).strip() if title is not None else str(current["title"] or row.get("title") or "")
    new_summary = str(summary).strip() if summary is not None else str(current["summary"] or row.get("summary") or "")
    new_cover_title = (
        str(cover_title).strip() if cover_title is not None
        else str(current.get("cover_title") or "")
    )
    if hashtags is not None:
        new_tags = normalize_metadata({"hashtags": hashtags})["hashtags"]
    else:
        new_tags = normalize_metadata({"hashtags": row.get("hashtags")})["hashtags"] or current["hashtags"]

    new_caption = None
    if caption is not None:
        new_caption = _clean_caption(caption)
    elif title is not None or summary is not None or hashtags is not None:
        new_caption = _rebuild_caption(new_title, new_summary, new_tags)
    if new_caption is None:
        new_caption = str(current["caption"] or row.get("caption") or new_title)

    # metadata.json: claves canonicas + alias en espanol, conservando el resto.
    raw["title"] = new_title
    raw["titulo"] = new_title
    raw["cover_title"] = new_cover_title
    raw["titulo_portada"] = new_cover_title
    raw["summary"] = new_summary
    raw["descripcion"] = new_summary
    raw["caption"] = new_caption
    raw["hashtags"] = new_tags
    # Solo se escribe si la carpeta del clip existe: no crear rutas fantasma
    # bajo la raiz vieja cuando el archivo ya no esta.
    if folder.is_dir():
        write_json(folder / "metadata.json", raw)

    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        state.update_clip(
            row["id"],
            title=new_title,
            caption=new_caption,
            summary=new_summary,
            hashtags=new_tags,
        )
    finally:
        state.close()
    return load_clip(cfg, row["id"])
