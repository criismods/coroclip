from __future__ import annotations

from pathlib import Path

from ..publish.http import ApiError, put_file, request_json

GRAPH = "https://graph.facebook.com/v21.0"


def _creds(cfg):
    settings = cfg.publish["facebook"]
    token = settings.get("access_token")
    page_id = settings.get("page_id")
    if not token or not page_id:
        raise ApiError(
            "Faltan credenciales de Facebook. Necesitas una pagina, un token con "
            "pages_manage_posts/pages_read_engagement y permisos de Reels. "
            "Configura VIRALCUT_FB_TOKEN y VIRALCUT_FB_PAGE_ID."
        )
    return str(token), str(page_id)


def publish(clip: dict, cfg, dry: bool = False,
             visibility: str | None = None, include_cover_frame: bool | None = None) -> dict:
    token, page_id = _creds(cfg)
    vis = str(visibility or cfg.publish.get("visibility", "draft") or "draft").strip().lower()
    vis = vis if vis in ("public", "draft") else "draft"
    # Facebook Reels: el mismo upload termina publicado o guardado como borrador.
    video_state = "PUBLISHED" if vis == "public" else "DRAFT"

    path = Path(clip["path"])
    size = path.stat().st_size
    description = str(clip.get("caption") or clip.get("title") or "")[:2000]

    if dry:
        return {
            "platform": "facebook",
            "dry_run": True,
            "size": size,
            "visibility": vis,
            "video_state": video_state,
            "caption": description,
        }

    started = request_json(
        f"{GRAPH}/{page_id}/video_reels",
        data={"upload_phase": "start", "access_token": token},
    )
    video_id = started.get("video_id")
    upload_url = started.get("upload_url")
    if not video_id or not upload_url:
        raise ApiError(f"Facebook no devolvio upload_url: {started}")

    put_file(
        upload_url,
        path,
        headers={
            "Authorization": f"OAuth {token}",
            "offset": "0",
            "file_size": str(size),
            "Content-Type": "application/octet-stream",
        },
    )

    finished = request_json(
        f"{GRAPH}/{page_id}/video_reels",
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": video_state,
            "description": description,
            "access_token": token,
        },
    )
    return {
        "platform": "facebook",
        "video_id": video_id,
        "visibility": vis,
        "status": finished.get("success", finished),
        "url": f"https://www.facebook.com/reel/{video_id}",
    }
