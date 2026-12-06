from __future__ import annotations

import re
import shutil
from pathlib import Path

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
        "duration": float(meta.get("render_duration") or max(0.0, end - start)),
        "score": float(row.get("score") or meta["score"] or 0),
        "source": _rebase(row.get("source"), cfg) or meta["source"] or "",
        "folder": str(folder),
        "created": row.get("created") or "",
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
