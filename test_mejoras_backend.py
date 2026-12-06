# Pruebas de las 3 mejoras de backend: instancia unica de la GUI, clips
# largos (35-65 s) con cierre de frase y motor de subtitulos moderno.
#
# Ejecutar desde la carpeta del proyecto:
#   python test_mejoras_backend.py
#
# No toca el proyecto real: usa un COROCLIP_HOME temporal y lo borra al
# final. Todas las llamadas externas estan simuladas (mocks); sin Internet.
# El unico archivo real que se crea (y se borra) es un .ttf de prueba en
# coroclip/assets/fonts/ para verificar el fontsdir de FFmpeg.

from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import coroclip.gui as gui
import coroclip.render as render
import coroclip.subtitles as subtitles
from coroclip import analyze, llm
from coroclip.config import load_config
from coroclip.util import read_json

QUIET = lambda *a, **k: None  # noqa: E731
CHECKS: list = []


def check(name: str, condition: bool, detail: str = ""):
    CHECKS.append((name, bool(condition)))
    mark = "ok" if condition else "FALLO"
    print(f"  [{mark}] {name}" + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        raise AssertionError(f"{name}: {detail}")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def make_transcript(duration: float, step: float = 4.0) -> dict:
    """Transcripcion fake: una 'oracion' cada `step` segundos, con palabras."""
    segments = []
    moment = 0.0
    index = 0
    while moment + step <= duration + 0.01:
        end = min(moment + step - 0.4, duration)
        texts = ["esta", "es", "la", "frase", "numero", str(index),
                 "de", "la", "conversacion", "larga"]
        words = []
        count = len(texts)
        for j, text in enumerate(texts):
            w_start = moment + (end - moment) * j / count
            w_end = moment + (end - moment) * (j + 1) / count - 0.02
            words.append({
                "word": text,
                "start": round(w_start, 3),
                "end": round(max(w_start + 0.05, w_end), 3),
            })
        segments.append({
            "start": round(moment, 3), "end": round(end, 3),
            "text": " ".join(texts), "words": words,
        })
        moment += step
        index += 1
    return {"segments": segments, "language": "es", "language_probability": 0.99}


def mock_audio(duration: float, grid: float = 0.5, loud=(40.0, 75.0)):
    times = [round(i * grid, 3) for i in range(int(duration / grid))]
    values = [-8.0 if loud[0] <= t <= loud[1] else -30.0 for t in times]
    return times, values


def style_fields(ass_text: str) -> list:
    for line in ass_text.splitlines():
        if line.startswith("Style: Viral,"):
            return line.split(",")
    raise AssertionError("no hay linea Style en el .ass")


# --------------------------------------------------------------------------
# 1) Instancia unica: puerto ocupado -> aviso claro y salida limpia
# --------------------------------------------------------------------------

def test_instancia_unica(home: Path, cfg):
    print("\n1) GUI: instancia unica en el puerto")
    hub = gui.Hub(cfg)
    server = gui._Server(("127.0.0.1", 0), gui.make_handler(hub, "<html>CoroClip</html>"))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        check("allow_reuse_address desactivado", gui._Server.allow_reuse_address is False)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            exclusive = server.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE)
            check("SO_EXCLUSIVEADDRUSE activo (Windows)", exclusive == 1)

        rejected = False
        try:
            other = gui._Server(("127.0.0.1", port), gui.make_handler(hub, "<html></html>"))
            other.server_close()
        except OSError:
            rejected = True
        check("segundo bind al mismo puerto rechazado", rejected)

        check("sondeo detecta el CoroClip activo", gui._probe_existing_gui(port) is True)
        logs: list = []
        gui.run_gui(cfg, port=port, open_browser=False, log=logs.append)  # no debe lanzar
        check("run_gui sale limpio (sin traceback)",
              any("ya hay un CoroClip activo" in line for line in logs), str(logs))
        check("el aviso incluye la URL activa",
              any(f"http://127.0.0.1:{port}/" in line for line in logs), str(logs))
    finally:
        server.shutdown()
        server.server_close()
        hub.queue.close()
    check("sondeo en puerto ya libre -> False", gui._probe_existing_gui(port) is False)

    # Un programa ajeno en el puerto no dispara el aviso de instancia unica.
    class OtroHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"hola"
            self.send_response(200)
            self.send_header("Server", "OtroPrograma/1.0")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    otro = HTTPServer(("127.0.0.1", 0), OtroHandler)
    otro_port = otro.server_address[1]
    threading.Thread(target=otro.serve_forever, daemon=True).start()
    try:
        check("programa ajeno no cuenta como CoroClip", gui._probe_existing_gui(otro_port) is False)
    finally:
        otro.shutdown()
        otro.server_close()


