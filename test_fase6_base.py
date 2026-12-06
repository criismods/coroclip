# Pruebas de la fase 6 "base": cola persistente, palabras por clip,
# hardening local de la GUI, persistencia del Pool IA y fixes de directos.
#
# Ejecutar desde la carpeta del proyecto:
#   python test_fase6_base.py
#
# No toca el proyecto real: usa un COROCLIP_HOME temporal y lo borra al
# final. Todas las llamadas externas estan simuladas (mocks); sin Internet.

from __future__ import annotations

import http.client
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import coroclip.gui as gui
import coroclip.live as live
import coroclip.pipeline as pipeline
from coroclip import llm, transcribe
from coroclip.analyze import Candidate
from coroclip.config import load_config
from coroclip.metadata import normalize_metadata
from coroclip.state import State
from coroclip.taskqueue import TaskQueue
from coroclip.util import write_json

QUIET = lambda *a, **k: None  # noqa: E731
CHECKS: list = []


def check(name: str, condition: bool, detail: str = ""):
    CHECKS.append((name, bool(condition)))
    mark = "ok" if condition else "FALLO"
    print(f"  [{mark}] {name}" + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def wait_until(predicate, timeout: float = 10.0, step: float = 0.02) -> bool:
    """Espera activa corta para condiciones de hilos (sin sleeps largos)."""
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def fake_clip_dict(clip_id: str = "clipfake") -> dict:
    return {
        "id": clip_id, "title": "Titulo fake", "cover_title": "PORTADA",
        "summary": "resumen", "caption": "caption", "hashtags": ["#test"],
        "path": "", "cover": "", "start": 0.0, "end": 30.0, "score": 0.9,
        "kind": "clip", "source": "demo.mp4", "folder": "",
    }


# --------------------------------------------------------------------------
# 1) TaskQueue: prioridad, recuperacion tras reinicio y cancelacion
# --------------------------------------------------------------------------

def test_taskqueue(home: Path):
    print("\n1) TaskQueue: prioridad, recuperacion y cancelacion")
    db = home / "data" / "queue_test.db"
    q = TaskQueue(db, log=QUIET, start_workers=False)
    order: list = []
    gate = threading.Event()
    started: dict = {}

    def handler(payload, ctx):
        name = payload["name"]
        order.append(name)
        started[name] = threading.Event()
        started[name].set()
        if payload.get("block"):
            gate.wait(10)
        if payload.get("watch_stop"):
            ctx.stop_event.wait(10)
        return name

    q.register("render", handler)
    q.register("publish", lambda p, ctx: order.append(p["name"]) or p["name"])

    # Prioridad: A(0) bloquea el worker; B(10) y C(5) esperan en cola.
    a = q.submit("render", {"name": "A", "block": True}, priority=0)
    q.start_workers()
    check("worker pesado arranca", wait_until(lambda: "A" in started))
    c = q.submit("render", {"name": "C"}, priority=5)
    b = q.submit("render", {"name": "B"}, priority=10)
    gate.set()
    q.wait(c, timeout=10)
    check("prioridad: mayor va antes (A, B, C)", order[:3] == ["A", "B", "C"], str(order))
    check("estados done persistidos", q.get(b)["status"] == "done" and q.get(a)["attempts"] == 1)

    # Cancelar una tarea en cola: nunca llega a ejecutarse.
    gate2 = threading.Event()
    started.clear()

    def handler2(payload, ctx):
        order.append(payload["name"])
        started[payload["name"]] = True
        if payload.get("block"):
            gate2.wait(10)
        if payload.get("watch_stop"):
            ctx.stop_event.wait(10)
        return payload["name"]

    q.register("render", handler2)
    e = q.submit("render", {"name": "E", "block": True}, priority=0)
    f = q.submit("render", {"name": "F"}, priority=0)
    check("E en ejecucion", wait_until(lambda: "E" in started))
    check("cancelar tarea en cola", q.cancel(f) is True)
    gate2.set()
    q.wait(e, timeout=10)
    check("tarea cancelada no se ejecuta", q.get(f)["status"] == "cancelled" and "F" not in order)

    # Cancelar la que corre: el stop_event existente la detiene.
    g = q.submit("render", {"name": "G", "watch_stop": True}, priority=0)
    check("G en ejecucion", wait_until(lambda: "G" in started))
    check("cancelar tarea en ejecucion", q.cancel(g) is True)
    outcome = q.wait(g, timeout=10)
    check("tarea detenida queda cancelled", outcome["status"] == "cancelled", str(outcome))

    # Worker liviano (publish) en paralelo al pesado bloqueado.
    gate3 = threading.Event()
    q.register("render", lambda p, ctx: (order.append(p["name"]), gate3.wait(10))[1])
    h = q.submit("render", {"name": "H"}, priority=0)
    p = q.submit("publish", {"name": "P"}, priority=0)
    check("publish corre mientras el pesado esta ocupado",
          q.wait(p, timeout=5)["status"] == "done" and q.get(h)["status"] == "running")
    gate3.set()
    q.wait(h, timeout=10)

    # Recuperacion: una tarea 'running' de otra sesion vuelve a 'queued'.
    with q._db_lock:
        q.conn.execute("UPDATE tasks SET status='running', started_at=NULL WHERE id=?", (b,))
    q.close()
    q2 = TaskQueue(db, log=QUIET, start_workers=False)
    check("running de sesion anterior -> queued", q2.get(b)["status"] == "queued")
    q2.register("render", lambda p, ctx: order.append(p["name"] + "2") or p["name"])
    q2.start_workers()
    outcome = q2.wait(b, timeout=10)
    check("tarea recuperada se reejecuta", outcome["status"] == "done" and "B2" in order)
    check("attempts incrementado", q2.get(b)["attempts"] == 2)
    q2.close()


# --------------------------------------------------------------------------
# 2) Hub: coexistencia de directo + trabajo de archivo y prioridades
# --------------------------------------------------------------------------

def test_hub_coexistence(home: Path, cfg):
    print("\n2) Hub: directo + archivo coexisten; manual > ventana de directo")
    saved_watch, saved_process = gui.watch, gui.process_video
    live_started = threading.Event()
    release_file = threading.Event()
    process_calls: list = []

    def fake_watch(url, cfg_, **kwargs):
        live_started.set()
        kwargs["stop_event"].wait(15)
        return []

    def fake_process(source, cfg_, **kwargs):
        process_calls.append(str(source))
        release_file.wait(15)
        return [fake_clip_dict()]

    gui.watch, gui.process_video = fake_watch, fake_process
    hub = gui.Hub(cfg)
    try:
        video = home / "video.mp4"
        video.write_bytes(b"FAKE" * 64)
        live_job = hub.start({"kind": "live", "source": "https://x.example/directo"})
        check("captura del directo arranca fuera de la cola", live_started.wait(5))
        check("directo sin tarea de cola", live_job.task_id is None)

        file_job = hub.start({"kind": "file", "source": str(video)})
        check("archivo coexiste con el directo (sin RuntimeError)",
              file_job.status == "running" and live_job.status == "running")
        check("trabajo de archivo espera/usa la cola", file_job.task_id is not None)
        check("prioridad manual alta",
              hub.queue.get(file_job.task_id)["priority"] == gui.PRIORITY_MANUAL)
        release_file.set()
        check("archivo termina mientras el directo sigue",
              wait_until(lambda: file_job.status == "done") and live_job.status == "running")
        check("active sigue apuntando al directo en curso",
              wait_until(lambda: hub.active is live_job))

        # Ventana de directo via runner: prioridad baja y payload sin secretos.
        cfg.publish["tiktok"]["access_token"] = "secreto-tiktok-xyz"
        window = home / "ventana.mp4"
        window.write_bytes(b"FAKE" * 64)
        runner = hub._window_runner(live_job, cfg)
        clips = runner(window, options={"max_clips": 1})
        check("runner devuelve los clips de la ventana", len(clips) == 1)
        window_tasks = [t for t in hub.queue.list_tasks(50)
                        if "live_window" in (t["payload"] or {})]
        check("ventana encolada con prioridad baja",
              bool(window_tasks) and window_tasks[0]["priority"] == gui.PRIORITY_LIVE)
        raw = json.dumps(window_tasks[0]["payload"], ensure_ascii=False)
        check("payload persistido sin secretos", "secreto-tiktok-xyz" not in raw)

        # Segundo directo rechazado; archivo + directo siguen siendo compatibles.
        try:
            hub.start({"kind": "live", "source": "https://x.example/otro"})
            check("segundo directo rechazado", False)
        except RuntimeError:
            check("segundo directo rechazado", True)

        hub.stop(live_job.id)
        check("directo detenido", wait_until(lambda: live_job.status != "running"))
    finally:
        gui.watch, gui.process_video = saved_watch, saved_process
        hub.queue.close()


# --------------------------------------------------------------------------
# 3) GUI: Host invalido -> 403, X-Token en GET y ?t= en /media/*
# --------------------------------------------------------------------------

def _request(port: int, method: str, path: str, *, token: str | None = None,
             host: str | None = None, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {}
    if host is not None:
        headers["Host"] = host
    if token is not None:
        headers["X-Token"] = token
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=body, headers=headers)
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, data


def test_http_security(home: Path, cfg):
    print("\n3) GUI: Host, X-Token en GET y ?t= en /media/*")
    # Clip falso registrado para probar /media/cover/.
    folder = Path(cfg.out) / "clips" / "cliphttp"
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / "video.mp4"
    video.write_bytes(b"FAKE_MP4" * 32)
    cover = folder / "portada.jpg"
    cover.write_bytes(b"FAKE_JPG")
    write_json(folder / "metadata.json", {"title": "Clip HTTP"})
    state = State(Path(cfg.data) / "state.db")
    state.add_clip("cliphttp", "demo.mp4", 0.0, 30.0, 0.9, video, cover, "Clip HTTP", "cap")
    state.close()

    hub = gui.Hub(cfg)
    server = gui._Server(("127.0.0.1", 0), gui.make_handler(hub, "<html>__TOKEN__</html>"))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token = gui.TOKEN
    try:
        status, _ = _request(port, "GET", "/")
        check("index sigue abierto (sin token)", status == 200)

        status, _ = _request(port, "GET", "/api/info")
        check("GET /api/info sin token -> 403", status == 403)
        status, _ = _request(port, "GET", "/api/info", token=token)
        check("GET /api/info con token -> 200", status == 200)
        status, body = _request(port, "GET", "/api/info", token=token, host="evil.example")
        check("Host invalido -> 403 (aun con token)", status == 403)
        status, _ = _request(port, "GET", "/api/info", token=token, host=f"localhost:{port}")
        check("Host localhost:<puerto> aceptado", status == 200)
        status, _ = _request(port, "GET", "/api/info", token=token, host=f"127.0.0.1:{port + 1}")
        check("Host con otro puerto -> 403", status == 403)

        for path in ("/api/clips", "/api/jobs", "/api/queue"):
            status, _ = _request(port, "GET", path)
            check(f"GET {path} sin token -> 403", status == 403)
            status, body = _request(port, "GET", path, token=token)
            check(f"GET {path} con token -> 200", status == 200)
        status, body = _request(port, "GET", "/api/queue", token=token)
        check("/api/queue devuelve tasks", b"tasks" in body)
        status, _ = _request(port, "GET", "/api/jobs/noexiste", token=token)
        check("GET /api/jobs/<id> protegido y responde", status == 404)

        status, _ = _request(port, "GET", "/media/cover/cliphttp")
        check("/media/* sin token -> 403", status == 403)
        status, _ = _request(port, "GET", f"/media/cover/cliphttp?t={token}")
        check("/media/* con ?t= -> 200", status == 200)
        status, _ = _request(port, "GET", "/media/cover/cliphttp", token=token)
        check("/media/* con X-Token -> 200", status == 200)
        status, _ = _request(port, "GET", "/media/cover/cliphttp?t=incorrecto")
        check("/media/* con token malo -> 403", status == 403)
        status, _ = _request(port, "GET", f"/media/video/cliphttp?t={token}")
        check("/media/video con ?t= -> 200", status == 200)

        status, body = _request(port, "POST", "/api/queue/cancel", token=token,
                                body=json.dumps({"id": "no-existe"}).encode())
        check("POST /api/queue/cancel responde", status == 200 and json.loads(body)["ok"] is False)
        status, _ = _request(port, "POST", "/api/queue/cancel",
                             body=json.dumps({"id": "x"}).encode())
        check("POST sin token -> 403", status == 403)

        # Error 500 en GET: mensaje corto al cliente, detalle solo al log.
        saved_list = gui.list_clips

        def broken_list(*a, **k):
            raise RuntimeError("detalle-interno-que-no-debe-filtrarse")

        gui.list_clips = broken_list
        try:
            status, body = _request(port, "GET", "/api/clips", token=token)
            text = body.decode("utf-8", "replace")
            check("500 GET con mensaje corto", status == 500 and "Error interno" in text)
            check("500 GET no filtra el detalle", "detalle-interno" not in text)
            log_file = Path(cfg.data) / "logs" / "gui.log"
            check("detalle queda en el log interno",
                  log_file.exists() and "detalle-interno" in log_file.read_text(encoding="utf-8"))
        finally:
            gui.list_clips = saved_list
    finally:
        server.shutdown()
        server.server_close()
        hub.queue.close()


# --------------------------------------------------------------------------
# 4) Pool IA: persistencia sin secretos y linea [llm] ok via ...
# --------------------------------------------------------------------------

def test_pool_persistence(home: Path, cfg):
    print("\n4) Pool IA: data/pool_state.json sin secretos + log de proveedor")
    saved_post = llm._pool_post_json
    saved_env = {k: os.environ.get(k) for k in ("GEMINI_API_KEY", "GROQ_API_KEY")}
    try:
        os.environ["GEMINI_API_KEY"] = "secreto-gemini-12345"
        os.environ["GROQ_API_KEY"] = "secreto-groq-67890"
        llm.reset_pool_state()
        llm.configure_pool_persistence(Path(cfg.data))
        llm._POOL_STATE.cooldown("gemini", 900, "HTTP 429 (limite de uso)")
        llm._POOL_STATE.disable("groq", "HTTP 401 (clave/permisos)")
        llm._POOL_STATE.mark_ok("mistral", 120)

        path = Path(cfg.data) / "pool_state.json"
        check("pool_state.json creado", path.exists())
        raw = path.read_text(encoding="utf-8")
        check("persistencia sin API keys",
              "secreto-gemini-12345" not in raw and "secreto-groq-67890" not in raw
              and "api_key" not in raw.lower())
        data = json.loads(raw)
        check("cooldown con expiracion futura",
              data["providers"]["gemini"]["cooldown_until_wall"] > time.time() + 800)
        check("descarte persistido", data["providers"]["groq"]["disabled_for_session"] is True)

        # Simula reinicio: memoria vacia y recarga desde disco.
        with llm._POOL_STATE._lock:
            llm._POOL_STATE._entries.clear()
        restored = llm.configure_pool_persistence(Path(cfg.data))
        check("recarga al arrancar", restored >= 3)
        remaining = llm._POOL_STATE.get("gemini")["cooldown_until"] - time.monotonic()
        check("cooldown reconvertido a monotonic", 800 < remaining <= 900, str(remaining))
        check("descarte sigue activo tras reinicio",
              llm._POOL_STATE.get("groq")["disabled_for_session"] is True)

        cfg.llm["enabled"] = True
        entries = {p["id"]: p for p in llm.pool_status(cfg)}
        check("pool_status ve el cooldown persistido", entries["gemini"]["state"] == "cooldown")
        check("pool_status ve el descarte persistido", entries["groq"]["state"] == "disabled")

        # Cooldown vencido en disco -> vuelve a estar listo al recargar.
        data["providers"]["gemini"]["cooldown_until_wall"] = time.time() - 10
        write_json(path, data)
        with llm._POOL_STATE._lock:
            llm._POOL_STATE._entries.clear()
        llm.configure_pool_persistence(Path(cfg.data))
        check("cooldown vencido no se arrastra",
              llm._POOL_STATE.get("gemini")["cooldown_until"] <= time.monotonic())

        # Llamada exitosa: linea corta con el proveedor que resolvio.
        llm.reset_pool_state()
        llm._pool_post_json = lambda url, payload, headers, timeout: {
            "choices": [{"message": {"content": '{"ok": true}'}}]
        }
        cfg.llm["mode"] = "pool"
        lines: list = []
        result = llm.chat_json("system", "user", cfg, log=lines.append)
        check("chat_json resuelve via pool (mock)", result == {"ok": True})
        ok_lines = [line for line in lines if line.startswith("[llm] ok via ")]
        check("linea [llm] ok via <proveedor> (<s>s)",
              bool(ok_lines) and ok_lines[0].startswith("[llm] ok via gemini ("),
              str(lines))
    finally:
        llm._pool_post_json = saved_post
        llm.configure_pool_persistence(None)
        llm.reset_pool_state()
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# --------------------------------------------------------------------------
# 5) normalize_metadata: clips viejos sin words + conservacion de campos
# --------------------------------------------------------------------------

def test_metadata():
    print("\n5) normalize_metadata: compatibilidad con clips viejos")
    old = {"titulo": "Viejo", "gancho": "g", "inicio": 1, "fin": 9, "score": 0.7,
           "hashtags": "#uno #dos"}
    meta = normalize_metadata(old)
    check("clip viejo carga igual", meta["title"] == "Viejo" and meta["start"] == 1.0
          and meta["hashtags"] == ["#uno", "#dos"])
    check("clip viejo no inventa words", "words" not in meta and "viral_breakdown" not in meta)

    words = [{"word": "hola", "start": 0.0, "end": 0.4, "deleted": False, "corrected": False}]
    breakdown = {"hook": 0.9, "ritmo": 0.5, "claridad": 0.7, "debate": 0.2}
    new = normalize_metadata({"title": "Nuevo", "words": words, "viral_breakdown": breakdown})
    check("words se conserva", new["words"] == words)
    check("viral_breakdown se conserva", new["viral_breakdown"] == breakdown)
    ref = normalize_metadata({"title": "Ref", "words_file": "words.json"})
    check("words_file se conserva", ref["words_file"] == "words.json")
    check("normalize(None) sigue vacio y valido", normalize_metadata(None)["title"] == "")


# --------------------------------------------------------------------------
# 6) Palabras por clip: tiempos relativos, condensado y words.json
# --------------------------------------------------------------------------

def test_words(home: Path):
    print("\n6) Palabras por clip: relativas, condensadas y words.json")
    transcript = {"segments": [{
        "start": 10.0, "end": 14.0, "text": "hola mundo",
        "words": [{"start": 10.0, "end": 10.5, "word": " hola"},
                  {"start": 11.0, "end": 11.6, "word": " mundo"}],
    }]}
    words = transcribe.words_between(transcript, 10.0, 14.0)
    check("palabras relativas al clip", words[0]["start"] == 0.0 and words[1]["start"] == 1.0)
    check("esquema del editor", words[0]["word"] == "hola"
          and words[0]["deleted"] is False and words[0]["corrected"] is False)

    condensed = {"segments": [{
        "start": 10.0, "end": 14.0, "text": "a b",
        "words": [{"start": 10.2, "end": 10.6, "word": "a"},
                  {"start": 13.2, "end": 13.8, "word": "b"}],
    }]}
    words = transcribe.words_between(condensed, 10.0, 14.0, segments=[(10.0, 11.0), (13.0, 14.0)])
    check("condensado remapea a la linea concatenada",
          len(words) == 2 and words[0]["start"] == 0.2 and words[1]["start"] == 1.2,
          str(words))
    check("sin transcripcion devuelve []", transcribe.words_between(None, 0, 10) == [])

    folder = home / "words_test"
    folder.mkdir(parents=True, exist_ok=True)
    payload: dict = {}
    pipeline._attach_words(payload, folder, words)
    check("pocas palabras quedan inline", payload.get("words") == words and "words_file" not in payload)
    many = [{"word": f"w{i}", "start": i * 0.1, "end": i * 0.1 + 0.05,
             "deleted": False, "corrected": False} for i in range(250)]
    payload = {}
    pipeline._attach_words(payload, folder, many)
    check("mas de 200 palabras van a words.json",
          payload.get("words_file") == "words.json" and "words" not in payload
          and (folder / "words.json").exists())
    check("words.json con el contenido completo",
          len(json.loads((folder / "words.json").read_text(encoding="utf-8"))) == 250)


# --------------------------------------------------------------------------
# 7) pipeline.process_video escribe words + viral_breakdown (mocks)
# --------------------------------------------------------------------------

def test_pipeline_words(home: Path, cfg):
    print("\n7) process_video: metadata.json con words y viral_breakdown")
    saved = {
        "probe": pipeline.probe,
        "transcribe": transcribe.transcribe,
        "find_candidates": pipeline.analyze.find_candidates,
        "build_metadata": pipeline.metadata.build_metadata,
        "build_ass": pipeline.subtitles.build_ass,
        "render_clip": pipeline.render.render_clip,
        "generate_cover": pipeline.cover_module.generate_cover,
        "publish_clip": pipeline.publish_clip,
    }

    def make_transcript(count: int):
        words = [{"start": round(10.0 + i * 0.1, 3), "end": round(10.05 + i * 0.1, 3),
                  "word": f"palabra{i}"} for i in range(count)]
        return {"language": "es", "language_probability": 0.9,
                "segments": [{"start": 10.0, "end": 40.0,
                              "text": " ".join(w["word"] for w in words), "words": words}]}

    transcript_holder = {"data": make_transcript(4)}

    def fake_render(source, start, end, out_path, cfg_, **kwargs):
        Path(out_path).write_bytes(b"FAKE_MP4" * 16)
        return Path(out_path)

    def fake_cover(source, start, end, out_path, cfg_, **kwargs):
        Path(out_path).write_bytes(b"FAKE_JPG")
        return Path(out_path)

    try:
        pipeline.probe = lambda *a, **k: SimpleNamespace(
            width=1920, height=1080, fps=30.0, duration=120.0, has_audio=True)
        transcribe.transcribe = lambda *a, **k: transcript_holder["data"]
        pipeline.analyze.find_candidates = lambda *a, **k: [
            Candidate(10.0, 40.0, 0.8,
                      {"pico": 0.9, "habla": 0.7, "dinamica": 0.5, "lexico": 0.4},
                      "momento de prueba")
        ]
        pipeline.metadata.build_metadata = lambda *a, **k: {
            "title": "Titulo palabras", "hook": "gancho", "summary": "resumen",
            "caption": "caption", "hashtags": ["#test"], "cover_title": "PORTADA",
        }
        pipeline.subtitles.build_ass = lambda *a, **k: None
        pipeline.render.render_clip = fake_render
        pipeline.cover_module.generate_cover = fake_cover
        pipeline.publish_clip = lambda *a, **k: {}

        source = home / "fuente.mp4"
        source.write_bytes(b"FAKE" * 64)
        clips = pipeline.process_video(source, cfg, log=QUIET)
        check("clip generado con mocks", len(clips) == 1)
        meta = json.loads((Path(clips[0]["folder"]) / "metadata.json").read_text(encoding="utf-8"))
        check("metadata.json trae words", len(meta.get("words") or []) == 4)
        check("words en tiempos relativos", meta["words"][0]["start"] == 0.0)
        check("viral_breakdown escrito", set(meta.get("viral_breakdown") or {}) ==
              {"hook", "ritmo", "claridad", "debate"})
        check("breakdown en rango 0-1",
              all(0.0 <= v <= 1.0 for v in meta["viral_breakdown"].values()))
        check("normalize conserva lo escrito",
              normalize_metadata(meta)["viral_breakdown"] == meta["viral_breakdown"])

        # Mas de 200 palabras: el clip referencia words.json.
        transcript_holder["data"] = make_transcript(250)
        pipeline.metadata.build_metadata = lambda *a, **k: {
            "title": "Titulo largo", "hook": "gancho", "summary": "resumen",
            "caption": "caption", "hashtags": ["#test"], "cover_title": "PORTADA",
        }
        clips = pipeline.process_video(source, cfg, log=QUIET)
        folder = Path(clips[0]["folder"])
        meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        check("clip largo usa words.json", meta.get("words_file") == "words.json"
              and "words" not in meta and (folder / "words.json").exists())
    finally:
        pipeline.probe = saved["probe"]
        transcribe.transcribe = saved["transcribe"]
        pipeline.analyze.find_candidates = saved["find_candidates"]
        pipeline.metadata.build_metadata = saved["build_metadata"]
        pipeline.subtitles.build_ass = saved["build_ass"]
        pipeline.render.render_clip = saved["render_clip"]
        pipeline.cover_module.generate_cover = saved["generate_cover"]
        pipeline.publish_clip = saved["publish_clip"]


# --------------------------------------------------------------------------
# 8) Directos: techo del umbral y descarte de ventana muda
# --------------------------------------------------------------------------

def test_live_fixes(home: Path, cfg):
    print("\n8) Directos: umbral <= 0.88 y ventana sin voz omitida")
    check("techo del umbral adaptativo",
          live._live_threshold([0.99] * 10, 0.72, 0.5) <= 0.88)
    check("techo tambien con floor alto", live._live_threshold([], 0.95, 0.12) == 0.88)
    check("umbral normal sin techo", live._live_threshold([0.1] * 10, 0.72, 0.12) == 0.72)

    check("ventana muda detectada", pipeline.voiceless_window(
        {"segments": [{"words": [], "text": ""}], "language_probability": 0.2}) is True)
    check("ventana con voz no se descarta", pipeline.voiceless_window(
        {"segments": [{"words": [{"word": "hola"}], "text": "hola"}],
         "language_probability": 0.2}) is False)
    check("confianza alta no se descarta", pipeline.voiceless_window(
        {"segments": [{"words": [], "text": ""}], "language_probability": 0.9}) is False)
    check("sin transcripcion no se descarta", pipeline.voiceless_window(None) is False)

    # Integracion: watch omite la ventana muda y no llama a process_video.
    saved = {
        "resolve_stream": live.resolve_stream,
        "Popen": live.subprocess.Popen,
        "audio_envelope": live.audio_envelope,
        "concat": live._concat,
        "transcribe": transcribe.transcribe,
        "process_video": live.process_video,
    }
    logs: list = []
    process_calls: list = []

    class FakeRecorder:
        """Crea las partes .ts al arrancar; poll()=0 termina la captura luego."""

        def __init__(self, cmd, *a, **k):
            parts_dir = Path(str(cmd[-1])).parent
            for index in range(8):
                part = parts_dir / f"part_{index:05d}.ts"
                part.write_bytes(b"TS" * 2048)

        def poll(self):
            return 0

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def fake_concat(parts, out_path, cfg_, log=None):
        Path(out_path).write_bytes(b"FAKE_WINDOW" * 64)
        return Path(out_path)

    try:
        live.resolve_stream = lambda url, quality="best", cfg=None: ["http://mock/stream"]
        live.subprocess.Popen = FakeRecorder
        live.audio_envelope = lambda part, cfg_: ([0.0, 1.0], [-5.0, -5.0])
        live._concat = fake_concat
        transcribe.transcribe = lambda *a, **k: {
            "segments": [{"words": [], "text": ""}], "language_probability": 0.2,
        }
        live.process_video = lambda *a, **k: process_calls.append(1) or []
        cfg.live["cooldown"] = 0
        cfg.live["trigger_floor"] = 0.1
        cfg.live["trigger_margin"] = 0.0
        cfg.live["fallback_seconds"] = 9999
        produced = live.watch("https://x.example/directo", cfg, log=logs.append)
        check("ventana muda omitida en watch",
              any("[aviso] ventana sin voz; omitida" in line for line in logs),
              str(logs[-6:]))
        check("no se renderiza silencio por respaldo", not process_calls and produced == [])
    finally:
        live.resolve_stream = saved["resolve_stream"]
        live.subprocess.Popen = saved["Popen"]
        live.audio_envelope = saved["audio_envelope"]
        live._concat = saved["concat"]
        transcribe.transcribe = saved["transcribe"]
        live.process_video = saved["process_video"]


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="coroclip-fase6-"))
    os.environ["COROCLIP_HOME"] = str(home)
    try:
        cfg = load_config(home)
        test_taskqueue(home)
        test_hub_coexistence(home, cfg)
        test_http_security(home, cfg)
        test_pool_persistence(home, cfg)
        test_metadata()
        test_words(home)
        test_pipeline_words(home, cfg)
        test_live_fixes(home, cfg)
        print(f"\n[ok] Fase 6 base: {len(CHECKS)} verificaciones pasaron.")
        return 0
    except Exception:
        import traceback
        traceback.print_exc()
        print(f"\n[x] Fase 6 base: fallo tras {len(CHECKS)} verificaciones.")
        return 1
    finally:
        os.environ.pop("COROCLIP_HOME", None)
        shutil.rmtree(home, ignore_errors=True)
        print("[ok] temporales eliminados")


if __name__ == "__main__":
    raise SystemExit(main())
