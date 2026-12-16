#requires -Version 7.2
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)] [ValidateSet('Prepare','Install','Update')] [string] $Mode,
    [string] $Root = (Join-Path $env:LOCALAPPDATA 'Inference Box'),
    [string] $DataRoot,
    [string] $FastRoot,
    [string[]] $Models,
    [string[]] $DisableModels,
    [ValidateSet('ffmpeg','cloudflared')] [string[]] $Components,
    [ValidatePattern('^v\d+\.\d+\.\d+(-[a-zA-Z0-9.]+)?$')] [string] $Release,
    [ValidatePattern('^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$')] [string] $Repository = 'n3me5is-git/inference-box-workstation',
    [string] $Manifest = (Join-Path $PSScriptRoot 'pascal-catalog.json'),
    [switch] $PascalDefaults,
    [switch] $List,
    [switch] $Plan
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$catalog = Get-Content -LiteralPath $Manifest -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
$profiles = @(Get-Content -LiteralPath (Join-Path $PSScriptRoot '../profiles/workstation.json') -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable)
if ($List) {
    foreach ($profile in $profiles) {
        $recipe = $catalog.models[$profile.id]
        [pscustomobject]@{
            Model = $profile.id
            Name = $profile.title
            Provisioning = if (!$recipe.Contains('manual')) { 'Download' }
                           elseif ($recipe.engines -or $recipe.bundles) { 'Partial' }
                           else { 'Manual' }
            Notes = $recipe.manual
        }
    }
    return
}
if ($Mode -eq 'Prepare' -and ($Release -or $DisableModels)) {
    throw 'Prepare accepts model and component downloads. Use Install or Update for release and profile changes.'
}

$Root = [IO.Path]::GetFullPath($Root)
$DataRoot = if ($DataRoot) { [IO.Path]::GetFullPath($DataRoot) } else { $Root }
$FastRoot = if ($FastRoot) { [IO.Path]::GetFullPath($FastRoot) } else { $Root }
$localHome = Join-Path $Root 'Orchestrator Server'
$physicalHome = Join-Path $DataRoot 'Orchestrator Server'
$selectionFile = Join-Path $physicalHome 'managed-install.json'
$installed = if (Test-Path -LiteralPath $selectionFile -PathType Leaf) {
    Get-Content -LiteralPath $selectionFile -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
} else { @{} }
if ($installed.Count -and ($installed.root -ine $Root -or $installed.fast_root -ine $FastRoot)) {
    throw 'Use the same -Root, -DataRoot and -FastRoot as the original installation.'
}
$enable = @($Models | Where-Object { $_ })
$disable = @($DisableModels | Where-Object { $_ })
foreach ($id in ($enable + $disable)) {
    if (!$catalog.models.Contains($id)) { throw "Unknown model ID: $id. Use -List." }
    if ($id -in $enable -and $id -in $disable) { throw "Conflicting model selection: $id" }
}
$selected = @((@($installed.models) + $enable) | Where-Object { $_ -and $_ -notin $disable } | Sort-Object -Unique)
$extras = @((@($installed.components) + @($Components)) | Where-Object { $_ } | Sort-Object -Unique)
$wanted = @(if ($Mode -eq 'Prepare') { $enable } else { $selected })
$engineIds = @((@($extras) + @($wanted | ForEach-Object { $catalog.models[$_].engines })) |
    Where-Object { $_ } | Sort-Object -Unique)
