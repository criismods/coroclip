# CoroClip

Agente local que convierte videos y directos en **clips verticales 1080x1920** con subtitulos animados, listos para TikTok, Instagram Reels y Facebook Reels. Trae **interfaz grafica** (se abre en una ventana propia) y tambien linea de comandos.

Corre entero en tu PC (Ryzen 5900X + 64 GB va sobrado). No sube nada a ningun servicio salvo que vos lo pidas.

> **Renombre (2026-12-06):** el proyecto antes se llamaba **ViralCut**. Ahora el paquete es
> `coroclip/` y el comando `python -m coroclip`. **No hace falta editar tu `.env` ni `config.toml`:**
> las claves viejas `VIRALCUT_LLM_KEY`, `VIRALCUT_TIKTOK_TOKEN`, `VIRALCUT_IG_TOKEN`,
> `VIRALCUT_IG_USER_ID`, `VIRALCUT_FB_TOKEN`, `VIRALCUT_FB_PAGE_ID` y `VIRALCUT_HOME` siguen
> funcionando (los nombres nuevos `COROCLIP_*` tienen prioridad si estan definidos). Tus clips,
> `data/state.db` y las rutas de `data/`, `output/` y `tools/` no cambian.

---

## Que hace

1. **Entiende el video**: mide energia de audio cada 0.5 s, picos, cambios de escena y densidad de habla (Whisper).
2. **Elige los momentos virales**: puntua ventanas deslizantes y se queda con las mejores, sin superponerlas.
3. **Corta y reencuadra**: 9:16 con fondo desenfocado (o recorte/ajuste), audio normalizado a -14 LUFS.
4. **Sub titula**: karaoke palabra por palabra, con la palabra actual resaltada en amarillo.
5. **Genera texto**: titulo, gancho y hashtags (plantillas o IA opcional).
6. **Publica o prepara**: carpeta lista para subir, o subida automatica por APIs oficiales.

```
video / link / directo
        |
   [ analisis de audio + escenas + habla ]
        |
   [ mejores ventanas de 18-55 s ]
        |
   [ render 1080x1920 + subtitulos ]
        |
   output/clips/...      output/outbox/...      API (TikTok / IG / FB)
```

---

## Requisitos

- Windows 10/11 (tambien funciona en Linux/macOS)
- Python 3.10 o superior (probado en 3.14)
- Chrome, Edge o cualquier navegador moderno para la interfaz grafica
- ~2 GB de disco para ffmpeg + modelo de Whisper

No hace falta instalar ffmpeg a mano: el comando `setup` lo descarga y lo deja en `tools/`.

---

## Instalacion (3 pasos)

Abri PowerShell en la carpeta del proyecto:

```powershell
cd coroclip
```

**0. Configuracion local** (primera vez al clonar):

```powershell
Copy-Item config.example.toml config.toml
# En Linux/macOS: cp config.example.toml config.toml
```

**1. Dependencias opcionales** (links, directos y subtitulos):

```powershell
python -m pip install -r requirements-optional.txt
```

**2. ffmpeg + configuracion:**

```powershell
python -m coroclip setup
```

**3. Verificar:**

```powershell
python -m coroclip doctor
```

Si todo dice `[ok]`, estas listo. Para abrir la interfaz:

```powershell
python -m coroclip gui
```

> Tambien podes usar `.\run.ps1 ...` o `coroclip.cmd ...` desde cualquier carpeta; ambos se ubican solos en el proyecto.

---

## Uso rapido

### La interfaz grafica (recomendado)

```powershell
python -m coroclip gui
```

Se abre en una ventana tipo app (Chrome/Edge en modo `--app`) en `http://127.0.0.1:8765/`. Si preferis el navegador normal o no queres que se abra solo:

```powershell
python -m coroclip gui --no-browser --port 8765
```

La interfaz tiene cuatro pestanas:

| Pestana | Que hace |
|---|---|
| **Crear** | arrastra un video o pega un link, elige cantidad de clips, duracion, encuadre, idioma y modo de publicacion. Muestra el progreso en vivo. |
| **Directo** | mira un stream y corta solo (sensibilidad, espera entre clips, corte de respaldo). El boton **Detener captura** frena el directo en el momento. |
| **Clips** | grilla con portada, duracion y score. Reproduce en el navegador, abre la carpeta, publica o borra. |
| **Ajustes** | estado de ffmpeg/Whisper/yt-dlp/OpenCV, carpetas, boton para editar `config.toml` y limpieza de temporales. |