# --------------------------------------------------------------------------
# 2) Duracion: clips de 35-65 s con historia completa y degradacion limpia
# --------------------------------------------------------------------------

def test_duracion(home: Path, cfg):
    print("\n2) analyze: duraciones naturales y bordes de frase")
    saved = {
        "envelope": analyze.audio_envelope,
        "scenes": analyze.scene_times,
        "silences": analyze.silence_ranges,
        "available": llm.is_available,
        "chat": llm.chat_json,
    }
    try:
        analyze.scene_times = lambda path, cfg_: []
        analyze.silence_ranges = lambda path, cfg_: []
        llm.is_available = lambda cfg_: False

        # Video largo (120 s) con conversacion continua: nada de cortes de 15 s.
        duration = 120.0
        analyze.audio_envelope = lambda path, cfg_: mock_audio(duration)
        transcript = make_transcript(duration)
        candidates = analyze.find_candidates(Path("fake.mp4"), cfg, transcript, duration, log=QUIET)
        check("hay candidatos en video largo", len(candidates) > 0)
        durations = [c.duration for c in candidates]
        check("ningun recorte de ~15 s (minimo dinamico 30)",
              all(d >= 29.9 for d in durations), str(durations))
        check("al menos un clip en el rango natural 35-65 s",
              any(34.9 <= d <= 66.0 for d in durations), str(durations))
        check("nunca supera el maximo dinamico", all(d <= 85.1 for d in durations), str(durations))

        # Video corto (< 30 s): degrada al rango disponible sin romper.
        short = 20.0
        analyze.audio_envelope = lambda path, cfg_: mock_audio(short, loud=(5.0, 15.0))
        short_transcript = make_transcript(short)
        short_candidates = analyze.find_candidates(Path("fake.mp4"), cfg, short_transcript, short, log=QUIET)
        check("video corto: hay candidatos", len(short_candidates) > 0)
        check("video corto: nadie supera la duracion real",
              all(c.duration <= short + 0.01 and c.end <= short + 0.01 for c in short_candidates),
              str([str(c) for c in short_candidates]))

        # Modo fixed: compatibilidad total con clip_min/clip_max.
        cfg.analysis["duration_mode"] = "fixed"
        analyze.audio_envelope = lambda path, cfg_: mock_audio(duration)
        fixed = analyze.find_candidates(Path("fake.mp4"), cfg, transcript, duration, log=QUIET)
        check("fixed: respeta clip_min/clip_max",
              fixed and all(17.9 <= c.duration <= 55.1 for c in fixed),
              str([c.duration for c in fixed]))
        cfg.analysis["duration_mode"] = "dynamic"

        # Cierre de frase con respiro: _snap alinea al fin de oracion + 0.30 s.
        segments = [{"start": 10.0, "end": 50.0, "text": "frase"}]
        snapped = analyze._snap(analyze.Candidate(10.1, 50.05, 0.8), segments, [], cfg, 120.0)
        check("inicio alineado a la oracion (respiro 0.25)", abs(snapped.start - 9.75) < 0.05, str(snapped))
        check("cierre alineado a la oracion (respiro 0.30)", abs(snapped.end - 50.30) < 0.05, str(snapped))

        # IA: el prompt pide historia completa de 35-65 s y un clip de 15 s
        # devuelto por la IA se estira al minimo dinamico (nada de cortes secos).
        prompts: list = []

        def fake_chat(system, user, cfg_, **kwargs):
            prompts.append(user)
            return {"clips": [{"start": 40.0, "end": 55.0, "score": 0.9, "reason": "prueba"}]}

        llm.is_available = lambda cfg_: True
        llm.chat_json = fake_chat
        ai_candidates = analyze.find_candidates(Path("fake.mp4"), cfg, transcript, duration, log=QUIET)
        check("prompt IA pide rango 35-65", any("35 a 65" in p for p in prompts))
        check("prompt IA pide historia completa",
              any("gancho + desarrollo + remate" in p for p in prompts))
        check("clip IA de 15 s se estira al minimo",
              ai_candidates and all(c.duration >= 29.9 for c in ai_candidates),
              str([c.duration for c in ai_candidates]))

        # IA con video corto: el prompt degrada sin exigir 35-65 s.
        prompts.clear()
        analyze.audio_envelope = lambda path, cfg_: mock_audio(short, loud=(5.0, 15.0))
        analyze.find_candidates(Path("fake.mp4"), cfg, short_transcript, short, log=QUIET)
        check("prompt IA en video corto degrada", any("VIDEO CORTO" in p for p in prompts))
    finally:
        analyze.audio_envelope = saved["envelope"]
        analyze.scene_times = saved["scenes"]
        analyze.silence_ranges = saved["silences"]
        llm.is_available = saved["available"]
        llm.chat_json = saved["chat"]


