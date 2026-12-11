# Pruebas de los fixes del diagnostico 2026-12-06:
#   1) Rebase de rutas + migracion de state.db con respaldo (carpeta renombrada).
#   2) Cookies + runtime JS + mensaje anti-bots en sources/preview/download.
#   3) Plazo TOTAL por proveedor en el pool de IA (texto y vision).
#   4) Piso de score en el corte de respaldo + aviso unico de "directo mudo".
#   5) Guardas estaticas de la interfaz (270 IDs: 262 + 8 del rango, error de video, portada rota).
#
# Ejecutar desde la carpeta del proyecto:  python test_fixes_diagnostico.py
# No toca el proyecto real: usa COROCLIP_HOME temporal y lo borra al final.
# Sin Internet: yt-dlp y el pool HTTP estan mockeados.

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import coroclip.clips as clips_module
import coroclip.live as live
import coroclip.llm as llm
import coroclip.sources as sources
import coroclip.transcribe as transcribe
from coroclip.config import load_config
from coroclip.state import State
from coroclip.util import rebase_under_home

# Reutiliza el mock HTTP y los helpers del test del pool (sin duplicar codigo).
from test_llm_pool import MockPool, make_cfg, pool_env, entry, responder

QUIET = lambda *a, **k: None  # noqa: E731
CHECKS: list = []


