# Pruebas del backend de Vision IA: keyframes a memoria, chat multimodal del
# pool (sin penalizar proveedores solo-texto), analisis visual del clip,
# metadatos/portada enriquecidos y exposicion en GUI/CLI.
#
# Ejecutar desde la carpeta del proyecto:
#   python test_vision_backend.py
#
# No toca el proyecto real: usa un COROCLIP_HOME temporal y lo borra al
# final. Las llamadas a proveedores de IA estan simuladas (mocks); sin
# Internet. Los unicos procesos reales son ffmpeg sobre videos sinteticos.

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import coroclip.clips as clips_module
import coroclip.cover as cover_module
import coroclip.gui as gui
import coroclip.llm as llm
import coroclip.metadata as metadata
import coroclip.pipeline as pipeline
import coroclip.vision as vision
from coroclip import transcribe
from coroclip.analyze import Candidate
from coroclip.cli import _apply, build_parser
from coroclip.config import DEFAULTS, load_config
from coroclip.media import ffmpeg, probe
from coroclip.setup import CONFIG_TEMPLATE
from coroclip.util import write_json

QUIET = lambda *a, **k: None  # noqa: E731
CHECKS: list = []
POOL_KEYS = ("GEMINI_API_KEY", "GROQ_API_KEY", "CF_API_TOKEN", "CF_ACCOUNT_ID")


