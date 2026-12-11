from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import time
import unicodedata
from pathlib import Path


def _kill_tree(proc):
    """Mata el proceso y sus hijos (ffmpeg/yt-dlp lanzan hijos en Windows)."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            proc.kill()
    except Exception:  # noqa: BLE001 - respaldo: kill directo
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.communicate(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def run(cmd, *, cwd=None, timeout=None, check=False, env=None, stop_event=None):
    """Ejecuta un comando y devuelve el CompletedProcess (texto utf-8 tolerante).

    Con stop_event revisa cada 0.5 s si el usuario pidio detener: mata el
    arbol de procesos y lanza RuntimeError limpio (el trabajo queda detenido).
    Sin stop_event el comportamiento es identico al de siempre.
    """
    args = [str(c) for c in cmd]
    kwargs = dict(
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if stop_event is None:
        proc = subprocess.run(args, timeout=timeout, **kwargs)
        out, err, code = proc.stdout, proc.stderr, proc.returncode
    else:
        popen = subprocess.Popen(args, **kwargs)
        deadline = time.monotonic() + timeout if timeout else None
        while True:
            if stop_event.is_set():
                _kill_tree(popen)
                raise RuntimeError("Trabajo detenido por el usuario.")
            try:
                out, err = popen.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if deadline is not None and time.monotonic() >= deadline:
                    _kill_tree(popen)
                    raise subprocess.TimeoutExpired(args, timeout) from None
        code = popen.returncode
    if check and code != 0:
        raise RuntimeError(
            "Fallo el comando: {}\n{}".format(" ".join(args), (err or "")[-3000:])
        )
    return subprocess.CompletedProcess(args, code, out, err)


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


# --------------------------------------------------------------------------
# Recorte por rango (Desde / Hasta): parser y validacion de tiempos
# --------------------------------------------------------------------------

_TC_FORMAT_ERROR = "Formato de tiempo inválido: usa segundos, MM:SS o HH:MM:SS"


def parse_timecode(value) -> float | None:
    """Convierte un tiempo de usuario a segundos.

    Acepta None/vacio (-> None), numeros (90, 90.5), segundos en texto ("90"),
    MM:SS ("14:30", "14:30.5") y HH:MM:SS ("1:14:30"). Rechaza negativos y
    minutos/segundos >= 60 en formato ":" con ValueError en espanol.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError("El tiempo no puede ser negativo ni infinito")
        return number
    text = str(value).strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(_TC_FORMAT_ERROR)
        try:
            nums = [float(part) for part in parts]
        except ValueError:
            raise ValueError(_TC_FORMAT_ERROR) from None
        if any(not math.isfinite(n) or n < 0 for n in nums):
            raise ValueError("El tiempo no puede ser negativo ni infinito")
        # MM:SS: minutos y segundos < 60. HH:MM:SS: horas libres, resto < 60.
        limited = nums if len(parts) == 2 else nums[1:]
        if any(n >= 60 for n in limited):
            raise ValueError(
                "Formato de tiempo inválido: minutos y segundos deben ser menores a 60 "
                "(usa HH:MM:SS para una hora o más)"
            )
        if len(parts) == 2:
            return nums[0] * 60 + nums[1]
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    try:
        number = float(text)
    except ValueError:
        raise ValueError(_TC_FORMAT_ERROR) from None
    if not math.isfinite(number) or number < 0:
        raise ValueError("El tiempo no puede ser negativo ni infinito")
    return number


def normalize_range(start, end) -> tuple[float | None, float | None]:
    """Normaliza el rango Desde/Hasta a segundos (None = sin limite).

    - Ambos vacios -> (None, None): descarga/procesamiento completo.
    - Solo 'Hasta' -> 'Desde' = 0.0.
    - 'Hasta' <= 'Desde' -> ValueError claro en espanol.
    """
    s = parse_timecode(start)
    e = parse_timecode(end)
    if s is None and e is None:
        return (None, None)
    if s is None:
        s = 0.0
    if e is not None and e <= s:
        raise ValueError("El tiempo 'Hasta' debe ser mayor que 'Desde'")
    return (s, e)


def format_timecode(seconds) -> str:
    """Segundos -> 'MM:SS' o 'H:MM:SS' legible (1 decimal si hace falta)."""
    total = float(seconds or 0.0)
    if not math.isfinite(total):
        return "final"
    tenths = round(max(0.0, total) * 10)
    hours, rem = divmod(tenths // 10, 3600)
    minutes, secs = divmod(rem, 60)
    dec = tenths % 10
    sec_text = f"{secs:02d}.{dec}" if dec else f"{secs:02d}"
    if hours:
        return f"{hours}:{minutes:02d}:{sec_text}"
    return f"{minutes:02d}:{sec_text}"


def range_suffix(start, end) -> str:
    """Sufijo de archivo para un tramo: '_r840-1080' o '_r840-end'.

    Evita que la descarga de un tramo pise la del video completo u otro tramo.
    """
    s = int(start or 0)
    e = int(end) if end is not None else "end"
    return f"_r{s}-{e}"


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
