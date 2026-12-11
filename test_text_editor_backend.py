# Pruebas locales del backend de edicion de clips basada en texto.
# Ejecutar: python test_text_editor_backend.py
# No usa Internet ni toca los datos reales del proyecto.

from __future__ import annotations

import copy
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from pathlib import Path

import coroclip.editor as editor
import coroclip.gui as gui
from coroclip.clips import (
    get_clip_transcript,
    load_clip,
    reset_clip_transcript,
    save_clip_transcript,
)
from coroclip.config import load_config
from coroclip.editor import (
    _words_to_source_timeline,
    compute_kept_segments,
    remap_words_to_segments,
)
from coroclip.media import ffmpeg, probe
from coroclip.state import State
from coroclip.subtitles import build_ass
from coroclip.util import read_json, write_json

QUIET = lambda *a, **k: None  # noqa: E731
CHECKS: list = []


def check(name: str, condition: bool, detail: str = ""):
    CHECKS.append((name, bool(condition)))
    print(f"  [{'ok' if condition else 'FALLO'}] {name}"
          + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def make_words() -> list[dict]:
    texts = ["hola", "mundo", "tramo", "central", "final", "listo"]
    return [
        {
            "word": text,
            "start": round(index + 0.05, 3),
            "end": round(index + 0.85, 3),
            "deleted": False,
            "corrected": False,
            "prob": 0.9,
        }
        for index, text in enumerate(texts)
    ]


def configure(home: Path):
    cfg = load_config(home)
    # Render real pequeno y rapido; todas las rutas quedan en el home temporal.
    cfg.render.update({
        "width": 180,
        "height": 320,
        "fps": 15,
        "crf": 28,
        "preset": "ultrafast",
        "layout": "fit",
        "normalize_audio": False,
        "dynamic_edit": False,
        "subtitles": True,
        "subtitle_style": "pop",
        "subtitle_size": 24,
        "subtitle_margin_v": 40,
        "subtitle_outline": 2,
        "subtitle_uppercase": False,
        "subtitle_emojis": False,
        "hook": False,
        "watermark_enabled": False,
    })
    return cfg


def register_clip(cfg, clip_id: str, source: Path, words: list | None,
                  *, duration: float = 6.0, real_video: bool = False) -> dict:
    folder = Path(cfg.out) / "clips" / clip_id
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / "video.mp4"
    if real_video:
        shutil.copy2(source, video)
    else:
        video.write_bytes(b"CLIP_PREVIO" * 64)
    meta = {
        "id": clip_id,
        "title": f"Clip {clip_id}",
        "hook": "gancho",
        "summary": "resumen",
        "caption": "caption",
        "hashtags": ["#test"],
        "source": str(source),
        "start": 0.0,
        "end": duration,
        "duration": duration,
        "render_duration": duration,
        "segments": [],
        "transcript": " ".join(w["word"] for w in (words or [])),
        "edited": False,
        "subtitle_style": "pop",
    }
    if words is not None:
        meta["words"] = copy.deepcopy(words)
    write_json(folder / "metadata.json", meta)
    if words:
        build_ass({"segments": [{"words": words}]}, folder / "subtitles.ass", cfg, log=QUIET)
    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        state.add_clip(
            clip_id, source, 0.0, duration, 0.8, video, folder / "portada.jpg",
            meta["title"], meta["caption"], summary=meta["summary"], hashtags=meta["hashtags"],
        )
    finally:
        state.close()
    return load_clip(cfg, clip_id)


def make_synthetic_source(cfg, path: Path) -> Path:
    """Video vertical de 6 s con imagen y tono de audio, todo sintetico/local."""
    command = [
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=duration=6:size=180x320:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=6",
        "-t", "6",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ]
    proc = subprocess.run(command, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0 or not path.is_file():
        raise AssertionError(f"No se pudo crear el video sintetico: {proc.stderr[-800:]}")
    return path


def test_time_engine():
    print("\n1) Motor de segmentos, remapeo y coordenadas condensadas")
    words = [
        {"word": "a", "start": 10.0, "end": 11.0},
        {"word": "b", "start": 11.0, "end": 12.0},
        {"word": "c", "start": 12.0, "end": 13.0},
        {"word": "d", "start": 14.0, "end": 15.0},
    ]
    original = compute_kept_segments(words, 10.0, 16.0)
    check("sin borrados conserva el rango integro", original == [(10.0, 16.0)], str(original))

    edited = copy.deepcopy(words)
    edited[1]["deleted"] = True
    edited[2]["deleted"] = True
    kept = compute_kept_segments(edited, 10.0, 16.0, pad=0.0, merge_gap=0.0)
    check("borrado central genera dos segmentos", kept == [(10.0, 11.0), (14.0, 15.0)], str(kept))
    remapped = remap_words_to_segments(edited, kept)
    check("palabras restantes quedan consecutivas",
          [(w["word"], w["start"], w["end"]) for w in remapped]
          == [("a", 0.0, 1.0), ("d", 1.0, 2.0)], str(remapped))
    check("el remapeo omite deleted", all(not w["deleted"] for w in remapped))

    padded = compute_kept_segments(edited, 10.0, 16.0, pad=0.06, merge_gap=0.22)
    check("el padding no invade el tramo eliminado",
          padded[0][1] <= 11.0 and padded[1][0] >= 13.0, str(padded))

    all_deleted = [dict(word, deleted=True) for word in words]
    try:
        compute_kept_segments(all_deleted, 10.0, 16.0)
        check("borrar todo lanza ValueError", False)
    except ValueError as exc:
        check("borrar todo lanza ValueError", str(exc) == editor.EMPTY_EDIT_ERROR, str(exc))

    # Persistido relativo -> fuente absoluta en un clip ya condensado.
    base = [(10.0, 11.0), (20.0, 21.0)]
    relative = [
        {"word": "primera", "start": 0.2, "end": 0.5},
        {"word": "segunda", "start": 1.2, "end": 1.5},
    ]
    absolute = _words_to_source_timeline(relative, 10.0, 21.0, base)
    check("words condensadas vuelven a coordenadas fuente",
          absolute[0]["start"] == 10.2 and absolute[1]["start"] == 20.2, str(absolute))
    restored = remap_words_to_segments(absolute, base)
    check("ida y vuelta conserva la linea condensada",
          [(w["start"], w["end"]) for w in restored] == [(0.2, 0.5), (1.2, 1.5)], str(restored))


def test_snapshot_and_reset(cfg, home: Path):
    print("\n2) Snapshot inmutable y restauracion")
    source = home / "snapshot_fuente.mp4"
    source.write_bytes(b"FUENTE" * 32)
    original = make_words()
    clip = register_clip(cfg, "snapshot", source, original)

    first = copy.deepcopy(original)
    first[0]["word"] = "primera_edicion"
    first[2]["deleted"] = True
    save_clip_transcript(clip["id"], first, cfg)
    folder = Path(clip["folder"])
    snapshot_1 = read_json(folder / "metadata.json", {})
    check("la primera edicion crea original_words", snapshot_1.get("original_words") == original)
    check("tambien guarda segmentos y duracion originales",
          snapshot_1.get("original_segments") == [] and snapshot_1.get("original_duration") == 6.0)

    second = copy.deepcopy(first)
    second[0]["word"] = "segunda_edicion"
    second[3]["deleted"] = True
    save_clip_transcript(clip["id"], second, cfg)
    snapshot_2 = read_json(folder / "metadata.json", {})
    check("la segunda edicion no pisa original_words", snapshot_2.get("original_words") == original)
    check("transcript reconstruido sin palabras eliminadas",
          "tramo" not in snapshot_2["transcript"] and "central" not in snapshot_2["transcript"]
          and "segunda_edicion" in snapshot_2["transcript"], snapshot_2["transcript"])

    restored = reset_clip_transcript(clip["id"], cfg)
    check("reset recupera el texto original",
          [w["word"] for w in restored["words"]] == [w["word"] for w in original])
    check("reset desmarca todos los borrados", all(not w["deleted"] for w in restored["words"]))
    check("reset conserva el historial original", restored["has_original"] is True)
    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        row = state.get_clip(clip["id"])
    finally:
        state.close()
    check("state.db sincroniza el transcript restaurado",
          row["transcript"] == " ".join(w["word"] for w in original), str(row["transcript"]))


def test_real_rerender(cfg, home: Path):
    print("\n3) Re-render real end-to-end y fallo atomico")
    source = make_synthetic_source(cfg, home / "fuente_real.mp4")
    original = make_words()
    clip = register_clip(cfg, "real", source, original, real_video=True)
    edited = copy.deepcopy(original)
    edited[0]["word"] = "CoroClip"
    edited[2]["deleted"] = True
    edited[3]["deleted"] = True
    pending = save_clip_transcript(clip["id"], edited, cfg)
    check("duracion estimada cerca de 4 s", 3.8 <= pending["estimated_duration"] <= 4.1,
          str(pending["estimated_duration"]))

    updated = editor.rerender_clip(clip["id"], cfg, subtitle_style="karaoke", log=QUIET)
    video = Path(updated["path"])
    info = probe(video, cfg)
    check("el re-render existe y dura aproximadamente 4 s",
          video.is_file() and 3.5 <= info.duration <= 4.4, str(info.duration))
    check("el resultado es mas corto que el original", info.duration < 5.5, str(info.duration))

    folder = Path(clip["folder"])
    meta = read_json(folder / "metadata.json", {})
    ass = (folder / "subtitles.ass").read_text(encoding="utf-8")
    check("ASS contiene la palabra corregida", "CoroClip" in ass)
    check("ASS omite las palabras eliminadas", "tramo" not in ass and "central" not in ass)
    check("metadata guarda la nueva duracion y estilo",
          abs(meta["duration"] - info.duration) < 0.15 and meta["subtitle_style"] == "karaoke",
          f"{meta['duration']} vs {info.duration}")
    check("metadata marca edited y conserva el snapshot",
          meta["edited"] is True and meta["original_words"] == original)
    check("words guardadas vuelven a ser relativas al nuevo clip",
          meta["words"][0]["start"] < 0.2 and all(not w["deleted"] for w in meta["words"]))

    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        row = state.get_clip(clip["id"])
    finally:
        state.close()
    check("state.db sincroniza duracion y edicion",
          abs(row["duration"] - meta["duration"]) < 0.01 and row["edited"] == 1)

    previous_video = video.read_bytes()
    previous_ass = (folder / "subtitles.ass").read_bytes()
    saved_render = editor.render.render_clip

    def broken_render(*args, **kwargs):
        Path(args[3]).write_bytes(b"render incompleto")
        raise RuntimeError("fallo simulado de FFmpeg")

    editor.render.render_clip = broken_render
    try:
        try:
            editor.rerender_clip(clip["id"], cfg, log=QUIET)
            check("el fallo simulado se propaga", False)
        except RuntimeError as exc:
            check("el fallo simulado se propaga", "fallo simulado" in str(exc))
    finally:
        editor.render.render_clip = saved_render
    check("un fallo deja el MP4 previo intacto", video.read_bytes() == previous_video)
    check("un fallo deja el ASS previo intacto", (folder / "subtitles.ass").read_bytes() == previous_ass)
    check("no quedan temporales de re-render",
          not list(folder.glob("*.rerender.tmp.mp4"))
          and not (folder / "subtitles.rerender.tmp.ass").exists())


def request(port: int, method: str, path: str, body=None, *, token: bool = True,
            host: str | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if token:
        headers["X-Token"] = gui.TOKEN
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw.decode("utf-8", "replace")
        return response.status, payload
    finally:
        conn.close()


def test_http_endpoints(cfg, home: Path):
    print("\n4) Endpoints HTTP, validaciones y cola asincrona")
    source = home / "http_fuente.mp4"
    source.write_bytes(b"FUENTE" * 32)
    words = make_words()
    clip = register_clip(cfg, "http", source, words)
    missing = register_clip(cfg, "missing", home / "no_existe_fuente.mp4", make_words())
    old = register_clip(cfg, "old", source, None)

    hub = gui.Hub(cfg)
    server = gui._Server(("127.0.0.1", 0), gui.make_handler(hub, "<html>CoroClip</html>"))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    saved_rerender = gui.rerender_clip
    try:
        for method, suffix, body in (
            ("GET", "transcript", None),
            ("PUT", "transcript", {"words": words}),
            ("POST", "transcript/reset", {}),
            ("POST", "rerender", {}),
        ):
            status, _ = request(port, method, f"/api/clips/{clip['id']}/{suffix}", body, token=False)
            check(f"{method} {suffix} sin X-Token -> 403", status == 403, str(status))

        status, _ = request(port, "GET", f"/api/clips/{clip['id']}/transcript",
                            host="evil.example")
        check("Host ajeno tambien bloquea transcript", status == 403)
        status, data = request(port, "GET", f"/api/clips/{clip['id']}/transcript")
        check("GET transcript valido -> 200 y estado completo",
              status == 200 and data["clip_id"] == clip["id"] and len(data["words"]) == 6
              and data["can_rerender"] is True and data["estimated_duration"] == 6.0,
              str(data)[:300])
        status, _ = request(port, "GET", "/api/clips/no-existe/transcript")
        check("GET clip inexistente -> 404", status == 404)

        deleted_all = [dict(word, deleted=True) for word in words]
        status, data = request(port, "PUT", f"/api/clips/{clip['id']}/transcript",
                               {"words": deleted_all})
        check("PUT borrando todo -> 400", status == 400 and "No puedes eliminar" in data["error"],
              str(data))
        check("PUT invalido no crea snapshot",
              "original_words" not in read_json(Path(clip["folder"]) / "metadata.json", {}))

        corrected = copy.deepcopy(words)
        corrected[0]["word"] = "TextoHTTP"
        status, data = request(port, "PUT", f"/api/clips/{clip['id']}/transcript",
                               {"words": corrected})
        check("PUT valido guarda y devuelve estado", status == 200 and data["has_original"] is True)
        status, data = request(port, "POST", f"/api/clips/{clip['id']}/transcript/reset", {})
        check("POST reset -> 200 y texto restaurado",
              status == 200 and data["words"][0]["word"] == "hola", str(data)[:200])
        status, _ = request(port, "POST", f"/api/clips/{old['id']}/transcript/reset", {})
        check("reset sin historial -> 400", status == 400)

        jobs_before = len(hub.jobs)
        status, data = request(port, "POST", f"/api/clips/{missing['id']}/rerender", {})
        check("fuente ausente -> 409 JSON claro",
              status == 409 and "video fuente original" in data["error"], str(data))
        check("fuente ausente no encola", len(hub.jobs) == jobs_before)
        status, data = request(port, "POST", f"/api/clips/{old['id']}/rerender", {})
        check("clip viejo sin words -> 409", status == 409 and "palabra por palabra" in data["error"],
              str(data))

        started = threading.Event()
        release = threading.Event()
        seen = {}

        def fake_rerender(clip_id, cfg_, **kwargs):
            seen["clip_id"] = clip_id
            seen["stop_event"] = kwargs.get("stop_event")
            started.set()
            release.wait(10)
            return load_clip(cfg_, clip_id)

        gui.rerender_clip = fake_rerender
        status, data = request(port, "POST", f"/api/clips/{clip['id']}/rerender",
                               {"subtitle_style": "neon"})
        check("rerender valido -> 202 con job_id", status == 202 and data["ok"] is True
              and bool(data.get("job_id")), str(data))
        job_id = data.get("job_id", "")
        check("el trabajo rerender llego al worker", started.wait(5))
        check("el Job pasa su stop_event", seen.get("stop_event") is not None)
        status, data = request(port, "POST", f"/api/clips/{clip['id']}/rerender", {})
        check("segundo rerender del mismo clip -> 409", status == 409, str(data))
        release.set()
        check("trabajo asincrono termina correctamente",
              wait_until(lambda: hub.jobs[job_id].status == "done"))
        task = hub.queue.get(hub.jobs[job_id].task_id)
        check("TaskQueue usa el tipo rerender", task["kind"] == "rerender" and task["status"] == "done")
    finally:
        gui.rerender_clip = saved_rerender
        release = locals().get("release")
        if release is not None:
            release.set()
        server.shutdown()
        server.server_close()
        hub.queue.close()


def main() -> int:
    temp_base = Path(tempfile.gettempdir()) / "opencode"
    temp_base.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="coroclip-text-editor-", dir=temp_base))
    try:
        cfg = configure(home)
        test_time_engine()
        test_snapshot_and_reset(cfg, home)
        test_real_rerender(cfg, home)
        test_http_endpoints(cfg, home)
        print(f"\n[ok] Editor de texto backend: {len(CHECKS)} verificaciones pasaron.")
        return 0
    except Exception:
        traceback.print_exc()
        print(f"\n[x] Editor de texto backend: fallo tras {len(CHECKS)} verificaciones.")
        return 1
    finally:
        shutil.rmtree(home, ignore_errors=True)
        print("[ok] temporales eliminados")


if __name__ == "__main__":
    raise SystemExit(main())
