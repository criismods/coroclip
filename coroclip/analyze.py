from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import llm
from .media import ffmpeg
from .util import clamp, percentile, run

# Perfiles editoriales: texto para la IA, pesos para el respaldo heuristico y
# señales lexicas que se puntuan sobre la transcripcion.
EDITORIAL_PRESETS = {
    "mixto": {
        "label": "Mixto",
        "prompt": (
            "Combinacion equilibrada de humor, polemica, reacciones inesperadas "
            "y alto potencial viral."
        ),
        "weights": {},
        "lexicon": ["jaja", "risa", "increible", "no puede ser", "wow", "!"],
    },
    "humor": {
        "label": "Humor y reacciones",
        "prompt": (
            "Momentos graciosos, chistes, risas, respuestas ingeniosas y "
            "reacciones inesperadas."
        ),
        "weights": {"energy": 0.30, "peak": 0.15, "dynamics": 0.20, "speech": 0.30, "scenes": 0.05},
        "lexicon": [
            "jaja", "jeje", "jiji", "risa", "risas", "riendo", "gracios", "chiste",
            "humor", "payaso", "bolud", "pelotud", "lol", "que locura", "!",
        ],
    },
    "polemica": {
        "label": "Polemicas y discusiones",
        "prompt": (
            "Polemicas, discusiones, desacuerdos, enfrentamientos, criticas "
            "directas y momentos tensos."
        ),
        "weights": {"energy": 0.35, "peak": 0.30, "dynamics": 0.15, "speech": 0.15, "scenes": 0.05},
        "lexicon": [
            "no estoy de acuerdo", "discrepo", "mentira", "mientes", "discutir",
            "pelea", "enojo", "enfad", "critica", "culpa", "idiota", "tonto",
            "como vas a", "?", "!",
        ],
    },
    "viral": {
        "label": "Maximo potencial viral",
        "prompt": (
            "Momentos con mayor potencial de viralizarse, ganchos fuertes, "
            "revelaciones y ritmo alto."
        ),
        "weights": {"energy": 0.35, "peak": 0.25, "dynamics": 0.10, "speech": 0.15, "scenes": 0.15},
        "lexicon": [
            "increible", "wow", "no puede ser", "secreto", "nadie sabe", "revelacion",
            "atencion", "mira esto", "primera vez", "record", "lo mejor", "!",
        ],
    },
}


PRESET_ORDER = ("humor", "polemica", "viral")


def editorial_preset(cfg) -> str:
    """Enfoque unico heredado (compatibilidad con configs viejas)."""
    name = str(cfg.analysis.get("editorial_preset", "mixto") or "mixto").lower()
    return name if name in EDITORIAL_PRESETS else "mixto"


def _normalize_presets(value) -> list:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return []
    names = []
    for item in value:
        name = str(item or "").strip().lower()
        if name in EDITORIAL_PRESETS and name != "mixto" and name not in names:
            names.append(name)
    return names


def editorial_presets(cfg) -> list:
    """Enfoques activos. "mixto" o lista vacia equivale a los tres a la vez."""
    names = _normalize_presets(cfg.analysis.get("editorial_presets"))
    if names:
        return names
    legacy = editorial_preset(cfg)
    if legacy != "mixto":
        return [legacy]
    return list(PRESET_ORDER)


@dataclass
class Candidate:
    start: float
    end: float
    score: float
    reasons: dict = field(default_factory=dict)
    reason: str = ""
    segments: list = field(default_factory=list)  # sub-rangos si se condensa

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def __str__(self) -> str:
        return f"{self.start:7.1f}s -> {self.end:7.1f}s  score={self.score:.2f}"