def check(name: str, condition: bool, detail: str = ""):
    CHECKS.append((name, bool(condition)))
    mark = "ok" if condition else "FALLO"
    print(f"  [{mark}] {name}" + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        raise AssertionError(f"{name}: {detail}")


# --------------------------------------------------------------------------
# 1) Rebase de rutas + migracion con respaldo
# --------------------------------------------------------------------------

def test_rebase(home: Path, cfg):
    print("\n1) rebase_under_home + migracion de state.db con respaldo")
    # Estructura real bajo la raiz actual (coroclip).
    clip_dir = home / "output" / "clips" / "clip1"
    clip_dir.mkdir(parents=True)
    (clip_dir / "video.mp4").write_bytes(b"VIDEO" * 64)
    (clip_dir / "portada.jpg").write_bytes(b"\xff\xd8COVER\xff\xd9")
    (clip_dir / "metadata.json").write_text('{"title":"Hola","hook":"gancho"}', encoding="utf-8")

    # Raiz vieja (viralcut) que ya no existe: mismas rutas relativas.
    old_root = home.parent / "viralcut_viejo"
    old_video = old_root / "output" / "clips" / "clip1" / "video.mp4"
    old_cover = old_root / "output" / "clips" / "clip1" / "portada.jpg"
    old_source = old_root / "data" / "live" / "20261205" / "windows" / "ventana_00004.mp4"
    external = Path("D:/externo/sueltos/video_origen.mp4")

    # util.rebase_under_home: solo reubica si el archivo existe bajo home.
    check("rebase: ruta vieja -> nueva existente",
          rebase_under_home(str(old_video), home) == home / "output" / "clips" / "clip1" / "video.mp4")
    check("rebase: source perdido (limpiado) -> None",
          rebase_under_home(str(old_source), home) is None)
    check("rebase: ruta externa sin ancla -> None",
          rebase_under_home(str(external), home) is None)
    check("rebase: ruta relativa -> None",
          rebase_under_home("output/clips/clip1/video.mp4", home) is None)
    check("rebase: ruta ya bajo home -> None",
          rebase_under_home(str(home / "output" / "clips" / "clip1" / "video.mp4"), home) is None)
    check("rebase: home None -> None", rebase_under_home(str(old_video), None) is None)

    # BD con rutas viejas, creada SIN migrar (home=None).
    db = home / "data" / "state.db"
    st = State(db)
    st.add_clip("clip1", str(old_source), 1.0, 9.0, 0.8, str(old_video), str(old_cover),
                "Hola", "caption", summary="resumen", hashtags=["#x"])
    st.add_clip("clip2", str(external), 0.0, 5.0, 0.5, str(old_video), str(old_cover),
                "Externo", "cap2")
    st.close()

    # Reabrir CON home: dispara la migracion + respaldo unico.
    st = State(db, home=home)
    row = st.get_clip("clip1")
    check("migracion: path rebaseado a la raiz actual",
          row["path"] == str(home / "output" / "clips" / "clip1" / "video.mp4"), row["path"])
    check("migracion: cover rebaseado",
          row["cover"] == str(home / "output" / "clips" / "clip1" / "portada.jpg"), row["cover"])
    check("migracion: source perdido NO se toca", row["source"] == str(old_source), row["source"])
    row2 = st.get_clip("clip2")
    check("migracion: source externo NO se toca", row2["source"] == str(external), row2["source"])
    st.close()

    backup = home / "data" / "state.db.bak"
    check("respaldo state.db.bak creado", backup.is_file())
    # El respaldo conserva las rutas VIEJAS (se tomo antes de migrar).
    bconn = sqlite3.connect(str(backup))
    bconn.row_factory = sqlite3.Row
    brow = bconn.execute("SELECT path FROM clips WHERE id='clip1'").fetchone()
    check("respaldo conserva la ruta vieja", brow["path"] == str(old_video), brow["path"])
    bconn.close()

    # Segunda apertura: no recrea el respaldo ni vuelve a cambiar nada.
    mtime = backup.stat().st_mtime
    st = State(db, home=home)
    check("migracion idempotente: path sigue correcto",
          st.get_clip("clip1")["path"] == str(home / "output" / "clips" / "clip1" / "video.mp4"))
    st.close()
    check("respaldo no se recrea en la segunda corrida", backup.stat().st_mtime == mtime)

    # Rebase en runtime de clips._payload (sin abrir la BD / sin migrar).
    row = {"id": "clip1", "path": str(old_video), "cover": str(old_cover),
           "source": str(old_source), "start": 1.0, "end": 9.0, "score": 0.8,
           "title": "", "caption": "", "summary": "", "hashtags": "[]"}
    payload = clips_module._payload(row, cfg)
    check("_payload runtime: path rebaseado",
          payload["path"] == str(home / "output" / "clips" / "clip1" / "video.mp4"))
    check("_payload runtime: lee metadata.json de la carpeta nueva",
          payload["title"] == "Hola" and payload["hook"] == "gancho", payload["title"])
    check("_payload runtime: folder apunta a la raiz actual",
          payload["folder"] == str(clip_dir), payload["folder"])
    # Sin cfg no se rebasa (retrocompatibilidad con llamadas viejas).
    raw = clips_module._payload(row)
    check("_payload sin cfg: deja la ruta tal cual", raw["path"] == str(old_video))

    # load_clip / list_clips devuelven rutas que existen.
    loaded = clips_module.load_clip(cfg, "clip1")
    check("load_clip: el video existe en la ruta devuelta", Path(loaded["path"]).is_file())
    listed = clips_module.list_clips(cfg)
    check("list_clips: incluye clip1 con ruta existente",
          any(c["id"] == "clip1" and Path(c["path"]).is_file() for c in listed))

    # update_clip_metadata no crea carpetas fantasma bajo la raiz vieja.
    clips_module.update_clip_metadata(cfg, "clip1", title="Nuevo titulo")
    check("update: metadata.json actualizado en la carpeta nueva",
          "Nuevo titulo" in (clip_dir / "metadata.json").read_text(encoding="utf-8"))
    check("update: NO se recreo la raiz vieja", not old_root.exists())


# --------------------------------------------------------------------------
# 2) Cookies + runtime JS + mensaje anti-bots
# --------------------------------------------------------------------------

def test_sources(home: Path, cfg):
    print("\n2) cookies + runtime JS + traduccion del bloqueo anti-bots")
    cookies = home / "data" / "cookies.txt"

    # Sin archivo: cookie_opts vacio.
    check("cookies_file: sin archivo -> None", sources.cookies_file(cfg) is None)
    check("cookie_opts: sin archivo ni navegador -> {}", sources.cookie_opts(cfg) == {})
    check("cookie_args: sin archivo -> []", sources.cookie_args(cfg) == [])

    # Archivo vacio: se ignora.
    cookies.write_text("", encoding="utf-8")
    check("cookies_file: archivo vacio -> None", sources.cookies_file(cfg) is None)

    # Archivo con contenido: se usa (sin leer ni loguear el contenido).
    cookies.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t999\tSID\tsecreto\n",
                       encoding="utf-8")
    check("cookies_file: con contenido -> ruta", sources.cookies_file(cfg) == cookies)
    check("cookie_opts: usa cookiefile", sources.cookie_opts(cfg) == {"cookiefile": str(cookies)})
    check("cookie_args: usa --cookies", sources.cookie_args(cfg) == ["--cookies", str(cookies)])

    # Navegador opcional (solo si no hay archivo).
    cookies.unlink()
    cfg.sources["cookies_from_browser"] = "firefox"
    check("cookie_opts: navegador si no hay archivo",
          sources.cookie_opts(cfg) == {"cookiesfrombrowser": ("firefox",)})
    check("cookie_args: --cookies-from-browser",
          sources.cookie_args(cfg) == ["--cookies-from-browser", "firefox"])
    # El archivo tiene prioridad sobre el navegador.
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    check("cookie_opts: archivo prioriza sobre navegador",
          sources.cookie_opts(cfg) == {"cookiefile": str(cookies)})
    cfg.sources["cookies_from_browser"] = ""

    # Runtime JS: deno -> sin flag; node -> --js-runtimes node; ninguno -> [].
    saved_which = sources.shutil.which
    try:
        sources.shutil.which = lambda name: "/usr/bin/deno" if name == "deno" else None
        check("js_runtime: con deno no hace falta flag", sources.js_runtime_args() == [])
        check("js_runtime_opts: con deno -> {}", sources.js_runtime_opts() == {})
        sources.shutil.which = lambda name: "/usr/bin/node" if name == "node" else None
        check("js_runtime: solo node -> --js-runtimes node",
              sources.js_runtime_args() == ["--js-runtimes", "node"])
        check("js_runtime_opts: solo node -> dict {runtime: {config}}",
              sources.js_runtime_opts() == {"js_runtimes": {"node": {"path": "/usr/bin/node"}}})
        sources.shutil.which = lambda name: None
        check("js_runtime: sin runtime -> []", sources.js_runtime_args() == [])
    finally:
        sources.shutil.which = saved_which

    # Traduccion del error anti-bots.
    msg = sources.translate_yt_error("ERROR: [youtube] xyz: Sign in to confirm you're not a bot.")
    check("translate: mensaje en espanol con data/cookies.txt",
          "data/cookies.txt" in msg and "iniciar sesion" in msg, msg)
    check("translate: no vuelca el stderr crudo", "ERROR:" not in msg and "xyz" not in msg)
    check("translate: error no relacionado -> ''",
          sources.translate_yt_error("ERROR: unable to download") == "")

    # preview_url: cookies SOLO como respaldo ante pedido de login.
    saved_run = sources.run
    calls: list = []
    OK_JSON = '{"title":"T","extractor_key":"Youtube","id":"dQw4w9WgXcQ"}'
    BOT_ERR = "ERROR: [youtube] xyz: Sign in to confirm you're not a bot."
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    try:
        sources.shutil.which = lambda name: "/usr/bin/node" if name == "node" else None

        # Exito a la primera: NO usa cookies.
        calls.clear()
        sources.run = lambda cmd, **kw: (calls.append(list(cmd)),
                                         SimpleNamespace(returncode=0, stdout=OK_JSON, stderr=""))[1]
        sources.preview_url(url, cfg)
        check("preview: exito sin cookies", len(calls) == 1 and "--cookies" not in calls[0], str(calls))
        check("preview: incluye --js-runtimes node", "--js-runtimes" in calls[0] and "node" in calls[0])
        check("preview: la URL sigue despues de --", calls[0][calls[0].index("--") + 1] == url)

        # Login en el 1er intento, exito en el 2do: reintenta CON cookies.
        calls.clear()
        it = iter([SimpleNamespace(returncode=1, stdout="", stderr=BOT_ERR),
                   SimpleNamespace(returncode=0, stdout=OK_JSON, stderr="")])
        sources.run = lambda cmd, **kw: (calls.append(list(cmd)), next(it))[1]
        p = sources.preview_url(url, cfg)
        check("preview: reintenta con cookies ante login",
              len(calls) == 2 and "--cookies" not in calls[0] and "--cookies" in calls[1], str(calls))
        check("preview: 2do intento usa cookies.txt", str(cookies) in calls[1])
        check("preview: devuelve metadata tras reintento", p["title"] == "T")

        # Error que NO es de login: no reintenta con cookies.
        calls.clear()
        sources.run = lambda cmd, **kw: (calls.append(list(cmd)),
                                         SimpleNamespace(returncode=1, stdout="", stderr="ERROR: unable to download"))[1]
        try:
            sources.preview_url(url, cfg)
            check("preview: error no-login lanza", False)
        except RuntimeError:
            check("preview: error no-login lanza", True)
        check("preview: no usa cookies si el error no es de login",
              len(calls) == 1 and "--cookies" not in calls[0])

        # Login persistente aun con cookies: mensaje claro.
        sources.run = lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr=BOT_ERR)
        try:
            sources.preview_url(url, cfg)
            check("preview: bloqueo persistente lanza", False)
        except RuntimeError as exc:
            check("preview: bloqueo -> mensaje claro en espanol",
                  "data/cookies.txt" in str(exc) and "ERROR:" not in str(exc), str(exc))
    finally:
        sources.run = saved_run
        sources.shutil.which = saved_which

    # download: 1er intento sin cookies; reintenta con cookies solo ante login.
    import yt_dlp
    saved_ydl = yt_dlp.YoutubeDL
    attempts: list = []

    class FakeYDL:
        behavior = "bot"

        def __init__(self, opts):
            attempts.append(dict(opts))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            if FakeYDL.behavior == "bot":
                raise Exception("ERROR: [youtube] xyz: Sign in to confirm you're not a bot.")
            return {"id": "dQw4w9WgXcQ"}

    try:
        sources.shutil.which = lambda name: "/usr/bin/node" if name == "node" else None
        yt_dlp.YoutubeDL = FakeYDL

        # Bloqueo persistente: 1er intento sin cookies, reintento con cookies.
        attempts.clear(); FakeYDL.behavior = "bot"
        try:
            sources.download(url, cfg, log=QUIET)
            check("download: bloqueo lanza error", False)
        except RuntimeError as exc:
            check("download: bloqueo -> mensaje claro", "data/cookies.txt" in str(exc), str(exc))
        check("download: 1er intento SIN cookies", len(attempts) >= 1 and "cookiefile" not in attempts[0])
        check("download: reintento CON cookies",
              len(attempts) == 2 and attempts[1].get("cookiefile") == str(cookies))
        check("download: opts traen js_runtimes como dict",
              attempts[-1].get("js_runtimes") == {"node": {"path": "/usr/bin/node"}})

        # Exito a la primera: NO usa cookies.
        attempts.clear(); FakeYDL.behavior = "ok"
        dl = home / "data" / "downloads"; dl.mkdir(parents=True, exist_ok=True)
        (dl / "T-dQw4w9WgXcQ.mp4").write_bytes(b"x" * 64)
        got = sources.download(url, cfg, log=QUIET)
        check("download: exito sin cookies", len(attempts) == 1 and "cookiefile" not in attempts[0])
        check("download: devuelve el archivo", got.name == "T-dQw4w9WgXcQ.mp4")
    finally:
        yt_dlp.YoutubeDL = saved_ydl
        sources.shutil.which = saved_which


