from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import unicodedata
from pathlib import Path


def run(cmd, *, cwd=None, timeout=None, check=False, env=None):
    """Ejecuta un comando y devuelve el CompletedProcess (texto utf-8 tolerante)."""
    proc = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd else None,
        timeout=timeout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            "Fallo el comando: {}\n{}".format(
                " ".join(str(c) for c in cmd), (proc.stderr or "")[-3000:]
            )
        )
    return proc


def ensure_dir(path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def slugify(text: str, max_len: int = 60) -> str:
    text = unicodedata.normalize("NFKD", str(text))
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return (text[:max_len].rstrip("-")) or "clip"


def human_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds or 0))
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def clamp(value, low, high):
    return max(low, min(high, value))


def percentile(values, pct):
    """Percentil simple (0-100) sin dependencias externas."""
    data = sorted(v for v in values if v is not None)
    if not data:
        return 0.0
    if len(data) == 1:
        return float(data[0])
    k = (len(data) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(data) - 1)
    frac = k - lo
    return float(data[lo] * (1 - frac) + data[hi] * frac)


def file_hash(path: Path, extra: str = "") -> str:
    stat = Path(path).stat()
    key = f"{Path(path).resolve()}|{stat.st_size}|{int(stat.st_mtime)}|{extra}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def rebase_under_home(value, home) -> Path | None:
    """Reubica una ruta absoluta vieja bajo la raiz actual del proyecto.

    Pensada para el renombre de la carpeta del proyecto (ej. viralcut ->
    coroclip): busca el ultimo componente "output" o "data" de la ruta vieja
    y arma la misma ruta relativa bajo `home`. Devuelve la ruta nueva SOLO si
    el archivo existe realmente ahi y el viejo ya no existe; en cualquier otro
    caso devuelve None (rutas externas o archivos perdidos no se tocan).
    """
    text = str(value or "").strip()
    if not text or home is None:
        return None
    old = Path(text)
    if not old.is_absolute():
        return None
    try:
        if old.exists():
            return None  # la ruta vieja sigue viva: no se toca
        root = Path(home).resolve()
        if old.is_relative_to(root):
            return None  # ya esta bajo la raiz actual: el archivo falta de verdad
        parts = old.parts
        anchor = None
        for index in range(len(parts) - 1, -1, -1):
            if parts[index].lower() in ("output", "data"):
                anchor = index
                break
        if anchor is None:
            return None
        candidate = root.joinpath(*parts[anchor:])
        if candidate.is_file():
            return candidate
    except (OSError, ValueError):
        return None
    return None


def read_json(path: Path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path: Path, data):
    ensure_dir(Path(path).parent)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def load_env_file(path: Path) -> dict:
    """Lee un .env simple: CLAVE=valor, ignora # y comillas."""
    result = {}
    path = Path(path)
    if not path.exists():
        return result
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            result[key] = value
    return result


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def filter_path(path: Path) -> str:
    """Ruta apta para usarse dentro de un filtro de ffmpeg en Windows."""
    text = str(Path(path).resolve()).replace("\\", "/")
    text = text.replace(":", "\\:").replace("'", "\\'")
    return text


def open_folder(path: Path):
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception:
        pass
