from __future__ import annotations

import csv
import json
import shutil
from datetime import datetime
from pathlib import Path

from ..util import ensure_dir, slugify

PLATFORM_LIMITS = {"tiktok": 2200, "instagram": 2200, "facebook": 63206}


def _outbox(cfg) -> Path:
    return ensure_dir(Path(cfg.out) / "outbox")


def _full_caption(clip: dict) -> str:
    """Caption completo listo para copiar: titulo + resumen + hashtags."""
    caption = str(clip.get("caption") or "").strip()
    if caption:
        return caption[:2200]
    parts = [
        str(clip.get("title") or "").strip(),
        str(clip.get("summary") or "").strip(),
        " ".join(str(tag) for tag in (clip.get("hashtags") or [])).strip(),
    ]
    return "\n\n".join(part for part in parts if part)[:2200]


def export(clip: dict, cfg, platforms: list, visibility: str | None = None,
           include_cover_frame: bool | None = None) -> dict:
    """Deja el clip listo para subir a mano, con textos por plataforma.

    El video y la portada se copian intactos (la marca de agua ya viene
    quemada en el render y la portada se inserta solo al subir por API);
    aqui no se re-codifica nada.
    """
    vis = str(visibility or cfg.publish.get("visibility", "draft") or "draft").strip().lower()
    vis = vis if vis in ("public", "draft") else "draft"
    if include_cover_frame is None:
        wants_cover = bool(cfg.publish.get("include_cover_frame", True))
    else:
        wants_cover = bool(include_cover_frame)

    folder = ensure_dir(_outbox(cfg) / f"{clip['id']}-{slugify(clip.get('title', 'clip'), 40)}")
    video = folder / "video.mp4"
    if Path(clip["path"]).resolve() != video.resolve():
        shutil.copy2(clip["path"], video)

    if clip.get("cover") and Path(clip["cover"]).exists():
        shutil.copy2(clip["cover"], folder / "portada.jpg")
    if clip.get("ass") and Path(clip["ass"]).exists():
        shutil.copy2(clip["ass"], folder / "subtitulos.ass")

    caption = _full_caption(clip)
    hashtags = [str(tag) for tag in (clip.get("hashtags") or [])]
    cover_title = str(clip.get("cover_title") or "")
    summary = str(clip.get("summary") or "")
    metadata = {
        "id": clip["id"],
        "title": clip.get("title"),
        "cover_title": cover_title,
        "summary": summary,
        "caption": caption,
        "hashtags": hashtags,
        "visibility": vis,
        "include_cover_frame": wants_cover,
        # Alias historicos en espanol (siguen siendo validos).
        "titulo": clip.get("title"),
        "titulo_portada": cover_title,
        "gancho": clip.get("hook"),
        "descripcion": summary,
        "caption_completo": caption,
        "inicio": clip.get("start"),
        "fin": clip.get("end"),
        "score": clip.get("score"),
        "origen": clip.get("source"),
        "creado": datetime.now().isoformat(timespec="seconds"),
    }
    (folder / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    texts_dir = ensure_dir(folder / "textos")
    captions = {}
    for platform in platforms:
        limit = PLATFORM_LIMITS.get(platform, 2200)
        captions[platform] = caption[:limit]
        (texts_dir / f"{platform}.txt").write_text(captions[platform], encoding="utf-8")

    guia = _guia(clip, captions, platforms, visibility=vis, full_caption=caption)
    (folder / "PUBLICAR.md").write_text(guia, encoding="utf-8")

    _append_queue(cfg, clip, folder, platforms)

    return {
        "folder": str(folder),
        "video": str(video),
        "visibility": vis,
        "captions": captions,
        "guide": str(folder / "PUBLICAR.md"),
    }


def _guia(clip: dict, captions: dict, platforms: list, visibility: str = "draft",
          full_caption: str = "") -> str:
    vis_text = "Publico" if visibility == "public" else "Borrador (revisar antes de publicar)"
    lines = [
        f"# {clip.get('title', 'Clip')}",
        "",
        f"- Duracion: {float(clip.get('end', 0)) - float(clip.get('start', 0)):.1f}s",
        f"- Score viral: {clip.get('score', 0)}",
        f"- Origen: {clip.get('source', '')}",
        f"- Visibilidad: {vis_text}",
        "",
        "## Caption listo para copiar (titulo + resumen + hashtags)",
        "",
        "```",
        full_caption,
        "```",
        "",
        "## Como publicar",
        "",
        "1. Abri `video.mp4` (1080x1920, listo para vertical).",
        "2. Copia el texto de la plataforma que quieras desde la carpeta `textos/`.",
        "3. Subilo desde la app o desde el navegador.",
        "",
    ]
    for platform in platforms:
        lines += [f"### {platform.capitalize()}", "", "```", captions.get(platform, ""), "```", ""]
    lines += [
        "## Publicacion automatica",
        "",
        "Si configuraste las APIs en `config.toml`, podes usar:",
        "",
        "```",
        f"python -m viralcut publish {clip['id']} --mode api --visibility {visibility}",
        "```",
        "",
    ]
    return "\n".join(lines)


def _append_queue(cfg, clip: dict, folder: Path, platforms: list):
    path = _outbox(cfg) / "cola.csv"
    exists = path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if not exists:
            writer.writerow(["id", "creado", "titulo", "duracion", "score", "plataformas", "carpeta", "estado"])
        writer.writerow(
            [
                clip["id"],
                datetime.now().isoformat(timespec="seconds"),
                clip.get("title", ""),
                round(float(clip.get("end", 0)) - float(clip.get("start", 0)), 1),
                clip.get("score", 0),
                "|".join(platforms),
                str(folder),
                "pendiente",
            ]
        )


def mark_queue_done(cfg, clip_id: str, platform: str):
    path = _outbox(cfg) / "cola.csv"
    if not path.exists():
        return
    rows = list(csv.reader(path.open("r", encoding="utf-8", newline="")))
    if not rows:
        return
    for row in rows[1:]:
        if row and row[0] == clip_id:
            row[-1] = f"publicado:{platform}"
    with open(path, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)