def audio_envelope(path: Path, cfg):
    """RMS (dBFS) cada `grid` segundos. Devuelve (tiempos, valores)."""
    grid = float(cfg.analysis["grid"])
    rate = 8000
    samples = max(400, int(rate * grid))
    filt = (
        f"aresample={rate},aformat=channel_layouts=mono,"
        f"asetnsamples=n={samples}:p=0,"
        "astats=metadata=1:reset=1,"
        "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-"
    )
    cmd = [
        ffmpeg(cfg), "-hide_banner", "-nostats", "-v", "error",
        "-i", str(path), "-vn",
        "-af", filt, "-f", "null", "-",
    ]
    proc = run(cmd, timeout=3600)
    times, values = [], []
    current = None
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("frame:"):
            match = re.search(r"pts_time:([0-9.]+)", line)
            current = float(match.group(1)) if match else None
        elif line.startswith("lavfi.astats.Overall.RMS_level="):
            raw = line.split("=", 1)[1].strip()
            try:
                value = float(raw)
            except ValueError:
                value = -90.0
            if not math.isfinite(value) or value < -90.0:
                value = -90.0
            if current is not None:
                times.append(current)
                values.append(value)
    return times, values


def silence_ranges(path: Path, cfg):
    """Intervalos de silencio [(inicio, fin), ...]."""
    db = cfg.analysis["silence_db"]
    cmd = [
        ffmpeg(cfg), "-hide_banner", "-nostats", "-v", "info",
        "-i", str(path), "-vn",
        "-af", f"silencedetect=noise={db}dB:d=0.45",
        "-f", "null", "-",
    ]
    proc = run(cmd, timeout=3600)
    text = (proc.stderr or "") + (proc.stdout or "")
    starts = [float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", text)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", text)]
    ranges = []
    for idx, start in enumerate(starts):
        end = ends[idx] if idx < len(ends) else start + 0.5
        ranges.append((start, end))
    return ranges


def scene_times(path: Path, cfg):
    """Instantes donde hay un cambio de escena fuerte."""
    threshold = cfg.analysis["scene_threshold"]
    cmd = [
        ffmpeg(cfg), "-hide_banner", "-nostats", "-v", "info",
        "-i", str(path), "-an",
        "-vf", f"select='gt(scene,{threshold})',showinfo",
        "-f", "null", "-",
    ]
    proc = run(cmd, timeout=3600)
    text = (proc.stderr or "") + (proc.stdout or "")
    times = []
    for line in text.splitlines():
        if "Parsed_showinfo" not in line:
            continue
        match = re.search(r"pts_time:([0-9.]+)", line)
        if match:
            times.append(float(match.group(1)))
    return sorted(times)


def _flatten_words(transcript) -> list:
    words = []
    if not transcript:
        return words
    for segment in transcript.get("segments", []):
        for word in segment.get("words", []) or []:
            text = str(word.get("word", "")).strip()
            if text:
                words.append({"start": float(word["start"]), "end": float(word["end"]), "text": text})
    return words


def _normalize(values):
    if not values:
        return []
    low = percentile(values, 10)
    high = percentile(values, 95)
    span = max(1.0, high - low)
    return [clamp((v - low) / span, 0.0, 1.0) for v in values]


def _limits(cfg) -> tuple[float, float]:
    """Min/max de duracion segun el modo (dinamico o fijo)."""
    if str(cfg.analysis.get("duration_mode", "dynamic")).lower() == "dynamic":
        return (
            float(cfg.analysis.get("dynamic_min", 30)),
            float(cfg.analysis.get("dynamic_max", 85)),
        )
    return float(cfg.analysis["clip_min"]), float(cfg.analysis["clip_max"])