Detalles utiles:

- **Arrastrar y soltar**: el archivo se copia a `data/uploads` y se procesa desde ahi (sirve para archivos fuera del proyecto).
- **Un trabajo a la vez**: si ya hay uno corriendo, la interfaz avisa. El boton **Detener** frena cualquier trabajo: en archivo/link corta entre clips (el clip que se esta renderizando termina) y en directos frena la captura.
- **Recargar no pierde el trabajo**: si la pagina se recarga con un trabajo en curso, se reconecta sola a los logs, al estado y al boton Detener, en la pestana que corresponda.
- **Limpiar temporales**: en **Ajustes** se ve cuanto ocupan `data/uploads`, `data/downloads` y `data/live`, y se borran con confirmacion. No toca los clips y solo funciona sin trabajos en curso.
- **Primera vez**: si falta ffmpeg aparece un aviso con el boton **Instalar ahora**.
- **Cerrar**: en **Ajustes** esta el boton **Cerrar CoroClip**, que apaga el servidor (necesario en el `.exe`, que no tiene consola).
- **Seguridad**: el servidor escucha solo en `127.0.0.1` y cada accion usa un token de la pagina. No lo expongas a internet.
- `Esc` cierra el reproductor y los dialogos.

Si cerras la ventana, el servidor sigue vivo: volve a abrir `http://127.0.0.1:8765/` o corta con `Ctrl+C` en la terminal.

### Un video local

```powershell
python -m coroclip file "C:\videos\mi_video.mp4" --clips 5
```

### Un video de YouTube / Twitch / Kick

```powershell
python -m coroclip url "https://www.youtube.com/watch?v=XXXX" --clips 3
```

### Un directo, en vivo

```powershell
python -m coroclip live "https://www.twitch.tv/canal" --minutes 120
```

Queda mirando el stream, detecta los picos de emocion y va cortando clips solo. `Ctrl+C` para terminar.

Si queres una prueba corta con varios cortes:

```powershell
python -m coroclip live "https://www.youtube.com/watch?v=XXXX" --minutes 5 --clips 5 --fallback 60 --cooldown 30
```

### Ver y publicar lo generado

```powershell
python -m coroclip list
python -m coroclip publish 20261126-031532_mi-clip_01 --mode local
```

### Opciones utiles

| Opcion | Para que |
|---|---|
| `--clips 5` | cuantos clips generar |
| `--target 30` | duracion ideal en segundos |
| `--layout blur` | `blur` (fondo desenfocado), `crop` (llenar pantalla), `fit` (barras), `face` (sigue al streamer), `auto` |
| `--no-subs` | sin subtitulos |
| `--hook` | muestra el gancho como texto los primeros 3 s |
| `--mode none` | solo generar clips, no publicar |
| `--mode local` | carpeta lista para subir a mano |
| `--mode dry-run` | valida credenciales sin publicar |
| `--mode api` | publica de verdad |
| `--platforms tiktok,instagram` | elegir redes |
| `--language es` | idioma de los subtitulos (`auto` detecta) |
| `--sensitivity 0.58` | solo directos: umbral mas bajo = mas clips |
| `--cooldown 30` | solo directos: segundos minimos entre clips |
| `--fallback 60` | solo directos: cortar igual si no hay pico claro |

---

## Modos de publicacion

### `local` (recomendado para empezar)

No usa APIs. Deja todo en `output/outbox/<clip>/`:

```
video.mp4        clip vertical final
portada.jpg      miniatura
subtitulos.ass   subtitulos editables
metadata.json    datos del clip
PUBLICAR.md      instrucciones + textos
textos/
  tiktok.txt
  instagram.txt
  facebook.txt
```

Y una cola en `output/outbox/cola.csv`. Copias el texto, subis el video desde la app y listo. Cero riesgo de bloqueos.

### `api` (automatico)

Sube directo usando las APIs oficiales. Requiere configurar credenciales y, en la mayoria de los casos, **aprobacion de la app** por parte de la plataforma.

Configura los tokens en `.env` (recomendado) o en `config.toml`:

```powershell
Copy-Item .env.example .env
notepad .env
```

#### TikTok

1. Crea una app en <https://developers.tiktok.com/>.
2. Agrega el producto **Content Posting API** y los scopes `video.publish` / `video.upload`.
3. Genera un **access token de usuario** (OAuth) y ponelo en `COROCLIP_TIKTOK_TOKEN`.
4. Con la app en modo sandbox solo podes publicar en cuentas de prueba/privadas. Para publicar publico hay que pasar la **auditoria** de TikTok.

