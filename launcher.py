from __future__ import annotations

import sys

from viralcut.cli import main

if __name__ == "__main__":
    # Sin argumentos abre la interfaz; con argumentos funciona como CLI.
    if len(sys.argv) == 1:
        raise SystemExit(main(["gui"]))
    raise SystemExit(main())