def _snap(candidate: Candidate, segments, silences, cfg, duration: float) -> Candidate:
    start, end = candidate.start, candidate.end
    min_len, max_len = _limits(cfg)

    if segments:
        seg_starts = [float(s["start"]) for s in segments]
        seg_ends = [float(s["end"]) for s in segments]
        nearest_start = min(seg_starts, key=lambda x: abs(x - start))
        if abs(nearest_start - start) <= 4.0:
            start = max(0.0, nearest_start - 0.25)
        nearest_end = min(seg_ends, key=lambda x: abs(x - end))
        if abs(nearest_end - end) <= 4.5:
            end = min(duration, nearest_end + 0.35)
    elif silences:
        # Acerca los bordes al silencio mas cercano para no cortar una frase.
        def nearest_edge(point):
            best_edge, best_distance = point, 2.0
            for start_sil, end_sil in silences:
                for edge in (start_sil, end_sil):
                    distance = abs(edge - point)
                    if distance < best_distance:
                        best_distance, best_edge = distance, edge
            return best_edge

        start = nearest_edge(start)
        end = nearest_edge(end)

    if end - start < min_len:
        end = start + min_len
    if end - start > max_len:
        end = start + max_len
    if end > duration:
        end = duration
        start = max(0.0, end - min_len)

    # Cierre limpio de frase: alinea los bordes al inicio/fin de oracion mas
    # cercano en Whisper con un respiro (~0.25-0.35 s) para no cortar palabras
    # a medias. Solo se aplica si respeta el min/max (y degrada en videos
    # mas cortos que el minimo).
    if segments:
        eff_min = min(min_len, max(1.0, duration))
        seg_starts = [float(s["start"]) for s in segments]
        seg_ends = [float(s["end"]) for s in segments]
        near_start = min(seg_starts, key=lambda x: abs(x - start))
        if abs(near_start - start) <= 1.2:
            probe = max(0.0, near_start - 0.25)
            if eff_min <= end - probe <= max_len:
                start = probe
        near_end = min(seg_ends, key=lambda x: abs(x - end))
        if abs(near_end - end) <= 1.5:
            probe = min(duration, near_end + 0.30)
            if eff_min <= probe - start <= max_len:
                end = probe

    start = clamp(start, 0.0, max(0.0, duration - 1.0))
    end = clamp(end, start + 1.0, duration)

    return Candidate(
        round(start, 2), round(end, 2), candidate.score, candidate.reasons,
        candidate.reason, list(candidate.segments),
    )


def _dynamic_bounds(candidate: Candidate, segments, cfg, duration: float) -> Candidate:
    """En modo dinamico, el clip sigue el inicio/fin natural del momento.

    Apunta a 35-65 s con historia completa (gancho + desarrollo + remate):
    si la frase caliente es corta, agrega las oraciones vecinas sin saltar
    huecos grandes. En videos cortos (< 30 s) degrada al rango disponible.
    """
    if not segments or candidate.duration <= 0:
        return candidate
    min_len, max_len = _limits(cfg)
    ordered = sorted(segments, key=lambda s: float(s["start"]))
    peak = candidate.start + candidate.duration * 0.5
    # Oracion caliente: la que contiene el pico o, si el pico cae en una
    # pausa entre frases, la mas cercana (nunca se pierde el momento).
    hot_index = None
    best_distance = None
    for index, segment in enumerate(ordered):
        seg_start, seg_end = float(segment["start"]), float(segment["end"])
        distance = 0.0 if seg_start <= peak <= seg_end else min(abs(peak - seg_start), abs(peak - seg_end))
        if best_distance is None or distance < best_distance:
            best_distance, hot_index = distance, index
    if hot_index is None:
        return candidate

    ideal_low = min(35.0, max_len, max(1.0, duration))
    ideal_high = max(ideal_low, min(65.0, max_len, duration))
    hot = ordered[hot_index]
    start = float(hot["start"]) - 0.25
    end = float(hot["end"]) + 0.35

    # Historia completa: extiende con frases siguientes (y anteriores si
    # hace falta) hasta entrar en el rango natural, siempre dentro del video.
    index = hot_index
    while end - start < ideal_low and index + 1 < len(ordered):
        nxt = ordered[index + 1]
        nxt_end = float(nxt["end"]) + 0.35
        if nxt_end > duration or nxt_end - start > ideal_high:
            break
        if float(nxt["start"]) - end > 2.0:  # hueco grande: otra conversacion
            break
        end = nxt_end
        index += 1
    index = hot_index
    while end - start < ideal_low and index - 1 >= 0:
        prev = ordered[index - 1]
        prev_start = float(prev["start"]) - 0.25
        if prev_start < 0.0 or end - prev_start > ideal_high:
            break
        if start - float(prev["end"]) > 2.0:
            break
        start = prev_start
        index -= 1

    if end - start < min_len:
        start = min(start, candidate.start)
        end = max(end, candidate.end)
    if end - start < min_len:
        end = start + min_len
    if end - start > max_len:
        start = max(0.0, peak - max_len * 0.35)
        end = start + max_len
    if end > duration:
        end = duration
        start = max(0.0, end - min_len)

    adjusted = Candidate(
        round(clamp(start, 0.0, max(0.0, duration - 1.0)), 2),
        round(clamp(end, start + 1.0, duration), 2),
        candidate.score, candidate.reasons, candidate.reason, list(candidate.segments),
    )
    return _snap(adjusted, segments, [], cfg, duration)


