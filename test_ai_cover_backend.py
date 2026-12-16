# Pruebas 100% locales/offline de la portada IA con Cloudflare Flux.
# Ejecutar: python test_ai_cover_backend.py
# No lee .env, cookies ni config.toml reales; Cloudflare es un HTTP mock local.

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import coroclip.cover as cover
import coroclip.gui as gui
import coroclip.vision as vision
from coroclip.config import DEFAULTS, load_config
from coroclip.media import ffmpeg
from coroclip.setup import CONFIG_TEMPLATE
from coroclip.state import State
from coroclip.util import read_json, write_json

CHECKS: list = []
DUMMY_ACCOUNT = "cuenta-ficticia-local"
DUMMY_TOKEN = "token-ficticio-local"


def check(name: str, condition: bool, detail: str = ""):
    CHECKS.append((name, bool(condition)))
    print(f"  [{'ok' if condition else 'FALLO'}] {name}"
          + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def image_bytes(kind="PNG", size=(640, 360)) -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", size, (30, 80, 160))
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 30, size[0] - 30, size[1] - 30), fill=(220, 90, 45))
    draw.ellipse((size[0] // 3, 20, size[0] // 2, size[1] - 20), fill=(240, 200, 60))
    out = io.BytesIO()
    image.save(out, kind, quality=90)
    return out.getvalue()


class CloudflareMock(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            payload = {}
        self.server.requests.append({
            "path": self.path,
            "payload": payload,
            "authorization": self.headers.get("Authorization", ""),
            "user_agent": self.headers.get("User-Agent", ""),
        })
        mode = self.server.mode
        if mode == "slow":
            time.sleep(2.0)
        try:
            if mode in ("429", "500"):
                code = int(mode)
                body = json.dumps({"success": False, "errors": [{"message": "fallo ficticio"}]}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if mode == "binary":
                body = self.server.jpeg
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
            elif mode == "invalid":
                body = b"esto no es una imagen"
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
            else:
                result = {"success": True, "result": {"image": base64.b64encode(self.server.png).decode()}}
                body = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


def make_cloudflare_mock():
    server = ThreadingHTTPServer(("127.0.0.1", 0), CloudflareMock)
    server.mode = "json"
    server.requests = []
    server.png = image_bytes("PNG", (640, 360))
    server.jpeg = image_bytes("JPEG", (360, 640))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.base_url = f"http://127.0.0.1:{server.server_address[1]}/client/v4/accounts"
    return server


def make_source(cfg, path: Path) -> Path:
    proc = subprocess.run([
        ffmpeg(cfg), "-y", "-hide_banner", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=duration=2:size=180x320:rate=10",
        "-f", "lavfi", "-i", "sine=frequency=700:duration=2",
        "-t", "2", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0 or not path.is_file():
        raise AssertionError(f"No pude crear el video de prueba: {proc.stderr[-500:]}")
    return path


def assert_cover(path: Path):
    from PIL import Image

    with Image.open(path) as image:
        image.load()
        check("portada JPEG valida de 1080x1920", image.size == (1080, 1920) and image.format == "JPEG",
              f"{image.size} {image.format}")


def set_credentials(enabled: bool):
    if enabled:
        os.environ["CF_ACCOUNT_ID"] = DUMMY_ACCOUNT
        os.environ["CF_API_TOKEN"] = DUMMY_TOKEN
    else:
        os.environ.pop("CF_ACCOUNT_ID", None)
        os.environ.pop("CF_API_TOKEN", None)


def test_availability_and_prompt(cfg):
    print("\n1) Credenciales y prompt determinista")
    set_credentials(False)
    check("sin credenciales no esta disponible", cover.is_ai_cover_available(cfg) is False)
    set_credentials(True)
    check("con ambas credenciales esta disponible", cover.is_ai_cover_available(cfg) is True)
    os.environ.pop("CF_API_TOKEN")
    check("sin token no esta disponible", cover.is_ai_cover_available(cfg) is False)
    set_credentials(True)

    saved_available = cover.llm.is_available
    cover.llm.is_available = lambda _: False
    try:
        prompt = cover.build_ai_cover_prompt(
            "MIRA ESTO", title="A surprising debate", summary="Two people argue",
            editorial_preset="polemica", cfg=cfg, log=lambda *a: None,
        )
    finally:
        cover.llm.is_available = saved_available
    anti = "no text, no letters, no typography, no watermark"
    check("prompt fallback incluye instruccion anti-texto", anti in prompt, prompt)
    check("prompt pide 9:16 y espacio inferior",
          "vertical 9:16 composition" in prompt and "lower third" in prompt)
    check("prompt tiene contexto editorial", "debate" in prompt.lower())
    check("DEFAULTS y template incluyen Flux y limites",
          DEFAULTS["render"]["cover_ai_model"] == cover.DEFAULT_AI_COVER_MODEL
          and DEFAULTS["render"]["cover_ai_steps"] == 4
          and "cover_ai_timeout = 30" in CONFIG_TEMPLATE
          and "cover_ai_steps = 4" in CONFIG_TEMPLATE)


def test_ai_generation_and_fallback(cfg, home: Path, mock, source: Path):
    print("\n2) JSON/base64, binario JPEG y composicion local")
    fake_source = home / "fuente_no_leida.mp4"
    fake_source.write_bytes(b"no se usa cuando el fondo IA funciona")
    saved_viral, saved_stamp = cover._viral_cover, cover._stamp_watermark
    calls = []

    def tracked_viral(*args, **kwargs):
        calls.append("viral")
        return saved_viral(*args, **kwargs)

    def tracked_stamp(*args, **kwargs):
        calls.append("watermark")
        return saved_stamp(*args, **kwargs)

    cover._viral_cover, cover._stamp_watermark = tracked_viral, tracked_stamp
    try:
        cfg.render["cover_style"] = "ai"
        cfg.render["cover_ai_steps"] = 4
        mock.mode = "json"
        logs = []
        status = {}
        out = home / "cover_json.jpg"
        cover.generate_cover(
            fake_source, 0, 6, out, cfg, cover_title="PORTADA IA", badge="PRUEBA",
            title="Titulo", summary="Resumen", ai_status=status, log=logs.append,
        )
        assert_cover(out)
        check("JSON/base64 usa el acabado viral y la marca de agua",
              calls == ["viral", "watermark"], str(calls))
        check("JSON/base64 no activa fallback", status["used_fallback"] is False)
        request = mock.requests[-1]
        check("request usa endpoint Flux y steps=4",
              request["path"].endswith("/ai/run/@cf/black-forest-labs/flux-1-schnell")
              and request["payload"].get("steps") == 4, str(request["path"]))
        check("request no manda width/height",
              "width" not in request["payload"] and "height" not in request["payload"])
        check("request incluye prompt anti-texto",
              "no text, no letters, no typography, no watermark" in request["payload"].get("prompt", ""))
        check("request usa User-Agent compatible y Bearer ficticio",
              request["user_agent"].startswith("Mozilla/") and request["authorization"] == f"Bearer {DUMMY_TOKEN}")

        mock.mode = "binary"
        out_binary = home / "cover_binary.jpg"
        cover.generate_cover(fake_source, 0, 6, out_binary, cfg, cover_title="BINARIA", log=lambda *a: None)
        assert_cover(out_binary)
    finally:
        cover._viral_cover, cover._stamp_watermark = saved_viral, saved_stamp

    print("\n3) Fallback obligatorio sin credenciales, HTTP 429/500 y timeout")
    saved_candidates = cover._candidate_times
    cover._candidate_times = lambda start, end: [(start + end) / 2]
    try:
        scenarios = [
            ("sin_credenciales", False, "json"),
            ("http_429", True, "429"),
            ("http_500", True, "500"),
            ("timeout", True, "slow"),
        ]
        for name, credentials, mode in scenarios:
            set_credentials(credentials)
            mock.mode = mode
            cfg.render["cover_ai_timeout"] = 1
            logs, status = [], {}
            out = home / f"fallback_{name}.jpg"
            started = time.monotonic()
            cover.generate_cover(source, 0, 2, out, cfg, cover_title="FALLBACK", ai_status=status, log=logs.append)
            assert_cover(out)
            check(f"{name}: activa fallback viral", status["used_fallback"] is True and bool(status["note"]))
            check(f"{name}: registra aviso claro", any("[aviso]" in line for line in logs), str(logs))
            if name == "timeout":
                check("timeout total acotado", time.monotonic() - started < 4.0)
    finally:
        cover._candidate_times = saved_candidates
        cfg.render["cover_ai_timeout"] = 30
        set_credentials(True)


def request(port: int, method: str, path: str, body=None, *, token=True):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    headers = {}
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
            payload = {}
        return response.status, payload, raw
    finally:
        conn.close()


def register_clip(cfg, source: Path):
    clip_id = "clip_ai_cover"
    folder = Path(cfg.out) / "clips" / clip_id
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / "video.mp4"
    shutil.copy2(source, video)
    meta = {
        "id": clip_id, "title": "Clip IA", "cover_title": "TITULAR IA",
        "summary": "Resumen del clip", "caption": "caption", "hashtags": [],
        "start": 0.0, "end": 2.0, "duration": 2.0, "source": str(source), "segments": [],
    }
    write_json(folder / "metadata.json", meta)
    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        state.add_clip(clip_id, source, 0, 2, 0.8, video, folder / "portada.jpg", "Clip IA", "caption")
    finally:
        state.close()
    return clip_id, folder


def test_endpoints(cfg, home: Path, mock, source: Path, config_path: Path, original_config: bytes):
    print("\n4) Endpoints /api/info, /api/render/config y regenerate-cover")
    clip_id, folder = register_clip(cfg, source)
    hub = gui.Hub(cfg)
    server = gui._Server(("127.0.0.1", 0), gui.make_handler(hub, "<html>CoroClip</html>"))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    saved_candidates = cover._candidate_times
    cover._candidate_times = lambda start, end: [(start + end) / 2]
    try:
        status, _, _ = request(port, "GET", "/api/info", token=False)
        check("GET /api/info sin token -> 403", status == 403)
        status, info, raw = request(port, "GET", "/api/info")
        render = (info.get("render") or {})
        check("info expone disponibilidad y modelo sin secretos",
              status == 200 and render.get("ai_cover_available") is True
              and render.get("cover_ai_model") == cover.DEFAULT_AI_COVER_MODEL)
        check("info no expone credenciales", DUMMY_TOKEN.encode() not in raw and DUMMY_ACCOUNT.encode() not in raw)

        body = {
            "cover_style": "ai", "cover_ai_steps": 99, "cover_ai_timeout": 30,
            "watermark_enabled": False, "subtitle_style": "pop",
            "subtitle_color": "#FFFFFF", "subtitle_highlight": "#FFD60A",
        }
        status, _, _ = request(port, "POST", "/api/render/config", body, token=False)
        check("render/config sin token -> 403", status == 403)
        status, saved, raw = request(port, "POST", "/api/render/config", body)
        overrides = read_json(Path(cfg.data) / "render_config.json", {}).get("render", {})
        check("render/config acepta ai y clampa steps",
              status == 200 and saved["render"]["cover_style"] == "ai"
              and overrides.get("cover_ai_steps") == 8, str(overrides)[:300])
        check("render/config no expone credenciales", DUMMY_TOKEN.encode() not in raw and DUMMY_ACCOUNT.encode() not in raw)
        check("config.toml permanece intacto", config_path.read_bytes() == original_config)

        mock.mode = "json"
        body = {"clip_id": clip_id, "cover_style": "ai", "cover_title": "PORTADA ENDPOINT",
                "ai_prompt": "Cinematic city lights with one expressive person"}
        status, _, _ = request(port, "POST", "/api/clips/regenerate-cover", body, token=False)
        check("regenerate-cover sin token -> 403", status == 403)
        status, regenerated, raw = request(port, "POST", "/api/clips/regenerate-cover", body)
        check("regenerate-cover ai responde sin fallback",
              status == 200 and regenerated.get("used_fallback") is False and regenerated.get("note") == "",
              str(regenerated)[:300])
        assert_cover(folder / "portada.jpg")
        meta = read_json(folder / "metadata.json", {})
        check("metadata guarda estilo y prompt usado",
              meta.get("cover_style") == "ai"
              and "Cinematic city lights" in meta.get("cover_ai_prompt", "")
              and "no text, no letters" in meta["cover_ai_prompt"])
        check("regenerate-cover no expone credenciales",
              DUMMY_TOKEN.encode() not in raw and DUMMY_ACCOUNT.encode() not in raw)

        mock.mode = "429"
        status, fallback, raw = request(port, "POST", "/api/clips/regenerate-cover", body)
        check("regenerate-cover informa fallback por HTTP 429",
              status == 200 and fallback.get("used_fallback") is True and bool(fallback.get("note")),
              str(fallback)[:400])
        assert_cover(folder / "portada.jpg")
        check("respuesta fallback sigue sin secretos", DUMMY_TOKEN.encode() not in raw and DUMMY_ACCOUNT.encode() not in raw)
        check("config.toml sigue intacto al final", config_path.read_bytes() == original_config)
    finally:
        cover._candidate_times = saved_candidates
        server.shutdown()
        server.server_close()
        hub.queue.close()


def test_visual_context_prompt(cfg, home: Path, source: Path):
    print("\n5) Contexto visual real en el prompt de portada IA")
    quiet = lambda *a, **k: None  # noqa: E731
    scene = ("A man lies on a massage table in a living room while another person "
             "massages his shoulders")
    joke = "lo tienen vuelto una princesa"
    frame = home / "frame_clave.png"
    frame.write_bytes(image_bytes("PNG", (320, 240)))

    saved = {
        "avail": cover.llm.is_available, "chat": cover.llm.chat_text,
        "has": cover.llm.has_vision_provider, "vchat": cover.llm.chat_vision_json,
        "best": cover._best_frame, "desc": vision.describe_cover_frame,
        "bg": cover.generate_ai_background,
    }
    captured = {}
    calls = {"desc": 0, "bg": [], "path": None}
    cover.llm.is_available = lambda _: True

    def fake_chat(system, user, cfg_, **kwargs):
        captured["user"] = user
        return scene + ", cinematic lighting, vivid colors"

    def fake_bg(prompt, cfg_, **kwargs):
        calls["bg"].append(prompt)
        return image_bytes("PNG", (640, 360))

    def fake_desc(path, cfg_, **kwargs):
        calls["desc"] += 1
        calls["path"] = path
        return scene

    cover.llm.chat_text = fake_chat
    try:
        # 5a) El redactor del prompt recibe escena visual + extracto + reglas.
        prompt = cover.build_ai_cover_prompt(
            "LO TIENEN VUELTO UNA PRINCESA", title="Massage joke", summary="Reality clip",
            cfg=cfg, log=quiet, visual_context=scene, transcript_excerpt=joke,
        )
        check("redactor recibe la escena visual real", scene in captured.get("user", ""))
        check("redactor recibe el extracto de transcripcion", joke in captured.get("user", ""))
        check("regla anti-literal para sarcasmo/modismos",
              "sarcasm" in captured.get("user", "") and "princess" in captured.get("user", ""))
        check("prompt final conserva anti-texto y 9:16",
              "no text, no letters" in prompt and "vertical 9:16 composition" in prompt)

        # 5b) Sin LLM disponible: la escena visual entra igual en el prompt base.
        cover.llm.is_available = lambda _: False
        base = cover.build_ai_cover_prompt("TITULO", cfg=cfg, log=quiet, visual_context=scene)
        check("prompt base prioriza la escena visual", scene in base)
        cover.llm.is_available = lambda _: True

        # 5c) generate_cover ai sin visual_context: describe el fotograma clave.
        cfg.render["cover_style"] = "ai"
        set_credentials(True)
        cover._best_frame = lambda *a, **k: (1.0, frame)
        cover.llm.has_vision_provider = lambda _: True
        vision.describe_cover_frame = fake_desc
        cover.generate_ai_background = fake_bg
        status = {}
        out = home / "cover_visual.jpg"
        cover.generate_cover(source, 0, 2, out, cfg, cover_title="PRINCESA?",
                             ai_status=status, log=quiet)
        assert_cover(out)
        check("sin visual_context describe el fotograma clave", calls["desc"] == 1)
        check("describe usa el fotograma clave extraido", calls["path"] == frame)
        check("la escena descrita llega al prompt de Flux",
              bool(calls["bg"]) and scene in calls["bg"][0])
        check("vision respondiendo no activa fallback", status["used_fallback"] is False)

        # 5d) Vision falla -> degrada limpio, la portada sigue saliendo.
        calls["desc"] = 0
        vision.describe_cover_frame = lambda *a, **k: ""
        status2 = {}
        out2 = home / "cover_visual_fail.jpg"
        cover.generate_cover(source, 0, 2, out2, cfg, cover_title="PRINCESA?",
                             ai_status=status2, log=quiet)
        assert_cover(out2)
        check("vision fallida degrada limpio sin fallback", status2["used_fallback"] is False)

        # 5e) Con visual_context guardado no se describe de nuevo; el extracto viaja.
        calls["desc"] = 0
        captured.clear()
        out3 = home / "cover_visual_meta.jpg"
        cover.generate_cover(source, 0, 2, out3, cfg, cover_title="PRINCESA?",
                             visual_context=scene, transcript_excerpt=joke, log=quiet)
        check("visual_context existente evita describir de nuevo", calls["desc"] == 0)
        check("transcript_excerpt llega al redactor del prompt", joke in captured.get("user", ""))

        # 5f) Prompt manual del usuario: no dispara vision ni redaccion.
        calls["desc"] = 0
        out4 = home / "cover_manual.jpg"
        cover.generate_cover(source, 0, 2, out4, cfg, cover_title="X",
                             ai_prompt="A custom scenic background", log=quiet)
        check("ai_prompt manual no dispara vision",
              calls["desc"] == 0 and calls["bg"][-1].startswith("A custom scenic background"))

        # 5g) viral/meme/clean intactos: ni vision ni Flux.
        calls["desc"] = 0
        bg_count = len(calls["bg"])
        for style in ("viral", "meme", "clean"):
            cfg.render["cover_style"] = style
            out_s = home / f"cover_{style}_check.jpg"
            cover.generate_cover(source, 0, 2, out_s, cfg, cover_title="TITULO", log=quiet)
            assert_cover(out_s)
        check("viral/meme/clean no usan vision ni Flux",
              calls["desc"] == 0 and len(calls["bg"]) == bg_count)

        # 5h) describe_cover_frame: JPEG al motor visual y degradacion a "".
        vision.describe_cover_frame = saved["desc"]
        cover.llm.has_vision_provider = lambda _: True
        seen = {}

        def fake_vision(system, user, images, cfg_, **kwargs):
            seen["b64"] = images[0]
            return {"description": "  A man gets a massage in a living room  "}

        cover.llm.chat_vision_json = fake_vision
        desc = vision.describe_cover_frame(frame, cfg, log=quiet)
        check("describe_cover_frame devuelve descripcion limpia",
              desc == "A man gets a massage in a living room")
        check("el fotograma se envia como JPEG",
              base64.b64decode(seen.get("b64", "")).startswith(b"\xff\xd8"))

        def broken_vision(*a, **k):
            raise RuntimeError("vision caida")

        cover.llm.chat_vision_json = broken_vision
        check("vision caida devuelve cadena vacia",
              vision.describe_cover_frame(frame, cfg, log=quiet) == "")
        cover.llm.has_vision_provider = lambda _: False
        check("sin proveedor con vision devuelve vacio",
              vision.describe_cover_frame(frame, cfg, log=quiet) == "")
    finally:
        cover.llm.is_available = saved["avail"]
        cover.llm.chat_text = saved["chat"]
        cover.llm.has_vision_provider = saved["has"]
        cover.llm.chat_vision_json = saved["vchat"]
        cover._best_frame = saved["best"]
        vision.describe_cover_frame = saved["desc"]
        cover.generate_ai_background = saved["bg"]
        cfg.render["cover_style"] = "viral"


def main() -> int:
    temp_base = Path(tempfile.gettempdir()) / "opencode"
    temp_base.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="coroclip-ai-cover-", dir=temp_base))
    saved_env = {key: os.environ.get(key) for key in ("CF_ACCOUNT_ID", "CF_API_TOKEN")}
    saved_base = cover.CLOUDFLARE_API_BASE
    mock = make_cloudflare_mock()
    try:
        config_path = home / "config.toml"
        original_config = b"# comentario que debe conservarse\n[render]\ncover_style = \"viral\"\n"
        config_path.write_bytes(original_config)
        cfg = load_config(home)
        cfg.llm["enabled"] = False
        cfg.llm["mode"] = "off"
        cfg.render["watermark_enabled"] = True
        cfg.render["watermark_mode"] = "text"
        cfg.render["watermark_text"] = "@Prueba"
        cover.CLOUDFLARE_API_BASE = mock.base_url
        source = make_source(cfg, home / "fuente.mp4")
        test_availability_and_prompt(cfg)
        test_ai_generation_and_fallback(cfg, home, mock, source)
        test_endpoints(cfg, home, mock, source, config_path, original_config)
        test_visual_context_prompt(cfg, home, source)
        print(f"\n[ok] Portada IA backend: {len(CHECKS)} verificaciones pasaron (offline).")
        return 0
    except Exception:
        traceback.print_exc()
        print(f"\n[x] Portada IA backend: fallo tras {len(CHECKS)} verificaciones.")
        return 1
    finally:
        mock.shutdown()
        mock.server_close()
        cover.CLOUDFLARE_API_BASE = saved_base
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(home, ignore_errors=True)
        print("[ok] temporales eliminados")


if __name__ == "__main__":
    raise SystemExit(main())
