from __future__ import annotations

import json
import re
from collections import Counter

from . import llm
from .util import slugify

STOPWORDS = {
    "para", "pero", "porque", "como", "cuando", "donde", "este", "esta", "esto",
    "estos", "estas", "aquel", "aquella", "tiene", "tienen", "hacer", "hace",
    "todo", "toda", "todos", "todas", "mucho", "mucha", "muchos", "muchas",
    "sobre", "entre", "desde", "hasta", "tambien", "también", "entonces",
    "bueno", "buena", "vamos", "estoy", "estas", "estamos", "seria", "sería",
    "aqui", "aquí", "alla", "allá", "pues", "nada", "algo", "cosa", "cosas",
    "that", "this", "with", "have", "just", "your", "from", "they", "what",
    "when", "will", "would", "there", "their", "about", "like", "dont", "don't",
    "the", "and", "you", "are", "for", "not", "but", "was", "were", "his",
    "her", "its", "our", "can", "get", "got", "all", "out", "one", "how",
}

PLATFORM_TAGS = {
    "tiktok": ["#fyp", "#parati", "#viral"],
    "instagram": ["#reels", "#viral", "#explore"],
    "facebook": ["#reels", "#viral"],
}

# Esquema canonico de metadata.json (claves en ingles) y alias historicos en
# espanol. Los clips viejos siguen leyendose sin tocar sus archivos.
ALIASES = {
    "title": ("title", "titulo"),
    "hook": ("hook", "gancho"),
    "summary": ("summary", "descripcion"),
    "caption": ("caption",),
    "hashtags": ("hashtags",),
    "start": ("start", "inicio"),
    "end": ("end", "fin"),
    "score": ("score",),
    "source": ("source", "origen"),
    "cover_title": ("cover_title", "titulo_portada"),
}
TEXT_KEYS = ("title", "hook", "summary", "caption", "source", "cover_title")
NUMBER_KEYS = ("start", "end", "score")


