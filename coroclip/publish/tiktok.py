from __future__ import annotations

import math
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from ..publish.http import ApiError, put_bytes, request_json
from ..render import prepend_cover_frame
from ..util import slugify

INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
INBOX_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
STATUS_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"


def _token(cfg) -> str:
    token = cfg.publish["tiktok"].get("access_token")
    if not token:
        raise ApiError(
            "Falta el token de TikTok. Configura COROCLIP_TIKTOK_TOKEN o "
            "[publish.tiktok].access_token en config.toml."
        )
    return str(token)


def publish(clip: dict, cfg, dry: bool = False,
            visibility: str | None = None, include_cover_frame: bool | None = None) -> dict:
    """Sube el clip a TikTok como publico (Direct Post) o borrador (Inbox).

    Con include_cover_frame y portada existente, se sube un MP4 temporal con
    la portada insertada en el frame 0 (miniatura garantizada) que se borra
    al terminar, siempre en un bloque finally.
    """
    token = _token(cfg)
    vis = str(visibility or cfg.publish.get("visibility", "draft") or "draft").strip().lower()
    vis = vis if vis in ("public", "draft") else "draft"
    if include_cover_frame is None:
        wants_cover = bool(cfg.publish.get("include_cover_frame", True))
    else:
        wants_cover = bool(include_cover_frame)

    endpoint = INIT_URL if vis == "public" else INBOX_INIT_URL
    cover = Path(str(clip.get("cover") or "")) if clip.get("cover") else None
    has_cover = bool(cover and cover.is_file())
    use_cover = bool(wants_cover and has_cover)

    settings = cfg.publish["tiktok"]
    caption = str(clip.get("caption") or clip.get("title") or "")[:2200]

    if dry:
        # Sin tocar ffmpeg: solo informa que pasaria.
        return {
            "platform": "tiktok",
            "dry_run": True,
            "visibility": vis,
            "endpoint": endpoint,
            "has_cover_frame": use_cover,
            "caption": caption,
        }

    upload_path = Path(clip["path"])
    temp_dir = None
    try:
        if use_cover:
            temp_dir = TemporaryDirectory(prefix="coroclip-tiktok-cover-")
            tmp_mp4 = Path(temp_dir.name) / f"{slugify(clip.get('id') or 'clip', 60)}-portada.mp4"
            prepend_cover_frame(upload_path, cover, tmp_mp4, cfg, seconds=0.12)
            upload_path = tmp_mp4

        size = upload_path.stat().st_size
        chunk_size = size if size <= 64 * 1024 * 1024 else 10 * 1024 * 1024
        chunk_count = max(1, math.ceil(size / chunk_size))

        source_info = {
            "source": "FILE_UPLOAD",
            "video_size": size,
            "chunk_size": chunk_size,
            "total_chunk_count": chunk_count,
        }
        if vis == "public":
            payload = {
                "post_info": {
                    "title": caption,
                    "privacy_level": settings.get("privacy_level", "PUBLIC_TO_EVERYONE"),
                    "disable_comment": bool(settings.get("disable_comment", False)),
                    "disable_duet": bool(settings.get("disable_duet", False)),
                    "disable_stitch": bool(settings.get("disable_stitch", False)),
                    # Con la portada en el frame 0, el fotograma inicial del
                    # video es la miniatura; si no, se toma del segundo 1.
                    "video_cover_timestamp_ms": 0 if use_cover else 1000,
                },
                "source_info": source_info,
            }
        else:
            # Creator Inbox Upload: solo source_info; el video queda como
            # borrador dentro de la app de TikTok listo para revisar.
            payload = {"source_info": source_info}

        response = request_json(endpoint, data=payload, headers={"Authorization": f"Bearer {token}"})
        data = response.get("data", {})
        upload_url = data.get("upload_url")
        publish_id = data.get("publish_id")
        if not upload_url or not publish_id:
            raise ApiError(f"TikTok no devolvio upload_url: {response}")

        raw = upload_path.read_bytes()
        for index in range(chunk_count):
            start = index * chunk_size
            end = min(size, start + chunk_size)
            headers = {
                "Content-Type": "video/mp4",
                "Content-Length": str(end - start),
                "Content-Range": f"bytes {start}-{end - 1}/{size}",
            }
            put_bytes(upload_url, raw[start:end], headers=headers)
            print(f"    TikTok: chunk {index + 1}/{chunk_count} subido")

        status = wait_for_publish(publish_id, token, timeout=300)
        return {
            "platform": "tiktok",
            "publish_id": publish_id,
            "visibility": vis,
            "has_cover_frame": use_cover,
            "status": status.get("status"),
            "url": status.get("url", ""),
        }
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()  # el MP4 temporal con portada se elimina siempre


def wait_for_publish(publish_id: str, token: str, timeout: int = 300) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        try:
            response = request_json(
                STATUS_URL,
                data={"publish_id": publish_id},
                headers={"Authorization": f"Bearer {token}"},
            )
            last = response.get("data", {}) or {}
            status = str(last.get("status", "")).upper()
            if status in ("PUBLISH_COMPLETE", "FAILED"):
                return last
        except ApiError:
            pass
        time.sleep(5)
    return last