if (!$Release -and $Mode -eq 'Update') { $Release = $installed.release }
if ($Mode -ne 'Prepare' -and !$Release) { throw 'Specify a release tag, for example -Release v0.1.0-preview.56.' }
if ($Mode -eq 'Update' -and !$installed.Count) { throw 'Use Install for the initial managed installation.' }
if ($Mode -eq 'Install' -and $installed.Count) { throw 'Use Update for an existing managed installation.' }
if (!$installed.Count -and (Test-Path -LiteralPath (Join-Path $physicalHome 'InferenceBox/InferenceBox.exe'))) {
    throw 'This is an existing unmanaged installation. Choose a new root.'
}
$planRecord = [ordered]@{
    mode = $Mode; root = $Root; data_root = $DataRoot; fast_root = $FastRoot
    release = $Release; models = $wanted; engines = $engineIds; disable = $disable
    manual = @($wanted | Where-Object { $catalog.models[$_].Contains('manual') })
    local_conversion = @($wanted | Where-Object { $catalog.models[$_].script -eq 'strata' })
}
$preset = @{
    idle_seconds=600; gpu_resident_limit=2; gpu_reserve_mib=300
    ram_reserve_mib=1024; queue_limit=32; stt_request_limit_mib=512
}
if ($PascalDefaults -and $Mode -eq 'Install') { $planRecord.settings_defaults = $preset }
if ($Plan -or -not $PSCmdlet.ShouldProcess($Root, "$Mode Inference Box")) {
    [pscustomobject]$planRecord
    return
}

function New-Folder([string] $Path) {
    if (!(Test-Path -LiteralPath $Path -PathType Container)) {
        [void][IO.Directory]::CreateDirectory($Path)
    }
}

function Set-DirectoryView([string] $Path, [string] $Target) {
    New-Folder $Target
    if ($Path -ieq $Target) { return }
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($item) {
        if ($item.LinkType -ne 'Junction' -or [IO.Path]::GetFullPath([string]$item.Target) -ine $Target) {
            throw "Existing path at $Path does not point to $Target."
        }
        return
    }
    New-Folder (Split-Path -Parent $Path)
    New-Item -ItemType Junction -Path $Path -Target $Target | Out-Null
}

function Write-JsonFile([string] $Path, $Value) {
    $temporary = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    try {
        ConvertTo-Json -InputObject $Value -Depth 50 | Set-Content -LiteralPath $temporary -Encoding utf8NoBOM
        [IO.File]::Move($temporary, $Path, $true)
    } finally { Remove-Item -LiteralPath $temporary -ErrorAction SilentlyContinue }
}

function Get-VerifiedFile([string] $Url, [string] $Path, [string] $Hash, [long] $Size = 0) {
    if ($Hash -notmatch '^[a-fA-F0-9]{64}$' -and $Size -le 0) { throw "Missing verification metadata for $Url." }
    $uri = [uri]$Url
    if (!$uri.IsAbsoluteUri -or $uri.Scheme -cne 'https' -or $uri.UserInfo) { throw "Expected an HTTPS source: $Url" }
    if (Test-Path -LiteralPath $Path -PathType Leaf) {
        if (($Hash -and (Get-FileHash -LiteralPath $Path).Hash -ieq $Hash) -or
            (!$Hash -and (Get-Item -LiteralPath $Path).Length -eq $Size)) { return }
    }
    New-Folder (Split-Path -Parent $Path)
    & curl.exe -fLsS --retry 3 --proto '=https' --proto-redir '=https' --output "$Path.part" $Url
    if ($LASTEXITCODE) { throw "Download failed: $Url" }
    if (($Size -gt 0 -and (Get-Item -LiteralPath "$Path.part").Length -ne $Size) -or
        ($Hash -and (Get-FileHash -LiteralPath "$Path.part").Hash -ine $Hash)) {
        throw "Downloaded file failed verification: $Url"
    }
    [IO.File]::Move("$Path.part", $Path, $true)
}

