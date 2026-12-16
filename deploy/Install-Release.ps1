param(
    [Parameter(Mandatory)] [string] $BinaryArchive,
    [Parameter(Mandatory)] [string] $SourceArchive,
    [Parameter(Mandatory)] [ValidatePattern('^[0-9a-fA-F]{64}$')] [string] $BinarySha256,
    [Parameter(Mandatory)] [ValidatePattern('^[0-9a-fA-F]{64}$')] [string] $SourceSha256,
    [Parameter(Mandatory)] [string] $HomePath,
    [Parameter(Mandatory)] [string] $ModelRoot,
    [ValidatePattern('^https://github\.com/n3me5is-git/inference-box(?:-workstation)?/releases/tag/v[0-9][a-zA-Z0-9.\-]*$')]
    [string] $ReleaseUrl,
    [ValidatePattern('^[0-9a-f]{40}$')] [string] $SourceRevision
)

$ErrorActionPreference = 'Stop'
$HomePath = (Resolve-Path -LiteralPath $HomePath).ProviderPath
$ModelRoot = (Resolve-Path -LiteralPath $ModelRoot).ProviderPath
if (Get-Process -Name InferenceBox -ErrorAction SilentlyContinue) { throw 'Stop Inference Box before installing an update.' }
if ((Get-FileHash -LiteralPath $BinaryArchive).Hash -ne $BinarySha256) { throw 'The Windows package checksum differs.' }
if ((Get-FileHash -LiteralPath $SourceArchive).Hash -ne $SourceSha256) { throw 'The source archive checksum differs.' }