def _scene_only_candidates(scene_list, duration: float, cfg) -> list:
    if duration <= 0:
        return []
    target = clamp(float(cfg.analysis["target"]), float(cfg.analysis["clip_min"]), float(cfg.analysis["clip_max"]))
    target = min(target, max(1.0, duration))
    ranked = []
    for moment in scene_list:
        start = clamp(moment - 2.0, 0.0, max(0.0, duration - target))
        end = min(duration, start + target)
        density = sum(1 for t in scene_list if start <= t < end)
        ranked.append(Candidate(round(start, 2), round(end, 2), round(min(1.0, density / 6.0), 3), {"escenas": density}))
    ranked.sort(key=lambda c: c.score, reverse=True)
    chosen = []
    for candidate in ranked:
        if any(candidate.start < other.end and candidate.end > other.start for other in chosen):
            continue
        chosen.append(candidate)
        if len(chosen) >= int(cfg.analysis["max_clips"]):
            break
    chosen.sort(key=lambda c: c.start)
    return chosen


def segments_duration(segments) -> float:
    return round(sum(max(0.0, float(end) - float(start)) for start, end in segments or []), 2)


def _to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _subtract_silences(start, end, silences):
    pieces = [(start, end)]
    for sil_start, sil_end in silences or []:
        if sil_end - sil_start < 0.45:
            continue
        result = []
        for piece_start, piece_end in pieces:
            if sil_end <= piece_start or sil_start >= piece_end:
                result.append((piece_start, piece_end))
                continue
            if sil_start - piece_start >= 0.35:
                result.append((piece_start, min(piece_end, sil_start)))
            if piece_end - sil_end >= 0.35:
                result.append((max(piece_start, sil_end), piece_end))
        pieces = result
        if not pieces:
            break
    return pieces


def _energy_scorer(times, values):
    normalized = _normalize(values)

    def score(start, end):
        if not times:
            return 1.0
        chunk = [normalized[i] for i, t in enumerate(times) if start <= t < end]
        if not chunk:
            return 0.0
        return (sum(chunk) / len(chunk)) * 0.7 + max(chunk) * 0.3

    return score


def _condense(candidate, segments, silences, cfg, times, values):
    """Quita silencios y partes flojas hasta acercarse a condense_target."""
    condense_over = float(cfg.analysis.get("condense_over", 80))
    # Un clip corto ya dura lo que debe: condensarlo solo empeora el resultado.
    if candidate.duration <= condense_over:
        return []
    target = float(cfg.analysis.get("condense_target", 60))
    chunks = []
    for segment in segments or []:
        start = max(candidate.start, float(segment["start"]))
        end = min(candidate.end, float(segment["end"]))
        if end - start >= 0.4:
            chunks.append((start, end))
    if not chunks:
        # Sin transcripcion: bloques de 3 segundos sobre el rango.
        step = 3.0
        moment = candidate.start
        while moment < candidate.end - 0.4:
            chunks.append((moment, min(candidate.end, moment + step)))
            moment += step

    pieces = []
    for start, end in chunks:
        pieces.extend(_subtract_silences(start, end, silences))
    if not pieces:
        return []

    total = sum(end - start for start, end in pieces)
    if total <= target:
        return [(round(s, 2), round(e, 2)) for s, e in pieces]

    scorer = _energy_scorer(times, values)
    ranked = sorted(pieces, key=lambda piece: scorer(*piece), reverse=True)
    kept = []
    accumulated = 0.0
    for start, end in ranked:
        if kept and accumulated >= target:
            break
        kept.append((start, end))
        accumulated += end - start
    kept.sort()

    merged = []
    for start, end in kept:
        if merged and start - merged[-1][1] < 0.35:
            merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(round(s, 2), round(e, 2)) for s, e in merged]


