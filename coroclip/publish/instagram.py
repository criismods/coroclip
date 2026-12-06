from __future__ import annotations

import shutil
import time
from pathlib import Path

from ..publish.http import ApiError, get_json, request_json
from ..util import ensure_dir, slugify
from . import local

GRAPH = "https://graph.facebook.com/v21.0"


def _creds(cfg):
    settings = cfg.publish["instagram"]
    token = settings.get("access_token")
    user_id = settings.get("user_id")
    if not token or not user_id:
        raise ApiError(
            "Faltan credenciales de Instagram. Necesitas una cuenta profesional (Business/Creator) "
            "vinculada a una pagina de Facebook y un token con permisos instagram_content_publish. "
            "Configura COROCLIP_IG_TOKEN y COROCLIP_IG_USER_ID."
        )
    return str(token), str(user_id)


def public_url(clip: dict, cfg) -> str:
    base = str(cfg.publish.get("public_base_url", "")).rstrip("/")
    if not base:
        raise ApiError(
            "Instagram exige una URL publica del video. Ejecuta 'python -m coroclip serve' "
            "y expone el puerto con cloudflared/ngrok; despues configura publish.public_base_url."
        )
    served = ensure_dir(Path(cfg.out) / "outbox" / "serve")
    name = f"{slugify(clip['id'])}-{slugify(clip.get('title', 'clip'), 30)}.mp4"
    target = served / name
    if Path(clip["path"]).resolve() != target.resolve():
        shutil.copy2(clip["path"], target)
    return f"{base}/serve/{name}"


def public_cover_url(clip: dict, cfg) -> str:
    """Copia portada.jpg al servidor estatico del outbox y devuelve su URL."""
    base = str(cfg.publish.get("public_base_url", "")).rstrip("/")
    if not base:
        raise ApiError(
            "Instagram exige una URL publica para la portada. Ejecuta "
            "'python -m coroclip serve' y configura publish.public_base_url."
        )
    served = ensure_dir(Path(cfg.out) / "outbox" / "serve")
    name = f"{slugify(clip['id'])}-{slugify(clip.get('title', 'clip'), 30)}.jpg"
    target = served / name
    if Path(clip["cover"]).resolve() != target.resolve():
        shutil.copy2(clip["cover"], target)
    return f"{base}/serve/{name}"


def publish(clip: dict, cfg, dry: bool = False,
            visibility: str | None = None, include_cover_frame: bool | None = None) -> dict:
    vis = str(visibility or cfg.publish.get("visibility", "draft") or "draft").strip().lower()
    vis = vis if vis in ("public", "draft") else "draft"
    if include_cover_frame is None:
        wants_cover = bool(cfg.publish.get("include_cover_frame", True))
    else:
        wants_cover = bool(include_cover_frame)

    # La Graph API de Reels no tiene borradores nativos: en modo API con
    # visibility="draft" se deja el clip listo en el outbox (video + portada
    # + textos) para publicarlo a mano desde la app, sin lanzar error.
    if not dry and vis == "draft":
        exported = local.export(
            clip, cfg, ["instagram"], visibility="draft", include_cover_frame=wants_cover,
        )
        return {
            "platform": "instagram",
            "status": "draft_local",
            "folder": exported["folder"],
            "note": "Instagram API no soporta borradores nativos; guardado listo en outbox con portada y texto.",
        }

    token, user_id = _creds(cfg)
    caption = str(clip.get("caption") or clip.get("title") or "")[:2200]
    video_url = public_url(clip, cfg)
    cover_url = ""
    if clip.get("cover") and Path(clip["cover"]).is_file():
        cover_url = public_cover_url(clip, cfg)

    if dry:
        return {
            "platform": "instagram",
            "dry_run": True,
            "visibility": vis,
            "video_url": video_url,
            "cover_url": cover_url,
            "caption": caption,
        }

    data = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "share_to_feed": "true",
        "access_token": token,
    }
    if cover_url:
        data["cover_url"] = cover_url
    created = request_json(f"{GRAPH}/{user_id}/media", data=data)
    creation_id = created.get("id")
    if not creation_id:
        raise ApiError(f"Instagram no devolvio creation_id: {created}")

    state = wait_ready(creation_id, token, timeout=600)
    if str(state.get("status_code", "")).upper() not in ("FINISHED", "PUBLISHED"):
        raise ApiError(f"Instagram no proceso el video: {state}")

    published = request_json(
        f"{GRAPH}/{user_id}/media_publish",
        data={"creation_id": creation_id, "access_token": token},
    )
    media_id = published.get("id", "")
    url = ""
    if media_id:
        try:
            info = get_json(f"{GRAPH}/{media_id}?fields=permalink&access_token={token}")
            url = info.get("permalink", "")
        except ApiError:
            pass
    return {
        "platform": "instagram",
        "media_id": media_id,
        "visibility": vis,
        "status": "PUBLISHED",
        "url": url,
    }


def wait_ready(creation_id: str, token: str, timeout: int = 600) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        try:
            last = get_json(f"{GRAPH}/{creation_id}?fields=status_code,status&access_token={token}")
            code = str(last.get("status_code", "")).upper()
            if code in ("FINISHED", "ERROR", "EXPIRED"):
                return last
        except ApiError:
            pass
        time.sleep(6)
    return last