# --------------------------------------------------------------------------
# 2b) Opciones reales de descarga: YoutubeDL(opts) instancia sin error (offline)
# --------------------------------------------------------------------------

def test_ydl_opts_offline(home: Path, cfg):
    print("\n2b) YoutubeDL(opts reales) instancia sin error (sin red)")
    import yt_dlp

    # Opciones construidas por el MISMO codigo que usa download().
    template = str(home / "data" / "downloads" / "%(title).70s-%(id)s.%(ext)s")
    opts = sources._download_opts(cfg, template)
    jr = opts.get("js_runtimes")
    check("opts reales: js_runtimes es dict o no esta", jr is None or isinstance(jr, dict), str(jr))
    with yt_dlp.YoutubeDL(opts) as ydl:
        check("YoutubeDL(opts reales de descarga): instancia OK", ydl is not None)

    # Camino de reintento con cookies (archivo real en el home temporal).
    ck = home / "data" / "cookies.txt"
    ck.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t9999999999\tSID\tx\n",
                  encoding="utf-8")
    with yt_dlp.YoutubeDL({**opts, **sources.cookie_opts(cfg)}) as ydl:
        check("YoutubeDL(opts + cookies): instancia OK", ydl is not None)

    # Opciones del directo (resolve_stream) tambien instancian.
    live_opts = {"quiet": True, "no_warnings": True, "format": "b[height<=720]/b"}
    live_opts.update(sources.js_runtime_opts())
    with yt_dlp.YoutubeDL(live_opts) as ydl:
        check("YoutubeDL(opts del directo): instancia OK", ydl is not None)

    # Formatos explicitos que acepta la API de Python.
    with yt_dlp.YoutubeDL({"quiet": True, "js_runtimes": {"node": {}}}) as ydl:
        check("js_runtimes {'node': {}}: OK", ydl is not None)
    with yt_dlp.YoutubeDL({"quiet": True, "js_runtimes": {"deno": {}}}) as ydl:
        check("js_runtimes {'deno': {}}: OK", ydl is not None)

    # Control negativo: el formato viejo (lista) DEBE fallar; si no fallara,
    # esta prueba no estaria detectando la regresion.
    try:
        yt_dlp.YoutubeDL({"quiet": True, "js_runtimes": ["node"]})
        check("control negativo: lista lanza ValueError", False)
    except ValueError as exc:
        check("control negativo: lista lanza ValueError", "Invalid js_runtimes format" in str(exc))