def _finalize(candidates, cfg, transcript, silences, times, values, log):
    condense_over = float(cfg.analysis.get("condense_over", 80))
    segments = (transcript or {}).get("segments", [])
    for candidate in candidates:
        if not candidate.segments and candidate.duration > condense_over:
            candidate.segments = _condense(candidate, segments, silences, cfg, times, values)
        if len(candidate.segments) > 1:
            log(
                f"[..] momento de {candidate.duration:.0f}s condensado en "
                f"{len(candidate.segments)} partes (~{segments_duration(candidate.segments):.0f}s)"
            )
    candidates.sort(key=lambda c: c.start)
    return candidates


# --------------------------------------------------------------------------
# Analisis hibrido con IA
# --------------------------------------------------------------------------

def _transcript_blocks(transcript, limit: int = 12000, overlap: int = 400) -> list:
    lines = []
    for segment in transcript.get("segments", []):
        lines.append(
            f"[{float(segment['start']):.1f} -> {float(segment['end']):.1f}] "
            f"{segment.get('text', '').strip()}"
        )
    blocks, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > limit:
            blocks.append(current)
            current = current[-overlap:] + "\n" + line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        blocks.append(current)
    return blocks


def _valid_range(start, end, duration):
    try:
        start = float(start)
        end = float(end)
    except (TypeError, ValueError):
        return None
    if end <= start:
        return None
    start = clamp(start, 0.0, max(0.0, duration - 0.5))
    end = clamp(end, start + 0.5, duration)
    if end - start < 1.0:
        return None
    return start, end


def _signal_score(start, end, times, values, scene_list):
    if not times:
        return 0.5
    normalized = _normalize(values)
    chunk = [normalized[i] for i, t in enumerate(times) if start <= t < end]
    energy = (sum(chunk) / len(chunk)) if chunk else 0.0
    peak = max(chunk) if chunk else 0.0
    scenes = sum(1 for t in scene_list if start <= t < end)
    scene_score = clamp(scenes / 4.0, 0.0, 1.0)
    return clamp(0.45 * energy + 0.35 * peak + 0.20 * scene_score, 0.0, 1.0)


def _profile_instructions(cfg) -> tuple[str, str]:
    """Texto del perfil (uno o varios combinados) y etiquetas para reason."""
    profiles = [EDITORIAL_PRESETS[name] for name in editorial_presets(cfg)]
    labels = " / ".join(preset["label"] for preset in profiles)
    if len(profiles) == 1:
        return f"PERFIL EDITORIAL: {profiles[0]['prompt']}", labels
    criteria = "\n".join(f"- {preset['prompt']}" for preset in profiles)
    text = (
        f"ENFOQUES ACTIVOS: {labels}.\n"
        "Busca en una sola pasada los mejores momentos que encajen con CUALQUIERA "
        f"de estos estilos:\n{criteria}"
    )
    return text, labels


