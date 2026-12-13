function Set-ModelTitles($Profiles, $Defaults) {
    $legacy = @{
        'elephant-1' = @('Elephant 1 9B', 'System One')
        'joey-1' = @('Joey 1 2B', 'System One')
        'embeddinggemma-2' = @('EmbeddingGemma 2 Q8', 'multimodale')
        'z-image-turbo' = @('Z-Image Turbo', 'poster')
        'z-image-turbo-dp4a' = @('Z-Image Turbo', 'DP4A')
    }
    foreach ($row in $Profiles) {
        if (-not $legacy.ContainsKey($row.id)) { continue }
        $default = $Defaults | Where-Object id -CEQ $row.id | Select-Object -First 1
        if (-not $default) { continue }
        $prefix, $suffix = $legacy[$row.id]
        # Older Windows PowerShell installs could decode the UTF-8 separator as Windows-1252.
        $pattern = '^{0} (?:\u00b7|[\u00c2\u00c3][^\x00-\x20]+) {1}$' -f [regex]::Escape($prefix), [regex]::Escape($suffix)
        if ($row.title -cmatch $pattern) { $row.title = $default.title }
    }
}
