from __future__ import annotations

import functools
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..util import ensure_dir


class _Handler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, fmt, *args):  # silencioso
        pass


def serve(cfg, port: int = 8080, log=print):
    folder = ensure_dir(Path(cfg.out) / "outbox")
    handler = functools.partial(_Handler, directory=str(folder))
    server = ThreadingHTTPServer(("0.0.0.0", int(port)), handler)
    log(f"[ok] sirviendo {folder}")
    log(f"     http://localhost:{port}/")
    log("     Para Instagram expone este puerto con cloudflared o ngrok y configura")
    log("     publish.public_base_url con la URL publica.")
    log("     Ctrl+C para detener.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("\n[ok] servidor detenido")
    finally:
        server.server_close()