function Get-RelativePath([string] $Parent, [string] $Relative) {
    $child = [IO.Path]::GetFullPath((Join-Path $Parent $Relative))
    if (!$child.StartsWith("$Parent\", [StringComparison]::OrdinalIgnoreCase)) { throw "Path outside package: $Relative" }
    return $child
}

function Install-Engine([string] $Id, $Recipe, [string] $Scratch) {
    $destination = Get-RelativePath (Join-Path $DataRoot 'Engines') $Recipe.path
    $marker = Join-Path $destination 'SOURCE.txt'
    $references = @()
    foreach ($package in $Recipe.packages) {
        $references += @($package.url, "SHA-256 $($package.sha256)")
    }
    if ((Test-Path -LiteralPath $marker) -and (@(Compare-Object @(Get-Content -LiteralPath $marker) $references -SyncWindow 0).Count -eq 0) -and
        !($Recipe.verify | Where-Object { !(Test-Path -LiteralPath (Get-RelativePath $destination $_) -PathType Leaf) })) {
        return
    }
    $assembly = Join-Path $Scratch ([guid]::NewGuid().ToString('N'))
    New-Folder $assembly
    foreach ($package in $Recipe.packages) {
        if ($package.file) {
            Get-VerifiedFile $package.url (Get-RelativePath $assembly $package.file) $package.sha256
            continue
        }
        $archive = Join-Path $Scratch "$([guid]::NewGuid().ToString('N')).zip"
        $unpacked = [IO.Path]::ChangeExtension($archive, 'expanded')
        Get-VerifiedFile $package.url $archive $package.sha256
        Expand-Archive -LiteralPath $archive -DestinationPath $unpacked
        $entries = @(Get-ChildItem -LiteralPath $unpacked -Recurse -File | Where-Object Name -CEQ $package.entry)
        if ($entries.Count -ne 1) { throw "Package for $Id must contain exactly one $($package.entry)." }
        $payload = $entries[0].Directory.FullName
        for ($i = 0; $i -lt [int]$package.up; $i++) { $payload = Split-Path -Parent $payload }
        if ($payload -ne $unpacked -and !$payload.StartsWith("$unpacked\", [StringComparison]::OrdinalIgnoreCase)) {
            throw "Package for $Id has the wrong directory structure."
        }
        $target = if ($package.to -eq '.') { $assembly } else { Get-RelativePath $assembly $package.to }
        New-Folder $target
        Get-ChildItem -LiteralPath $payload -Force | Copy-Item -Destination $target -Recurse -Force
    }
    foreach ($required in $Recipe.verify) {
        if (!(Test-Path -LiteralPath (Get-RelativePath $assembly $required) -PathType Leaf)) {
            throw "Missing runtime file for ${Id}: $required."
        }
    }
    Set-Content -LiteralPath (Join-Path $assembly 'SOURCE.txt') -Value $references -Encoding utf8
    $existing = Get-Item -LiteralPath $destination -Force -ErrorAction SilentlyContinue
    $backupEngine = Join-Path $Scratch ([guid]::NewGuid().ToString('N'))
    if ($existing) {
        if (!$existing.PSIsContainer -or $existing.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
            throw "Unexpected engine directory: $destination"
        }
        [IO.Directory]::Move($destination, $backupEngine)
    }
    try { [IO.Directory]::Move($assembly, $destination) }
    catch {
        if ($existing) { [IO.Directory]::Move($backupEngine, $destination) }
        throw
    }
}

$expandedRoot = @{
    '{models}' = (Join-Path $Root 'Models')
    '{engines}' = (Join-Path $Root 'Engines')
    '{box}' = $localHome
}
function Get-ProfilePath([string] $Path) {
    foreach ($prefix in $expandedRoot.Keys) {
        if ($Path.StartsWith("$prefix/")) { return Get-RelativePath $expandedRoot[$prefix] $Path.Substring($prefix.Length + 1) }
    }
    throw "Unsupported asset path in profile: $Path"
}

function Initialize-StrataPacks([string[]] $Ids, [string] $Scratch) {
    $needed = @()
    foreach ($id in $Ids) {
        $family = Join-Path $Root "Models/LLM/$id"
        $trunk = Join-Path $family 'strata/trunk40.gguf'
        $pack = Join-Path $family 'strata/pack'
        if ((Test-Path -LiteralPath $trunk -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $pack 'index.txt') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $pack 'dense.bin') -PathType Leaf)) { continue }
        $needed += $id
    }
    if (!$needed) { return }
    $source = $catalog.strata_pack_source
    $archive = Join-Path $Scratch 'strata-tools.zip'
    $directory = Join-Path $Scratch 'strata-tools'
    Get-VerifiedFile $source.url $archive $source.sha256
    Expand-Archive -LiteralPath $archive -DestinationPath $directory
    $rootSource = @(Get-ChildItem -LiteralPath $directory -Directory)
    if ($rootSource.Count -ne 1) { throw 'Unexpected Strata tools archive layout.' }
    $tools = Join-Path $rootSource[0].FullName 'terminal/tools'
    $venv = Join-Path $Scratch 'strata-python'
    & py -3.12 -m venv $venv
    if ($LASTEXITCODE) { throw 'Install Python 3.12 to generate the local Strata packs.' }
    $python = Join-Path $venv 'Scripts/python.exe'
    & $python -m pip install --no-cache-dir 'numpy==2.2.6'
    if ($LASTEXITCODE) { throw 'Unable to install the Strata converter dependencies.' }
    foreach ($id in $needed) {
        $family = Join-Path $Root "Models/LLM/$id"
        $shards = @($catalog.bundles[$id].files.Values | Where-Object { $_ -like '*-00001-of-00002.gguf' })
        if ($shards.Count -ne 1) { throw "Expected one first GGUF shard for $id." }
        $folder = Join-Path $family 'strata'
        $trunk = Join-Path $folder 'trunk40.gguf'
        $pack = Join-Path $folder 'pack'
        New-Folder $folder
        if (!(Test-Path -LiteralPath $trunk -PathType Leaf)) {
            $temporary = Join-Path $folder 'trunk40.download.gguf'
            & $python (Join-Path $tools 'qwen4_split_gguf.py') --gguf (Join-Path $family $shards[0]) --out $temporary
            if ($LASTEXITCODE -or !(Test-Path -LiteralPath $temporary -PathType Leaf)) { throw "Strata trunk conversion failed for $id." }
            [IO.File]::Move($temporary, $trunk, $false)
        }
        & $python (Join-Path $tools 'iq_pack.py') --gguf $trunk --out $pack --compat-bf16
        if ($LASTEXITCODE) { throw "Strata expert pack conversion failed for $id." }
        Set-Content -LiteralPath (Join-Path $folder 'SOURCE.txt') -Value @(
            $source.url, "SHA-256 $($source.sha256)", "Source shard: $($shards[0])"
        ) -Encoding utf8
    }
}

$exe = Join-Path $physicalHome 'InferenceBox/InferenceBox.exe'
if (Get-Process -Name InferenceBox -ErrorAction SilentlyContinue | Where-Object { $_.Path -ieq $exe -or $_.Path -ieq (Join-Path $localHome 'InferenceBox/InferenceBox.exe') }) {
    throw 'Exit Inference Box from the tray before changing this installation.'
}
New-Folder $Root
New-Folder $DataRoot
Set-DirectoryView (Join-Path $Root 'Engines') (Join-Path $DataRoot 'Engines')
Set-DirectoryView $localHome $physicalHome
New-Folder (Join-Path $Root 'Models')
foreach ($group in 'Audio','Decision','Embeddings','Image','Music','OCR','STT','TTS') {
    Set-DirectoryView (Join-Path $Root "Models/$group") (Join-Path $DataRoot "Models/$group")
}
foreach ($profile in $profiles) {
    foreach ($asset in $profile.assets) {
        if ($asset -match '^\{models\}/LLM/([^/]+)/') {
            $family = $Matches[1]
            $physical = if ($family -like 'qwen4-*') { $FastRoot } else { $DataRoot }
            Set-DirectoryView (Join-Path $Root "Models/LLM/$family") (Join-Path $physical "Models/LLM/$family")
        }
    }
}
$scratch = Join-Path $physicalHome ('.install-' + [guid]::NewGuid().ToString('N'))
New-Folder $scratch
try {
    foreach ($id in $engineIds) { Install-Engine $id $catalog.engines[$id] $scratch }
    $separation = @($wanted | Where-Object { $catalog.models[$_].script -eq 'audio' })
    if ($separation) { & (Join-Path $PSScriptRoot 'Install-AudioSeparation.ps1') -ProductionRoot $Root -Models $separation }
    if ($wanted -contains 'whisperx-large-v3') {
        & (Join-Path $PSScriptRoot 'Install-WhisperX.ps1') -ProductionRoot $Root
    }
    $bundles = @($wanted | ForEach-Object { $catalog.models[$_].bundles } | Where-Object { $_ } | Sort-Object -Unique)
    $sources = @{}
    foreach ($id in $bundles) {
        $bundle = $catalog.bundles[$id]
        $bundleRoot = if ($bundle.root -eq 'Engines') { 'Engines' } else { 'Models' }
        $destination = Get-RelativePath (Join-Path $Root $bundleRoot) $bundle.path
        $base = "https://huggingface.co/$($bundle.repo)"
        $metadata = Invoke-RestMethod -Uri "https://huggingface.co/api/models/$($bundle.repo)/revision/$($bundle.revision)?blobs=true" -TimeoutSec 30
        $references = @("$base/tree/$($bundle.revision)")
        foreach ($file in $bundle.files.GetEnumerator()) {
            $asset = $metadata.siblings | Where-Object rfilename -CEQ $file.Key | Select-Object -First 1
            if (!$asset) { throw "Can't locate $($bundle.repo)/$($file.Key) at the pinned revision." }
            $urlPath = ($file.Key.Split('/') | ForEach-Object { [uri]::EscapeDataString($_) }) -join '/'
            $url = "$base/resolve/$($bundle.revision)/$urlPath"
            Get-VerifiedFile $url (Get-RelativePath $destination $file.Value) $asset.lfs.sha256 $asset.size
            $references += $url
        }
        $sources[$destination] = @($sources[$destination] + $references)
    }
    $staticDownloads = @{}
    foreach ($id in $wanted) {
        foreach ($asset in $catalog.models[$id].downloads) {
            $sourceRoot = if ($asset.root -eq 'Engines') { 'Engines' } else { 'Models' }
            $target = Get-RelativePath (Join-Path $Root $sourceRoot) $asset.to
            if ($staticDownloads[$target] -eq $asset.sha256) { continue }
            Get-VerifiedFile $asset.url $target $asset.sha256 $asset.size
            $staticDownloads[$target] = $asset.sha256
            $directory = Split-Path -Parent $target
            $sources[$directory] = @($sources[$directory] + $asset.url + "SHA-256 $($asset.sha256)")
            if ($asset.index) {
                $index = Get-RelativePath (Join-Path $Root 'Models/Music/runtime-index') $asset.index
                New-Folder (Split-Path -Parent $index)
                if (!(Test-Path -LiteralPath $index -PathType Leaf)) {
                    New-Item -ItemType HardLink -Path $index -Target $target | Out-Null
                }
            }
        }
        foreach ($resource in $catalog.models[$id].resources) {
            $source = Get-RelativePath (Join-Path (Split-Path -Parent $PSScriptRoot) 'resources') $resource.file
            if ((Get-FileHash -LiteralPath $source).Hash -ine $resource.sha256) { throw "Resource hash mismatch for $id." }
            $destination = Get-RelativePath (Join-Path $Root 'Models') $resource.to
            if (!(Test-Path -LiteralPath $destination -PathType Leaf)) {
                New-Folder (Split-Path -Parent $destination)
                Copy-Item -LiteralPath $source -Destination $destination
            }
        }
    }
    foreach ($directory in $sources.Keys) {
        Set-Content -LiteralPath (Join-Path $directory 'SOURCE.txt') -Value $sources[$directory] -Encoding utf8
    }
    $strata = @($wanted | Where-Object { $catalog.models[$_].script -eq 'strata' })
    Initialize-StrataPacks $strata $scratch
    foreach ($row in $profiles | Where-Object id -in $strata) {
        $original = $row.engine_config.vision.mmproj
        if (!(Test-Path -LiteralPath (Get-ProfilePath $original) -PathType Leaf)) {
            $projector = '{models}/LLM/qwen4-unsloth/mmproj-BF16.gguf'
            $row.assets = @($row.assets | ForEach-Object { if ($_ -eq $original) { $projector } else { $_ } })
            $row.engine_config.vision.mmproj = $projector
        }
    }
    foreach ($profile in $profiles | Where-Object id -in $wanted) {
        $recipe = $catalog.models[$profile.id]
        $missing = @($profile.assets | ForEach-Object { Get-ProfilePath $_ } | Where-Object { !(Test-Path -LiteralPath $_ -PathType Leaf) })
        if ($missing) {
            $message = "Missing assets for $($profile.id). $($recipe.manual)`n$($missing -join "`n")"
            if ($Mode -eq 'Prepare' -and $recipe.Contains('manual')) {
                Write-Warning $message
            } else { throw $message }
        }
    }
    if ($Mode -eq 'Prepare') { return }
    $releaseUrl = "https://github.com/$Repository/releases/download/$Release"
    $checksumFile = Join-Path $scratch 'SHA256SUMS.txt'
    $binaryZip = Join-Path $scratch 'InferenceBox-Windows-x64.zip'
    $binaryDirectory = Join-Path $scratch 'delivery'
    $sourceUrl = "https://github.com/$Repository/releases/tag/$Release"
    $downloadBinary = $Release -cne $installed.release -or !(Test-Path -LiteralPath $exe -PathType Leaf)
    if ($downloadBinary) {
        & curl.exe -fLsS --retry 3 --proto '=https' --proto-redir '=https' --output $checksumFile "$releaseUrl/SHA256SUMS.txt"
        if ($LASTEXITCODE) { throw "Checksums unavailable for $sourceUrl." }
        $hashes = @(Get-Content -LiteralPath $checksumFile | Where-Object { $_ -match '^[a-fA-F0-9]{64}\s+InferenceBox-Windows-x64\.zip$' })
        if ($hashes.Count -ne 1) { throw 'The release must include exactly one Windows package checksum.' }
        Get-VerifiedFile "$releaseUrl/InferenceBox-Windows-x64.zip" $binaryZip $hashes[0].Substring(0, 64)
        Expand-Archive -LiteralPath $binaryZip -DestinationPath $binaryDirectory
    }
    $profileDir = Join-Path $physicalHome 'profiles'
    $profileFile = Join-Path $profileDir 'workstation.json'
    New-Folder $profileDir
    $currentProfiles = if (Test-Path -LiteralPath $profileFile -PathType Leaf) {
        @(Get-Content -LiteralPath $profileFile -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable)
    } else { @() }
    $previousDefaults = @($installed.profile_defaults | Where-Object { $_ })
    $merged = [ordered]@{}
    foreach ($row in $currentProfiles) { $merged[$row.id] = $row }
    foreach ($row in $profiles) {
        $previous = $previousDefaults | Where-Object id -CEQ $row.id | Select-Object -First 1
        $local = $merged[$row.id]
        $unmodified = $previous -and $local -and
            ((ConvertTo-Json -InputObject $previous -Depth 50 -Compress) -ceq (ConvertTo-Json -InputObject $local -Depth 50 -Compress))
        if (!$local -or $unmodified) { $merged[$row.id] = $row.Clone() }
        if (!$installed.Count -or $row.id -in ($enable + $disable) -or !$local -or $unmodified) {
            $merged[$row.id].enabled = $row.id -in $selected
        }
    }
    $candidate = Join-Path $scratch 'workstation.json'
    Write-JsonFile $candidate @($merged.Values)
    $candidateExe = if ($downloadBinary) { Join-Path $binaryDirectory 'InferenceBox.exe' } else { $exe }
    if (!(Test-Path -LiteralPath $candidateExe -PathType Leaf)) { throw 'The release has no InferenceBox.exe.' }
    $argsCheck = '--check-config --home "{0}" --root "{1}" --profiles "{2}"' -f $physicalHome, $Root, $candidate
    $check = Start-Process -FilePath $candidateExe -ArgumentList $argsCheck -WindowStyle Hidden -PassThru -Wait
    if ($check.ExitCode) { throw "Configuration check failed ($($check.ExitCode))." }
    $settingsFile = Join-Path $physicalHome 'state/settings.json'
    $settings = $null
    if ($PascalDefaults -and $Mode -eq 'Install' -and !(Test-Path -LiteralPath $settingsFile)) {
        $settings = $preset
    } elseif ((Test-Path -LiteralPath $settingsFile -PathType Leaf) -and ($enable -or $disable)) {
        $settings = Get-Content -LiteralPath $settingsFile -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
        foreach ($id in ($enable + $disable)) {
            if ($settings.model_overrides -and $settings.model_overrides[$id]) {
                $settings.model_overrides[$id].Remove('enabled') | Out-Null
            }
        }
    }
    $activeShortcut = Join-Path $Root 'Inference Box.lnk'
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($activeShortcut)
    $shortcut.TargetPath = $exe
    $shortcut.WorkingDirectory = $physicalHome
    $shortcut.Arguments = '--home "{0}" --root "{1}" --profiles "{2}"' -f $physicalHome, $Root, $profileFile
    $shortcut.Description = 'Start Inference Box'
    $baseline = foreach ($row in $profiles) {
        $copy = $row.Clone()
        $old = $previousDefaults | Where-Object id -CEQ $row.id | Select-Object -First 1
        $copy.enabled = if (!$installed.Count -or $row.id -in ($enable + $disable) -or !$old) { $row.id -in $selected } else { $old.enabled }
        $copy
    }
    $newSelection = @{
        root = $Root; fast_root = $FastRoot; release = $Release; models = $selected; components = $extras
        profile_defaults = @($baseline)
    }
    $exeSource = Join-Path (Split-Path -Parent $exe) 'SOURCE.txt'
    $filesToRestore = @($profileFile, $selectionFile, $activeShortcut)
    if ($settings) { $filesToRestore += $settingsFile }
    if ($downloadBinary) { $filesToRestore += @($exe, $exeSource) }
    $backup = @{}
    foreach ($path in $filesToRestore) {
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            $backup[$path] = Join-Path $scratch ([guid]::NewGuid().ToString('N'))
            Copy-Item -LiteralPath $path -Destination $backup[$path]
        }
    }
    try {
        if ($downloadBinary) {
            New-Folder (Split-Path -Parent $exe)
            if (Test-Path -LiteralPath $exe -PathType Leaf) {
                Set-Acl -LiteralPath $candidateExe -AclObject (Get-Acl -LiteralPath $exe)
            }
            [IO.File]::Move($candidateExe, $exe, $true)
            Set-Content -LiteralPath $exeSource -Encoding utf8 -Value @(
                $sourceUrl, "InferenceBox.exe SHA-256 $((Get-FileHash -LiteralPath $exe).Hash)"
            )
        }
        [IO.File]::Move($candidate, $profileFile, $true)
        if ($settings) {
            New-Folder (Split-Path -Parent $settingsFile)
            Write-JsonFile $settingsFile $settings
        }
        $shortcut.Save()
        Write-JsonFile $selectionFile $newSelection
    } catch {
        foreach ($path in $filesToRestore) {
            if ($backup[$path]) {
                Copy-Item -LiteralPath $backup[$path] -Destination $path -Force
            } elseif (Test-Path -LiteralPath $path -PathType Leaf) {
                Remove-Item -LiteralPath $path
            }
        }
        throw
    }
} finally {
    $stage = Get-Item -LiteralPath $scratch -Force -ErrorAction SilentlyContinue
    if ($stage -and $stage.FullName.StartsWith("$physicalHome\.install-", [StringComparison]::OrdinalIgnoreCase) -and
        !$stage.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $stage.FullName -Recurse -Force
    }
}
