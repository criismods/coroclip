# Empaqueta CoroClip como aplicacion de Windows (dist\CoroClip\CoroClip.exe)
# Uso:
#   .\build\build_windows.ps1
#   .\build\build_windows.ps1 -Console   # con ventana de consola para depurar

param([switch]$Console)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $root

Write-Host "== CoroClip build (Windows) ==" -ForegroundColor Cyan
python -m pip install --upgrade pyinstaller
try { python "build\make_icon.py" } catch { Write-Host "Sin icono (opcional): instala Pillow" -ForegroundColor DarkGray }

$args = @(
    "--noconfirm", "--clean", "--name", "CoroClip",
    "--collect-all", "faster_whisper",
    "--collect-all", "ctranslate2",
    "--collect-all", "tokenizers",
    "--collect-all", "huggingface_hub",
    "--collect-all", "av",
    "--collect-all", "yt_dlp",
    "--collect-all", "streamlink",
    "--collect-data", "cv2",
    "--hidden-import", "cv2",
    "--hidden-import", "numpy",
    "--hidden-import", "tkinter",
    "--hidden-import", "tkinter.filedialog",
    "--add-data", "coroclip/web;coroclip/web",
    "launcher.py"
)
if (-not $Console) { $args = @("--windowed") + $args }
if (Test-Path "tools\ffmpeg") { $args += @("--add-data", "tools/ffmpeg;tools/ffmpeg") }
if (Test-Path "build\icon.ico") { $args += @("--icon", "build\icon.ico") }

python -m PyInstaller @args
if ($LASTEXITCODE -ne 0) { throw "PyInstaller fallo" }

Copy-Item "config.toml" "dist\CoroClip\" -Force
Copy-Item "README.md" "dist\CoroClip\" -Force
New-Item -ItemType Directory -Force "dist\CoroClip\tools" | Out-Null

Write-Host ""
Write-Host "Listo: dist\CoroClip\CoroClip.exe" -ForegroundColor Green
Write-Host "Probalo con doble clic. La primera vez descarga el modelo de Whisper." -ForegroundColor DarkGray
