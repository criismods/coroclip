# Pruebas del backend del Visor 1.0: vista previa de links (preview_url +
# POST /api/sources/preview) y monitor visual del directo (latest_live_segment,
# extract_live_frame_jpeg + GET /media/live-frame con cache de 2.5 s).
#
# Ejecutar desde la carpeta del proyecto:
#   python test_visor_backend.py
#
# No toca el proyecto real: usa un COROCLIP_HOME temporal y lo borra al
# final. Las consultas a yt-dlp estan simuladas (mocks); sin Internet.
# Los unicos procesos reales son ffmpeg locales sobre segmentos sinteticos.

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import coroclip.gui as gui
import coroclip.live as live
import coroclip.sources as sources
from coroclip.config import load_config
from coroclip.media import ffmpeg

QUIET = lambda *a, **k: None  # noqa: E731
CHECKS: list = []

YT_INFO = {
    "title": "Video viral de prueba",
    "uploader": "CanalTop",
    "duration": 183.0,
    "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
    "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "extractor_key": "Youtube",
    "id": "dQw4w9WgXcQ",
    "is_live": False,
}


def check(name: str, condition: bool, detail: str = ""):
    CHECKS.append((name, bool(condition)))
    mark = "ok" if condition else "FALLO"
    print(f"  [{mark}] {name}" + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        raise AssertionError(f"{name}: {detail}")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def serve(hub):
    server = gui._Server(("127.0.0.1", 0), gui.make_handler(hub, "<html>CoroClip</html>"))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def request(port, method, path, body=None, token=True, query_token=False, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if token:
        headers["X-Token"] = gui.TOKEN
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    url = path + (f"?t={gui.TOKEN}" if query_token else "")
    try:
        conn.request(method, url, body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        return res.status, {k.lower(): v for k, v in res.getheaders()}, raw
    finally:
        conn.close()


def make_segment(path: Path, duration: float = 3.0):
    """Segmento .ts sintetico real (testsrc de ffmpeg, sin Internet)."""
    proc = subprocess.run(
        [
            ffmpeg(), "-y", "-hide_banner", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc=duration={duration}:size=320x240:rate=15",
            "-f", "mpegts", str(path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    if proc.returncode != 0 or not path.exists():
        raise AssertionError(f"ffmpeg no pudo crear el segmento: {proc.stderr[-400:]}")
    return path


# --------------------------------------------------------------------------
# 1) preview_url: normalizacion, embed de YouTube y errores limpios
# --------------------------------------------------------------------------

def test_preview_url(home: Path, cfg):
    print("\n1) sources.preview_url con yt-dlp mockeado")
    saved_run = sources.run
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout=json.dumps(fake_run.info), stderr="")

    fake_run.info = YT_INFO
    sources.run = fake_run
    try:
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        preview = sources.preview_url(url, cfg)
        check("YouTube: can_embed=True", preview["can_embed"] is True)
        check("YouTube: embed youtube-nocookie",
              preview["embed_url"] == "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
              preview["embed_url"])
        check("YouTube: extractor en minusculas", preview["extractor"] == "youtube")
        check("YouTube: titulo y canal", preview["title"] == "Video viral de prueba"
              and preview["channel"] == "CanalTop")
        check("YouTube: duration float", preview["duration"] == 183.0)
        check("YouTube: thumbnail y webpage_url",
              preview["thumbnail"].startswith("https://i.ytimg.com/")
              and preview["webpage_url"] == url)
        check("YouTube: is_live=False", preview["is_live"] is False)

        cmd = calls[-1]
        check("comando incluye --dump-single-json y --no-download",
              "--dump-single-json" in cmd and "--no-download" in cmd
              and "--no-playlist" in cmd and "--socket-timeout" in cmd)
        check('"--" va justo antes de la URL',
              "--" in cmd and cmd[cmd.index("--") + 1] == url, str(cmd))

        fake_run.info = {"title": "Directo Twitch", "channel": "StreamerX",
                         "extractor_key": "Twitch", "id": "canal123", "is_live": True}
        preview = sources.preview_url("https://www.twitch.tv/streamerx", cfg)
        check("Twitch: can_embed=False y embed vacio",
              preview["can_embed"] is False and preview["embed_url"] == "")
        check("Twitch: directo sin duration", preview["duration"] is None
              and preview["is_live"] is True)
        check("Twitch: canal usa 'channel' si no hay uploader", preview["channel"] == "StreamerX")

        fake_run.info = {"title": "Clip TikTok", "extractor_key": "TikTok",
                         "id": "7301234567890123456", "duration": 30}
        preview = sources.preview_url("https://www.tiktok.com/@user/video/7301234567890123456", cfg)
        check("TikTok: can_embed=False", preview["can_embed"] is False
              and preview["embed_url"] == "" and preview["extractor"] == "tiktok")

        fake_run.info = {**YT_INFO, "id": "corto"}
        preview = sources.preview_url(url, cfg)
        check("YouTube con ID invalido: can_embed=False", preview["can_embed"] is False)

        fake_run.info = {**YT_INFO, "is_live": True, "duration": None}
        preview = sources.preview_url(url, cfg)
        check("YouTube en vivo: duration None pero embed valido",
              preview["duration"] is None and preview["can_embed"] is True)

        fake_run.info = {"title": "Sin thumb", "extractor_key": "Youtube", "id": "dQw4w9WgXcQ",
                         "thumbnails": [{"url": "https://t/chica.jpg", "width": 120},
                                        {"url": "https://t/grande.jpg", "width": 1280}]}
        preview = sources.preview_url(url, cfg)
        check("thumbnail: elige la mejor disponible", preview["thumbnail"] == "https://t/grande.jpg")

        for bad in ("", "   ", "ftp://ejemplo.com/video", "C:\\videos\\clip.mp4",
                    "javascript:alert(1)", "/ruta/local.mp4"):
            rejected = False
            try:
                sources.preview_url(bad, cfg)
            except ValueError:
                rejected = True
            check(f"URL no HTTP/HTTPS rechazada: {bad[:30]!r}", rejected)

        def timeout_run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd="yt-dlp", timeout=18)

        sources.run = timeout_run
        try:
            sources.preview_url(url, cfg)
            check("timeout lanza error limpio", False)
        except RuntimeError as exc:
            check("timeout lanza error limpio", "tardo demasiado" in str(exc), str(exc))
            check("mensaje de timeout corto y sin trazas",
                  len(str(exc)) < 120 and "Traceback" not in str(exc))

        def fail_run(cmd, **kwargs):
            return SimpleNamespace(returncode=1, stdout="",
                                   stderr="ERROR: [youtube] Private video. Sign in required.")

        sources.run = fail_run
        try:
            sources.preview_url(url, cfg)
            check("fallo de yt-dlp lanza error limpio", False)
        except RuntimeError as exc:
            check("fallo de yt-dlp lanza error limpio", True)
            check("no se vuelca stderr interno al cliente",
                  "ERROR:" not in str(exc) and "Private video" not in str(exc), str(exc))

        sources.run = lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="no-json", stderr="")
        try:
            sources.preview_url(url, cfg)
            check("JSON invalido lanza error limpio", False)
        except RuntimeError:
            check("JSON invalido lanza error limpio", True)
    finally:
        sources.run = saved_run


# --------------------------------------------------------------------------
# 2) latest_live_segment: penultimo segmento cerrado, ignora vacios
# --------------------------------------------------------------------------

def test_latest_segment(home: Path, cfg):
    print("\n2) live.latest_live_segment")
    parts = home / "parts_test"
    parts.mkdir()
    check("carpeta inexistente -> None", live.latest_live_segment(home / "no_existe") is None)
    check("carpeta vacia -> None", live.latest_live_segment(parts) is None)

    base = time.time() - 100
    for index, size in enumerate((100, 200, 300)):
        path = parts / f"part_{index:05d}.ts"
        path.write_bytes(b"x" * size)
        os.utime(path, (base + index * 10, base + index * 10))
    chosen = live.latest_live_segment(parts)
    check("con 3 segmentos elige el penultimo (cerrado)",
          chosen is not None and chosen.name == "part_00001.ts", str(chosen))

    # El ultimo (en escritura) queda excluido aunque sea el mas nuevo.
    newest = parts / "part_00003.ts"
    newest.write_bytes(b"x" * 400)
    os.utime(newest, (base + 50, base + 50))
    chosen = live.latest_live_segment(parts)
    check("con 4 segmentos elige el penultimo", chosen.name == "part_00002.ts", str(chosen))

    # Archivo de 0 bytes recien creado: se ignora.
    empty = parts / "part_00004.ts"
    empty.write_bytes(b"")
    os.utime(empty, (base + 90, base + 90))
    chosen = live.latest_live_segment(parts)
    check("ignora segmentos de 0 bytes", chosen.name == "part_00002.ts", str(chosen))

    single = home / "parts_single"
    single.mkdir()
    only = single / "part_00000.ts"
    only.write_bytes(b"x" * 500)
    check("con 1 solo segmento usa ese", live.latest_live_segment(single) == only)

    only_empty = home / "parts_empty"
    only_empty.mkdir()
    (only_empty / "part_00000.ts").write_bytes(b"")
    check("un unico segmento vacio -> None", live.latest_live_segment(only_empty) is None)


# --------------------------------------------------------------------------
# 3) extract_live_frame_jpeg: fotograma real desde un .ts sintetico
# --------------------------------------------------------------------------

def test_extract_frame(home: Path, cfg):
    print("\n3) live.extract_live_frame_jpeg con ffmpeg real")
    seg = make_segment(home / "seg_largo.ts", duration=3.0)
    jpeg = live.extract_live_frame_jpeg(seg, cfg)
    check("devuelve bytes JPEG", isinstance(jpeg, bytes) and len(jpeg) > 500)
    check("magic JPEG de inicio", jpeg.startswith(b"\xff\xd8"))
    check("magic JPEG de cierre", jpeg.rstrip().endswith(b"\xff\xd9"))

    short = make_segment(home / "seg_corto.ts", duration=0.4)
    jpeg_short = live.extract_live_frame_jpeg(short, cfg)
    check("segmento muy corto: respaldo sin -sseof funciona",
          jpeg_short.startswith(b"\xff\xd8") and jpeg_short.rstrip().endswith(b"\xff\xd9"))

    rejected = False
    try:
        live.extract_live_frame_jpeg(home / "no_existe.ts", cfg)
    except RuntimeError:
        rejected = True
    check("segmento inexistente: RuntimeError limpio", rejected)


# --------------------------------------------------------------------------
# 4) Endpoints: POST /api/sources/preview y GET /media/live-frame
# --------------------------------------------------------------------------

def test_endpoints(home: Path, cfg):
    print("\n4) endpoints del Visor (servidor local real)")
    hub = gui.Hub(cfg)
    server, port = serve(hub)
    saved_preview = gui.preview_url
    saved_extract = gui.extract_live_frame_jpeg
    try:
        # -- POST /api/sources/preview ------------------------------------
        status, _, raw = request(port, "POST", "/api/sources/preview",
                                 {"url": "https://youtu.be/dQw4w9WgXcQ"}, token=False)
        check("preview sin X-Token -> 403", status == 403, str(status))

        status, _, raw = request(port, "POST", "/api/sources/preview",
                                 {"url": "https://youtu.be/dQw4w9WgXcQ"},
                                 host="evil.example.com")
        check("preview con Host ajeno -> 403", status == 403, str(status))

        fake = {"title": "Falso", "channel": "C", "duration": 10.0, "thumbnail": "",
                "webpage_url": "https://youtu.be/dQw4w9WgXcQ", "extractor": "youtube",
                "is_live": False, "can_embed": True,
                "embed_url": "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"}
        gui.preview_url = lambda url, cfg_, **kw: fake
        status, _, raw = request(port, "POST", "/api/sources/preview",
                                 {"url": "https://youtu.be/dQw4w9WgXcQ"})
        data = json.loads(raw)
        check("preview mockeado -> 200 con ok y preview",
              status == 200 and data.get("ok") is True and data.get("preview") == fake,
              raw[:200].decode("utf-8", "replace"))

        gui.preview_url = lambda url, cfg_, **kw: (_ for _ in ()).throw(
            RuntimeError("No pude consultar el link."))
        status, _, raw = request(port, "POST", "/api/sources/preview",
                                 {"url": "https://youtu.be/dQw4w9WgXcQ"})
        check("fallo de consulta -> 502 con mensaje corto",
              status == 502 and "error" in json.loads(raw), str(status))
        gui.preview_url = saved_preview

        status, _, raw = request(port, "POST", "/api/sources/preview", {"url": "ftp://x"})
        check("URL invalida -> 400 (preview_url real)", status == 400, str(status))
        status, _, raw = request(port, "POST", "/api/sources/preview", {})
        check("URL vacia -> 400", status == 400, str(status))

        # -- GET /media/live-frame -----------------------------------------
        status, _, raw = request(port, "GET", "/media/live-frame", token=False)
        check("live-frame sin token -> 403", status == 403, str(status))

        status, headers, raw = request(port, "GET", "/media/live-frame",
                                       token=False, query_token=True)
        check("sin directo activo -> 404 JSON corto",
              status == 404
              and json.loads(raw) == {"error": "Sin fotograma de directo disponible"},
              raw[:200].decode("utf-8", "replace"))

        parts = home / "parts_live"
        parts.mkdir()
        make_segment(parts / "part_00000.ts", duration=2.0)
        make_segment(parts / "part_00001.ts", duration=2.0)
        hub.set_live_session(parts)

        status, headers, raw = request(port, "GET", "/media/live-frame",
                                       token=False, query_token=True)
        check("con directo activo -> 200 image/jpeg",
              status == 200 and headers.get("content-type") == "image/jpeg",
              f"{status} {headers.get('content-type')}")
        check("Cache-Control: no-store", headers.get("cache-control") == "no-store")
        check("cuerpo es un JPEG real", raw.startswith(b"\xff\xd8") and raw.rstrip().endswith(b"\xff\xd9"))

        hub.clear_live_session()
        status, _, raw = request(port, "GET", "/media/live-frame",
                                       token=False, query_token=True)
        check("al limpiar la sesion -> 404 (cache borrada)", status == 404, str(status))

        # Cache de 2.5 s: dos llamadas seguidas -> un solo ffmpeg.
        calls = {"n": 0}

        def counting_extract(segment, cfg_, **kw):
            calls["n"] += 1
            return b"\xff\xd8FAKEJPEG\xff\xd9"

        gui.extract_live_frame_jpeg = counting_extract
        hub.set_live_session(parts)
        s1, _, b1 = request(port, "GET", "/media/live-frame", token=False, query_token=True)
        s2, _, b2 = request(port, "GET", "/media/live-frame", token=False, query_token=True)
        check("dos llamadas seguidas -> 200 las dos", s1 == 200 and s2 == 200)
        check("cache: ffmpeg invocado 1 sola vez", calls["n"] == 1, str(calls))
        check("cache: mismo cuerpo en ambas", b1 == b2 == b"\xff\xd8FAKEJPEG\xff\xd9")

        time.sleep(gui.LIVE_FRAME_TTL + 0.2)
        s3, _, _ = request(port, "GET", "/media/live-frame", token=False, query_token=True)
        check("vencida la cache (2.5 s) se reextrae", s3 == 200 and calls["n"] == 2, str(calls))
        gui.extract_live_frame_jpeg = saved_extract

        # Directorio registrado pero sin segmentos todavia -> 404, no 500.
        empty = home / "parts_live_empty"
        empty.mkdir()
        hub.set_live_session(empty)
        status, _, raw = request(port, "GET", "/media/live-frame", token=False, query_token=True)
        check("directo sin segmentos aun -> 404 limpio", status == 404, str(status))
        hub.clear_live_session()
    finally:
        gui.preview_url = saved_preview
        gui.extract_live_frame_jpeg = saved_extract
        server.shutdown()
        server.server_close()
        hub.queue.close()


# --------------------------------------------------------------------------
# 5) Cableado: watch(on_session=...) y limpieza al terminar el Job live
# --------------------------------------------------------------------------

def test_watch_wiring(home: Path, cfg):
    print("\n5) watch(on_session) + limpieza del Hub al terminar")
    saved_resolve = live.resolve_stream
    saved_popen = live.subprocess.Popen

    class FakeRecorder:
        def poll(self):
            return 0  # la "grabacion" termina enseguida

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    try:
        live.resolve_stream = lambda url, quality="best", cfg=None: ["http://fake/stream"]
        live.subprocess.Popen = lambda *a, **k: FakeRecorder()
        captured: list = []
        stop = threading.Event()
        stop.set()  # la captura sale en la primera vuelta del bucle
        clips = live.watch("https://fake.live", cfg, stop_event=stop,
                           log=QUIET, on_session=captured.append)
        check("watch termina limpio con stop_event", clips == [])
        check("on_session recibe la carpeta de segmentos",
              len(captured) == 1 and captured[0].name == "parts" and captured[0].is_dir(),
              str(captured))
    finally:
        live.resolve_stream = saved_resolve
        live.subprocess.Popen = saved_popen

    # Hub._run con un Job live que falla: limpia referencia y cache igual.
    hub = gui.Hub(cfg)
    try:
        parts = home / "parts_wiring"
        parts.mkdir()
        hub.set_live_session(parts)
        hub._live_frame_cache = {"jpeg": b"\xff\xd8VIEJO\xff\xd9", "at": time.monotonic()}
        job = gui.Job("live", "directo de prueba")
        with contextlib.redirect_stdout(io.StringIO()):
            hub._run(job, {"source": ""})  # falla: falta el link
        check("Job live fallido queda en error", job.status == "error", job.status)
        check("al terminar se limpia la carpeta activa", hub.live_parts_dir is None)
        check("al terminar se limpia la cache del fotograma",
              hub._live_frame_cache["jpeg"] == b"")
        check("live_frame sin sesion -> None", hub.live_frame() is None)
    finally:
        hub.queue.close()


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="coroclip-visor-"))
    os.environ["COROCLIP_HOME"] = str(home)
    try:
        cfg = load_config(home)
        test_preview_url(home, cfg)
        test_latest_segment(home, cfg)
        test_extract_frame(home, cfg)
        test_endpoints(home, cfg)
        test_watch_wiring(home, cfg)
        print(f"\n[ok] Visor backend: {len(CHECKS)} verificaciones pasaron.")
        return 0
    except Exception:
        import traceback
        traceback.print_exc()
        print(f"\n[x] Visor backend: fallo tras {len(CHECKS)} verificaciones.")
        return 1
    finally:
        os.environ.pop("COROCLIP_HOME", None)
        shutil.rmtree(home, ignore_errors=True)
        print("[ok] temporales eliminados")


if __name__ == "__main__":
    raise SystemExit(main())
