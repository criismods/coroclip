# Pruebas del Recorte por Rango (Desde / Hasta) — backend, sin internet.
#
# Ejecutar desde la carpeta del proyecto:  python test_download_sections.py
#
# 1) parse_timecode / normalize_range (segundos, MM:SS, HH:MM:SS, errores).
# 2) download() con rango: opts reales de yt-dlp (download_ranges,
#    force_keyframes_at_cuts, ffmpeg_location, js_runtimes dict, outtmpl con
#    sufijo) + YoutubeDL(opts) instancia sin error (offline) + respaldo CLI.
# 3) trim_local_range() sobre un video sintetico real de ~8 s (ffmpeg/ffprobe).
# 4) GUI: rango invalido -> HTTP 400 limpio ANTES de crear el job.
#
# No toca el proyecto real: COROCLIP_HOME temporal, borrado al final.

from __future__ import annotations

import contextlib
import hashlib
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
import coroclip.media as media
import coroclip.sources as sources
from coroclip.cli import build_parser
from coroclip.config import load_config
from coroclip.media import ffmpeg, probe, trim_local_range
from coroclip.util import format_timecode, normalize_range, parse_timecode, range_suffix

QUIET = lambda *a, **k: None  # noqa: E731
CHECKS: list = []


def check(name: str, condition: bool, detail: str = ""):
    CHECKS.append((name, bool(condition)))
    mark = "ok" if condition else "FALLO"
    print(f"  [{mark}] {name}" + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def raises_value_error(fn, *a, **kw):
    try:
        fn(*a, **kw)
        return None
    except ValueError as exc:
        return str(exc)


# --------------------------------------------------------------------------
# 1) Parser y validacion de tiempos
# --------------------------------------------------------------------------

def test_parser():
    print("\n1) parse_timecode / normalize_range")
    check("None -> None", parse_timecode(None) is None)
    check("vacio -> None", parse_timecode("") is None and parse_timecode("   ") is None)
    check("segundos texto", parse_timecode("90") == 90.0)
    check("segundos con decimal", parse_timecode("90.5") == 90.5)
    check("numero int", parse_timecode(90) == 90.0)
    check("numero float", parse_timecode(90.5) == 90.5)
    check("MM:SS", parse_timecode("14:30") == 870.0)
    check("MM:SS con decimal", parse_timecode("14:30.5") == 870.5)
    check("HH:MM:SS", parse_timecode("1:14:30") == 4470.0)
    check("HH:MM:SS grande", parse_timecode("2:00:00") == 7200.0)
    check("cerca de cero", parse_timecode("0:00") == 0.0)
    check("espacios alrededor", parse_timecode("  14:30  ") == 870.0)

    for bad in ("-5", "abc", "14:xx", "1:2:3:4", "14:70", "60:00", "1:60:00", "1:00:60", "-1:30"):
        msg = raises_value_error(parse_timecode, bad)
        check(f"rechaza {bad!r} con ValueError", msg is not None, str(msg))
    check("rechaza numero negativo", raises_value_error(parse_timecode, -5) is not None)
    check("rechaza nan", raises_value_error(parse_timecode, float("nan")) is not None)
    check("mensaje de formato en espanol",
          "Formato de tiempo inválido" in (raises_value_error(parse_timecode, "abc") or ""))

    check("rango vacio -> (None, None)", normalize_range(None, None) == (None, None))
    check("rango en blanco -> (None, None)", normalize_range("", "   ") == (None, None))
    check("solo Hasta asume Desde=0", normalize_range(None, "18:00") == (0.0, 1080.0))
    check("rango MM:SS", normalize_range("14:00", "18:00") == (840.0, 1080.0))
    check("rango mixto segundos/texto", normalize_range(90, "2:00") == (90.0, 120.0))
    check("solo Desde", normalize_range("14:00", None) == (840.0, None))

    msg = raises_value_error(normalize_range, "10:00", "05:00")
    check("Hasta < Desde: ValueError", msg == "El tiempo 'Hasta' debe ser mayor que 'Desde'", str(msg))
    check("Hasta == Desde: ValueError", raises_value_error(normalize_range, "10:00", "10:00") is not None)
    check("Hasta=0 sin Desde: ValueError", raises_value_error(normalize_range, None, "0") is not None)
    check("Desde negativo: ValueError", raises_value_error(normalize_range, "-1", "10") is not None)
    check("texto basura: ValueError", raises_value_error(normalize_range, "hola", "10") is not None)

    check("format_timecode MM:SS", format_timecode(870) == "14:30")
    check("format_timecode HH:MM:SS", format_timecode(4470) == "1:14:30")
    check("format_timecode decimal", format_timecode(870.5) == "14:30.5")
    check("format_timecode inf -> final", format_timecode(float("inf")) == "final")
    check("range_suffix completo", range_suffix(840, 1080) == "_r840-1080")
    check("range_suffix sin Hasta", range_suffix(840, None) == "_r840-end")


# --------------------------------------------------------------------------
# 2) download() con rango: opts reales + instancia offline + respaldo CLI
# --------------------------------------------------------------------------

def test_download_range(home: Path, cfg):
    print("\n2) download() con rango (yt-dlp mockeado, sin red)")
    import yt_dlp

    dl_dir = home / "data" / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    fake_file = dl_dir / "T-abc123.mp4"
    fake_file.write_bytes(b"x" * 64)

    saved_ydl = yt_dlp.YoutubeDL
    instances: list = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = dict(opts)
            instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            return {"id": "abc123"}

    url = "https://www.youtube.com/watch?v=abc123"
    try:
        yt_dlp.YoutubeDL = FakeYDL

        # Descarga COMPLETA: sin rango, opts identicas a siempre.
        instances.clear()
        logs: list = []
        sources.download(url, cfg, log=logs.append)
        full_opts = instances[-1].opts
        check("completa: sin download_ranges", "download_ranges" not in full_opts)
        check("completa: sin force_keyframes_at_cuts", "force_keyframes_at_cuts" not in full_opts)
        check("completa: outtmpl sin sufijo", "_r" not in Path(full_opts["outtmpl"]).name)
        check("completa: sin log de tramo", not any("tramo" in line for line in logs))

        # Descarga con RANGO 14:00 -> 18:00 (strings, como llegan de la GUI).
        instances.clear()
        logs = []
        sources.download(url, cfg, start="14:00", end="18:00", log=logs.append)
        opts = instances[-1].opts
        check("rango: download_ranges presente y callable", callable(opts.get("download_ranges")))
        sections = list(opts["download_ranges"]({"duration": 5000}, None))
        check("rango: seccion exacta 840->1080",
              sections == [{"start_time": 840.0, "end_time": 1080.0}], str(sections))
        check("rango: force_keyframes_at_cuts=False", opts.get("force_keyframes_at_cuts") is False)
        check("rango: ffmpeg_location presente", bool(opts.get("ffmpeg_location")), str(opts.get("ffmpeg_location")))
        jr = opts.get("js_runtimes")
        check("rango: js_runtimes dict o ausente (fix previo intacto)",
              jr is None or isinstance(jr, dict), str(jr))
        check("rango: outtmpl con sufijo _r840-1080", "_r840-1080" in opts["outtmpl"], opts["outtmpl"])
        check("rango: outtmpl distinto al de descarga completa", opts["outtmpl"] != full_opts["outtmpl"])
        check("rango: log legible del tramo",
              any("[sources] descargando tramo 14:00 -> 18:00" in line for line in logs), str(logs))

        # La API de Python REAL acepta estas opts (constructor, sin red).
        with yt_dlp.YoutubeDL(opts) as ydl:
            check("rango: YoutubeDL(opts reales) instancia sin error", ydl is not None)

        # Solo Hasta: Desde=0, sufijo _r0-1080, seccion 0->1080.
        instances.clear()
        sources.download(url, cfg, end="18:00", log=QUIET)
        opts_end = instances[-1].opts
        sections = list(opts_end["download_ranges"]({"duration": 5000}, None))
        check("solo Hasta: seccion 0->1080",
              sections == [{"start_time": 0.0, "end_time": 1080.0}], str(sections))
        check("solo Hasta: sufijo _r0-1080", "_r0-1080" in opts_end["outtmpl"])
        with yt_dlp.YoutubeDL(opts_end) as ydl:
            check("solo Hasta: YoutubeDL instancia sin error", ydl is not None)

        # Desde sin Hasta: seccion 840->inf.
        instances.clear()
        sources.download(url, cfg, start="14:00", log=QUIET)
        opts_open = instances[-1].opts
        sections = list(opts_open["download_ranges"]({"duration": 5000}, None))
        check("Desde sin Hasta: seccion 840->inf",
              len(sections) == 1 and sections[0]["start_time"] == 840.0
              and sections[0]["end_time"] == float("inf"), str(sections))
        check("Desde sin Hasta: sufijo _r840-end", "_r840-end" in opts_open["outtmpl"])

        # Rango invalido: ValueError antes de tocar yt-dlp.
        instances.clear()
        msg = raises_value_error(sources.download, url, cfg, start="10:00", end="05:00")
        check("rango invalido: ValueError claro",
              msg == "El tiempo 'Hasta' debe ser mayor que 'Desde'", str(msg))
        check("rango invalido: no se instancia YoutubeDL", not instances)

        # Respaldo CLI (yt_dlp.YoutubeDL=None): --download-sections con el tramo.
        yt_dlp.YoutubeDL = None
        saved_run = sources.run
        cmds: list = []
        try:
            sources.run = lambda cmd, **kw: (cmds.append(list(cmd)),
                                             SimpleNamespace(returncode=0, stdout=str(fake_file), stderr=""))[1]
            sources.download(url, cfg, start="14:00", end="18:00", log=QUIET)
            cmd = cmds[-1]
            check("CLI: usa --download-sections", "--download-sections" in cmd, str(cmd))
            i = cmd.index("--download-sections")
            check("CLI: seccion *840.0-1080.0", cmd[i + 1] == "*840.0-1080.0", cmd[i + 1])
            check("CLI: outtmpl con sufijo", "_r840-1080" in cmd[cmd.index("-o") + 1])
            check("CLI: no fuerza keyframes", "--force-keyframes-at-cuts" not in cmd)
        finally:
            sources.run = saved_run
    finally:
        yt_dlp.YoutubeDL = saved_ydl


# --------------------------------------------------------------------------
# 3) trim_local_range con video sintetico real (ffmpeg + ffprobe)
# --------------------------------------------------------------------------

def make_video(path: Path, duration: float = 8.0):
    """Video real de ~8 s con keyframe cada segundo (-g 15 a 15 fps)."""
    proc = subprocess.run(
        [
            ffmpeg(), "-y", "-hide_banner", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc=duration={duration}:size=320x240:rate=15",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-preset", "veryfast", "-g", "15",
            "-c:a", "aac", "-shortest",
            str(path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    if proc.returncode != 0 or not path.exists():
        raise AssertionError(f"ffmpeg no pudo crear el video: {proc.stderr[-400:]}")
    return path


def test_trim_local(home: Path, cfg):
    print("\n3) trim_local_range sobre video sintetico real (~8 s)")
    orig = make_video(home / "original.mp4", duration=8.0)
    info = probe(orig, cfg)
    check("video original ~8 s", 7.5 <= info.duration <= 8.5, str(info.duration))
    digest = hashlib.sha256(orig.read_bytes()).hexdigest()
    mtime = orig.stat().st_mtime

    out = home / "trims" / "original_r2-5.mp4"
    logs: list = []
    got = trim_local_range(orig, out, 2.0, 5.0, cfg, log=logs.append)
    check("devuelve el archivo recortado", got == out and out.is_file())
    dur = probe(out, cfg).duration
    check("tramo 2->5 dura ~3 s", 2.6 <= dur <= 3.5, str(dur))
    check("el original no se modifico (contenido)",
          hashlib.sha256(orig.read_bytes()).hexdigest() == digest)
    check("el original no se modifico (mtime)", orig.stat().st_mtime == mtime)

    # Acepta MM:SS como los pasa la GUI/CLI.
    out2 = home / "trims" / "original_mmss.mp4"
    trim_local_range(orig, out2, "0:02", "0:05", cfg, log=QUIET)
    dur2 = probe(out2, cfg).duration
    check("tramo con MM:SS dura ~3 s", 2.6 <= dur2 <= 3.5, str(dur2))

    # Solo Hasta: Desde=0 -> ~3 s desde el principio.
    out3 = home / "trims" / "original_end3.mp4"
    trim_local_range(orig, out3, None, "3", cfg, log=QUIET)
    dur3 = probe(out3, cfg).duration
    check("solo Hasta=3 dura ~3 s", 2.6 <= dur3 <= 3.5, str(dur3))

    # Rango invalido: ValueError limpio, sin crear archivo.
    msg = raises_value_error(trim_local_range, orig, home / "trims" / "malo.mp4", "5", "2", cfg)
    check("rango invalido: ValueError", msg == "El tiempo 'Hasta' debe ser mayor que 'Desde'", str(msg))
    check("rango invalido: no crea archivo", not (home / "trims" / "malo.mp4").exists())

    # Degradacion: si la copia directa falla, re-encode ligero con aviso.
    saved_run = media.run
    calls: list = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr="codec no copiable")
        Path(cmd[-1]).write_bytes(b"RECODED" * 64)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    try:
        media.run = fake_run
        logs = []
        out4 = home / "trims" / "degradado.mp4"
        got4 = trim_local_range(orig, out4, 2, 5, cfg, log=logs.append)
        check("degradacion: devuelve el archivo", got4 == out4 and out4.is_file())
        check("degradacion: aviso en log",
              any("la copia directa fallo" in line for line in logs), str(logs))
        check("degradacion: 2 intentos (copy -> re-encode)", len(calls) == 2, str(len(calls)))
        check("degradacion: 1er intento con -c copy", "copy" in calls[0])
        check("degradacion: 2do intento con libx264", "libx264" in calls[1])
    finally:
        media.run = saved_run


# --------------------------------------------------------------------------
# 4) GUI: validacion 400 antes de crear el job
# --------------------------------------------------------------------------

def serve(hub):
    server = gui._Server(("127.0.0.1", 0), gui.make_handler(hub, "<html>CoroClip</html>"))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def request(port, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Host": f"127.0.0.1:{port}", "X-Token": gui.TOKEN}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        return res.status, raw
    finally:
        conn.close()


def wait_job_finished(hub, job_id, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = hub.jobs.get(job_id)
        if job and job.status != "running":
            return job
        time.sleep(0.1)
    return hub.jobs.get(job_id)


def test_gui_validation(home: Path, cfg):
    print("\n4) GUI: rango invalido -> 400 sin crear job")
    hub = gui.Hub(cfg)
    server, port = serve(hub)
    try:
        # Hasta < Desde -> 400 con mensaje claro, sin job.
        status, raw = request(port, "POST", "/api/process", {
            "kind": "url", "source": "https://youtu.be/abc123",
            "range_start": "10:00", "range_end": "05:00",
        })
        data = json.loads(raw)
        check("Hasta<Desde -> 400", status == 400, str(status))
        check("400 con mensaje claro",
              data.get("error") == "El tiempo 'Hasta' debe ser mayor que 'Desde'", str(data))
        check("400: no se creo ningun job", not hub.jobs, str(list(hub.jobs)))

        # Texto invalido -> 400, sin job.
        status, raw = request(port, "POST", "/api/process", {
            "kind": "file", "source": "C:/no/existe.mp4",
            "range_start": "hola", "range_end": "18:00",
        })
        check("texto invalido -> 400", status == 400, str(status))
        check("400 de formato en espanol",
              "Formato de tiempo inválido" in json.loads(raw).get("error", ""), raw[:120].decode())
        check("texto invalido: sin job", not hub.jobs)

        # Negativo -> 400, sin job.
        status, _ = request(port, "POST", "/api/process", {
            "kind": "url", "source": "https://youtu.be/abc123",
            "range_start": "-5", "range_end": "18:00",
        })
        check("negativo -> 400", status == 400, str(status))
        check("negativo: sin job", not hub.jobs)

        # Rango VALIDO en archivo local -> 200, job con range en el resumen.
        # (source inexistente: el job falla rapido sin procesar nada pesado)
        status, raw = request(port, "POST", "/api/process", {
            "kind": "file", "source": str(home / "no_existe.mp4"),
            "range_start": "10", "range_end": "20",
        })
        data = json.loads(raw)
        check("rango valido -> 200", status == 200, str(status))
        job_id = data["job"]["id"]
        check("resumen del job trae el range", data["job"].get("range") == [10.0, 20.0], str(data["job"].get("range")))
        job = wait_job_finished(hub, job_id)
        check("job de prueba termina en error (archivo inexistente)", job.status == "error", job.status)
        check("log del job muestra el tramo solicitado",
              any("tramo solicitado: 00:10 -> 00:20" in line for line in job.logs), str(list(job.logs)[:4]))

        # Sin rango -> comportamiento normal, range None.
        status, raw = request(port, "POST", "/api/process", {
            "kind": "file", "source": str(home / "no_existe2.mp4"),
        })
        data = json.loads(raw)
        check("sin rango -> 200 y range None",
              status == 200 and data["job"].get("range") is None, str(data["job"].get("range")))
        wait_job_finished(hub, data["job"]["id"])
    finally:
        server.shutdown()
        server.server_close()
        hub.queue.close()


# --------------------------------------------------------------------------
# 5) CLI: --start / --end en file y url (parser, offline)
# --------------------------------------------------------------------------

def test_cli_parser():
    print("\n5) CLI: --start / --end en file y url")
    parser = build_parser()
    args = parser.parse_args(["file", "video.mp4", "--start", "14:00", "--end", "18:00"])
    check("file: --start/--end parseados", args.start == "14:00" and args.end == "18:00")
    args = parser.parse_args(["url", "https://youtu.be/x", "--start", "90", "--end", "2:00"])
    check("url: --start/--end parseados", args.start == "90" and args.end == "2:00")
    args = parser.parse_args(["file", "video.mp4"])
    check("sin flags: start/end None", args.start is None and args.end is None)
    # live NO acepta --start (el rango no afecta a live).
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            parser.parse_args(["live", "https://x", "--start", "14:00"])
            check("live: rechaza --start", False)
        except SystemExit:
            check("live: rechaza --start", True)


# --------------------------------------------------------------------------
# 6) ffmpeg_location REAL: FFmpegPostProcessor.available con el ffmpeg local
# --------------------------------------------------------------------------

def test_ffmpeg_location_real(home: Path, cfg):
    print("\n6) ffmpeg_location real (offline, sin red)")
    import yt_dlp
    from yt_dlp.postprocessor import FFmpegPostProcessor

    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    probe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"

    # Helper: ruta absoluta real, con y sin cfg.
    exe = media.ffmpeg_bin(cfg)
    check("ffmpeg_bin: devuelve str", isinstance(exe, str), str(exe))
    check("ffmpeg_bin: archivo existente y absoluto", bool(exe) and Path(exe).is_file() and Path(exe).is_absolute(), str(exe))
    folder = media.ffmpeg_dir(cfg)
    check("ffmpeg_dir: carpeta absoluta str", isinstance(folder, str) and Path(folder).is_absolute(), str(folder))
    check("ffmpeg_dir: coincide con el padre del ejecutable", folder == str(Path(exe).resolve().parent))
    check("ffmpeg_dir: contiene ffmpeg y ffprobe",
          (Path(folder) / exe_name).is_file() and (Path(folder) / probe_name).is_file(), folder)
    check("ffmpeg_bin: funciona sin cfg", media.ffmpeg_bin() is not None)

    # opts REALES de download(start="00:10", end="00:20"), capturadas con mock.
    dl_dir = home / "data" / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    (dl_dir / "T-abc123.mp4").write_bytes(b"x" * 64)
    saved_ydl = yt_dlp.YoutubeDL
    instances: list = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = dict(opts)
            instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            return {"id": "abc123"}

    url = "https://www.youtube.com/watch?v=abc123"
    try:
        yt_dlp.YoutubeDL = FakeYDL
        sources.download(url, cfg, start="00:10", end="00:20", log=QUIET)
        opts = instances[-1].opts
        loc = opts.get("ffmpeg_location")
        check("opts: ffmpeg_location es str absoluto",
              isinstance(loc, str) and Path(loc).is_absolute(), str(loc))
        check("opts: la carpeta existe con ffmpeg.exe",
              bool(loc) and (Path(loc) / exe_name).is_file(), str(loc))

        # YoutubeDL REAL + postprocessor REAL: available debe ser True.
        yt_dlp.YoutubeDL = saved_ydl
        with yt_dlp.YoutubeDL(opts) as ydl:
            pp = FFmpegPostProcessor(ydl)
            check("FFmpegPostProcessor.available=True (ffmpeg local del proyecto)",
                  pp.available is True, str(loc))

        # Sin ffmpeg en ningun lado: error claro en espanol SOLO si hay rango.
        yt_dlp.YoutubeDL = FakeYDL
        saved_dir = sources.ffmpeg_dir
        try:
            sources.ffmpeg_dir = lambda cfg=None: ""
            try:
                sources.download(url, cfg, start="00:10", end="00:20", log=QUIET)
                check("sin ffmpeg + rango: RuntimeError", False, "no lanzo error")
            except RuntimeError as exc:
                msg = str(exc)
                check("sin ffmpeg + rango: RuntimeError", True)
                check("error menciona tools/ffmpeg/bin", "tools" in msg and "ffmpeg" in msg and "bin" in msg, msg)
                check("error sugiere python -m coroclip setup", "coroclip setup" in msg, msg)
            # Sin rango NO se bloquea: yt-dlp intenta igual (sin ffmpeg_location).
            instances.clear()
            sources.download(url, cfg, log=QUIET)
            check("sin ffmpeg + sin rango: no se bloquea", bool(instances))
            check("sin ffmpeg: opts sin ffmpeg_location", "ffmpeg_location" not in instances[-1].opts)
        finally:
            sources.ffmpeg_dir = saved_dir
    finally:
        yt_dlp.YoutubeDL = saved_ydl


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="coroclip-sections-"))
    os.environ["COROCLIP_HOME"] = str(home)
    try:
        cfg = load_config(home)
        test_parser()
        test_download_range(home, cfg)
        test_trim_local(home, cfg)
        test_gui_validation(home, cfg)
        test_cli_parser()
        test_ffmpeg_location_real(home, cfg)
        print(f"\n[ok] Recorte por rango: {len(CHECKS)} verificaciones pasaron.")
        return 0
    except Exception:
        import traceback
        traceback.print_exc()
        print(f"\n[x] Recorte por rango: fallo tras {len(CHECKS)} verificaciones.")
        return 1
    finally:
        os.environ.pop("COROCLIP_HOME", None)
        shutil.rmtree(home, ignore_errors=True)
        print("[ok] temporales eliminados")


if __name__ == "__main__":
    raise SystemExit(main())
