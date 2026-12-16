from __future__ import annotations

import sys
from pathlib import Path

from . import cover as cover_module, llm
from .media import find_tool
from .util import run


def _version_of(cmd) -> str:
    try:
        proc = run(cmd, timeout=60)
        text = (proc.stdout or proc.stderr or "").strip()
        return text.splitlines()[0][:110] if text else "sin salida"
    except Exception as exc:  # noqa: BLE001
        return f"error: {exc}"


def run_doctor(cfg, log=print):
    ok = True

    def line(status, name, detail):
        nonlocal ok
        if status == "fail":
            ok = False
        log(f"  [{status}] {name:<22} {detail}")

    log(f"\nCoroClip - diagnostico ({cfg.home})\n")

    ffmpeg_path = find_tool("ffmpeg", cfg)
    line("ok" if ffmpeg_path else "fail", "ffmpeg", ffmpeg_path or "falta -> python -m coroclip setup")
    ffprobe_path = find_tool("ffprobe", cfg)
    line("ok" if ffprobe_path else "fail", "ffprobe", ffprobe_path or "falta -> python -m coroclip setup")

    try:
        import yt_dlp  # noqa: F401

        line("ok", "yt-dlp", _version_of([sys.executable, "-m", "yt_dlp", "--version"]))
    except Exception:
        line("warn", "yt-dlp", "no instalado (solo necesario para links) -> pip install yt-dlp")

    try:
        import streamlink  # noqa: F401

        line("ok", "streamlink", _version_of([sys.executable, "-m", "streamlink", "--version"]))
    except Exception:
        line("warn", "streamlink", "no instalado (solo necesario para directos) -> pip install streamlink")

    try:
        import faster_whisper

        line("ok", "faster-whisper", faster_whisper.__version__)
    except Exception:
        line("warn", "faster-whisper", "no instalado (sin subtitulos) -> pip install faster-whisper")

    try:
        import cv2

        line("ok", "opencv", cv2.__version__)
    except Exception:
        line("warn", "opencv", "no instalado (encuadre facial) -> pip install opencv-python-headless")

    try:
        import edge_tts  # noqa: F401

        line("ok", "edge-tts", "instalado (resumenes narrados)")
    except Exception:
        line("warn", "edge-tts", "no instalado (resumenes narrados) -> pip install edge-tts")

    config_path = Path(cfg.home) / "config.toml"
    line("ok" if config_path.exists() else "warn", "config.toml", str(config_path) if config_path.exists() else "se creara al ejecutar setup")

    line("ok", "salida de clips", str(cfg.out))
    line("ok", "datos/cache", str(cfg.data))

    log("\n  Credenciales de publicacion:")
    checks = [
        ("TikTok", cfg.publish["tiktok"].get("access_token")),
        ("Instagram", cfg.publish["instagram"].get("access_token") and cfg.publish["instagram"].get("user_id")),
        ("Facebook", cfg.publish["facebook"].get("access_token") and cfg.publish["facebook"].get("page_id")),
    ]
    for name, value in checks:
        line("ok" if value else "info", name, "configurado" if value else "sin configurar (opcional)")

    log("\n  Motor de IA (pool + nube + local):")
    status = llm.status(cfg)
    line(
        "info", "modo IA",
        f"{status['mode']} | activada={status['enabled']} | prioridad={status['priority']}",
    )
    pool = status.get("pool") or {}
    entries = pool.get("providers") or []
    with_key = [p for p in entries if p.get("configured")]
    ready = [p["id"] for p in entries if p.get("state") == "ready"]
    paused = [p["id"] for p in entries if p.get("state") == "cooldown"]
    disabled = [p["id"] for p in entries if p.get("state") == "disabled"]
    pool_detail = (
        f"{len(with_key)}/{len(entries)} con clave lista en .env | "
        f"activos: {', '.join(ready) or 'ninguno'}"
    )
    if paused:
        pool_detail += f" | en pausa: {', '.join(paused)}"
    if disabled:
        pool_detail += f" | desactivados: {', '.join(disabled)}"
    line("ok" if ready else "info", "Pool multi-API", pool_detail)
    cloud = status["cloud"]
    cloud_ready = bool(cloud["base_url"] and cloud["model"])
    line(
        "ok" if cloud_ready else "info", "IA nube",
        f"{cloud['base_url'] or 'sin URL'} | modelo={cloud['model'] or 'sin definir'} | "
        f"clave={'lista ' + cloud['api_key_hint'] if cloud['has_api_key'] else 'falta'} | preset={cloud['preset']}",
    )
    local = status["local"]
    models = llm.list_local_models(local["base_url"], timeout=3.0)
    line(
        "ok" if models else "info", "IA local",
        f"{local['base_url']} | {len(models)} modelo(s) detectados"
        + (f": {', '.join(models[:4])}" if models else " (no responde o sin modelos)")
        + (f" | configurado={local['model']}" if local["model"] else ""),
    )
    ai_cover = cover_module.is_ai_cover_available(cfg)
    line(
        "ok" if ai_cover else "info", "Portada IA",
        "Cloudflare Flux lista" if ai_cover else "sin configurar (Cloudflare Flux)",
    )

    log("\n  Modo de publicacion actual: " + str(cfg.publish.get("mode")))
    log("\n  Nota GPU: en Windows la RX 9070 no usa ROCm; Whisper corre en CPU (int8) muy bien con el 5900X.")
    log("\n" + ("Todo listo." if ok else "Faltan cosas: revisa los [fail] de arriba."))
    return ok
