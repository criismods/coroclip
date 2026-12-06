import sys

# La consola de Windows suele usar cp1252 y rompe con acentos/simbolos.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from .cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