def _llm_candidates(cfg, transcript, duration, times, values, scene_list, segments, silences, log):
    profile_text, profile_labels = _profile_instructions(cfg)
    user_prompt = str(cfg.analysis.get("editorial_prompt", "") or "").strip()
    min_len, max_len = _limits(cfg)
    found = []

    # Duracion natural: historia completa de 35-65 s cuando el video da para
    # eso; en videos cortos se degrada al rango disponible sin cortar frases.
    if duration >= 30.0 and max_len >= 20.0:
        ideal_low = min(35.0, max_len)
        ideal_high = max(ideal_low, min(65.0, max_len))
        duration_hint = (
            f"DURACION NATURAL: apunta a clips de {ideal_low:.0f} a {ideal_high:.0f} segundos "
            "con historia completa (gancho + desarrollo + remate). Evita cortes secos de ~15 s "
            "que pierden contexto: si la ventana tiene suficiente conversacion, incluye el "
            "planteo, el desarrollo y el cierre de la idea. Empieza y termina donde la frase "
            "este completa (no cortes una palabra ni una idea a la mitad).\n"
        )
    else:
        duration_hint = (
            "VIDEO CORTO: usa el rango disponible sin cortar frases ni palabras a la mitad.\n"
        )

    for block in _transcript_blocks(transcript):
        system = "Sos un editor senior de videos virales para TikTok/Reels/Shorts. Respondes SOLO con JSON valido."
        user = (
            f"{profile_text}\n"
            f"INSTRUCCION DEL USUARIO: {user_prompt or '(ninguna: guiate por el perfil)'}\n\n"
            "Transcripcion con marcas [inicio -> fin] en segundos:\n"
            f"{block}\n\n"
            "Elegi los mejores momentos para clips verticales. Devolve:\n"
            '{"clips":[{"start":0.0,"end":0.0,"score":0.0,"reason":"por que destaca",'
            '"keep_segments":[[0.0,0.0]]}]}\n'
            f"{duration_hint}"
            f"Reglas: cada clip entre {min_len:.0f} y {max_len:.0f} segundos; score de 0 a 1; "
            "keep_segments solo si el momento es largo y conviene condensarlo (sub-rangos clave); "
            "usa solo tiempos que existan en la transcripcion; "
            f"en reason indica que tipo de momento es ({profile_labels}) y por que destaca."
        )
        data = llm.chat_json(system, user, cfg, temperature=0.3, log=log)
        if not isinstance(data, dict):
            continue
        for item in data.get("clips") or []:
            if not isinstance(item, dict):
                continue
            valid = _valid_range(item.get("start"), item.get("end"), duration)
            if not valid:
                continue
            start, end = valid
            score = clamp(_to_float(item.get("score"), 0.6), 0.0, 1.0)
            signal = _signal_score(start, end, times, values, scene_list)
            combined = round(0.65 * score + 0.35 * signal, 3)
            candidate = Candidate(
                round(start, 2), round(end, 2), combined,
                {"ia": round(score, 2), "senal": round(signal, 2)},
                reason=str(item.get("reason") or "").strip(),
            )
            keep = []
            for pair in item.get("keep_segments") or []:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                sub = _valid_range(pair[0], pair[1], duration)
                if not sub:
                    continue
                sub_start = max(start, sub[0])
                sub_end = min(end, sub[1])
                if sub_end - sub_start >= 0.4:
                    keep.append((round(sub_start, 2), round(sub_end, 2)))
            condense_over = float(cfg.analysis.get("condense_over", 80))
            # keep_segments solo tiene sentido en momentos largos que se condensan.
            if len(keep) > 1 and (end - start) > condense_over:
                candidate.segments = sorted(keep)
            found.append(candidate)

    if not found:
        return []

    snapped = [_snap(c, segments, silences, cfg, duration) for c in found]
    chosen = []
    for candidate in sorted(snapped, key=lambda c: c.score, reverse=True):
        if any(candidate.start < other.end + 1.0 and candidate.end > other.start - 1.0 for other in chosen):
            continue
        chosen.append(candidate)
        if len(chosen) >= int(cfg.analysis["max_clips"]):
            break
    log(f"[ok] la IA encontro {len(chosen)} momento(s) ({profile_labels.lower()})")
    return chosen


