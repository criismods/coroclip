# AGENTS.md — CoroClip

## Preferencias del usuario (importantes)

- **Los resúmenes de trabajo se entregan SIEMPRE también en un archivo** Markdown dentro de `resumenes/`, con nombre `AAAA-MM-DD_tema.md`, listo para que el usuario se lo envíe a Gemini. Además del archivo, se avisa en el chat con la ruta.
- Mantener actualizado **`resumenes/ViralCut_resumen_completo.md`**: un único archivo que junta
  todos los resúmenes en orden (estabilización → motor IA → fases), para enviarlo a Gemini
  de una sola vez. Se regenera al terminar cada fase.
- Idioma: **español** en la interfaz, la documentación y las respuestas.
- Explicaciones **simples, sin tecnicismos innecesarios**.
- Todo debe correr **local y gratis** en la PC del usuario (Windows 11, Ryzen 5900X, RX 9070, 64 GB).
- No hacer `git commit`/`push` ni otras mutaciones de git sin pedir confirmación.

## Qué es el proyecto

Convierte videos, links (YouTube/Twitch/Kick) y directos en clips verticales 1080x1920
con subtítulos karaoke, portada y publicación local/API.

- GUI web local con stdlib `http.server` + un solo `coroclip/web/index.html` (HTML/CSS/JS).
- `launcher.py` sin argumentos abre la GUI; con argumentos funciona como CLI.
- Un trabajo activo a la vez (`Hub.active`), con `stop_event` para detener.
- Empaquetado con PyInstaller `one-folder` (`build/`), compilando en cada SO.

## Comandos útiles

```powershell
python -m coroclip setup        # instala ffmpeg y prepara el entorno
python -m coroclip doctor       # diagnostico del entorno
python -m coroclip gui          # abre la interfaz (puerto 8765)
python -m compileall coroclip   # chequeo de sintaxis
```

## Convenciones del código

- Python 3.14, stdlib siempre que sea posible; `from __future__ import annotations`.
- `metadata.json` usa claves en inglés (`title`, `hook`, `summary`, `caption`, `hashtags`,
  `start`, `end`, `score`, `source`) y mantiene alias en español para compatibilidad.
  Leer siempre con `metadata.normalize_metadata()`.
- Cambios de esquema SQLite: migración segura con `PRAGMA table_info` + `ALTER TABLE`
  solo si falta la columna (ver `state.MIGRATIONS`).
- Los POST de la GUI consumen siempre el cuerpo de la petición (salvo `/api/upload`)
  para no romper el keep-alive; `/api/upload` se lee en streaming.
- Motor de IA dual en `coroclip/llm.py` (solo stdlib): nube compatible con OpenAI y local
  (Ollama/LM Studio), con `mode`/`priority` y fallback automático. Los títulos se generan
  con `llm.chat_json()` desde `metadata.py`; si la IA falla, hay títulos automáticos.
- La configuración de IA hecha desde la GUI se guarda en `data/llm_config.json` y
  `load_config()` la fusiona con `deep_merge` **encima** de `config.toml` (que nunca se
  reescribe). Las claves van solo a `.env` con `config.update_env_key()`; en `/api/info`
  y en la interfaz solo se muestran los últimos 4 caracteres.
- Las peticiones de IA llevan User-Agent de navegador (Cloudflare devuelve 403/1010 con el
  de Python) y, con el preset `opencode_go`, el header `x-opencode-session` (si falta,
  OpenCode Go responde 400 MissingSessionID). Headers extra por config: `[llm.cloud].headers`.
- Fase 2: `general.output_language` (`original`|`es`|`en`|`pt`|`fr`) traduce con
  `transcribe.translate_transcript()` conservando los tiempos de segmento y repartiendo
  los de las palabras. `analysis.editorial_preset`/`editorial_prompt` guían
  `analyze.find_candidates()` (híbrido IA + señales, con respaldo heurístico).
  `Candidate.segments` son sub-rangos de jump-cut: `render.render_clip(segments=...)`
  los une con trim/concat y `subtitles.build_ass(segments=...)` remapea los tiempos.
  Estilos de subtítulos: `render.subtitle_style` = `pop`|`karaoke`|`box`.
  Duración `dynamic` usa `dynamic_min`/`dynamic_max`; si supera `condense_over` se condensa.