#### Instagram Reels

1. Cuenta de Instagram **Business o Creator** vinculada a una pagina de Facebook.
2. App en <https://developers.facebook.com/> con el producto **Instagram Graph API**.
3. Permisos: `instagram_basic`, `instagram_content_publish`, `pages_show_list`, `pages_read_engagement`.
4. Obtene el **IG user id** (via `GET /{page-id}?fields=instagram_business_account`) y un token de larga duracion.
5. Completa `COROCLIP_IG_TOKEN` y `COROCLIP_IG_USER_ID`.

Instagram exige que el video este en una **URL publica HTTPS**. CoroClip lo resuelve asi:

```powershell
# terminal 1
python -m coroclip serve --port 8080

# terminal 2 (instalar antes: winget install Cloudflare.cloudflared)
cloudflared tunnel --url http://localhost:8080
```

Copias la URL `https://algo.trycloudflare.com` y la pones en `config.toml`:

```toml
[publish]
public_base_url = "https://algo.trycloudflare.com"
```

#### Facebook Reels

1. Pagina de Facebook + app con permisos `pages_manage_posts` y `pages_read_engagement`.
2. Genera un **token de pagina** (no de usuario).
3. Completa `COROCLIP_FB_TOKEN` y `COROCLIP_FB_PAGE_ID`.

> Los tokens caducan. Si algo empieza a fallar con 401/403, renova el token.

---

## Encuadre facial (`--layout face`)

Para videos donde el streamer ocupa la pantalla (podcast, webcam, charla), `face` detecta la cara con **YuNet** y mueve el recorte 9:16 para mantenerla centrada, con suavizado para que no tiemble:

```powershell
python -m coroclip file "C:\videos\entrevista.mp4" --layout face --clips 3
```

- La primera vez descarga el detector (~230 KB) en `data/models/`.
- Si no encuentra caras, cae automaticamente a recorte centrado (`crop`).
- Funciona mejor con la cara de frente y buena luz.
- **Ojo con gameplay**: si el streamer esta en un recuadro chico sobre el juego, `face` va a recortar solo la camara y perder el juego. Para ese caso conviene `blur` o `crop`.

Requiere `opencv-python-headless` (`python -m pip install -r requirements-optional.txt`).

---

## Como decide que es "viral"

Cada 0.5 s se calcula:

| Senal | Peso por defecto | Que mide |
|---|---|---|
| `energy` | 0.40 | volumen medio de la ventana |
| `peak` | 0.20 | pico de volumen (gritos, risas, golpes) |
| `dynamics` | 0.10 | cambios bruscos de volumen |
| `speech` | 0.22 | palabras por segundo (habla intensa) |
| `scenes` | 0.08 | cambios de escena (accion) |

Se prueban ventanas deslizantes, se ordenan por puntaje y se eligen las mejores sin solaparse. Despues los bordes se ajustan a una frase o a un silencio para no cortar a mitad de palabra.

Ajustes tipicos en `config.toml`:

```toml
[analysis]
# gameplay / accion: subi escenas y dynamics
weights = { energy = 0.30, peak = 0.20, dynamics = 0.20, speech = 0.05, scenes = 0.25 }

# podcast / charla: subi habla
weights = { energy = 0.20, peak = 0.15, dynamics = 0.05, speech = 0.55, scenes = 0.05 }
```

Otras perillas:

- `target`, `clip_min`, `clip_max`: duracion.
- `max_clips`: cuantos clips por video.
- `min_gap`: separacion minima entre clips.
- `asr_model`: `tiny` (rapido), `small` (equilibrio), `medium` (mejor, mas lento).
- `language`: `"es"`, `"en"`, o `"auto"`.

### Idioma, enfoque editorial y subtitulos

En **Crear** (y por CLI) podes ajustar:

| Opcion | Que hace |
|---|---|
| **Idioma del video** | `auto` detecta el idioma del audio con Whisper y lo muestra en el log con su confianza |
| **Idioma de salida** | `original` o traduce subtitulos, titulo, resumen y hashtags a `es`, `en`, `pt`, `fr` (usa la IA; si falla, conserva el original) |
| **Enfoque viral** | `mixto`, `humor`, `polemica`, `viral`: guia a la IA y al respaldo heuristico (pesos y señales lexicas) |
| **Que momentos buscar** | instruccion libre, ej. "cuando discuten por dinero o se rien del reto" |
| **Duracion** | `dynamic` sigue el inicio/fin natural del momento (15-90 s); `fixed` usa la ventana de siempre |
| **Estilo de subtitulos** | `pop` (2-3 palabras con escala animada), `karaoke` (clasico), `box` (caja semitransparente) |