def find_candidates(path: Path, cfg, transcript=None, duration: float | None = None, log=print) -> list:
    times, values = audio_envelope(path, cfg)
    scene_list = scene_times(path, cfg)
    segments = (transcript or {}).get("segments", [])
    grid = float(cfg.analysis["grid"])
    duration = float(duration or ((times[-1] + grid) if times else 0.0))
    silence_list = silence_ranges(path, cfg) if values else []

    # 1) Analisis hibrido con IA (si esta disponible y hay transcripcion).
    if segments and llm.is_available(cfg):
        try:
            candidates = _llm_candidates(
                cfg, transcript, duration, times, values, scene_list, segments, silence_list, log,
            )
            if candidates:
                return _finalize(candidates, cfg, transcript, silence_list, times, values, log)
            log("[aviso] la IA no devolvio momentos validos; uso el analisis automatico.")
        except Exception as exc:  # noqa: BLE001
            log(f"[aviso] el analisis con IA fallo ({exc}); uso el analisis automatico.")

    # 2) Respaldo heuristico con pesos y señales lexicas del perfil editorial.
    if not values:
        # Video sin audio: nos guiamos solo por cambios de escena.
        return _scene_only_candidates(scene_list, duration, cfg) if scene_list else []
    target = clamp(float(cfg.analysis["target"]), float(cfg.analysis["clip_min"]), float(cfg.analysis["clip_max"]))
    target = min(target, max(1.0, duration))
    window = max(2, int(round(target / grid)))
    min_len, max_len = _limits(cfg)

    energy = _normalize(values)
    dynamics_raw = [0.0] + [abs(values[i] - values[i - 1]) for i in range(1, len(values))]
    dynamics = _normalize(dynamics_raw)

    silence_list = silence_ranges(path, cfg) if not silence_list else silence_list
    words = _flatten_words(transcript)

    # Un perfil por cada enfoque activo: se combinan sus lexicos y, para cada
    # ventana, se queda el mejor puntaje entre todos ellos.
    profiles = []
    for name in editorial_presets(cfg):
        preset = EDITORIAL_PRESETS[name]
        weights = dict(cfg.analysis["weights"])
        weights.update(preset["weights"])
        profiles.append((name, weights, preset["lexicon"]))
    if not profiles:
        weights = dict(cfg.analysis["weights"])
        profiles = [("mixto", weights, EDITORIAL_PRESETS["mixto"]["lexicon"])]

    def between(items, low, high, key="start"):
        total = 0
        for item in items:
            if isinstance(item, dict):
                value = float(item[key])
            else:
                value = float(item)
            if low <= value < high:
                total += 1
        return total

    scores = []
    step = max(1, int(round(1.0 / grid)))
    for idx in range(0, max(1, len(energy) - window + 1), step):
        chunk = energy[idx: idx + window]
        if len(chunk) < window * 0.6:
            break
        start = float(times[idx]) if idx < len(times) else idx * grid
        end = start + target
        loudness = sum(chunk) / len(chunk)
        peak = max(chunk)
        dyn = sum(dynamics[idx: idx + window]) / len(chunk)

        speech_score = 0.0
        if words:
            count = between(words, start, end)
            words_per_second = count / max(1.0, end - start)
            speech_score = clamp(words_per_second / 4.0, 0.0, 1.0)
        scene_score = 0.0
        if scene_list:
            scene_score = clamp((between(scene_list, start, end) / max(1.0, end - start)) / 0.5, 0.0, 1.0)

        window_text = ""
        if words:
            window_text = " ".join(w["text"].lower() for w in words if start <= w["start"] < end)

        best_total, best_lex = -1.0, 0.0
        for name, weights, lexicon in profiles:
            lex_score = 0.0
            if window_text and lexicon:
                hits = sum(window_text.count(token) for token in lexicon)
                lex_score = clamp(hits / 3.0, 0.0, 1.0)
            total = (
                weights["energy"] * loudness
                + weights["peak"] * peak
                + weights["dynamics"] * dyn
                + weights["speech"] * speech_score
                + weights["scenes"] * scene_score
                + 0.15 * lex_score
            )
            if total > best_total:
                best_total, best_lex = total, lex_score
        scores.append((
            best_total, idx, start, loudness, peak, dyn, speech_score, scene_score, best_lex,
        ))

    if not scores:
        return []

    # Con transcripcion preferimos ventanas donde de verdad se habla: el ruido
    # o la musica alta no debe ganarle a una conversacion.
    if words:
        with_speech = [item for item in scores if item[6] > 0.0]
        if with_speech:
            scores = with_speech

    scores.sort(key=lambda item: item[0], reverse=True)
    max_clips = int(cfg.analysis["max_clips"])
    min_gap = float(cfg.analysis["min_gap"])
    chosen = []
    for item in scores:
        total, idx, start, loudness, peak, dyn, speech_score, scene_score, lex_score = item
        end = start + target
        if words and segments:
            # Si el margen lo permite, cerramos en el fin de la frase para no
            # cortar una palabra a la mitad.
            max_end = min(duration, start + max_len)
            for segment in sorted(segments, key=lambda s: float(s["end"])):
                seg_end = float(segment["end"])
                if end - 0.2 <= seg_end <= min(max_end, end + 3.5):
                    end = seg_end
                    break
        conflict = False
        for other in chosen:
            if start < other.end + min_gap and end > other.start - min_gap:
                conflict = True
                break
        if conflict:
            continue
        reasons = {
            "energia": round(loudness, 2),
            "pico": round(peak, 2),
            "dinamica": round(dyn, 2),
            "habla": round(speech_score, 2),
            "escenas": round(scene_score, 2),
            "lexico": round(lex_score, 2),
        }
        chosen.append(Candidate(start, end, round(total, 3), reasons))
        if len(chosen) >= max_clips:
            break

    if str(cfg.analysis.get("duration_mode", "dynamic")).lower() == "dynamic":
        snapped = [_dynamic_bounds(c, segments, cfg, duration) for c in chosen]
    else:
        snapped = [_snap(c, segments, silence_list, cfg, duration) for c in chosen]

    # El ajuste a frases/silencios puede juntar dos candidatos: dejamos el mejor.
    final = []
    for candidate in sorted(snapped, key=lambda c: c.score, reverse=True):
        if any(
            candidate.start < other.end + 1.0 and candidate.end > other.start - 1.0
            for other in final
        ):
            continue
        final.append(candidate)
    return _finalize(final, cfg, transcript, silence_list, times, values, log)


