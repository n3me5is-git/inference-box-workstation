function Set-StrataProfiles($Profiles, $Defaults) {
    $rename = @{'qwen4-unsloth-strata' = 'qwen4-unsloth'}
    $removed = @('qwen4-ista-iq2s', 'qwen4-ista-iq2s-strata', 'qwen4-ista-iq3xxs-strata',
                 'qwen4-sc117-abliterated', 'qwen4-unsloth-iq3xxs-strata',
                 'qwen4-unsloth-loop2', 'qwen4-unsloth-loop-dynamic', 'qwen4-nanoplus-abliterated')
    $canonical = @($Profiles | Where-Object { $_.command -contains 'strata' } | ForEach-Object id)
    $converted = foreach ($row in $Profiles) {
        $id = $row.id
        if ($id -in $removed -or ($id -eq 'qwen4-unsloth' -and 'strata' -notin $row.command)) { continue }
        if ($id -in @('joey-1', 'elephant-1')) {
            $row.command = @($row.command | ForEach-Object { $_ -replace '/PrismML/systemone/', '/PrismML/runtime/' })
            $row.assets = @($row.assets | ForEach-Object { $_ -replace '/PrismML/systemone/', '/PrismML/runtime/' })
        }
        if ($rename.ContainsKey($id)) {
            $target = $rename[$id]
            if ($target -in $canonical) { continue }
            $row.id = $target
            $row.engine_config.model_name = $target
            $prefix = "$id-"
            foreach ($variant in $row.context_variants) {
                if ($variant.id.StartsWith($prefix, [StringComparison]::Ordinal)) {
                    $variant.id = "$target-" + $variant.id.Substring($prefix.Length)
                }
            }
        }
        $default = $Defaults | Where-Object id -eq $row.id | Select-Object -First 1
        if ($default -and $row.kind -eq 'embeddings' -and !$row.embedding_min_dimensions -and
            $default.embedding_min_dimensions -and $row.embedding_dimensions -eq $default.embedding_dimensions) {
            $row | Add-Member -NotePropertyName embedding_min_dimensions -NotePropertyValue $default.embedding_min_dimensions -Force
        }
        if ($default -and $row.title -eq 'Qwen4 35B Unsloth · Strata') {
            $row.title = $default.title
        }
        if ($default -and $row.id -in @('bonsai-24k', 'bonsai-9b')) {
            foreach ($recipe in @($row) + @($row.context_variants | Where-Object command)) {
                $model = [array]::IndexOf($recipe.command, '--model')
                $shipped = [array]::IndexOf($default.command, '--model')
                if ($model -lt 0 -or $shipped -lt 0 -or $recipe.command[0] -ne $default.command[0] -or
                    $recipe.command[$model + 1] -ne $default.command[$shipped + 1] -or
                    @($recipe.command | Where-Object { $_ -in @('--chat-template', '--chat-template-file') }).Count) { continue }
                foreach ($flag in '--reasoning-format', '--reasoning-effort-allow', '--reasoning-effort-fallback') {
                    $index = [array]::IndexOf($default.command, $flag)
                    if ($index -ge 0 -and $flag -notin $recipe.command) {
                        $recipe.command = @($recipe.command) + @($flag, $default.command[$index + 1])
                    }
                }
            }
        }
        $row
    }
    foreach ($row in $Defaults | Where-Object id -in @('elephant-1','joey-1','qwen4-unsloth','qwen4-atomicchat-xxs')) {
        if ($row.id -notin $converted.id) { $converted = @($converted) + @($row) }
    }
    $converted
}
