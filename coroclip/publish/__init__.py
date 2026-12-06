from __future__ import annotations

from . import facebook, instagram, local, tiktok

HANDLERS = {
    "tiktok": tiktok.publish,
    "instagram": instagram.publish,
    "facebook": facebook.publish,
}


def _visibility(cfg, visibility) -> str:
    """Resuelve "public" | "draft"; lo invalido cae en draft (lo seguro)."""
    value = visibility
    if value is None:
        value = cfg.publish.get("visibility", "draft")
    value = str(value or "draft").strip().lower()
    return value if value in ("public", "draft") else "draft"


def _cover_frame(cfg, include_cover_frame) -> bool:
    if include_cover_frame is None:
        return bool(cfg.publish.get("include_cover_frame", True))
    return bool(include_cover_frame)


def publish_clip(clip: dict, cfg, platforms=None, mode=None, state=None,
                 visibility=None, include_cover_frame=None, log=print) -> dict:
    mode = str(mode or cfg.publish.get("mode", "local")).lower()
    visibility = _visibility(cfg, visibility)
    include_cover_frame = _cover_frame(cfg, include_cover_frame)
    platforms = list(platforms or cfg.publish.get("platforms", []))
    platforms = [p for p in platforms if p in HANDLERS]
    if not platforms:
        return {"mode": mode, "visibility": visibility, "results": [], "skipped": "sin plataformas"}

    if mode in ("none", "off", "no"):
        log("[ok] publicacion desactivada (solo se generaron los clips).")
        return {"mode": "none", "visibility": visibility, "results": []}

    if mode == "local":
        exported = local.export(
            clip, cfg, platforms,
            visibility=visibility, include_cover_frame=include_cover_frame,
        )
        log(f"[ok] carpeta lista para subir: {exported['folder']}")
        if state is not None:
            for platform in platforms:
                state.add_publication(clip["id"], platform, "local", "ready", url=exported["folder"])
        return {"mode": "local", "visibility": visibility, **exported, "results": []}

    results = []
    for platform in platforms:
        handler = HANDLERS[platform]
        try:
            result = handler(
                clip, cfg, dry=(mode == "dry-run"),
                visibility=visibility, include_cover_frame=include_cover_frame,
            )
            results.append(result)
            log(f"[ok] {platform}: {result}")
            if state is not None:
                state.add_publication(
                    clip["id"], platform, mode,
                    str(result.get("status", "ok")),
                    external_id=str(result.get("publish_id") or result.get("media_id") or result.get("video_id") or ""),
                    url=str(result.get("url") or result.get("folder") or ""),
                )
        except Exception as exc:  # noqa: BLE001 - queremos seguir con las demas redes
            log(f"[x] {platform}: {exc}")
            results.append({"platform": platform, "error": str(exc)})
            if state is not None:
                state.add_publication(clip["id"], platform, mode, "error", error=str(exc))
    return {"mode": mode, "visibility": visibility, "results": results}