def describe(candidate: Candidate) -> str:
    if candidate.reason:
        return candidate.reason
    if not candidate.reasons:
        return ""
    top = sorted(candidate.reasons.items(), key=lambda kv: kv[1], reverse=True)[:2]
    return ", ".join(f"{name}={value}" for name, value in top)


def viral_breakdown(reasons: dict) -> dict:
    """Desglose viral opcional (0-1) a partir de las senales del candidato.

    Mapeo heuristico: hook = pico/lexico/IA, ritmo = dinamica/energia/senal,
    claridad = habla (o senal/IA si no hay transcripcion), debate = lexico.
    Devuelve {} si no hay senales (clips viejos o solo por escenas).
    """
    if not isinstance(reasons, dict) or not reasons:
        return {}

    def num(name: str) -> float:
        try:
            return clamp(float(reasons.get(name, 0.0) or 0.0), 0.0, 1.0)
        except (TypeError, ValueError):
            return 0.0

    has_heuristic = any(key in reasons for key in ("energia", "pico", "dinamica", "habla", "lexico"))
    hook = max(num("pico"), num("lexico"), num("ia"))
    ritmo = max(num("dinamica"), num("energia"), num("senal"))
    claridad = num("habla") if "habla" in reasons else max(num("senal"), num("ia"))
    debate = num("lexico")
    if not has_heuristic and not any(key in reasons for key in ("ia", "senal")):
        return {}
    return {
        "hook": round(hook, 2),
        "ritmo": round(ritmo, 2),
        "claridad": round(claridad, 2),
        "debate": round(debate, 2),
    }