def _as_tags(value) -> list:
    """Acepta lista, texto JSON o texto separado por espacios/comas."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                value = json.loads(text)
            except ValueError:
                value = text
        if isinstance(value, str):
            value = [t for t in re.split(r"[\s,]+", text) if t]
    if not isinstance(value, (list, tuple)):
        return []
    tags = []
    for tag in value:
        text = str(tag).strip()
        if text and text not in tags:
            tags.append(text)
    return tags


def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def normalize_metadata(data: dict | None) -> dict:
    """Devuelve el esquema canonico aunque el archivo use claves antiguas."""
    data = data or {}
    result = {key: "" for key in TEXT_KEYS}
    result.update({key: 0.0 for key in NUMBER_KEYS})
    result["hashtags"] = []

    for key, names in ALIASES.items():
        for name in names:
            value = data.get(name)
            if value is None:
                continue
            if key == "hashtags":
                tags = _as_tags(value)
                if tags:
                    result[key] = tags
                    break
            elif key in NUMBER_KEYS:
                if value == "":
                    continue
                result[key] = _as_float(value)
                break
            elif str(value).strip():
                result[key] = str(value).strip()
                break

    if not result["caption"]:
        result["caption"] = result["title"]

    # Claves opcionales de la Fase 2: se conservan si existen, sin inventarlas.
    for key in ("id", "duration", "render_duration", "reason", "source_language",
                "output_language", "segments", "original_segments", "original_duration",
                "edited", "subtitle_style"):
        if key in data:
            result[key] = data[key]
    if isinstance(data.get("transcript"), str):
        result["transcript"] = data["transcript"]
    if isinstance(data.get("original_words"), list):
        result["original_words"] = data["original_words"]
    # Fase 6: palabras con timestamps y desglose viral. Los clips viejos no
    # los traen y siguen cargando igual (no se inventan valores).
    if isinstance(data.get("words"), list):
        result["words"] = data["words"]
    if isinstance(data.get("words_file"), str) and data["words_file"].strip():
        result["words_file"] = data["words_file"].strip()
    if isinstance(data.get("viral_breakdown"), dict):
        result["viral_breakdown"] = data["viral_breakdown"]
    # Vision IA: campos opcionales. Los clips viejos no los traen y siguen
    # cargando igual (no se inventan valores).
    if isinstance(data.get("visual_context"), str) and data["visual_context"].strip():
        result["visual_context"] = data["visual_context"].strip()
    if data.get("visual_score") is not None:
        try:
            result["visual_score"] = float(data["visual_score"])
        except (TypeError, ValueError):
            pass
    return result


def clip_metadata_payload(meta: dict, *, start, end, score, source: str = "", clip_id: str = "") -> dict:
    """Arma el metadata.json completo, con alias en espanol para compatibilidad."""
    payload = normalize_metadata(meta)
    payload["start"] = _as_float(start)
    payload["end"] = _as_float(end)
    payload["score"] = _as_float(score)
    if source:
        payload["source"] = str(source)
    payload["duration"] = max(0.0, payload["end"] - payload["start"])
    if clip_id:
        payload["id"] = clip_id

    # Alias historicos: cualquier lector viejo sigue encontrando sus claves.
    payload["titulo"] = payload["title"]
    payload["gancho"] = payload["hook"]
    payload["descripcion"] = payload["summary"]
    payload["inicio"] = payload["start"]
    payload["fin"] = payload["end"]
    payload["origen"] = payload["source"]
    payload["titulo_portada"] = payload.get("cover_title", "")
    return payload


def keywords(text: str, limit: int = 5) -> list:
    tokens = re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]{4,}", text or "")
    counts = Counter()
    for token in tokens:
        low = token.lower()
        if low in STOPWORDS:
            continue
        counts[low] += 1
    return [word for word, _ in counts.most_common(limit)]


def _fallback_title(text: str) -> str:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return "El momento más épico"
    sentences = re.split(r"(?<=[.!?])\s+", clean)
    title = sentences[0] if sentences else clean
    title = title.strip(" .,!?¡¿\"'")
    if len(title) > 72:
        title = title[:69].rsplit(" ", 1)[0] + "..."
    return title[0].upper() + title[1:] if title else "El momento más épico"


SYSTEM_PROMPT = (
    "Eres un editor de contenido viral para TikTok, Reels y Shorts. "
    "Respondes SOLO con JSON valido, sin markdown."
)


def _llm(prompt: str, cfg) -> dict | None:
    """Titulos con el motor dual (nube/local). None si esta apagado o falla."""
    return llm.chat_json(SYSTEM_PROMPT, prompt, cfg, temperature=0.8)


LANG_NAMES = {
    "es": "espanol neutro",
    "en": "ingles",
    "pt": "portugues",
    "fr": "frances",
}


def output_language(cfg, detected: str = "") -> str:
    """Idioma efectivo de salida: el elegido, o el detectado, con fallback a es."""
    general = getattr(cfg, "general", {}) or {}
    chosen = str(general.get("output_language", "original") or "original").lower()
    if chosen not in ("", "original", "auto"):
        return chosen
    detected = str(detected or "").strip().lower()
    if detected and detected not in ("auto", "original"):
        return detected.split("-")[0]
    configured = str(general.get("language", "") or "").lower()
    if configured and configured not in ("auto", "original"):
        return configured
    return "es"


FALLBACK_COVERS = {
    "es": {
        "mixto": "NO ESPERABA ESTO",
        "humor": "ME MUERO DE RISA",
        "polemica": "SE ARMÓ LA DISCUSIÓN",
        "viral": "MIRA CÓMO TERMINÓ",
    },
    "en": {
        "mixto": "DIDN'T SEE THIS COMING",
        "humor": "CAN'T STOP LAUGHING",
        "polemica": "IT GOT HEATED",
        "viral": "WATCH HOW IT ENDS",
    },
    "pt": {
        "mixto": "NÃO ESPERAVA ISSO",
        "humor": "TÔ MORRENDO DE RIR",
        "polemica": "DEU BRIGA AO VIVO",
        "viral": "OLHA COMO TERMINOU",
    },
    "fr": {
        "mixto": "JE N'Y CROYAIS PAS",
        "humor": "JE N'ARRÊTE PAS DE RIRE",
        "polemica": "ÇA S'EST CHAUFFÉ",
        "viral": "REGARDE LA FIN",
    },
}


def _fallback_cover_title(clip_text: str, editorial_preset: str = "mixto", language: str = "es") -> str:
    """Titular de portada corto y con gancho cuando no hay IA disponible."""
    lang = language if language in FALLBACK_COVERS else "es"
    presets = FALLBACK_COVERS[lang]
    text = presets.get(editorial_preset, presets["mixto"])
    return text[:42].strip()


def build_metadata(clip_text: str, cfg, *, source_name: str = "", platform: str = "",
                   editorial_preset: str = "mixto", language: str = "",
                   visual_context: str = "") -> dict:
    title = ""
    hook = ""
    summary = ""
    cover_title = ""
    extra_tags = []

    lang = str(language or "").strip().lower()
    if lang in ("", "original", "auto"):
        lang = output_language(cfg)
    lang_name = LANG_NAMES.get(lang, lang)

    # Contexto visual (Vision IA): si existe, guia titulo/gancho/portada para
    # que sean acordes a lo que realmente pasa en imagen.
    visual_block = ""
    visual_text = str(visual_context or "").strip()
    if visual_text:
        visual_block = (
            "CONTEXTO VISUAL (lo que se ve en el clip):\n"
            f'"""{visual_text[:600]}"""\n'
            "Tene en cuenta lo que pasa en imagen para el titulo, el gancho, "
            "la descripcion y el titulo de portada.\n\n"
        )

    prompt = (
        "Este es el texto de un clip de video. Genera material para publicarlo.\n\n"
        f'TEXTO DEL CLIP:\n"""{(clip_text or "")[:4000]}"""\n\n'
        f"{visual_block}"
        "Devuelve JSON con las claves: titulo (max 70 caracteres, con gancho), "
        "gancho (frase corta de 3-6 palabras para el overlay), "
        "descripcion (1-2 frases), hashtags (lista de 5 sin el simbolo #), "
        "titulo_portada (frase muy corta, jocosa, ingeniosa y llamativa de 3 a 6 palabras "
        "pensada para la miniatura/portada, sin clickbait falso). "
        "Ortografia obligatoria: en espanol usa tildes y signos correctos "
        "(¿ ¡ á é í ó ú ü ñ), incluso en mayusculas; por ejemplo: "
        '"¿QUIÉN LUCHÓ MÁS POR TI?". '
        f"Escribe en {lang_name}, sin comillas tipograficas."
    )
    llm = _llm(prompt, cfg)
    if isinstance(llm, dict):
        title = str(llm.get("titulo", "")).strip()
        hook = str(llm.get("gancho", "")).strip()
        summary = str(llm.get("descripcion", "")).strip()
        cover_title = str(llm.get("titulo_portada") or llm.get("cover_title") or "").strip()
        extra_tags = [str(t).lstrip("#") for t in (llm.get("hashtags") or []) if str(t).strip()]

    if not cover_title:
        cover_title = _fallback_cover_title(clip_text, editorial_preset, lang)
    cover_title = cover_title.strip().strip('"').strip()[:60]

    if not title:
        title = _fallback_title(clip_text)
    if not hook:
        hook = title
    if len(hook) > 42:
        hook = hook[:39].rsplit(" ", 1)[0]

    base_tags = keywords(clip_text, 5) if not extra_tags else extra_tags
    tags = [f"#{slugify(tag).replace('-', '')}" for tag in base_tags if tag]
    tags += [tag for tag in cfg.publish.get("extra_hashtags", []) if tag]
    tags += PLATFORM_TAGS.get(platform, [])
    seen, final_tags = set(), []
    for tag in tags:
        if tag.lower() in seen:
            continue
        seen.add(tag.lower())
        final_tags.append(tag)
    final_tags = final_tags[:8]

    tag_line = " ".join(final_tags)
    caption = f"{title}\n\n{summary}\n\n{tag_line}".strip()
    caption = re.sub(r"\n{3,}", "\n\n", caption)

    return {
        "title": title,
        "hook": hook,
        "summary": summary,
        "cover_title": cover_title,
        "hashtags": final_tags,
        "caption": caption[:2200],
        "keywords": base_tags,
        "source": source_name,
    }