function Assert-WithinHome([string] $Path) {
    $item = Get-Item -LiteralPath $Path
    if (-not $item.FullName.StartsWith("$HomePath\", [StringComparison]::OrdinalIgnoreCase) -or
        ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Unexpected application path: $Path"
    }
}

$sources = Join-Path $HomePath 'Sources'
$builds = Join-Path $sources 'Builds'
$staged = Join-Path $builds ('release-' + $BinarySha256.Substring(0, 12).ToLowerInvariant())
$backup = Join-Path $staged 'Previous'
$bin = Join-Path $staged 'Delivery'
$sourceStage = Join-Path $staged 'Sources'
$active = Join-Path $HomePath 'InferenceBox'
foreach ($dir in $sources, $builds) {
    if (Test-Path -LiteralPath $dir) { Assert-WithinHome $dir }
}
if (Test-Path -LiteralPath $staged) { throw "This release was already staged: $staged" }
New-Item -ItemType Directory -Force -Path $bin, $backup, $sourceStage | Out-Null
foreach ($dir in $sources, $builds, $staged, $backup, $bin, $sourceStage) { Assert-WithinHome $dir }
Copy-Item -LiteralPath $BinaryArchive -Destination (Join-Path $staged 'InferenceBox-Windows-x64.zip')
Copy-Item -LiteralPath $SourceArchive -Destination (Join-Path $staged 'source.zip')
Expand-Archive -LiteralPath $BinaryArchive -DestinationPath $bin
Expand-Archive -LiteralPath $SourceArchive -DestinationPath $sourceStage
$files = @(Get-ChildItem -LiteralPath $bin -Force)
if ($files.Count -ne 1 -or $files[0].Name -ne 'InferenceBox.exe' -or $files[0].PSIsContainer) { throw 'The delivery must contain only InferenceBox.exe.' }
$exe = $files[0].FullName

$profile = Join-Path $HomePath 'profiles\workstation.json'
if (!(Test-Path -LiteralPath $profile -PathType Leaf)) {
    $localProfiles = @(Get-ChildItem -LiteralPath (Split-Path -Parent $profile) -Filter '*.json' -File -ErrorAction SilentlyContinue)
    if ($localProfiles.Count -eq 1) { $profile = $localProfiles[0].FullName }
}
$newProfile = Join-Path $sourceStage 'profiles\workstation.json'
$mergedProfile = Join-Path $staged 'workstation.merged.json'
if (Test-Path -LiteralPath $profile) {
    $profileData = Get-Content -LiteralPath $profile -Raw -Encoding UTF8 | ConvertFrom-Json
    $defaults = Get-Content -LiteralPath $newProfile -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($row in $defaults | Where-Object { $_.kind -eq 'audio-separation' -or $_.id -eq 'whisperx-large-v3' }) {
        if ($row.id -notin $profileData.id) { $profileData = @($profileData) + $row }
    }
    . (Join-Path $sourceStage 'deploy\Set-StrataProfiles.ps1')
    $profileData = @(Set-StrataProfiles $profileData $defaults)
    . (Join-Path $sourceStage 'deploy\Set-ModelTitles.ps1')
    Set-ModelTitles $profileData $defaults
    foreach ($id in 'bonsai-9b','gemma-e4b','flux2-klein') {
        $row = $defaults | Where-Object id -EQ $id | Select-Object -First 1
        $target = $profileData | Where-Object id -EQ $id | Select-Object -First 1
        if (-not $target -or ($target.PSObject.Properties.Name -contains 'context_variants')) { continue }
        if ($id -ne 'flux2-klein' -and $target.max_context -eq 32768) {
            $presets = @($target.context_presets + $row.context_presets | Sort-Object -Unique)
            $target | Add-Member -NotePropertyName context_presets -NotePropertyValue $presets -Force
            $target | Add-Member -NotePropertyName max_context -NotePropertyValue $row.max_context -Force
        }
        if ($id -eq 'flux2-klein' -and -not $target.details) {
            $target | Add-Member -NotePropertyName enabled -NotePropertyValue $true -Force
            $target | Add-Member -NotePropertyName details -NotePropertyValue $row.details -Force
        }
    }
    $zonos = $profileData | Where-Object id -EQ 'zonos3-mini' | Select-Object -First 1
    if ($zonos -and $zonos.title -eq 'Zonos3 Mini · Ginevra') { $zonos.title = 'Zonos3 Mini' }
    foreach ($row in $defaults | Where-Object tool_use) {
        $familyIds = @($row.id) + @($row.context_variants | Where-Object legacy | ForEach-Object id)
        $shippedWeight = $row.command[[array]::IndexOf($row.command, '--model') + 1]
        foreach ($target in $profileData | Where-Object id -in $familyIds) {
            if ($target.PSObject.Properties.Name -contains 'tool_use' -or
                $target.kind -ne 'llm' -or $target.command[0] -cne $row.command[0]) { continue }
            $modelFlag = [array]::IndexOf($target.command, '--model')
            if ($modelFlag -ge 0 -and $target.command[$modelFlag + 1] -ceq $shippedWeight) {
                $target | Add-Member -NotePropertyName tool_use -NotePropertyValue $true
            }
        }
    }
    foreach ($row in $defaults | Where-Object gpu_memory) {
        $target = $profileData | Where-Object id -eq $row.id | Select-Object -First 1
        if (-not $target -or ($target.PSObject.Properties.Name -contains 'gpu_memory')) { continue }
        $sameRecipe = $true
        foreach ($field in 'command','mode_args','assets','engine_config','context') {
            $installed = ConvertTo-Json -InputObject $target.$field -Depth 30 -Compress
            $shipped = ConvertTo-Json -InputObject $row.$field -Depth 30 -Compress
            if ($installed -cne $shipped) { $sameRecipe = $false; break }
        }
        if ($sameRecipe) { $target | Add-Member -NotePropertyName gpu_memory -NotePropertyValue $row.gpu_memory }
    }
    ConvertTo-Json -InputObject @($profileData) -Depth 40 | Set-Content -LiteralPath $mergedProfile -Encoding utf8
    Copy-Item -LiteralPath $profile -Destination (Join-Path $backup 'workstation.json')
} else {
    Copy-Item -LiteralPath $newProfile -Destination $mergedProfile
}

$checkArgs = '--check-config --home "{0}" --root "{1}" --profiles "{2}"' -f $HomePath,$ModelRoot,$mergedProfile
$check = Start-Process -FilePath $exe -ArgumentList $checkArgs -PassThru -Wait -WindowStyle Hidden
if ($check.ExitCode) { throw "The executable could not load the merged profiles ($($check.ExitCode))." }

foreach ($name in '.venv','Packages') {
    $original = Join-Path $HomePath $name
    $destination = Join-Path $sources $name
    if (-not (Test-Path -LiteralPath $original)) { continue }
    if (Test-Path -LiteralPath $destination) { throw "Two copies of $name exist. Resolve them before updating." }
    Assert-WithinHome $original
    Move-Item -LiteralPath $original -Destination $destination
}
foreach ($name in 'box','deploy','ui','playground','docs','examples','tests','entry.py','README.md','requirements.txt') {
    $original = Join-Path $HomePath $name
    if (-not (Test-Path -LiteralPath $original)) { continue }
    Assert-WithinHome $original
    Move-Item -LiteralPath $original -Destination (Join-Path $backup $name)
}
Expand-Archive -LiteralPath $SourceArchive -DestinationPath $sources -Force

$previous = Join-Path $backup 'InferenceBox'
$whisperWorker = Join-Path $ModelRoot 'Engines\WhisperX\whisperx_server.py'
$savedWorker = Join-Path $backup 'whisperx_server.py'
if (Test-Path -LiteralPath $whisperWorker -PathType Leaf) {
    Copy-Item -LiteralPath $whisperWorker -Destination $savedWorker
}
if (Test-Path -LiteralPath $active) {
    Assert-WithinHome $active
    # Keep read/execute grants for the service when swapping the delivery directory.
    Set-Acl -LiteralPath $bin -AclObject (Get-Acl -LiteralPath $active)
    $currentExe = Join-Path $active 'InferenceBox.exe'
    if (Test-Path -LiteralPath $currentExe -PathType Leaf) {
        Set-Acl -LiteralPath $exe -AclObject (Get-Acl -LiteralPath $currentExe)
    }
    Move-Item -LiteralPath $active -Destination $previous
}
try {
    Move-Item -LiteralPath $bin -Destination $active
    if ($ReleaseUrl -and $SourceRevision) {
        $exeHash = (Get-FileHash -LiteralPath (Join-Path $active 'InferenceBox.exe')).Hash
        Set-Content -LiteralPath (Join-Path $active 'SOURCE.txt') -Encoding UTF8 -Value @(
            $ReleaseUrl, "Git commit $SourceRevision", "InferenceBox.exe SHA-256 $exeHash"
        )
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $profile) | Out-Null
    Copy-Item -LiteralPath $mergedProfile -Destination $profile -Force
    if (Test-Path -LiteralPath $savedWorker -PathType Leaf) {
        Copy-Item -LiteralPath (Join-Path $sourceStage 'deploy\whisperx_server.py') -Destination $whisperWorker -Force
    }
} catch {
    if (Test-Path -LiteralPath $active) {
        Assert-WithinHome $active
        Move-Item -LiteralPath $active -Destination $bin
    }
    if (Test-Path -LiteralPath $previous) {
        Assert-WithinHome $previous
        Move-Item -LiteralPath $previous -Destination $active
    }
    $savedProfile = Join-Path $backup 'workstation.json'
    if (Test-Path -LiteralPath $savedProfile) { Copy-Item -LiteralPath $savedProfile -Destination $profile -Force }
    if (Test-Path -LiteralPath $savedWorker) { Copy-Item -LiteralPath $savedWorker -Destination $whisperWorker -Force }
    throw
}
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $ModelRoot 'Avvia Inference Box.lnk'))
$shortcut.TargetPath = Join-Path $active 'InferenceBox.exe'
$shortcut.WorkingDirectory = $HomePath
$shortcut.Arguments = '--home "{0}" --root "{1}"' -f $HomePath, $ModelRoot
$shortcut.Description = 'Avvia Inference Box'
$shortcut.Save()
"Delivery: $active"
"Sources: $sources"
"Backup: $backup"