- Fase 3: `cover.generate_cover()` hace `portada.jpg` (frame por nitidez con OpenCV,
  estilos `viral`/`meme`/`clean`). `render._watermark()` estampa texto/logo en los tres
  caminos de render. `metadata.cover_title` (alias `titulo_portada`) es el titular jocoso.
  Las preferencias de render de la GUI van en `data/render_config.json` (mismo patrón que
  `llm_config.json`). `render.prepend_cover_frame()` inserta la portada al inicio del video.
- Endpoints POST protegidos con el header `X-Token` (token por arranque, en el meta de la página).
- La GUI lee `index.html` una sola vez al arrancar: **hay que reiniciar el servidor**
  para ver cambios de la interfaz.

## Entorno de esta PC

- Windows con **Acceso controlado a carpetas** activo: `python.exe`, `pythonw.exe`,
  `tools/ffmpeg/bin/ffmpeg.exe`, `tools/ffmpeg/bin/ffprobe.exe` y los ejecutables de
  OpenCode están en la lista de aplicaciones permitidas. Si se agrega otro programa que
  escriba en el proyecto (por ejemplo el `.exe` generado), hay que permitirlo también.
- Whisper corre en CPU int8 (la RX 9070 no tiene ROCm útil en Windows).
- Copia de pruebas con modelos y clips: `%TEMP%\coroclip_test`.
- **Renombre hecho (2026-12-06):** el proyecto pasó de "ViralCut" a **CoroClip**; el paquete
  Python es `coroclip/` y el comando `python -m coroclip`. La carpeta raíz del proyecto sigue
  llamándose `viralcut` (no se renombró para no romper rutas ni el remoto de Git).
- **Compatibilidad de claves:** los nombres nuevos son `COROCLIP_LLM_KEY`, `COROCLIP_TIKTOK_TOKEN`,
  `COROCLIP_IG_TOKEN`, `COROCLIP_IG_USER_ID`, `COROCLIP_FB_TOKEN`, `COROCLIP_FB_PAGE_ID` y
  `COROCLIP_HOME`, pero **los viejos `VIRALCUT_*` siguen funcionando** (`config.env_value()` hace el
  fallback). Se respeta siempre el `api_key_env` de `config.toml` / `data/llm_config.json`, y la GUI
  escribe la clave en `.env` con ese mismo nombre. `config.toml`, `.env`, `data/` y `output/` no se
  tocaron en el renombre.

## Subagente de resúmenes

- Cuando el usuario pida un resumen del estado, cierre de tarea o reporte de avance, delega la
  tarea al subagente `resumidor` (`.opencode/agents/resumidor.md`) en lugar de redactarlo tú mismo,
  y devuelve su respuesta. El subagente no modifica código fuente (solo lee y puede ejecutar
  `python -m compileall` para verificar sintaxis) y usa el modelo gratuito
  `opencode/deepseek-v4.1-flash-free`: no modifica archivos ni gasta cuota del modelo principal.
- Si ese modelo gratuito falla o no está disponible, reintenta con `opencode/hy4-flash-free`
  (también gratis, cero retención). OpenCode no soporta rotación automática de modelos en agentes.
- El subagente no escribe en disco; si aplica la convención de `resumenes/`, el agente principal
  guarda el texto devuelto en `resumenes/AAAA-MM-DD_tema.md` sin reescribirlo.

## Uso de Context7
- Consulta Context7 solo para librerías externas (`yt-dlp`, `faster-whisper`, Cloudflare Workers AI). No lo uses para HTML/CSS/JS puro ni Python stdlib.