def check(name: str, condition: bool, detail: str = ""):
    CHECKS.append((name, bool(condition)))
    mark = "ok" if condition else "FALLO"
    print(f"  [{mark}] {name}" + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def make_video(path: Path, duration: float = 10.0, size: str = "320x240"):
    proc = subprocess.run(
        [
            ffmpeg(), "-y", "-hide_banner", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={size}:rate=15",
            "-pix_fmt", "yuv420p", str(path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180,
    )
    if proc.returncode != 0 or not path.exists():
        raise AssertionError(f"ffmpeg no pudo crear el video: {proc.stderr[-400:]}")
    return path


def pool_cfg(cfg, *, enabled=True, mode="pool"):
    cfg.llm["enabled"] = enabled
    cfg.llm["mode"] = mode
    return cfg


def fake_completion(text: str):
    return {"choices": [{"message": {"content": text}}]}


# --------------------------------------------------------------------------
# 1) extract_keyframes: JPEGs reales a memoria, count y segments
# --------------------------------------------------------------------------

def test_keyframes(home: Path, cfg):
    print("\n1) vision.extract_keyframes con ffmpeg real")
    video = make_video(home / "sintetico.mp4", duration=10.0)
    frames = vision.extract_keyframes(video, 2.0, 8.0, cfg, count=4)
    check("count=4 devuelve 4 frames", len(frames) == 4, str(len(frames)))
    check("frames con timestamp/jpeg_bytes/b64",
          all({"timestamp", "jpeg_bytes", "b64"} <= set(f) for f in frames))
    check("JPEGs validos (magic inicio/fin)",
          all(f["jpeg_bytes"].startswith(b"\xff\xd8") and f["jpeg_bytes"].rstrip().endswith(b"\xff\xd9")
              for f in frames))
    check("b64 no vacio y coherente", all(f["b64"] for f in frames))
    times = [f["timestamp"] for f in frames]
    check("timestamps dentro del tramo", all(2.0 <= t <= 8.0 for t in times), str(times))
    check("evita primeros/ultimos 0.5 s (tramo > 3 s)",
          all(2.5 <= t <= 7.5 for t in times), str(times))
    check("timestamps crecientes y distribuidos",
          times == sorted(times) and times[-1] - times[0] > 2.0, str(times))

    condensed = vision.extract_keyframes(video, 0.0, 10.0, cfg, count=4,
                                         segments=[(1.0, 3.0), (6.0, 8.0)])
    check("segments: mismo count", len(condensed) == 4, str(len(condensed)))
    check("segments: puntos dentro de los sub-rangos",
          all(1.0 <= f["timestamp"] <= 3.0 or 6.0 <= f["timestamp"] <= 8.0 for f in condensed),
          str([f["timestamp"] for f in condensed]))
    check("segments: reparte entre ambos sub-rangos",
          any(f["timestamp"] <= 3.0 for f in condensed) and any(f["timestamp"] >= 6.0 for f in condensed))

    check("count=2 respetado", len(vision.extract_keyframes(video, 2.0, 8.0, cfg, count=2)) == 2)
    check("count=6 respetado", len(vision.extract_keyframes(video, 2.0, 8.0, cfg, count=6)) == 6)
    check("video inexistente: lista vacia sin excepcion",
          vision.extract_keyframes(home / "no_existe.mp4", 0, 5, cfg) == [])
    # Sin archivos temporales huertanos: todo vive en memoria.
    check("no deja archivos temporales", not list(home.glob("*.jpg")) and not list(home.glob("*.jpeg")))


# --------------------------------------------------------------------------
# 2) chat_vision_json: multimodal, solo-texto omitidos sin cooldown
# --------------------------------------------------------------------------

def test_chat_vision(home: Path, cfg):
    print("\n2) llm.chat_vision_json con proveedores mockeados")
    saved_env = {k: os.environ.get(k) for k in POOL_KEYS}
    saved_post = llm._pool_post_json
    llm.configure_pool_persistence(None)
    calls: list = []

    def fake_post(url, payload, headers, timeout):
        calls.append({"url": url, "payload": payload})
        return fake_completion('{"scene_summary": "persona riendo", "visual_score": 0.8}')

    try:
        # Deteccion de capacidad por modelo.
        for provider, model, expected in [
            ("gemini", "gemini-3.5-flash-lite", True),
            ("openrouter", "google/gemini-2.0-flash", True),
            ("openai", "gpt-4o-mini", True),
            ("github", "openai/gpt-4.1", True),
            ("openrouter", "anthropic/claude-3.5-sonnet", True),
            ("openrouter", "qwen/qwen2.5-vl-72b", True),
            ("nvidia", "meta/llama-3.2-11b-vision-instruct", True),
            ("openrouter", "meta-llama/llama-4-scout", True),
            ("mistral", "pixtral-12b", True),
            ("local", "gemma3:12b", True),
            ("local", "llava:7b", True),
            ("local", "minicpm-v", True),
            ("groq", "openai/gpt-oss-120b", False),
            ("nvidia", "meta/llama-3.3-70b-instruct", False),
            ("sambanova", "Meta-Llama-3.3-70B-Instruct", False),
            ("cloud", "deepseek-r1", False),
            ("openrouter", "openrouter/free", False),
            ("local", "llama3.1:8b", False),
        ]:
            check(f"is_vision_capable({provider}, {model}) = {expected}",
                  llm.is_vision_capable(provider, model) is expected)

        llm._pool_post_json = fake_post
        pool_cfg(cfg)
        for key in POOL_KEYS:
            os.environ.pop(key, None)

        # Sin ninguna clave: no hay vision.
        check("has_vision_provider sin claves -> False", llm.has_vision_provider(cfg) is False)
        logs: list = []
        result = llm.chat_vision_json("sys", "user", ["QUJD"], cfg, log=logs.append)
        check("sin proveedor de vision -> None limpio", result is None)
        check("aviso corto registrado", any("vision" in l for l in logs), str(logs))

        # Gemini (vision) + Groq (solo-texto): solo gemini recibe la llamada.
        os.environ["GEMINI_API_KEY"] = "test-gemini"
        os.environ["GROQ_API_KEY"] = "test-groq"
        llm.reset_pool_state()
        check("has_vision_provider con gemini -> True", llm.has_vision_provider(cfg) is True)
        check("status expone vision_available", llm.status(cfg)["vision_available"] is True)
        calls.clear()
        logs = []
        result = llm.chat_vision_json("sys", "analiza esto", ["QUJD", "REVG"], cfg, log=logs.append)
        check("devuelve el JSON del proveedor", isinstance(result, dict)
              and result.get("scene_summary") == "persona riendo", str(result))
        check("solo el proveedor con vision fue llamado",
              len(calls) == 1 and "generativelanguage" in calls[0]["url"], str(calls))
        content = calls[0]["payload"]["messages"][1]["content"]
        check("payload multimodal (lista de partes)", isinstance(content, list))
        check("parte de texto presente",
              any(p.get("type") == "text" and p.get("text") == "analiza esto" for p in content))
        images = [p for p in content if p.get("type") == "image_url"]
        check("dos imagenes image_url base64", len(images) == 2, str(len(images)))
        check("formato data:image/jpeg;base64",
              images[0]["image_url"]["url"] == "data:image/jpeg;base64,QUJD"
              and images[1]["image_url"]["url"] == "data:image/jpeg;base64,REVG")
        check("log [llm-vision] ok via gemini",
              any("[llm-vision] ok via gemini" in l for l in logs), str(logs))
        groq_state = llm._POOL_STATE.get("groq")
        check("groq solo-texto SIN cooldown ni penalizacion",
              groq_state["cooldown_until"] == 0.0 and groq_state["fail_count"] == 0
              and groq_state["ok_count"] == 0 and not groq_state["disabled_for_session"],
              str(groq_state))

        # Solo Groq (solo-texto): None sin tocar su estado.
        os.environ.pop("GEMINI_API_KEY", None)
        llm.reset_pool_state()
        calls.clear()
        check("has_vision_provider solo groq -> False", llm.has_vision_provider(cfg) is False)
        result = llm.chat_vision_json("sys", "user", ["QUJD"], cfg, log=QUIET)
        check("solo solo-texto -> None y ninguna llamada", result is None and not calls)
        groq_state = llm._POOL_STATE.get("groq")
        check("groq sigue intacto tras el intento",
              groq_state["cooldown_until"] == 0.0 and groq_state["fail_count"] == 0)

        # Cloudflare con modelo principal solo-texto: usa el modelo de vision.
        os.environ.pop("GROQ_API_KEY", None)
        os.environ["CF_API_TOKEN"] = "test-cf"
        os.environ["CF_ACCOUNT_ID"] = "cuenta123"
        for pid in ("gemini", "groq", "mistral", "nvidia", "sambanova", "github", "openrouter"):
            cfg.llm["pool"]["providers"][pid]["enabled"] = False
        llm.reset_pool_state()
        calls.clear()
        logs = []
        check("cloudflare configurado cuenta como vision", llm.has_vision_provider(cfg) is True)
        result = llm.chat_vision_json("sys", "user", ["QUJD"], cfg, log=logs.append)
        check("cloudflare respondio", isinstance(result, dict))
        check("modelo sustituido por el de vision",
              calls and calls[0]["payload"]["model"] == llm.CF_VISION_MODEL, str(calls))
        check("account_id sustituido en la URL",
              calls and "cuenta123" in calls[0]["url"])
        check("log [llm-vision] ok via cloudflare",
              any("[llm-vision] ok via cloudflare" in l for l in logs))

        # Cooldown activo: se respeta y devuelve None sin llamar.
        llm._POOL_STATE.cooldown("cloudflare", 300, "prueba")
        calls.clear()
        result = llm.chat_vision_json("sys", "user", ["QUJD"], cfg, log=QUIET)
        check("proveedor en cooldown se omite", result is None and not calls)
        llm.reset_pool_state()

        # IA apagada: None rapido.
        cfg.llm["enabled"] = False
        check("IA apagada -> None", llm.chat_vision_json("sys", "u", ["QUJD"], cfg, log=QUIET) is None)
        check("sin imagenes -> None", llm.chat_vision_json("sys", "u", [], cfg, log=QUIET) is None)
    finally:
        llm._pool_post_json = saved_post
        llm.reset_pool_state()
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# --------------------------------------------------------------------------
# 3) analyze_clip_visuals: limites, mapeo de frame y apagado
# --------------------------------------------------------------------------

def test_analyze(home: Path, cfg):
    print("\n3) vision.analyze_clip_visuals")
    saved_has = llm.has_vision_provider
    saved_chat = llm.chat_vision_json
    saved_extract = vision.extract_keyframes
    fake_frames = [
        {"timestamp": 10.0, "jpeg_bytes": b"\xff\xd8a\xff\xd9", "b64": "YQ=="},
        {"timestamp": 20.0, "jpeg_bytes": b"\xff\xd8b\xff\xd9", "b64": "Yg=="},
        {"timestamp": 30.0, "jpeg_bytes": b"\xff\xd8c\xff\xd9", "b64": "Yw=="},
    ]
    try:
        cfg.analysis["vision_enabled"] = False
        check("vision_enabled=False -> None rapido",
              vision.analyze_clip_visuals("x.mp4", 0, 10, "texto", cfg, log=QUIET) is None)

        cfg.analysis["vision_enabled"] = True
        llm.has_vision_provider = lambda cfg_: False
        check("sin proveedor de vision -> None",
              vision.analyze_clip_visuals("x.mp4", 0, 10, "texto", cfg, log=QUIET) is None)

        llm.has_vision_provider = lambda cfg_: True
        vision.extract_keyframes = lambda *a, **k: list(fake_frames)
        llm.chat_vision_json = lambda *a, **k: {
            "scene_summary": "persona riendo frente a camara",
            "visual_hook": "risa total",
            "visual_score": 1.7,
            "best_frame_index": 99,
        }
        result = vision.analyze_clip_visuals("x.mp4", 0, 30, "texto", cfg, log=QUIET)
        check("visual_score acotado a 1.0", result["visual_score"] == 1.0, str(result))
        check("best_frame_index acotado al rango real", result["best_frame_index"] == 2)
        check("best_frame_time = timestamp del frame ganador", result["best_frame_time"] == 30.0)
        check("scene_summary y visual_hook presentes",
              result["scene_summary"] and result["visual_hook"] == "risa total")

        llm.chat_vision_json = lambda *a, **k: {"visual_score": -0.5, "best_frame_index": -3}
        result = vision.analyze_clip_visuals("x.mp4", 0, 30, "texto", cfg, log=QUIET)
        check("visual_score negativo -> 0.0", result["visual_score"] == 0.0)
        check("index negativo -> 0", result["best_frame_index"] == 0
              and result["best_frame_time"] == 10.0)

        llm.chat_vision_json = lambda *a, **k: None
        check("IA devuelve None -> None limpio",
              vision.analyze_clip_visuals("x.mp4", 0, 30, "texto", cfg, log=QUIET) is None)
        vision.extract_keyframes = lambda *a, **k: []
        llm.chat_vision_json = lambda *a, **k: {"visual_score": 0.5}
        check("sin frames extraidos -> None",
              vision.analyze_clip_visuals("x.mp4", 0, 30, "texto", cfg, log=QUIET) is None)
    finally:
        llm.has_vision_provider = saved_has
        llm.chat_vision_json = saved_chat
        vision.extract_keyframes = saved_extract

    # Integracion real: video sintetico + IA mockeada (frames reales).
    video = make_video(home / "vision_real.mp4", duration=10.0)
    captured: list = []
    try:
        cfg.analysis["vision_enabled"] = True
        cfg.analysis["vision_frames"] = 4
        llm.has_vision_provider = lambda cfg_: True

        def fake_chat(system, user, images, cfg_, **kwargs):
            captured.append(list(images))
            return {"scene_summary": "escena de prueba", "visual_hook": "hook visual",
                    "visual_score": 0.7, "best_frame_index": 1}

        llm.chat_vision_json = fake_chat
        result = vision.analyze_clip_visuals(video, 2.0, 8.0, "hola mundo", cfg, log=QUIET)
        check("integracion real: resultado valido", isinstance(result, dict))
        check("se enviaron 4 fotogramas reales", captured and len(captured[0]) == 4)
        expected = vision._spread_times(2.0, 8.0, 4)[1]
        check("best_frame_time coincide con el frame 1 real",
              result["best_frame_time"] == expected, f"{result['best_frame_time']} != {expected}")

        cfg.analysis["vision_frames"] = 99
        captured.clear()
        vision.analyze_clip_visuals(video, 2.0, 8.0, "texto", cfg, log=QUIET)
        check("vision_frames=99 se acota a 6", captured and len(captured[0]) == 6)
        cfg.analysis["vision_frames"] = 1
        captured.clear()
        vision.analyze_clip_visuals(video, 2.0, 8.0, "texto", cfg, log=QUIET)
        check("vision_frames=1 se acota a 2", captured and len(captured[0]) == 2)
    finally:
        llm.has_vision_provider = saved_has
        llm.chat_vision_json = saved_chat
        cfg.analysis["vision_frames"] = 4
        cfg.analysis["vision_enabled"] = False


# --------------------------------------------------------------------------
# 4) metadata: contexto visual en el prompt y retrocompatibilidad
# --------------------------------------------------------------------------

def test_metadata(home: Path, cfg):
    print("\n4) metadata con visual_context y clips viejos")
    saved_llm = metadata._llm
    prompts: list = []
    try:
        metadata._llm = lambda prompt, cfg_: prompts.append(prompt) or {}
        metadata.build_metadata("texto del clip", cfg, visual_context="un gato salta a la mesa")
        check("prompt incluye CONTEXTO VISUAL", prompts and "CONTEXTO VISUAL" in prompts[-1])
        check("prompt incluye el contexto recibido", "un gato salta a la mesa" in prompts[-1])
        metadata.build_metadata("texto del clip", cfg)
        check("sin visual_context el prompt no cambia", "CONTEXTO VISUAL" not in prompts[-1])
    finally:
        metadata._llm = saved_llm

    old = {"title": "Clip viejo", "start": 1, "end": 9, "score": 0.8,
           "words": [{"word": "hola", "start": 0, "end": 1}],
           "viral_breakdown": {"energy": 0.9}}
    normalized = metadata.normalize_metadata(old)
    check("clip viejo carga igual", normalized["title"] == "Clip viejo")
    check("clip viejo: sin visual_context inventado", "visual_context" not in normalized)
    check("clip viejo: sin visual_score inventado", "visual_score" not in normalized)
    check("clip viejo conserva words y breakdown",
          normalized["words"] == old["words"] and normalized["viral_breakdown"] == old["viral_breakdown"])

    new = dict(old, visual_context="persona riendo", visual_score="0.75")
    normalized = metadata.normalize_metadata(new)
    check("visual_context conservado", normalized["visual_context"] == "persona riendo")
    check("visual_score convertido a float", normalized["visual_score"] == 0.75)
    payload = metadata.clip_metadata_payload(new, start=1, end=9, score=0.8, clip_id="x")
    check("payload conserva los campos visuales",
          payload["visual_context"] == "persona riendo" and payload["visual_score"] == 0.75)
    check("payload mantiene alias en espanol", payload["titulo"] == "Clip viejo")
    check("normalize(None) sigue vacio y valido", metadata.normalize_metadata(None)["title"] == "")


# --------------------------------------------------------------------------
# 5) cover: preferred_timestamp con fallback a la nitidez clasica
# --------------------------------------------------------------------------

def test_cover(home: Path, cfg):
    print("\n5) cover.generate_cover con preferred_timestamp")
    video = make_video(home / "cover_real.mp4", duration=8.0, size="640x360")
    saved_best = cover_module._best_frame
    calls: list = []

    def tracking_best(*args, **kwargs):
        calls.append(True)
        return saved_best(*args, **kwargs)

    try:
        cover_module._best_frame = tracking_best
        out = home / "portada_preferida.jpg"
        result = cover_module.generate_cover(video, 1.0, 6.0, out, cfg,
                                             cover_title="PRUEBA VISUAL", preferred_timestamp=3.5)
        check("portada generada con frame preferido", result == out and out.exists())
        info = probe(out, cfg)
        check("portada 1080x1920 real", info.width == 1080 and info.height == 1920,
              f"{info.width}x{info.height}")
        check("frame preferido valido: no se evalua nitidez", not calls)

        calls.clear()
        out2 = home / "portada_fuera_rango.jpg"
        cover_module.generate_cover(video, 1.0, 6.0, out2, cfg,
                                    cover_title="PRUEBA", preferred_timestamp=99.0)
        check("preferred fuera de rango: fallback clasico", out2.exists() and bool(calls))

        calls.clear()
        out3 = home / "portada_none.jpg"
        cover_module.generate_cover(video, 1.0, 6.0, out3, cfg, cover_title="PRUEBA")
        check("preferred None: logica clasica intacta", out3.exists() and bool(calls))

        calls.clear()
        out4 = home / "portada_invalida.jpg"
        cover_module.generate_cover(video, 1.0, 6.0, out4, cfg,
                                    cover_title="PRUEBA", preferred_timestamp="no-es-numero")
        check("preferred invalido: fallback clasico", out4.exists() and bool(calls))
    finally:
        cover_module._best_frame = saved_best


# --------------------------------------------------------------------------
# 6) config, GUI y CLI: vision_enabled / vision_available
# --------------------------------------------------------------------------

def test_config_gui_cli(home: Path, cfg):
    print("\n6) config + GUI + CLI")
    cfg = load_config(home)  # config fresca: los tests anteriores mutaron la compartida
    check("DEFAULTS trae vision_enabled=False", DEFAULTS["analysis"]["vision_enabled"] is False)
    check("DEFAULTS trae vision_frames=4", DEFAULTS["analysis"]["vision_frames"] == 4)
    check("DEFAULTS trae vision_weight=0.20", DEFAULTS["analysis"]["vision_weight"] == 0.20)
    check("CONFIG_TEMPLATE documenta vision_enabled", "vision_enabled = false" in CONFIG_TEMPLATE)
    check("CONFIG_TEMPLATE documenta vision_frames", "vision_frames = 4" in CONFIG_TEMPLATE)
    check("CONFIG_TEMPLATE documenta vision_weight", "vision_weight = 0.20" in CONFIG_TEMPLATE)
    check("config cargada: vision desactivada por defecto",
          cfg.analysis.get("vision_enabled") is False and cfg.analysis.get("vision_frames") == 4)

    # _apply_options acepta vision_enabled (Crear y Directo).
    gui._apply_options(cfg, {"vision_enabled": True})
    check("_apply_options activa vision", cfg.analysis["vision_enabled"] is True)
    gui._apply_options(cfg, {"vision_enabled": False})
    check("_apply_options desactiva vision", cfg.analysis["vision_enabled"] is False)
    gui._apply_options(cfg, {})
    check("_apply_options sin el campo no lo toca", cfg.analysis["vision_enabled"] is False)

    # CLI: --vision en file, url y live.
    parser = build_parser()
    for command in ("file", "url", "live"):
        args = parser.parse_args([command, "https://x.test/v", "--vision"])
        check(f"cli {command}: flag --vision parseado", args.vision is True)
        cfg.analysis["vision_enabled"] = False
        _apply(cfg, args)
        check(f"cli {command}: --vision activa analysis", cfg.analysis["vision_enabled"] is True)
    args = parser.parse_args(["file", "video.mp4"])
    check("cli file sin --vision queda como estaba", getattr(args, "vision", False) is False)
    cfg.analysis["vision_enabled"] = False  # el bucle CLI lo dejo activado

    # GET /api/info: defaults.vision_enabled y llm.vision_available.
    hub = gui.Hub(cfg)
    server = gui._Server(("127.0.0.1", 0), gui.make_handler(hub, "<html>CoroClip</html>"))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        info = hub.env()
        check("env: defaults.vision_enabled presente", "vision_enabled" in info["defaults"])
        check("env: llm.vision_available presente", "vision_available" in info["llm"])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request("GET", "/api/info", headers={"X-Token": gui.TOKEN})
            res = conn.getresponse()
            data = json.loads(res.read())
        finally:
            conn.close()
        check("/api/info responde 200", res.status == 200)
        check("/api/info: defaults.vision_enabled", data["defaults"]["vision_enabled"] is False)
        check("/api/info: llm.vision_available es bool",
              isinstance(data["llm"]["vision_available"], bool))
        cfg.analysis["vision_enabled"] = True
        hub._env_cache = None
        check("/api/info refleja el cambio", hub.env()["defaults"]["vision_enabled"] is True)
        cfg.analysis["vision_enabled"] = False
    finally:
        server.shutdown()
        server.server_close()
        hub.queue.close()


# --------------------------------------------------------------------------
# 7) Payloads de clips: visual_context / visual_score (biblioteca y feed)
# --------------------------------------------------------------------------

def test_clip_payloads(home: Path, cfg):
    print("\n7) clips._payload y gui._clip_summary con campos visuales")
    folder = home / "clip_payload"
    folder.mkdir()
    (folder / "video.mp4").write_bytes(b"FAKE")
    row = {"id": "clip_payload", "path": str(folder / "video.mp4"),
           "start": 1.0, "end": 9.0, "score": 0.8, "title": "Clip", "source": "video.mp4"}

    write_json(folder / "metadata.json", {
        "title": "Clip", "start": 1.0, "end": 9.0, "score": 0.8,
        "visual_context": "persona riendo frente a camara", "visual_score": 0.75,
    })
    payload = clips_module._payload(row)
    check("_payload expone visual_context",
          payload["visual_context"] == "persona riendo frente a camara", str(payload.get("visual_context")))
    check("_payload expone visual_score", payload["visual_score"] == 0.75)

    write_json(folder / "metadata.json", {"title": "Clip viejo", "start": 1.0, "end": 9.0, "score": 0.8})
    payload = clips_module._payload(row)
    check("_payload clip viejo: visual_context vacio", payload["visual_context"] == "")
    check("_payload clip viejo: visual_score None", payload["visual_score"] is None)

    summary = gui._clip_summary({"id": "x", "title": "T", "start": 0, "end": 10, "score": 0.9,
                                 "visual_context": "gato salta", "visual_score": 0.6})
    check("_clip_summary expone visual_context", summary["visual_context"] == "gato salta")
    check("_clip_summary expone visual_score", summary["visual_score"] == 0.6)
    old = gui._clip_summary({"id": "x", "title": "T", "start": 0, "end": 10, "score": 0.9})
    check("_clip_summary clip viejo: '' y None",
          old["visual_context"] == "" and old["visual_score"] is None)

    # End-to-end con mocks: process_video + vision -> clip del feed, metadata,
    # breakdown y portada con preferred_timestamp.
    saved = {
        "probe": pipeline.probe,
        "transcribe": transcribe.transcribe,
        "find_candidates": pipeline.analyze.find_candidates,
        "build_metadata": pipeline.metadata.build_metadata,
        "build_ass": pipeline.subtitles.build_ass,
        "render_clip": pipeline.render.render_clip,
        "generate_cover": pipeline.cover_module.generate_cover,
        "publish_clip": pipeline.publish_clip,
        "analyze_visuals": vision.analyze_clip_visuals,
    }
    cover_calls: list = []

    def fake_render(source, start, end, out_path, cfg_, **kwargs):
        Path(out_path).write_bytes(b"FAKE_MP4" * 16)
        return Path(out_path)

    def fake_cover(source, start, end, out_path, cfg_, **kwargs):
        cover_calls.append(kwargs)
        Path(out_path).write_bytes(b"FAKE_JPG")
        return Path(out_path)

    words = [{"start": round(10.0 + i * 0.1, 3), "end": round(10.05 + i * 0.1, 3),
              "word": f"palabra{i}"} for i in range(4)]
    transcript = {"language": "es", "language_probability": 0.9,
                  "segments": [{"start": 10.0, "end": 40.0,
                                "text": " ".join(w["word"] for w in words), "words": words}]}
    try:
        pipeline.probe = lambda *a, **k: SimpleNamespace(
            width=1920, height=1080, fps=30.0, duration=120.0, has_audio=True)
        transcribe.transcribe = lambda *a, **k: transcript
        pipeline.analyze.find_candidates = lambda *a, **k: [
            Candidate(10.0, 40.0, 0.8,
                      {"pico": 0.9, "habla": 0.7, "dinamica": 0.5, "lexico": 0.4},
                      "momento de prueba")
        ]
        pipeline.metadata.build_metadata = lambda *a, **k: {
            "title": "Titulo visual", "hook": "gancho", "summary": "resumen",
            "caption": "caption", "hashtags": ["#test"], "cover_title": "PORTADA",
        }
        pipeline.subtitles.build_ass = lambda *a, **k: None
        pipeline.render.render_clip = fake_render
        pipeline.cover_module.generate_cover = fake_cover
        pipeline.publish_clip = lambda *a, **k: {}
        vision.analyze_clip_visuals = lambda *a, **k: {
            "scene_summary": "persona riendo", "visual_hook": "risa total",
            "visual_score": 0.5, "best_frame_index": 0, "best_frame_time": 12.0,
        }

        source = home / "fuente_visual.mp4"
        source.write_bytes(b"FAKE" * 64)
        cfg.analysis["vision_enabled"] = True
        cfg.analysis["vision_weight"] = 0.20
        clips = pipeline.process_video(source, cfg, log=QUIET)
        check("process_video con vision genera el clip", len(clips) == 1)
        check("clip del feed trae visual_context",
              clips[0].get("visual_context") == "persona riendo risa total", str(clips[0].get("visual_context")))
        check("clip del feed trae visual_score", clips[0].get("visual_score") == 0.5)
        check("score combinado con vision_weight (0.8*0.8 + 0.5*0.2)",
              abs(clips[0]["score"] - 0.74) < 1e-6, str(clips[0]["score"]))
        check("portada recibio preferred_timestamp",
              cover_calls and cover_calls[0].get("preferred_timestamp") == 12.0, str(cover_calls))
        meta = json.loads((Path(clips[0]["folder"]) / "metadata.json").read_text(encoding="utf-8"))
        check("metadata.json guarda visual_context", meta.get("visual_context") == "persona riendo risa total")
        check("metadata.json guarda visual_score", meta.get("visual_score") == 0.5)
        check("viral_breakdown suma visual", (meta.get("viral_breakdown") or {}).get("visual") == 0.5)
        feed = gui._clip_summary(clips[0])
        check("_clip_summary del clip real expone los campos",
              feed["visual_context"] == "persona riendo risa total" and feed["visual_score"] == 0.5)
        library = clips_module._payload({"id": clips[0]["id"], "path": clips[0]["path"],
                                         "start": 10.0, "end": 40.0, "score": 0.74})
        check("_payload del clip real expone los campos",
              library["visual_context"] == "persona riendo risa total" and library["visual_score"] == 0.5)

        # Sin vision: el clip no trae campos y los payloads degradan limpio.
        cfg.analysis["vision_enabled"] = False
        cover_calls.clear()
        clips = pipeline.process_video(source, cfg, log=QUIET)
        check("sin vision: clip sin visual_context", "visual_context" not in clips[0])
        check("sin vision: portada sin preferred_timestamp",
              cover_calls and cover_calls[0].get("preferred_timestamp") is None)
        feed = gui._clip_summary(clips[0])
        check("sin vision: feed degrada a '' y None",
              feed["visual_context"] == "" and feed["visual_score"] is None)
    finally:
        pipeline.probe = saved["probe"]
        transcribe.transcribe = saved["transcribe"]
        pipeline.analyze.find_candidates = saved["find_candidates"]
        pipeline.metadata.build_metadata = saved["build_metadata"]
        pipeline.subtitles.build_ass = saved["build_ass"]
        pipeline.render.render_clip = saved["render_clip"]
        pipeline.cover_module.generate_cover = saved["generate_cover"]
        pipeline.publish_clip = saved["publish_clip"]
        vision.analyze_clip_visuals = saved["analyze_visuals"]
        cfg.analysis["vision_enabled"] = False
        cfg.analysis["vision_weight"] = 0.20


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="coroclip-vision-"))
    os.environ["COROCLIP_HOME"] = str(home)
    try:
        cfg = load_config(home)
        test_keyframes(home, cfg)
        test_chat_vision(home, cfg)
        test_analyze(home, cfg)
        test_metadata(home, cfg)
        test_cover(home, cfg)
        test_config_gui_cli(home, cfg)
        test_clip_payloads(home, cfg)
        print(f"\n[ok] Vision backend: {len(CHECKS)} verificaciones pasaron.")
        return 0
    except Exception:
        import traceback
        traceback.print_exc()
        print(f"\n[x] Vision backend: fallo tras {len(CHECKS)} verificaciones.")
        return 1
    finally:
        os.environ.pop("COROCLIP_HOME", None)
        shutil.rmtree(home, ignore_errors=True)
        print("[ok] temporales eliminados")


if __name__ == "__main__":
    raise SystemExit(main())