Si un momento importante dura mas de `condense_over` (55 s), se **condensa solo** con jump-cuts hasta ~`condense_target` (42 s), quitando silencios y partes flojas. Con `dynamic_edit = true` los cortes alternan un micro-zoom 1.05x. Los subtitulos se remapean solos a la nueva linea de tiempo.

```powershell
python -m coroclip file video.mp4 --output-lang es --editorial humor --prompt "risas y retos" --duration-mode dynamic --sub-style pop
```

### Marca de agua y portadas

En **Ajustes → Marca de agua y Portadas** activas tu marca (texto `@tu_pagina`, logo PNG transparente o ambos), elegís posición, opacidad y tamaño, y el **estilo de portada**:

- **Viral llamativa**: frame elegido por nitidez (OpenCV), degradado oscuro, píldora con la etiqueta y titular jocoso grande con la última palabra en amarillo.
- **Meme**: franja superior oscura con el texto y el frame debajo.
- **Limpia**: solo el frame encuadrado, sin textos.

El titular de la portada (`cover_title`) lo propone la IA (3-6 palabras, sin clickbait falso) o sale de frases automáticas por idioma y enfoque si no hay IA. En cualquier clip, el botón **Portada** la regenera con otro título u otro estilo sin rehacer el video.

La configuración se guarda en `data/render_config.json` (tu `config.toml` no se toca). La marca se quema en los clips y en las portadas, y `prepend_cover_frame()` permite insertar la portada al inicio del video para que la plataforma la use como frame 0.

### IA opcional para titulos (motor dual: nube + local)

CoroClip tiene dos motores de IA que conviven y se cubren entre si:

- **Nube**: cualquier API compatible con OpenAI. Hay presets para OpenCode Go, OpenAI, Groq, OpenRouter y Gemini, mas una opcion personalizada.
- **Local**: Ollama, LM Studio o llama.cpp server (no necesita clave). Detecta los modelos solo (`/api/tags` de Ollama o `/models` de OpenAI).

Se configura desde **Ajustes → Motor de IA (Nube + Local)**, con botones para probar cada motor y ver la latencia. El boton **Detectar modelos** (nube y local) lista los modelos que acepta tu API y te avisa si el que escribiste no existe. Tambien se puede escribir a mano:

```toml
[llm]
enabled = true
mode = "auto"            # auto | cloud | local | off
priority = "cloud"       # que motor se prueba primero en modo auto

[llm.cloud]
preset = "openai"
base_url = "https://api.openai.com/v1"
model = "gpt-4o-mini"
api_key_env = "COROCLIP_LLM_KEY"

[llm.local]
base_url = "http://localhost:11434/v1"
model = ""               # vacio = autodetectar
```

Reglas:

- `mode = "cloud"` usa solo la nube; `"local"` solo local; `"off"` apaga la IA.
- En `auto`, si el motor elegido falla (red, timeout, HTTP 401/403/429/5xx o falta de modelo), **prueba el otro automaticamente** y lo avisa en el log.
- Si los dos fallan o la IA esta desactivada, usa titulos automaticos a partir de la transcripcion (nunca frena el clip).
- El formato viejo (`base_url`/`model`/`api_key_env` sueltos en `[llm]`) sigue funcionando: se interpreta como `[llm.cloud]`.
- `api_key_env` puede seguir diciendo `"VIRALCUT_LLM_KEY"`: se respeta tal cual. Si no esta definida esa variable, se prueba tambien `COROCLIP_LLM_KEY` (y al reves), asi el `.env` anterior sigue funcionando sin editarlo.
- Los pedidos salen con User-Agent de navegador: algunas APIs (Cloudflare) rechazan el de Python con `403 error code: 1010`. Con el preset **OpenCode Go** se agrega solo el header `x-opencode-session`, que esa API exige. Si otro proveedor pide headers propios, se declaran en `[llm.cloud].headers`.

**Donde se guarda cada cosa**