# --------------------------------------------------------------------------
# 3) Subtitulos: estilos, agrupacion, deleted, colores y fontsdir
# --------------------------------------------------------------------------

def test_subtitulos(home: Path, cfg):
    print("\n3) subtitles: estilos modernos + retrocompatibilidad")
    transcript = make_transcript(8.0)
    texts = {}
    for style in subtitles.SUBTITLE_STYLES:
        cfg.render["subtitle_style"] = style
        out = subtitles.build_ass(transcript, home / f"subs_{style}.ass", cfg)
        check(f"{style}: genera .ass", out is not None and Path(out).exists())
        text = Path(out).read_text(encoding="utf-8")
        texts[style] = text
        check(f"{style}: cabecera ASS valida",
              "[Script Info]" in text and "[V4+ Styles]" in text and "Dialogue:" in text)
        fields = style_fields(text)
        if style == "box":
            check("box: conserva BorderStyle=3", fields[15] == "3")
        else:
            check(f"{style}: BorderStyle=1", fields[15] == "1")

    check("pop: conserva micro-escala 110%", "\\fscx110" in texts["pop"])
    check("karaoke: resalte por palabra", "\\c" in texts["karaoke"])
    check("hormozi: rebote 100->115->100",
          "\\t(0,90,\\fscx115\\fscy115)" in texts["hormozi"]
          and "\\t(90,220,\\fscx100\\fscy100)" in texts["hormozi"])
    check("hormozi: sombra difusa con blur", "\\blur" in texts["hormozi"])
    check("hormozi: MAYUSCULAS", "FRASE" in texts["hormozi"])
    check("neon: capa de resplandor", "Dialogue: 1," in texts["neon"] and "\\blur6" in texts["neon"])
    check("minimal: sombra suave sin caja", style_fields(texts["minimal"])[17] == "1")

    # Agrupacion inteligente: 2-4 palabras, pausas, puntuacion y palabras cortas.
    words = []
    moment = 0.0
    for text in ["hola", "mundo", "cruel", "y", "salvaje", "esto", "es", "una",
                 "prueba", "de", "agrupacion", "inteligente"]:
        words.append({"start": moment, "end": moment + 0.30, "text": text})
        moment += 0.35
    groups = subtitles._group_words(words, max_words=4, max_chars=30, max_seconds=2.6)
    check("agrupacion: entre 2 y 4 palabras",
          all(2 <= len(g) <= 4 for g in groups), str([[w['text'] for w in g] for g in groups]))
    check("agrupacion: sin palabras cortas colgadas al final",
          all(subtitles._core_len(g[-1]["text"]) > 2 for g in groups[:-1]),
          str([[w['text'] for w in g] for g in groups]))

    paused = [
        {"start": 0.0, "end": 0.3, "text": "primera"},
        {"start": 0.35, "end": 0.6, "text": "parte"},
        {"start": 2.0, "end": 2.3, "text": "segunda"},
        {"start": 2.35, "end": 2.6, "text": "parte"},
    ]
    pause_groups = subtitles._group_words(paused)
    check("agrupacion: la pausa real separa lineas", len(pause_groups) == 2)

    punctuated = [
        {"start": 0.0, "end": 0.3, "text": "idea"},
        {"start": 0.35, "end": 0.6, "text": "cerrada."},
        {"start": 0.7, "end": 1.0, "text": "otra"},
        {"start": 1.05, "end": 1.3, "text": "idea"},
    ]
    punct_groups = subtitles._group_words(punctuated)
    check("agrupacion: la puntuacion fuerte separa", len(punct_groups) == 2)

    # Palabras borradas (deleted=True del editor de Fase 0): nunca salen.
    deleted_transcript = make_transcript(6.0)
    deleted_transcript["segments"][0]["words"][2]["word"] = "BORRADA"
    deleted_transcript["segments"][0]["words"][2]["deleted"] = True
    deleted_word = "BORRADA"
    cfg.render["subtitle_style"] = "hormozi"
    out = subtitles.build_ass(deleted_transcript, home / "subs_deleted.ass", cfg)
    text = Path(out).read_text(encoding="utf-8")
    check("deleted=True se omite", deleted_word.upper() not in text)
    out = subtitles.build_ass(deleted_transcript, home / "subs_deleted_cond.ass", cfg,
                              segments=[(0.0, 6.0)])
    check("deleted=True se omite tambien en condensados",
          deleted_word.upper() not in Path(out).read_text(encoding="utf-8"))

    # Colores: hex #RRGGBB -> BGR ASS, y compatibilidad con el formato viejo.
    check("hex #FFFFFF -> &H00FFFFFF&", subtitles.ass_color("#FFFFFF") == "&H00FFFFFF&")
    check("hex #FFD60A -> &H000AD6FF&", subtitles.ass_color("#FFD60A") == "&H000AD6FF&")
    check("ASS viejo pasa tal cual", subtitles.ass_color("&H0000FFFF&") == "&H0000FFFF&")
    check("color invalido usa el default", subtitles.ass_color("rojo") == "&H00FFFFFF&")
    cfg.render["subtitle_color"] = "#FF0000"
    out = subtitles.build_ass(transcript, home / "subs_color.ass", cfg)
    check("subtitle_color hex llega al .ass", "&H000000FF&" in Path(out).read_text(encoding="utf-8"))
    cfg.render["subtitle_color"] = "#FFFFFF"

    # fontsdir: con un .ttf real en coroclip/assets/fonts/ se usa esa carpeta.
    fonts_dir = subtitles.local_fonts_dir()
    check("carpeta de fuentes creada", fonts_dir.is_dir())
    fake_font = fonts_dir / "Montserrat-Bold.ttf"
    created_font = not fake_font.exists()
    logs: list = []
    try:
        if created_font:
            fake_font.write_bytes(b"FAKE_TTF_PARA_TEST")
        check("resolve_font encuentra la familia local",
              subtitles.resolve_font("Montserrat") == "Montserrat")
        ass = home / "fuente.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        parts, _ = render._post_chain(cfg, 1080, ass, "", home, "fuente", "v0", log=logs.append)
        joined = " ".join(parts)
        check("fontsdir apunta a assets/fonts", "fontsdir=" in joined and "assets/fonts" in joined.replace("\\", "/"))
        if os.name == "nt":
            check("ruta Windows escapada para el filtro", "\\:" in joined)
    finally:
        if created_font and fake_font.exists():
            fake_font.unlink()

    # Carpeta vacia: degrada a bold del sistema con aviso suave.
    # (Si el usuario ya tiene fuentes reales, esta parte se omite.)
    if not subtitles.local_font_files():
        check("fuente pedida degrada a Arial Black",
              subtitles.resolve_font("Montserrat") == ("Arial Black" if os.name == "nt" else "Arial"))
        cfg.render["subtitle_font"] = "Montserrat"
        logs = []
        ass = home / "fuente2.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        parts, _ = render._post_chain(cfg, 1080, ass, "", home, "fuente2", "v0", log=logs.append)
        check("aviso suave de fuente no disponible",
              any("no disponible" in line for line in logs), str(logs))
        check("degradacion sigue pasando fontsdir del sistema",
              any("fontsdir=" in part for part in parts))
    else:
        print("  [..] hay fuentes locales reales: se omite la prueba de carpeta vacia")
    cfg.render["subtitle_font"] = "Arial Black"
    check("fuente del sistema se respeta", subtitles.resolve_font("Arial Black") == "Arial Black")

    # Emojis opcionales: con IA mockeada, maximo 1 cada 2 lineas.
    saved_available, saved_chat = llm.is_available, llm.chat_json
    saved_emoji_font = subtitles._emoji_font_available
    try:
        cfg.render["subtitle_emojis"] = True
        cfg.render["subtitle_style"] = "minimal"
        llm.is_available = lambda cfg_: True
        subtitles._emoji_font_available = lambda: True
        llm.chat_json = lambda *a, **k: {"emojis": [
            {"line": 0, "emoji": "🔥"}, {"line": 1, "emoji": "😂"}, {"line": 2, "emoji": "🚀"},
        ]}
        out = subtitles.build_ass(make_transcript(12.0), home / "subs_emoji.ass", cfg)
        text = Path(out).read_text(encoding="utf-8")
        check("emoji contextual presente", "🔥" in text)
        check("maximo 1 emoji cada 2 lineas", "😂" not in text)

        def broken_chat(*a, **k):
            raise RuntimeError("IA apagada")

        llm.chat_json = broken_chat
        out = subtitles.build_ass(make_transcript(12.0), home / "subs_emoji_fallo.ass", cfg)
        check("si la IA falla hay subtitulos sin emojis",
              out is not None and "🔥" not in Path(out).read_text(encoding="utf-8"))

        llm.chat_json = lambda *a, **k: {"emojis": [{"line": 0, "emoji": "🔥"}]}
        subtitles._emoji_font_available = lambda: False
        logs = []
        out = subtitles.build_ass(make_transcript(12.0), home / "subs_emoji_sinfuente.ass", cfg,
                                  log=logs.append)
        text = Path(out).read_text(encoding="utf-8")
        check("sin fuente emoji: avisa y omite", "🔥" not in text and any("emoji" in l for l in logs))

        cfg.render["subtitle_emojis"] = False
        llm.chat_json = lambda *a, **k: {"emojis": [{"line": 0, "emoji": "🔥"}]}
        subtitles._emoji_font_available = lambda: True
        out = subtitles.build_ass(make_transcript(12.0), home / "subs_emoji_off.ass", cfg)
        check("subtitle_emojis=false nunca llama a la IA",
              "🔥" not in Path(out).read_text(encoding="utf-8"))
    finally:
        llm.is_available, llm.chat_json = saved_available, saved_chat
        subtitles._emoji_font_available = saved_emoji_font
        cfg.render["subtitle_emojis"] = False
        cfg.render["subtitle_style"] = "pop"


