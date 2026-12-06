# Uso:  .\run.ps1 file "C:\videos\mi_video.mp4" --clips 3
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root
python -m coroclip @args