| Que | Donde |
|---|---|
| Config escrita a mano | `config.toml` (con tus comentarios, nunca se reescribe) |
| Cambios hechos desde la interfaz | `data/llm_config.json`, que se fusiona **encima** de `config.toml` al cargar |
| API key | solo en `.env` (`COROCLIP_LLM_KEY`), jamas en el JSON ni en la interfaz (se ven solo los ultimos 4 caracteres) |

El comando `python -m coroclip doctor` muestra el modo actual, si la nube tiene URL/modelo/clave y cuantos modelos locales detecto.

---

## Directos: como funciona

1. Resuelve el stream con **streamlink** (o yt-dlp como respaldo).
2. Graba en segmentos de 20 s con ffmpeg (sin recodificar, casi cero CPU).
3. Analiza cada segmento terminado y compara contra el umbral dinamico del stream.
4. Cuando hay un pico, une los segmentos vecinos y genera el clip con el pipeline normal.
5. Si el audio es muy parejo y no aparece ningun pico, igual corta el mejor momento cada `fallback_seconds` (asi nunca te quedas sin clips).
6. Respeta un enfriamiento (`cooldown`) y no repite fragmentos que ya entraron en un clip anterior.

Configurable en `[live]`:

```toml
[live]
segment_seconds = 20
cooldown = 90          # segundos minimos entre clips
trigger_floor = 0.72   # umbral minimo (0-1); menos = mas clips
trigger_margin = 0.12  # cuanto por encima del promedio del stream
fallback_seconds = 120 # sin pico claro, corta igual cada 2 minutos
lookback_parts = 3     # segmentos hacia atras que se unen para el clip
max_clips = 20
keep_minutes = 12      # cuanto buffer guarda
quality = "best"       # best | 720p | 480p | worst
```

Desde la linea de comandos: `--sensitivity 0.58` (umbral), `--cooldown 30`, `--fallback 60`.

Si tu PC va justa, usa `quality = "720p"` y `asr_model = "tiny"`.

---

## Empaquetar como aplicacion (.exe y Linux)

La interfaz se puede empaquetar con **PyInstaller** en modo `one-folder`: un ejecutable + una carpeta con las librerias. Se genera en `dist/`.

### Windows (.exe)

```powershell
cd coroclip
python -m pip install pyinstaller pillow
.\build\build_windows.ps1
```

Queda en `dist\CoroClip\CoroClip.exe`. Para distribuirlo, comprimi **toda** la carpeta `dist\CoroClip` en un `.zip` (el `.exe` solo no funciona).

- Doble clic abre la interfaz; no muestra consola.
- Para depurar con consola: `.\build\build_windows.ps1 -Console`.
- Si `tools\ffmpeg` existe al compilar, ffmpeg viaja dentro del paquete (recomendado, asi no depende del sistema).
- El icono sale de `build\icon.ico` (lo genera `build\make_icon.py`).
- `config.toml` y `README.md` se copian al lado del `.exe`.

### Linux (binario + AppImage)

Se compila **en Linux** (PyInstaller no compila cruzado desde Windows):

```bash
cd viralcut
python3 -m pip install pyinstaller pillow
bash build/build_linux.sh
```

Queda en `dist/CoroClip/CoroClip`. Para un unico archivo portable:

```bash
bash build/appimage.sh
# -> dist/CoroClip-x86_64.AppImage
```