# --------------------------------------------------------------------------
# 4) data/render_config.json: guarda y recarga sin tocar config.toml
# --------------------------------------------------------------------------

def test_render_config(home: Path, cfg):
    print("\n4) render_config: persistencia de los campos nuevos")
    config_path = home / "config.toml"
    config_path.write_text('[render]\nsubtitle_style = "pop"\n', encoding="utf-8")
    before = config_path.read_bytes()

    hub = gui.Hub(cfg)
    try:
        watermark = {
            "watermark_enabled": False, "watermark_mode": "text",
            "watermark_text": "@CoroClip", "watermark_image": "",
            "watermark_position": "top-right", "watermark_opacity": 0.75,
            "watermark_scale": 0.16, "cover_style": "viral", "cover_badge": "",
        }
        result = gui.save_render_settings(hub, {
            **watermark,
            "subtitle_style": "hormozi", "subtitle_font": "Poppins",
            "subtitle_color": "#FFFFFF", "subtitle_highlight": "#FFD60A",
            "subtitle_emojis": True,
        })
        check("guardado ok", result.get("ok") is True)
        saved = read_json(home / "data" / "render_config.json", {}).get("render", {})
        check("campos nuevos persistidos",
              saved.get("subtitle_style") == "hormozi" and saved.get("subtitle_font") == "Poppins"
              and saved.get("subtitle_color") == "#FFFFFF" and saved.get("subtitle_highlight") == "#FFD60A"
              and saved.get("subtitle_emojis") is True, str(saved))
        check("config.toml intacto", config_path.read_bytes() == before)

        reloaded = load_config(home)
        check("recarga: estilo hormozi", reloaded.render["subtitle_style"] == "hormozi")
        check("recarga: fuente Poppins", reloaded.render["subtitle_font"] == "Poppins")
        check("recarga: emojis activos", reloaded.render["subtitle_emojis"] is True)
        check("recarga: highlight nuevo", reloaded.render["subtitle_highlight"] == "#FFD60A")

        # Payload parcial (interfaz actual, solo marca de agua): conserva todo.
        gui.save_render_settings(hub, {**watermark, "watermark_enabled": True})
        again = load_config(home)
        check("payload parcial conserva subtitulos",
              again.render["subtitle_style"] == "hormozi" and again.render["subtitle_emojis"] is True)
        check("config.toml sigue intacto", config_path.read_bytes() == before)

        rejected = False
        try:
            gui.save_render_settings(hub, {"subtitle_style": "inexistente"})
        except ValueError:
            rejected = True
        check("estilo desconocido rechazado", rejected)
        rejected = False
        try:
            gui.save_render_settings(hub, {"subtitle_color": "no-es-color"})
        except ValueError:
            rejected = True
        check("color invalido rechazado", rejected)

        status = gui.render_status(again)
        check("render_status expone los campos nuevos",
              status["subtitle_style"] == "hormozi" and status["subtitle_font"] == "Poppins"
              and status["subtitle_emojis"] is True and "hormozi" in status["subtitle_styles"])
        info = hub.env()
        check("/api/info expone los defaults nuevos",
              info["defaults"]["subtitle_font"] == "Poppins"
              and info["defaults"]["subtitle_emojis"] is True)
    finally:
        hub.queue.close()


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="coroclip-mejoras-"))
    os.environ["COROCLIP_HOME"] = str(home)
    try:
        cfg = load_config(home)
        test_instancia_unica(home, cfg)
        test_duracion(home, cfg)
        test_subtitulos(home, cfg)
        test_render_config(home, cfg)
        print(f"\n[ok] Mejoras backend: {len(CHECKS)} verificaciones pasaron.")
        return 0
    except Exception:
        import traceback
        traceback.print_exc()
        print(f"\n[x] Mejoras backend: fallo tras {len(CHECKS)} verificaciones.")
        return 1
    finally:
        os.environ.pop("COROCLIP_HOME", None)
        shutil.rmtree(home, ignore_errors=True)
        print("[ok] temporales eliminados")


if __name__ == "__main__":
    raise SystemExit(main())
