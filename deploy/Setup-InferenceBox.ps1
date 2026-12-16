#requires -Version 7.2
[CmdletBinding(SupportsShouldProcess)]
param(
    [string] $Root = (Join-Path $env:LOCALAPPDATA 'Inference Box'),
    [string] $DataRoot,
    [string] $FastRoot,
    [string] $Release,
    [ValidateSet('Install','Update','Remove','Start','Status','Exit')] [string] $Action,
    [string[]] $SelectedModels,
    [switch] $SkipPascalDefaults,
    [switch] $Plan
)

$ErrorActionPreference = 'Stop'
$Root = [IO.Path]::GetFullPath($Root)
$DataRoot = if ($DataRoot) { [IO.Path]::GetFullPath($DataRoot) } else { $Root }
$FastRoot = if ($FastRoot) { [IO.Path]::GetFullPath($FastRoot) } else { $Root }
$location = Join-Path $DataRoot 'Orchestrator Server'
$selectionFile = Join-Path $location 'managed-install.json'
$exe = Join-Path $location 'InferenceBox/InferenceBox.exe'
$shortcut = Join-Path $Root 'Inference Box.lnk'
$manage = Join-Path $PSScriptRoot 'Manage-InferenceBox.ps1'
$installed = if (Test-Path -LiteralPath $selectionFile -PathType Leaf) {
    Get-Content -LiteralPath $selectionFile -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
} else { @{} }
$knownModels = @($installed.models | Where-Object { $_ })
if (!$Release) {
    $version = Select-String -LiteralPath (Join-Path $PSScriptRoot '../box/__init__.py') -Pattern '^VERSION = "([^"]+)"$'
    $Release = 'v' + $version.Matches.Groups[1].Value
}

function Read-Menu([string] $Title, [object[]] $Items, [string[]] $Checked, [switch] $Multiple) {
    if ([Console]::IsInputRedirected -or [Console]::IsOutputRedirected) {
        throw 'Serve un terminale interattivo. Per simulare, passa -Action e -SelectedModels con -Plan.'
    }
    $selected = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($id in $Checked) { [void]$selected.Add($id) }
    $cursor = 0
    while ($true) {
        [Console]::Clear()
        Write-Host 'Inference Box Workstation' -ForegroundColor Cyan
        Write-Host "$Title`n"
        $height = [Math]::Max(1, [Console]::WindowHeight - 8)
        $first = [Math]::Max(0, $cursor - $height + 1)
        $last = [Math]::Min($Items.Count - 1, $first + $height - 1)
        for ($i = $first; $i -le $last; $i++) {
            $item = $Items[$i]
            $pointer = if ($i -eq $cursor) { '>' } else { ' ' }
            $check = if ($Multiple) { if ($selected.Contains($item.Id)) { '[x] ' } else { '[ ] ' } } else { '' }
            $color = if ($i -eq $cursor) { 'Cyan' } else { 'Gray' }
            Write-Host "$pointer $check$($item.Label)" -ForegroundColor $color
        }
        Write-Host "`nFrecce per navigare, Invio per confermare, Esc per annullare."
        if ($Multiple) { Write-Host 'Spazio per cambiare la selezione.' }
        $key = [Console]::ReadKey($true).Key
        switch ($key) {
            UpArrow { $cursor = [Math]::Max(0, $cursor - 1) }
            DownArrow { $cursor = [Math]::Min($Items.Count - 1, $cursor + 1) }
            Home { $cursor = 0 }
            End { $cursor = $Items.Count - 1 }
            Spacebar {
                if ($Multiple -and !$selected.Remove($Items[$cursor].Id)) { [void]$selected.Add($Items[$cursor].Id) }
            }
            Escape { return @{cancelled = $true} }
            Enter {
                if (!$Multiple) { return @{value = $Items[$cursor].Id} }
                return @{value = @($Items | Where-Object { $selected.Contains($_.Id) } | ForEach-Object Id)}
            }
        }
    }
}

