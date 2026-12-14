# Локальна збірка VideoCutter-Setup.exe (якщо GitHub Actions недоступний).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Have($cmd) { [bool](Get-Command $cmd -ErrorAction SilentlyContinue) }

if (-not (Have "py")) {
    Write-Host "Встановлюю Python 3.12..."
    winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements --silent
    $env:PATH = [Environment]::GetEnvironmentVariable("PATH", "User") + ";" + [Environment]::GetEnvironmentVariable("PATH", "Machine")
}
$iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
if (-not (Test-Path $iscc)) { $iscc = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" }
if (-not (Test-Path $iscc)) {
    Write-Host "Встановлюю Inno Setup..."
    winget install -e --id JRSoftware.InnoSetup --accept-package-agreements --accept-source-agreements --silent
    $iscc = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
}

Write-Host "Готую середовище Python..."
if (-not (Test-Path .venv)) { py -3.12 -m venv .venv }
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\pip.exe install -r requirements.txt

Write-Host "Завантажую ffmpeg і deno..."
New-Item -ItemType Directory -Force -Path bin, tmp | Out-Null
if (-not (Test-Path bin\ffmpeg.exe)) {
    Invoke-WebRequest "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip" -OutFile tmp\ffmpeg.zip
    Expand-Archive tmp\ffmpeg.zip -DestinationPath tmp\ffmpeg -Force
    Get-ChildItem tmp\ffmpeg -Recurse -Include ffmpeg.exe, ffprobe.exe | Copy-Item -Destination bin
}
if (-not (Test-Path bin\deno.exe)) {
    Invoke-WebRequest "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip" -OutFile tmp\deno.zip
    Expand-Archive tmp\deno.zip -DestinationPath bin -Force
}

$v = "1.0.local"
Set-Content -Path app\version.txt -Value $v -NoNewline
Write-Host "Збираю програму..."
.\.venv\Scripts\pyinstaller.exe --noconfirm --clean --windowed --name VideoCutter `
    --icon app\icon.ico --paths app `
    --collect-all faster_whisper --collect-all ctranslate2 --collect-all av `
    --collect-all onnxruntime --collect-all tokenizers `
    --collect-all yt_dlp_ejs --collect-submodules yt_dlp `
    --collect-all customtkinter --add-data "app\ai_worker.py;." `
    --hidden-import ai --hidden-import dub --hidden-import separation --hidden-import voice_script `
    app\main.py
Copy-Item -Recurse -Force bin dist\VideoCutter\bin
Copy-Item -Force app\icon.ico, app\version.txt dist\VideoCutter\

Write-Host "Збираю інсталятор..."
& $iscc "/DMyVersion=$v" installer.iss
Write-Host ""
Write-Host "ГОТОВО: output\VideoCutter-Setup.exe" -ForegroundColor Green
Start-Process explorer.exe (Resolve-Path output)