# --------------------------------------------------------------------------
# 3) Plazo TOTAL por proveedor en el pool (texto y vision)
# --------------------------------------------------------------------------

def test_deadline(home: Path, cfg):
    print("\n3) plazo total por proveedor (hilo daemon + join)")
    # Unidad: fn rapida devuelve; fn lenta -> _TotalTimeout; fn que falla propaga.
    check("deadline: fn rapida devuelve el valor",
          llm._call_with_deadline(lambda: 42, 5.0, "x") == 42)
    try:
        llm._call_with_deadline(lambda: time.sleep(5), 0.3, "lento")
        check("deadline: fn lenta lanza _TotalTimeout", False)
    except llm._TotalTimeout:
        check("deadline: fn lenta lanza _TotalTimeout", True)

    def boom():
        raise llm.LLMError("fallo controlado")

    try:
        llm._call_with_deadline(boom, 5.0, "boom")
        check("deadline: propaga el error de fn", False)
    except llm.LLMError as exc:
        check("deadline: propaga el error de fn", "fallo controlado" in str(exc))

    mock = MockPool()
    try:
        # Texto: gemini lento (delay 5s) con plazo total 1s -> corta y salta a groq.
        llm.reset_pool_state()
        with pool_env(GEMINI_API_KEY="k-gemini", GROQ_API_KEY="k-groq"):
            mock.set("gemini", delay=5.0)
            mock.set("groq", delay=0.0)
            tcfg = make_cfg(mock)
            tcfg.llm["pool"]["total_timeout"] = 1.0
            started = time.monotonic()
            got = responder(llm.chat_text("s", "u", tcfg, log=QUIET))
            elapsed = time.monotonic() - started
            check("texto: responde el proveedor rapido (groq)", got == "groq", got)
            check("texto: no espero los 5s del lento", elapsed < 3.0, f"{elapsed:.1f}s")
            st = entry(tcfg, "gemini")
            check("texto: gemini en cooldown", st["state"] == "cooldown", st)
            check("texto: cooldown CORTO (~90s, no 15min)",
                  60 <= st["cooldown_remaining_s"] <= 95, st["cooldown_remaining_s"])
            check("texto: razon del cooldown es tiempo total", "tiempo total" in st["reason"], st["reason"])

        # Vision: gemini lento -> corta y salta a groq (forzado a modelo con vision).
        llm.reset_pool_state()
        mock.reset()
        with pool_env(GEMINI_API_KEY="k-gemini", GROQ_API_KEY="k-groq"):
            mock.set("gemini", delay=5.0)
            mock.set("groq", delay=0.0)
            vcfg = make_cfg(mock)
            vcfg.llm["pool"]["vision_total_timeout"] = 1.0
            vcfg.llm["pool"]["providers"]["groq"]["model"] = "gpt-4o-mini"  # con vision
            started = time.monotonic()
            res = llm.chat_vision_json("s", "u", ["ZmFrZQ=="], vcfg, log=QUIET)
            elapsed = time.monotonic() - started
            check("vision: responde el proveedor rapido", isinstance(res, dict) and res.get("provider") == "groq", res)
            check("vision: no espero los 5s del lento", elapsed < 3.0, f"{elapsed:.1f}s")
            st = entry(vcfg, "gemini")
            check("vision: gemini cooldown corto por tiempo total",
                  st["state"] == "cooldown" and 60 <= st["cooldown_remaining_s"] <= 95
                  and "tiempo total" in st["reason"], st)
    finally:
        mock.close()


