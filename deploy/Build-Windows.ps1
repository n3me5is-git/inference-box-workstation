$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    New-Item -ItemType Directory -Force -Path 'dist' | Out-Null
    & $csc /nologo /target:winexe /optimize+ /r:System.ServiceProcess.dll /out:dist\InferenceBox.Service.exe deploy\InferenceBox.Service.cs
    if ($LASTEXITCODE) { throw 'Windows service launcher build failed' }
    python -m PyInstaller --noconfirm --clean --windowed --onefile --name InferenceBox `
      --add-data 'ui;ui' --add-data 'profiles;profiles' --add-binary 'dist/InferenceBox.Service.exe;service' --collect-all ddgs `
      --add-data 'playground/index.html;playground' --add-data 'playground/playground.css;playground' `
      --add-data 'playground/playground.js;playground' --add-data 'playground/markdown-it.js;playground' --add-data 'playground/markdown-it.LICENSE.txt;playground' `
      --add-data 'playground/help.js;playground' --add-data 'playground/help.css;playground' --add-data 'playground/media-controls.js;playground' `
      --collect-all primp --collect-all mcp_server_fetch --copy-metadata mcp-server-fetch `
      --collect-all duckduckgo_mcp_server --copy-metadata duckduckgo-mcp-server `
      --collect-submodules uvicorn.protocols.websockets --collect-all websockets --collect-all curl_cffi --copy-metadata mcp --hidden-import pystray._win32 --hidden-import tokenizers entry.py
    if ($LASTEXITCODE) { throw 'PyInstaller failed' }
    $check = Start-Process -FilePath '.\dist\InferenceBox.exe' -ArgumentList '--check-config' -WindowStyle Hidden -Wait -PassThru
    if ($check.ExitCode) { throw "Packaged EXE check failed ($($check.ExitCode))" }
    python deploy/check_fetch_worker.py '.\dist\InferenceBox.exe'
    if ($LASTEXITCODE) { throw 'Packaged Fetch worker check failed' }
    python -m PyInstaller --noconfirm --clean --console --onefile --name remote_ffmpeg entry-remote-ffmpeg.py
    if ($LASTEXITCODE) { throw 'Remote FFmpeg client build failed' }
    Compress-Archive -LiteralPath 'dist\InferenceBox.exe' -DestinationPath 'dist\InferenceBox-Windows-x64.zip' -Force
    Get-FileHash -LiteralPath 'dist\InferenceBox-Windows-x64.zip'
} finally {
    Pop-Location
}