if (!$Action) {
    $menu = @(
        @{Id=if ($installed.Count) { 'Update' } else { 'Install' }; Label=if ($installed.Count) {
            'Aggiorna o modifica i modelli' } else { 'Installa Inference Box' }}
        @{Id='Status'; Label='Riepilogo installazione'}
    )
    if (Test-Path -LiteralPath $exe -PathType Leaf) { $menu += @{Id='Start'; Label='Avvia Inference Box'} }
    if ($installed.Count) { $menu += @{Id='Remove'; Label="Rimuovi l’app e il collegamento"} }
    $menu += @{Id='Exit'; Label='Esci'}
    $choice = Read-Menu "Installazione in $Root" $menu
    if ($choice.cancelled) { return }
    $Action = $choice.value
}
if ($Action -eq 'Exit') { return }
if ($installed.Count -and ($installed.root -ine $Root -or $installed.fast_root -ine $FastRoot)) {
    throw "Usa gli stessi percorsi scelti durante l’installazione."
}
if ($Action -eq 'Status') {
    [pscustomobject]@{root=$Root; data_root=$DataRoot; fast_root=$FastRoot; release=$installed.release;
                    app_present=(Test-Path -LiteralPath $exe -PathType Leaf); models=$knownModels}
    return
}
if ($Action -eq 'Start') {
    if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { throw "L’eseguibile di Inference Box è assente." }
    if (!$Plan -and $PSCmdlet.ShouldProcess($exe, 'Avvia Inference Box')) {
        Start-Process -FilePath $exe -WorkingDirectory $location -ArgumentList (
            '--home "{0}" --root "{1}"' -f $location,$Root)
    }
    return
}
if ($Action -eq 'Remove') {
    if (!$installed.Count) { throw 'Questa installazione non è stata gestita dal wizard.' }
    $startup = Join-Path ([Environment]::GetFolderPath('Startup')) 'Inference Box (tray).lnk'
    $remove = @($exe, $shortcut)
    if (!$Plan -and (Test-Path -LiteralPath $startup -PathType Leaf)) {
        $target = (New-Object -ComObject WScript.Shell).CreateShortcut($startup).TargetPath
        if ($target -iin @($exe, (Join-Path $Root 'Orchestrator Server/InferenceBox/InferenceBox.exe'))) { $remove += $startup }
    }
    $removal = [pscustomobject]@{action='Remove'; files=$remove; preserved=@('Models','Engines','Profili e impostazioni')}
    if ($Plan -or $WhatIfPreference) { $removal; return }
    $removal | Format-List | Out-Host
    $choice = Read-Menu "Rimuovere l’app mantenendo modelli, motori e configurazione?" @(
        @{Id='back'; Label='Annulla'}, @{Id='remove'; Label='Rimuovi app e collegamento'})
    if ($choice.value -ne 'remove' -or !$PSCmdlet.ShouldProcess($Root, "Rimuovi l’app e il collegamento")) { return }
    $logicalExe = Join-Path $Root 'Orchestrator Server/InferenceBox/InferenceBox.exe'
    if (Get-Process -Name InferenceBox -ErrorAction SilentlyContinue | Where-Object { $_.Path -iin @($exe, $logicalExe) }) {
        throw "Arresta il server e chiudi Inference Box dall’area di notifica prima di rimuoverlo."
    }
    $boot = Get-ScheduledTask -TaskName 'Inference Box - *' -ErrorAction SilentlyContinue | Where-Object {
        $_.Actions | Where-Object { $_.Execute -iin @($exe, $logicalExe) -and $_.Arguments -match '(?:^|\s)--boot-server(?:\s|$)' }
    }
    if ($boot) {
        throw "Disattiva «Avvia prima dell’accesso» dal menu della tray prima di rimuovere l’app."
    }
    $wrapper = Join-Path $location 'service-bin\InferenceBox.Service.exe'
    if (Get-CimInstance Win32_Service -Filter "Name LIKE 'InferenceBox-%'" | Where-Object { $_.PathName.StartsWith(('"'+$wrapper+'"'), [StringComparison]::OrdinalIgnoreCase) -or $_.PathName.StartsWith(($wrapper+' '), [StringComparison]::OrdinalIgnoreCase) }) {
        throw "Disattiva «Avvia prima dell’accesso» dal menu della tray prima di rimuovere l’app."
    }
    if (Test-Path -LiteralPath $wrapper -PathType Leaf) { $remove += $wrapper }
    foreach ($path in $remove) {
        $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
        if ($item -and ($item.PSIsContainer -or $item.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint))) {
            throw "Percorso inatteso: $path"
        }
    }
    foreach ($path in $remove) { if (Test-Path -LiteralPath $path -PathType Leaf) { Remove-Item -LiteralPath $path } }
    return
}

if (!$PSBoundParameters.ContainsKey('SelectedModels')) {
    $choices = foreach ($model in & $manage -Mode Prepare -List) {
        $provision = @{Download='download'; Partial='download e risorse aggiuntive'; Manual='risorse aggiuntive'}[$model.Provisioning]
        @{Id=$model.Model; Label="$($model.Name) · $provision"}
    }
    $defaultModels = if ($installed.Count) { $knownModels } else {
        @('bonsai-9b','embeddinggemma-2','parakeet-v3','whisperx-large-v3')
    }
    $checked = Read-Menu 'Scegli i modelli da esporre' $choices $defaultModels -Multiple
    if ($checked.cancelled) { return }
    $SelectedModels = $checked.value
}
$enable = @($SelectedModels | Where-Object { $_ -notin $knownModels })
$disable = @($knownModels | Where-Object { $_ -notin $SelectedModels })
$parameters = @{Mode=$Action; Root=$Root; DataRoot=$DataRoot; FastRoot=$FastRoot;
                Models=$enable; DisableModels=$disable; Release=$Release;
                PascalDefaults=($Action -eq 'Install' -and !$SkipPascalDefaults)}
$planInfo = & $manage @parameters -Plan
if ($Plan -or $WhatIfPreference) { $planInfo; return }
$planInfo | Format-List | Out-Host
$choice = Read-Menu 'Applicare il piano mostrato?' @(
    @{Id='back'; Label='Annulla'}, @{Id='apply'; Label='Applica download e configurazione'})
if ($choice.value -eq 'apply' -and $PSCmdlet.ShouldProcess($Root, 'Applica il piano')) { & $manage @parameters }