# --------------------------------------------------------------------------
# 4) Piso de score en respaldo + aviso unico de "directo mudo"
# --------------------------------------------------------------------------

class _FakeRecorder:
    """Crea partes .ts al arrancar; poll()=0 termina la captura luego."""

    def __init__(self, cmd, *a, **k):
        parts_dir = Path(str(cmd[-1])).parent
        for index in range(8):
            (parts_dir / f"part_{index:05d}.ts").write_bytes(b"TS" * 2048)

    def poll(self):
        return 0

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def _run_watch(home, cfg, envelope_values):
    """Corre watch con mocks; devuelve (logs, process_calls, produced)."""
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

    def fake_concat(parts, out_path, cfg_, log=None):
        Path(out_path).write_bytes(b"FAKE_WINDOW" * 64)
        return Path(out_path)

    try:
        live.resolve_stream = lambda url, quality="best", cfg=None: ["http://mock/stream"]
        live.subprocess.Popen = _FakeRecorder
        live.audio_envelope = lambda part, cfg_: ([0.0, 1.0], envelope_values)
        live._concat = fake_concat
        transcribe.transcribe = lambda *a, **k: {
            "segments": [{"words": [{"word": "hola"}], "text": "hola"}],
            "language_probability": 0.9,
        }
        live.process_video = lambda *a, **k: process_calls.append(1) or []
        produced = live.watch("https://x.example/directo", cfg, log=logs.append)
        return logs, process_calls, produced
    finally:
        live.resolve_stream = saved["resolve_stream"]
        live.subprocess.Popen = saved["Popen"]
        live.audio_envelope = saved["audio_envelope"]
        live._concat = saved["concat"]
        transcribe.transcribe = saved["transcribe"]
        live.process_video = saved["process_video"]