- Si no incluiste ffmpeg en `tools/ffmpeg` al compilar: `sudo apt install ffmpeg`.
- `appimage.sh` necesita `appimagetool` (<https://github.com/AppImage/AppImageKit/releases>); si no esta, el binario de `dist/CoroClip/CoroClip` ya funciona.
- Alternativa sin PC Linux: usa WSL (`wsl --install`), o un workflow de GitHub Actions con `runs-on: ubuntu-latest`.

### Que incluye el paquete

- Python embebido + interfaz web (`coroclip/web`).
- faster-whisper / ctranslate2 / tokenizers / av (subtitulos y transcripcion).
- yt-dlp + streamlink (links y directos).
- OpenCV (encuadre facial).
- ffmpeg, si estaba en `tools/ffmpeg` al compilar.

Ocupa varios cientos de MB y el primer arranque tarda unos segundos. Windows Defender a veces marca ejecutables nuevos de PyInstaller como sospechosos: es un falso positivo, se resuelve firmando el binario o agregando una exclusion.

`launcher.py` es el punto de entrada: sin argumentos abre la GUI; con argumentos se comporta como la CLI (`CoroClip.exe file video.mp4 --clips 3`).

---

## Estructura del proyecto

```
viralcut/                carpeta del proyecto (nombre historico de la carpeta)
  config.toml          configuracion
  .env                 secretos (no se sube a git)
  launcher.py          entrada del .exe: sin argumentos abre la GUI
  build/               scripts de empaquetado (Windows, Linux, AppImage) e iconos
  coroclip/            codigo (antes viralcut/)
    gui.py             servidor local + trabajos de la interfaz
    web/index.html     interfaz (HTML/CSS/JS, sin dependencias)
  output/
    clips/<id>/        video.mp4 + portada + subtitulos
    outbox/<id>/       carpeta lista para subir + textos
    outbox/cola.csv    cola de publicacion
  data/
    state.db           historial de clips y publicaciones
    transcripts/       transcripciones en cache
    models/            modelos de Whisper
    uploads/           archivos arrastrados a la interfaz
    live/              buffer de directos
  tools/ffmpeg/        ffmpeg portable
```

Si la carpeta del proyecto no es escribible (por ejemplo, una carpeta sincronizada o protegida), CoroClip usa automaticamente `%LOCALAPPDATA%\CoroClip` para `output`, `data` y `tools`. Si ya existe `%LOCALAPPDATA%\ViralCut` (nombre anterior), se sigue usando esa carpeta para no perder los datos.

---

## Problemas frecuentes

**"No encontre ffmpeg"**
Ejecuta `python -m coroclip setup`.

**Whisper tarda mucho o descarga lento**
Baja a `asr_model = "tiny"` o `"base"` en `config.toml`. El modelo se descarga una sola vez en `data/models`.

**Los subtitulos no aparecen**
Verifica `subtitles = true` y que el video tenga audio. Si el audio esta muy bajo, subi el volumen o baja `silence_db` a `-45`.

**No encuentra momentos**
Baja `trigger_floor` (directos) o `scene_threshold`, o fuerza `--clips`. En directos tambien podes usar `--fallback 60` para cortar igual cuando el audio es muy parejo.

**Acentos raros en la consola**
Usa `run.ps1` o `coroclip.cmd`, que ya configuran UTF-8. O ejecuta `chcp 65001` antes.

**La interfaz no abre o dice "Token invalido"**
El token cambia en cada arranque: recarga con `F5`. Si el puerto 8765 esta ocupado, usa `python -m coroclip gui --port 8800`. El servidor escucha solo en `127.0.0.1`.

**Cierro la ventana y el proceso sigue**
La ventana es solo el navegador; el servidor sigue en la terminal. Cerralo con `Ctrl+C` o usa `http://127.0.0.1:8765/` de nuevo.

**Windows Defender marca el .exe**
Es un falso positivo tipico de PyInstaller. Agrega una exclusion o firma el binario.

**TikTok devuelve 403 / scope**
La app no esta aprobada o el token no tiene `video.publish`. Revisa el panel de desarrollador y renova el token.

**Instagram: "video_url no accesible"**
Falta `serve` + tunel publico, o `public_base_url` esta mal. El video debe abrirse desde fuera de tu red.

**Facebook: token invalido**
Usa un **token de pagina** con `pages_manage_posts`, no el token de usuario.

**La RX 9070 no acelera Whisper**
En Windows no hay ROCm para RDNA4 y faster-whisper solo acelera con CUDA (NVIDIA). En tu 5900X, `small` en `int8` va bien; `medium` si queres mas precision.

**El modo `face` no encuentra caras**
Usa una escena con la cara de frente y bien iluminada. Si la cara es muy chica (gameplay con facecam), el detector puede ignorarla: usa `--layout blur` o `--layout crop`.

---

## Limites y uso responsable

- Descarga y recorta solo contenido **tuyo** o con permiso explicito. Las plataformas y los derechos de autor aplican igual para clips.
- Las APIs de TikTok/Instagram/Facebook requieren apps aprobadas; el modo `local` no tiene ese problema.
- El detector es heuristico: no "adivina" la viralidad real. Revisa los clips antes de publicar y ajusta los pesos con tu contenido.
- Si usas IA para el texto, revisa que no invente datos del video.

---

## Ideas para la proxima

- Editor manual para ajustar inicio/fin de cada clip antes de renderizar.
- Lectura del chat de Twitch/Kick como senal extra de "momento viral".
- Renovacion automatica de tokens de Meta/TikTok.
- Cola de publicacion programada (mejores horarios).
- Mas estilos de subtitulos (palabra central, caja, emoji).

Si queres alguna, se agrega sobre esta base.
