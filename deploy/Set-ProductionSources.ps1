param(
    [Parameter(Mandatory)] [string] $Production,
    [string] $Manifest = (Join-Path $PSScriptRoot 'workstation-sources.json')
)
$ErrorActionPreference = 'Stop'
$encoding = New-Object Text.UTF8Encoding($false)
$sources = Get-Content -LiteralPath $Manifest -Encoding UTF8 -Raw | ConvertFrom-Json
foreach ($entry in $sources.PSObject.Properties) {
    $relative = $entry.Name.Replace('/', '\')
    $path = if ([IO.Path]::IsPathRooted($relative)) { $relative } else { Join-Path $Production $relative }
    if (![IO.Directory]::Exists($path)) { continue }
    $folder = Get-Item -LiteralPath $path
    if ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Expected a physical production directory, found a link at $path"
    }
    $note = Join-Path $folder.FullName 'SOURCE.txt'
    $contents = ($entry.Value -join [Environment]::NewLine) + [Environment]::NewLine
    [IO.File]::WriteAllText($note, $contents, $encoding)
    Write-Output $note
}
