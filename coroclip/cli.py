from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .clips import load_clip
from .config import load_config
from .doctor import run_doctor
from .live import watch
from .media import trim_local_range
from .pipeline import process_summary, process_video
from .publish import publish_clip
from .publish.server import serve
from .setup import run_setup
from .sources import download
from .state import State
from .util import ensure_dir, normalize_range, range_suffix

MODES = ["local", "api", "dry-run", "none"]


def _clip_args(parser: argparse.ArgumentParser):
    parser.add_argument("--clips", type=int, help="cuantos clips generar")
    parser.add_argument("--target", type=float, help="duracion ideal del clip (segundos)")
    parser.add_argument("--start", help="recorte Desde: segundos, MM:SS o HH:MM:SS (ej. 14:00)")
    parser.add_argument("--end", help="recorte Hasta: segundos, MM:SS o HH:MM:SS (ej. 18:00)")
    parser.add_argument("--layout", choices=["auto", "blur", "crop", "fit", "face"])
    parser.add_argument("--language", help="idioma del audio: auto, es, en, pt, fr")
    parser.add_argument("--output-lang", choices=["original", "es", "en", "pt", "fr"],
                        help="idioma de salida (traduce subtitulos y textos)")
    parser.add_argument("--editorial", choices=["mixto", "humor", "polemica", "viral"],
                        help="enfoque editorial para elegir momentos")
    parser.add_argument("--prompt", help="instruccion libre: que momentos buscar")
    parser.add_argument("--duration-mode", choices=["dynamic", "fixed"],
                        help="duracion segun el momento o ventana fija")
    parser.add_argument("--sub-style", choices=["pop", "karaoke", "box"],
                        help="estilo de subtitulos")
    parser.add_argument("--mode", choices=MODES)
    parser.add_argument("--platforms", help="lista separada por comas: tiktok,instagram,facebook")
    parser.add_argument("--visibility", choices=["public", "draft"],
                        help="estado al publicar: public (publico) o draft (borrador)")
    parser.add_argument("--no-cover-frame", action="store_true",
                        help="no insertar la portada como frame 0 al subir a TikTok")
    parser.add_argument("--no-subs", action="store_true", help="no quemar subtitulos")
    parser.add_argument("--hook", action="store_true", help="mostrar el gancho como texto al inicio")
    parser.add_argument("--vision", action="store_true",
                        help="analisis visual de fotogramas con IA (requiere modelo con vision)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coroclip",
        description="Convierte videos y directos en clips verticales listos para TikTok, Reels y Facebook.",
    )
    parser.add_argument("--home", help="carpeta del proyecto (donde esta config.toml)")
    parser.add_argument("--version", action="version", version=f"CoroClip {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    setup = sub.add_parser("setup", help="descarga ffmpeg y crea la configuracion")
    setup.add_argument("--no-ffmpeg", action="store_true")
    setup.add_argument("--asr", action="store_true", help="instalar faster-whisper")
    setup.add_argument("--force", action="store_true")

    sub.add_parser("doctor", help="revisa que todo este instalado")

    file_cmd = sub.add_parser("file", help="procesar un video local")
    file_cmd.add_argument("source")
    _clip_args(file_cmd)

    url_cmd = sub.add_parser("url", help="descargar un video (YouTube/Twitch/Kick) y procesarlo")
    url_cmd.add_argument("source")
    _clip_args(url_cmd)

    live_cmd = sub.add_parser("live", help="mirar un directo y cortar los momentos virales")
    live_cmd.add_argument("source")
    live_cmd.add_argument("--clips", type=int)
    live_cmd.add_argument("--minutes", type=float, help="cuanto tiempo mirar")
    live_cmd.add_argument("--target", type=float)
    live_cmd.add_argument("--layout", choices=["auto", "blur", "crop", "fit", "face"])
    live_cmd.add_argument("--language", help="idioma del audio: auto, es, en, pt, fr")
    live_cmd.add_argument("--output-lang", choices=["original", "es", "en", "pt", "fr"])
    live_cmd.add_argument("--editorial", choices=["mixto", "humor", "polemica", "viral"])
    live_cmd.add_argument("--prompt", help="instruccion libre: que momentos buscar")
    live_cmd.add_argument("--duration-mode", choices=["dynamic", "fixed"])
    live_cmd.add_argument("--sub-style", choices=["pop", "karaoke", "box"])
    live_cmd.add_argument("--sensitivity", type=float, help="umbral de deteccion 0-1 (menos = mas clips)")
    live_cmd.add_argument("--cooldown", type=float, help="segundos minimos entre clips")
    live_cmd.add_argument("--fallback", type=float, help="si no hay pico, cortar igual pasado este tiempo")
    live_cmd.add_argument("--mode", choices=MODES)
    live_cmd.add_argument("--platforms")
    live_cmd.add_argument("--visibility", choices=["public", "draft"],
                          help="estado al publicar: public (publico) o draft (borrador)")
    live_cmd.add_argument("--no-cover-frame", action="store_true",
                          help="no insertar la portada como frame 0 al subir a TikTok")
    live_cmd.add_argument("--no-subs", action="store_true")
    live_cmd.add_argument("--hook", action="store_true")
    live_cmd.add_argument("--vision", action="store_true",
                          help="analisis visual de fotogramas con IA (requiere modelo con vision)")

    summary_cmd = sub.add_parser("summary", help="resumen narrado con locutor IA (archivo local o URL)")
    summary_cmd.add_argument("source")
    summary_cmd.add_argument("--style", choices=["jocoso", "dramatico", "informativo"])
    summary_cmd.add_argument("--voice", help="voz del locutor (ej. es-MX-JorgeNeural)")
    summary_cmd.add_argument("--target", type=float, help="duracion objetivo del resumen en segundos")
    summary_cmd.add_argument("--prompt", help="instruccion opcional para el guion")
    summary_cmd.add_argument("--layout", choices=["auto", "blur", "crop", "fit", "face"])
    summary_cmd.add_argument("--language", help="idioma del audio: auto, es, en, pt, fr")
    summary_cmd.add_argument("--output-lang", choices=["original", "es", "en", "pt", "fr"])
    summary_cmd.add_argument("--mode", choices=MODES)
    summary_cmd.add_argument("--platforms")
    summary_cmd.add_argument("--visibility", choices=["public", "draft"],
                             help="estado al publicar: public (publico) o draft (borrador)")
    summary_cmd.add_argument("--no-cover-frame", action="store_true",
                             help="no insertar la portada como frame 0 al subir a TikTok")
    summary_cmd.add_argument("--no-subs", action="store_true")
    summary_cmd.add_argument("--hook", action="store_true")

    list_cmd = sub.add_parser("list", help="ver clips generados")
    list_cmd.add_argument("--limit", type=int, default=20)

    publish = sub.add_parser("publish", help="publicar o exportar un clip ya generado")
    publish.add_argument("clip", help="id del clip (o parte del nombre)")
    publish.add_argument("--mode", choices=MODES)
    publish.add_argument("--platforms")
    publish.add_argument("--visibility", choices=["public", "draft"],
                         help="estado al publicar: public (publico) o draft (borrador)")
    publish.add_argument("--no-cover-frame", action="store_true",
                         help="no insertar la portada como frame 0 al subir a TikTok")

    serve_cmd = sub.add_parser("serve", help="servir la carpeta outbox para Instagram")
    serve_cmd.add_argument("--port", type=int, default=8080)

    gui_cmd = sub.add_parser("gui", help="abrir la interfaz grafica")
    gui_cmd.add_argument("--port", type=int, default=8765)
    gui_cmd.add_argument("--no-browser", action="store_true", help="no abrir el navegador")

    return parser


def _apply(cfg, args):
    if getattr(args, "layout", None):
        cfg.render["layout"] = args.layout
    if getattr(args, "language", None):
        cfg.general["language"] = args.language
    if getattr(args, "output_lang", None):
        cfg.general["output_language"] = args.output_lang
    if getattr(args, "editorial", None):
        cfg.analysis["editorial_preset"] = args.editorial
    if getattr(args, "prompt", None):
        cfg.analysis["editorial_prompt"] = args.prompt
    if getattr(args, "duration_mode", None):
        cfg.analysis["duration_mode"] = args.duration_mode
    if getattr(args, "sub_style", None):
        cfg.render["subtitle_style"] = args.sub_style
    if getattr(args, "no_subs", False):
        cfg.render["subtitles"] = False
    if getattr(args, "hook", False):
        cfg.render["hook"] = True
    if getattr(args, "vision", False):
        cfg.analysis["vision_enabled"] = True
    if getattr(args, "mode", None):
        cfg.publish["mode"] = args.mode
    if getattr(args, "visibility", None):
        cfg.publish["visibility"] = str(args.visibility).strip().lower()
    if getattr(args, "no_cover_frame", False):
        cfg.publish["include_cover_frame"] = False
    platforms = None
    if getattr(args, "platforms", None):
        platforms = [p.strip().lower() for p in args.platforms.split(",") if p.strip()]
    return platforms


def _run_pipeline(source: Path, cfg, args):
    platforms = _apply(cfg, args)
    return process_video(
        source, cfg,
        mode=args.mode,
        platforms=platforms,
        max_clips=args.clips,
        target=args.target,
        layout=args.layout,
        subtitles_on=False if args.no_subs else None,
        hook=True if args.hook else None,
    )


def _list_clips(cfg, limit: int):
    state = State(Path(cfg.data) / "state.db", home=cfg.home)
    try:
        rows = state.list_clips(limit)
    finally:
        state.close()
    if not rows:
        print("No hay clips todavia. Proba: python -m coroclip file <video>")
        return
    print(f"{'ID':<58} {'dur':>5} {'score':>5}  titulo")
    print("-" * 110)
    for row in rows:
        duration = float(row["end"]) - float(row["start"])
        print(f"{row['id']:<58} {duration:5.1f} {float(row['score']):5.2f}  {row['title'][:40]}")


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["--pick-file"]:
        from .gui import pick_file_dialog

        print(pick_file_dialog() or "")
        return 0

    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(Path(args.home) if args.home else None)
    # Recarga pausas/descartes del Pool IA de sesiones anteriores (sin secretos).
    from . import llm

    llm.configure_pool_persistence(cfg.data)

    if args.command == "setup":
        run_setup(cfg, ffmpeg=not args.no_ffmpeg, asr=args.asr, force=args.force)
        return 0

    if args.command == "doctor":
        return 0 if run_doctor(cfg) else 1

    if args.command == "serve":
        serve(cfg, port=args.port)
        return 0

    if args.command == "gui":
        from .gui import run_gui

        run_gui(cfg, port=args.port, open_browser=not args.no_browser)
        return 0

    if args.command == "list":
        _list_clips(cfg, args.limit)
        return 0

    if args.command == "publish":
        clip = load_clip(cfg, args.clip)
        if not clip:
            print(f"No encontre el clip '{args.clip}'. Usa: python -m coroclip list")
            return 2
        platforms = _apply(cfg, args)
        state = State(Path(cfg.data) / "state.db", home=cfg.home)
        try:
            publish_clip(
                clip, cfg, platforms=platforms, mode=args.mode, state=state,
                visibility=getattr(args, "visibility", None),
                include_cover_frame=False if getattr(args, "no_cover_frame", False) else None,
            )
        finally:
            state.close()
        return 0

    if args.command == "file":
        source = Path(args.source).expanduser()
        if not source.is_absolute():
            source = (Path.cwd() / source).resolve()
        try:
            r_start, r_end = normalize_range(args.start, args.end)
        except ValueError as exc:
            print(str(exc))
            return 2
        if r_start is not None or r_end is not None:
            if not source.is_file():
                print(f"No existe el archivo: {source}")
                return 2
            # El tramo va a un temporal bajo data/trims; el original no se toca.
            trims = ensure_dir(Path(cfg.data) / "trims")
            target = trims / f"{source.stem}{range_suffix(r_start, r_end)}{source.suffix or '.mp4'}"
            source = trim_local_range(source, target, r_start, r_end, cfg)
        _run_pipeline(source, cfg, args)
        return 0

    if args.command == "url":
        try:
            normalize_range(args.start, args.end)
        except ValueError as exc:
            print(str(exc))
            return 2
        source = download(args.source, cfg, start=args.start, end=args.end)
        _run_pipeline(source, cfg, args)
        return 0

    if args.command == "summary":
        platforms = _apply(cfg, args)
        if args.source.lower().startswith(("http://", "https://")):
            source = download(args.source, cfg)
        else:
            source = Path(args.source).expanduser()
            if not source.is_absolute():
                source = (Path.cwd() / source).resolve()
        process_summary(
            source, cfg,
            mode=args.mode, platforms=platforms,
            target_duration=args.target, style=args.style, voice=args.voice,
            prompt=args.prompt or "", layout=args.layout,
            subtitles_on=False if args.no_subs else None,
            hook=True if args.hook else None,
        )
        return 0

    if args.command == "live":
        _apply(cfg, args)
        if args.clips:
            cfg.live["max_clips"] = args.clips
        if args.sensitivity is not None:
            cfg.live["trigger_floor"] = args.sensitivity
        if args.cooldown is not None:
            cfg.live["cooldown"] = args.cooldown
        if args.fallback is not None:
            cfg.live["fallback_seconds"] = args.fallback
        watch(args.source, cfg, max_clips=args.clips, minutes=args.minutes)
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
