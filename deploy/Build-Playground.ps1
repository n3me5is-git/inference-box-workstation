$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    python -m PyInstaller --noconfirm --clean --windowed --onefile --name InferenceBox-Playground --hidden-import pystray._win32 `
        --add-data 'playground/index.html;.' --add-data 'playground/playground.css;.' `
        --add-data 'playground/playground.js;.' --add-data 'playground/markdown-it.js;.' --add-data 'playground/markdown-it.LICENSE.txt;.' `
        --add-data 'playground/help.js;.' --add-data 'playground/help.css;.' --add-data 'playground/media-controls.js;.' playground/launcher.py
    if ($LASTEXITCODE) { throw 'Playground packaging failed' }
    $app = 'dist\InferenceBox-Playground.exe'
    $check = Start-Process -FilePath $app -ArgumentList '--check' -WindowStyle Hidden -Wait -PassThru
    if ($check.ExitCode) { throw "Packaged playground assets are missing ($($check.ExitCode))" }
    Get-FileHash -LiteralPath $app
} finally {
    Pop-Location
}