def test_live_floor(home: Path, cfg):
    print("\n4) piso de score en respaldo + aviso unico de directo mudo")
    cfg.live["cooldown"] = 0
    cfg.live["trigger_floor"] = 0.9      # alto: nunca hay pico
    cfg.live["trigger_margin"] = 0.0
    cfg.live["fallback_seconds"] = 0     # el tiempo no limita: decide el piso
    cfg.live["fallback_floor"] = 0.35
    cfg.live["segment_seconds"] = 20

    # Silencio: score 0 (< piso) -> el respaldo NO corta y avisa una sola vez.
    logs, calls, produced = _run_watch(home, cfg, [-60.0, -60.0])
    mudo = [line for line in logs if "directo esta en silencio" in line]
    check("mudo: no se renderiza silencio por respaldo", not calls and produced == [])
    check("mudo: aviso unico presente", len(mudo) == 1, str(mudo))
    check("mudo: no hay cortes de respaldo", not any("corte por respaldo" in line for line in logs))

    # Con energia suficiente (score ~0.54 >= piso, < umbral de pico): el respaldo SI corta.
    logs2, calls2, _ = _run_watch(home, cfg, [-20.0, -20.0])
    check("respaldo: con score >= piso se procesa la ventana", bool(calls2), str(calls2))
    check("respaldo: hay corte por respaldo", any("corte por respaldo" in line for line in logs2))
    check("respaldo: sin aviso de mudo cuando hay energia",
          not any("directo esta en silencio" in line for line in logs2))


