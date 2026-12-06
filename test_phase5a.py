# Prueba rapida de la Fase 5A (publicacion publico/borrador, portada en el
# frame 0, edicion de metadatos y reporte de clips en tiempo real).
#
# Ejecutar desde la carpeta del proyecto:
#   python test_phase5a.py
#
# No toca el proyecto real: crea un COROCLIP_HOME temporal y lo borra al
# final. Las llamadas HTTP estan simuladas (mocks); no sale nada a Internet.

from __future__ import annotations

import inspect
import json
import shutil
import tempfile
import threading
from pathlib import Path

import coroclip.publish.facebook as fb
import coroclip.publish.instagram as ig
import coroclip.publish.tiktok as tk
from coroclip.clips import update_clip_metadata
from coroclip.config import load_config
from coroclip.gui import Job, _clip_summary
from coroclip.pipeline import _notify_clip, process_summary, process_video
from coroclip.live import watch
from coroclip.publish import publish_clip
from coroclip.state import State
from coroclip.util import write_json

QUIET = lambda *a, **k: None  # noqa: E731
CHECKS = []


def check(name: str, condition: bool, detail: str = ""):
    CHECKS.append((name, bool(condition)))
    mark = "ok" if condition else "FALLO"
    print(f"  [{mark}] {name}" + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def make_clip(cfg) -> dict:
    folder = Path(cfg.out) / "clips" / "prueba5a"
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / "video.mp4"
    video.write_bytes(b"FAKE_MP4_DATA_" * 64)
    cover = folder / "portada.jpg"
    cover.write_bytes(b"FAKE_JPEG_DATA")
    clip = {
        "id": "prueba5a",
        "path": str(video),
        "cover": str(cover),
        "ass": "",
        "title": "Titulo original",
        "cover_title": "PORTADA ORIGINAL",
        "hook": "gancho",
        "summary": "Resumen original",
        "caption": "",
        "hashtags": ["#test", "#viral"],
        "start": 0.0,
        "end": 30.0,
        "score": 0.9,
        "source": "demo.mp4",
        "folder": str(folder),
        "kind": "clip",
    }
    return clip


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="coroclip-fase5a-"))
    saved = {}
    try:
        cfg = load_config(home)
        cfg.publish["public_base_url"] = "https://demo.example.com"
        cfg.publish["tiktok"]["access_token"] = "tok-tiktok"
        cfg.publish["instagram"]["access_token"] = "tok-ig"
        cfg.publish["instagram"]["user_id"] = "1789000"
        cfg.publish["facebook"]["access_token"] = "tok-fb"
        cfg.publish["facebook"]["page_id"] = "page1"
        clip = make_clip(cfg)
        folder = Path(clip["folder"])

        # ------------------------------------------------------------------
        print("\n1) TikTok: public (Direct Post + portada) vs draft (Inbox Upload)")
        saved["prepend"] = tk.prepend_cover_frame
        captured: dict = {}

        def fake_prepend(video, cover_img, out_path, cfg_, seconds=0.12):
            shutil.copy2(video, out_path)
            captured.update(video=str(video), cover=str(cover_img),
                            out=str(out_path), seconds=seconds,
                            size=Path(out_path).stat().st_size)
            return Path(out_path)

        tk.prepend_cover_frame = fake_prepend

        calls: list = []

        def tk_request_json(url, *, method="POST", data=None, headers=None, timeout=120):
            calls.append({"url": url, "data": data})
            if "status/fetch" in url:
                return {"data": {"status": "PUBLISH_COMPLETE",
                                 "url": "https://www.tiktok.com/@demo/video/999"}}
            return {"data": {"upload_url": "https://mock.tiktok/upload", "publish_id": "PUB1"}}

        uploads: list = []

        def tk_put_bytes(url, data, headers=None, timeout=900):
            uploads.append(len(data))
            return {}

        saved["tk_request_json"], saved["tk_put_bytes"] = tk.request_json, tk.put_bytes
        tk.request_json, tk.put_bytes = tk_request_json, tk_put_bytes

        # publico + portada
        r = tk.publish(clip, cfg, dry=False, visibility="public", include_cover_frame=True)
        check("public usa Direct Post (INIT_URL)", calls[0]["url"] == tk.INIT_URL)
        check("public manda post_info con timestamp 0",
              calls[0]["data"]["post_info"]["video_cover_timestamp_ms"] == 0)
        check("public respeta privacy_level",
              calls[0]["data"]["post_info"]["privacy_level"] == "PUBLIC_TO_EVERYONE")
        check("portada insertada en frame 0", captured.get("seconds") == 0.12
              and Path(captured["cover"]).name == "portada.jpg")
        check("subio el mp4 temporal con portada", sum(uploads) == captured["size"])
        check("mp4 temporal borrado al terminar", not Path(captured["out"]).exists())
        check("resultado registra visibility", r["visibility"] == "public"
              and r["has_cover_frame"] is True and r["status"] == "PUBLISH_COMPLETE")

        # borrador
        calls.clear(); uploads.clear(); captured.clear()
        r = tk.publish(clip, cfg, dry=False, visibility="draft", include_cover_frame=True)
        check("draft usa Creator Inbox Upload (INBOX_INIT_URL)",
              calls[0]["url"] == tk.INBOX_INIT_URL)
        check("draft solo manda source_info (sin post_info)",
              set(calls[0]["data"].keys()) == {"source_info"})
        check("draft tambien lleva la portada en frame 0", captured.get("out") is not None)
        check("draft registra visibility", r["visibility"] == "draft")

        # dry-run (sin ffmpeg, solo informa)
        captured.clear(); calls.clear(); uploads.clear()
        d = tk.publish(clip, cfg, dry=True, visibility="public", include_cover_frame=True)
        check("dry-run public informa endpoint y portada",
              d["endpoint"] == tk.INIT_URL and d["has_cover_frame"] is True
              and d["visibility"] == "public" and not captured)
        d = tk.publish(clip, cfg, dry=True, visibility="draft", include_cover_frame=False)
        check("dry-run draft informa inbox y sin portada",
              d["endpoint"] == tk.INBOX_INIT_URL and d["has_cover_frame"] is False)

        # ------------------------------------------------------------------
        print("\n2) Facebook: PUBLISHED (public) vs DRAFT (draft)")
        saved["fb_request_json"], saved["fb_put_file"] = fb.request_json, fb.put_file
        fb_calls: list = []

        def fb_request_json(url, *, method="POST", data=None, headers=None, timeout=120):
            fb_calls.append(dict(data or {}))
            if (data or {}).get("upload_phase") == "start":
                return {"video_id": "FB777", "upload_url": "https://mock.fb/upload"}
            return {"success": True}

        fb.request_json = fb_request_json
        fb.put_file = lambda url, path, headers=None, timeout=900: {}

        fb.publish(clip, cfg, dry=False, visibility="public")
        finish = [c for c in fb_calls if c.get("upload_phase") == "finish"][0]
        check("public finaliza con video_state=PUBLISHED", finish["video_state"] == "PUBLISHED")

        fb_calls.clear()
        r = fb.publish(clip, cfg, dry=False, visibility="draft")
        finish = [c for c in fb_calls if c.get("upload_phase") == "finish"][0]
        check("draft finaliza con video_state=DRAFT", finish["video_state"] == "DRAFT")
        check("draft registra visibility", r["visibility"] == "draft")

        d = fb.publish(clip, cfg, dry=True, visibility="public")
        check("dry-run informa visibility y video_state",
              d["visibility"] == "public" and d["video_state"] == "PUBLISHED")

        # ------------------------------------------------------------------
        print("\n3) Instagram: cover_url en public; draft_local en draft")
        saved["ig_request_json"], saved["ig_get_json"] = ig.request_json, ig.get_json
        ig_calls: list = []

        def ig_request_json(url, *, method="POST", data=None, headers=None, timeout=120):
            ig_calls.append({"url": url, "data": dict(data or {})})
            if url.endswith("/media") or url.endswith("/media_publish"):
                return {"id": "IGCREA1" if url.endswith("/media") else "IGMEDIA9"}
            return {}

        def ig_get_json(url, headers=None, timeout=120):
            if "IGCREA1" in url:
                return {"status_code": "FINISHED", "status": "FINISHED"}
            return {"permalink": "https://www.instagram.com/reel/XYZ789/"}

        ig.request_json, ig.get_json = ig_request_json, ig_get_json

        d = ig.publish(clip, cfg, dry=True, visibility="public", include_cover_frame=True)
        check("dry-run publica portada en /serve",
              d["cover_url"].startswith("https://demo.example.com/serve/")
              and d["cover_url"].endswith(".jpg"))
        check("archivo de portada copiado al servidor estatico",
              Path(cfg.out, "outbox", "serve", d["cover_url"].rsplit("/", 1)[1]).exists())

        r = ig.publish(clip, cfg, dry=False, visibility="public")
        media = [c for c in ig_calls if c["url"].endswith("/media")][0]
        check("public manda cover_url con video_url y caption",
              media["data"].get("cover_url") == d["cover_url"]
              and media["data"].get("video_url", "").endswith(".mp4")
              and media["data"].get("caption"))
        check("public termina PUBLISHED", r["status"] == "PUBLISHED" and r["visibility"] == "public")

        ig_calls.clear()
        r = ig.publish(clip, cfg, dry=False, visibility="draft")
        out = Path(r["folder"])
        meta = json.loads((out / "metadata.json").read_text(encoding="utf-8"))
        check("draft cae en draft_local sin error",
              r["platform"] == "instagram" and r["status"] == "draft_local" and "note" in r)
        check("draft_local no llama a la API", not ig_calls)
        check("draft_local deja video y portada listos",
              (out / "video.mp4").exists() and (out / "portada.jpg").exists())
        check("draft_local registra visibility y caption completo",
              meta["visibility"] == "draft" and meta["cover_title"] == "PORTADA ORIGINAL"
              and "Resumen original" in meta["caption"] and meta["hashtags"] == ["#test", "#viral"])
        guia = (out / "PUBLICAR.md").read_text(encoding="utf-8")
        check("PUBLICAR.md trae caption listo y borrador",
              "Borrador" in guia and "Resumen original" in guia and "#test" in guia)

        # ------------------------------------------------------------------
        print("\n4) publish_clip y export local respetan visibility")
        res = publish_clip(clip, cfg, platforms=["tiktok", "facebook"], mode="dry-run",
                           visibility="public", log=QUIET)
        check("publish_clip registra visibility global",
              res["visibility"] == "public"
              and res["results"][0]["visibility"] == "public"
              and res["results"][1]["video_state"] == "PUBLISHED")

        res = publish_clip(clip, cfg, platforms=["instagram"], mode="local",
                           visibility="draft", include_cover_frame=True, log=QUIET)
        out_local = Path(res["folder"])
        meta_local = json.loads((out_local / "metadata.json").read_text(encoding="utf-8"))
        check("modo local guarda visibility y portada pedida",
              res["visibility"] == "draft" and meta_local["visibility"] == "draft"
              and meta_local["include_cover_frame"] is True)
        check("modo local deja video.mp4 y portada.jpg intactos",
              (out_local / "video.mp4").exists() and (out_local / "portada.jpg").exists()
              and meta_local["caption"].startswith("Titulo original"))

        # ------------------------------------------------------------------
        print("\n5) update_clip_metadata: state.db + metadata.json")
        state = State(Path(cfg.data) / "state.db")
        state.add_clip("prueba5a", "demo.mp4", 0.0, 30.0, 0.9, clip["path"], clip["cover"],
                       "Titulo original", "caption viejo",
                       summary="Resumen original", hashtags=["#test", "#viral"])
        state.close()
        write_json(folder / "metadata.json", {
            "id": "prueba5a", "title": "Titulo original", "titulo": "Titulo original",
            "cover_title": "PORTADA ORIGINAL", "summary": "Resumen original",
            "caption": "caption viejo", "hashtags": ["#test", "#viral"],
            "start": 0.0, "end": 30.0, "score": 0.9, "source": "demo.mp4",
        })

        updated = update_clip_metadata(cfg, "prueba5a", title="Titulo nuevo",
                                      cover_title="NUEVA PORTADA",
                                      summary="Resumen nuevo",
                                      hashtags="#editado, #fase5a")
        check("actualiza titulo/portada/resumen/hashtags",
              updated["title"] == "Titulo nuevo" and updated["cover_title"] == "NUEVA PORTADA"
              and updated["summary"] == "Resumen nuevo"
              and updated["hashtags"] == ["#editado", "#fase5a"])
        check("caption recalculado (titulo + resumen + hashtags)",
              updated["caption"] == "Titulo nuevo\n\nResumen nuevo\n\n#editado #fase5a")

        state = State(Path(cfg.data) / "state.db")
        row = state.get_clip("prueba5a")
        state.close()
        check("state.db actualizado", row["title"] == "Titulo nuevo"
              and row["caption"] == "Titulo nuevo\n\nResumen nuevo\n\n#editado #fase5a"
              and json.loads(row["hashtags"]) == ["#editado", "#fase5a"])

        raw = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        check("metadata.json actualizado con alias en espanol",
              raw["title"] == "Titulo nuevo" and raw["titulo"] == "Titulo nuevo"
              and raw["cover_title"] == "NUEVA PORTADA"
              and raw["titulo_portada"] == "NUEVA PORTADA"
              and raw["descripcion"] == "Resumen nuevo")

        updated = update_clip_metadata(cfg, "prueba5a", title="Otro titulo",
                                       caption="Caption manual que no se pisa")
        check("caption manual no se recalcula",
              updated["caption"] == "Caption manual que no se pisa")

        updated = update_clip_metadata(cfg, "prueba5a", summary="Solo resumen")
        check("recalcula cuando edita texto sin caption manual",
              updated["title"] in updated["caption"] and "Solo resumen" in updated["caption"])

        # ------------------------------------------------------------------
        print("\n6) Reporte de clips en tiempo real (on_clip -> Job.clips)")
        for name, func in (("process_video", process_video),
                           ("process_summary", process_summary),
                           ("watch", watch)):
            check(f"{name} acepta on_clip", "on_clip" in inspect.signature(func).parameters)

        job = Job("file", "prueba")
        _notify_clip(lambda c: job.add_clip(_clip_summary(c)), clip, log=QUIET)
        snap = job.snapshot()
        check("on_clip puebla Job.clips al instante",
              len(snap["clips"]) == 1 and snap["status"] == "running"
              and snap["clips"][0]["id"] == "prueba5a")
        wanted = {"id", "title", "cover_title", "summary", "caption", "hashtags", "path",
                  "cover", "duration", "score", "kind", "source", "folder", "created"}
        check("_clip_summary trae todos los campos", wanted.issubset(snap["clips"][0].keys()))
        check("campos con contenido",
              snap["clips"][0]["cover_title"] == "PORTADA ORIGINAL"
              and snap["clips"][0]["summary"] == "Resumen original"
              and snap["clips"][0]["duration"] == 30.0
              and snap["clips"][0]["hashtags"] == ["#test", "#viral"])

        def broken_callback(c):
            raise ValueError("callback roto a proposito")

        _notify_clip(broken_callback, clip, log=QUIET)  # no debe lanzar
        check("callback roto no rompe el pipeline", len(job.snapshot()["clips"]) == 1)

        def worker():
            for _ in range(50):
                _notify_clip(lambda c: job.add_clip(_clip_summary(c)), clip, log=QUIET)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        check("add_clip thread-safe (200 clips)", len(job.snapshot()["clips"]) == 201)

        print(f"\n[ok] Fase 5A: {len(CHECKS)} verificaciones pasaron.")
        return 0
    finally:
        # restaurar los mocks por si algo mas usa estos modulos en el proceso
        for module, attr, value in (
            (tk, "request_json", saved.get("tk_request_json")),
            (tk, "put_bytes", saved.get("tk_put_bytes")),
            (tk, "prepend_cover_frame", saved.get("prepend")),
            (fb, "request_json", saved.get("fb_request_json")),
            (fb, "put_file", saved.get("fb_put_file")),
            (ig, "request_json", saved.get("ig_request_json")),
            (ig, "get_json", saved.get("ig_get_json")),
        ):
            if value is not None:
                setattr(module, attr, value)
        shutil.rmtree(home, ignore_errors=True)
        print("[ok] temporales eliminados")


if __name__ == "__main__":
    raise SystemExit(main())