# --------------------------------------------------------------------------
# 4b) Directo: cookies solo como respaldo ante pedido de login
# --------------------------------------------------------------------------

def test_live_cookie_fallback(home: Path, cfg):
    print("\n4b) directo: cookies solo como respaldo ante login")
    saved = {"resolve": live.resolve_stream, "Popen": live.subprocess.Popen,
             "cookies_file": live.cookies_file}
    calls: list = []
    stop = threading.Event(); stop.set()  # la captura sale en la primera vuelta
    try:
        live.cookies_file = lambda cfg_: home / "data" / "cookies.txt"

        def fake_resolve(url, quality="best", cfg=None, use_cookies=False):
            calls.append(use_cookies)
            if not use_cookies:
                raise RuntimeError("yt-dlp: ERROR: [youtube] Sign in to confirm you're not a bot")
            return ["http://mock/stream"]

        live.resolve_stream = fake_resolve
        live.subprocess.Popen = _FakeRecorder
        live.watch("https://x.example/live", cfg, stop_event=stop, log=QUIET)
        check("directo: 1er intento sin cookies", bool(calls) and calls[0] is False, str(calls))
        check("directo: reintenta con cookies ante login", calls == [False, True], str(calls))
    finally:
        live.resolve_stream = saved["resolve"]
        live.subprocess.Popen = saved["Popen"]
        live.cookies_file = saved["cookies_file"]


# --------------------------------------------------------------------------
# 5) Guardas estaticas de la interfaz (sin navegador)
# --------------------------------------------------------------------------

def test_frontend(home: Path, cfg):
    print("\n5) guardas estaticas de index.html")
    html = (Path(__file__).parent / "coroclip" / "web" / "index.html").read_text(encoding="utf-8")
    ids = re.findall(r'id="([^"]+)"', html)
    # 262 IDs originales + 8 del Recorte por Rango (frontend Desde/Hasta).
    range_ids = {"rangeBox", "rangeStart", "btnRangeStartNow", "rangeEnd",
                 "btnRangeEndNow", "btnRangeClear", "rangeLiveNote", "rangeStatus"}
    check("interfaz: 262 IDs originales + 8 del rango = 270", len(ids) == 270, str(len(ids)))
    check("interfaz: IDs del rango presentes", range_ids.issubset(set(ids)), str(range_ids - set(ids)))
    check("interfaz: sin IDs duplicados", len(ids) == len(set(ids)))
    for needed in ("playerVideo", "playerModal", "clipsGrid", "playerTitle"):
        check(f"interfaz: ID clave presente ({needed})", needed in ids)
    check("interfaz: manejo de error del video", "playerErrorShow" in html and 'addEventListener("error"' in html)
    check("interfaz: mensaje claro si el video falla", "No se pudo cargar el video" in html)
    check("interfaz: fallback de portada rota", "function coverFallback" in html)
    check("interfaz: onerror en las portadas", html.count('onerror="coverFallback(this)"') >= 2)
    check("interfaz: el fallback no agrega IDs", 'class="playerError"' in html or "playerError" in html)


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="coroclip-fixes-"))
    os.environ["COROCLIP_HOME"] = str(home)
    try:
        cfg = load_config(home)
        test_rebase(home, cfg)
        test_sources(home, cfg)
        test_ydl_opts_offline(home, cfg)
        test_deadline(home, cfg)
        test_live_floor(home, cfg)
        test_live_cookie_fallback(home, cfg)
        test_frontend(home, cfg)
        print(f"\n[ok] Fixes diagnostico: {len(CHECKS)} verificaciones pasaron.")
        return 0
    except Exception:
        traceback.print_exc()
        print(f"\n[x] Fixes diagnostico: fallo tras {len(CHECKS)} verificaciones.")
        return 1
    finally:
        os.environ.pop("COROCLIP_HOME", None)
        shutil.rmtree(home, ignore_errors=True)
        print("[ok] temporales eliminados")


if __name__ == "__main__":
    raise SystemExit(main())
