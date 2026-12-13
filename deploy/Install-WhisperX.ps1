param(
    [Parameter(Mandatory)] [string] $ProductionRoot
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$engine = Join-Path $ProductionRoot 'Engines\WhisperX'
$model = Join-Path $ProductionRoot 'Models\STT\whisperx-large-v3'
New-Item -ItemType Directory -Force -Path $engine, $model | Out-Null
$sets = @(
    @{path=$model; repo='Systran/faster-whisper-large-v3'; revision='edaa852ec7e145841d8ffdb056a99866b5f0a478';
      files=@('config.json','preprocessor_config.json','tokenizer.json','vocabulary.json','model.bin')},
    @{path=(Join-Path $model 'alignment/en'); repo='facebook/wav2vec2-base-960h'; revision='22aad52d435eb6dbaf354bdad9b0da84ce7d6156';
      files=@('config.json','preprocessor_config.json','vocab.json','tokenizer_config.json','special_tokens_map.json','model.safetensors')},
    @{path=(Join-Path $model 'alignment/it'); repo='jonatasgrosman/wav2vec2-large-xlsr-53-italian'; revision='dab04a3e00d8326052f3fb22a6ff276b822f6131';
      files=@('config.json','preprocessor_config.json','vocab.json','special_tokens_map.json','pytorch_model.bin')}
)

foreach ($set in $sets) {
    $metadata = Invoke-RestMethod "https://huggingface.co/api/models/$($set.repo)/revision/$($set.revision)?blobs=true"
    New-Item -ItemType Directory -Force -Path $set.path | Out-Null
    $repo = "https://huggingface.co/$($set.repo)"
    $references = @("$repo/tree/$($set.revision)")
    foreach ($name in $set.files) {
        $asset = $metadata.siblings | Where-Object rfilename -CEQ $name | Select-Object -First 1
        if (!$asset) { throw "File not available: $($set.repo)/$name" }
        $target = Join-Path $set.path $name
        $url = "$repo/resolve/$($set.revision)/$name"
        $references += $url
        if ((Test-Path -LiteralPath $target) -and (Get-Item -LiteralPath $target).Length -eq $asset.size) {
            if (!$asset.lfs.sha256 -or (Get-FileHash -LiteralPath $target).Hash -ieq $asset.lfs.sha256) { continue }
        }
        & curl.exe -fLsS --retry 4 --continue-at - --output "$target.part" $url
        if ($LASTEXITCODE -or (Get-Item -LiteralPath "$target.part").Length -ne $asset.size) { throw "Incomplete download: $name" }
        if ($asset.lfs.sha256 -and (Get-FileHash -LiteralPath "$target.part").Hash -ine $asset.lfs.sha256) { throw "Hash mismatch: $name" }
        Move-Item -LiteralPath "$target.part" -Destination $target -Force
    }
    Set-Content -LiteralPath (Join-Path $set.path 'SOURCE.txt') -Encoding UTF8 -Value $references
}

$venv = Join-Path $engine 'runtime'
$python = Join-Path $venv 'Scripts\python.exe'
if (!(Test-Path -LiteralPath $python)) {
    & py -3.12 -m venv $venv
    if ($LASTEXITCODE) { throw 'Virtual environment creation failed' }
}
$cuda = @('torch==2.8.0+cu126','torchaudio==2.8.0+cu126','torchvision==0.23.0+cu126')
& $python -m pip install --no-cache-dir @cuda --index-url https://download.pytorch.org/whl/cu126
if ($LASTEXITCODE) { throw 'PyTorch CUDA provisioning failed' }
& $python -m pip install --no-cache-dir @cuda whisperx==3.8.6 ctranslate2==4.6.1 faster-whisper==1.2.1 av==15.1.0 'nltk>=3.9.4' fastapi uvicorn python-multipart
if ($LASTEXITCODE) { throw 'WhisperX installation failed' }
& $python -c "import sys,nltk; nltk.download('punkt_tab', quiet=True, raise_on_error=True, download_dir=sys.argv[1])" (Join-Path $engine 'nltk_data')
if ($LASTEXITCODE) { throw 'Sentence tokenizer installation failed' }
& $python -c "import torch, ctranslate2; assert 'int8_float32' in ctranslate2.get_supported_compute_types('cuda'); print(torch.version.cuda, torch.cuda.get_device_name(), torch.cuda.get_arch_list())"
if ($LASTEXITCODE) { throw 'CTranslate2 INT8 CUDA smoke test failed' }

Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'whisperx_server.py') -Destination $engine -Force
Set-Content -LiteralPath (Join-Path $engine 'SOURCE.txt') -Encoding UTF8 -Value @(
    'https://github.com/n3me5is-git/inference-box-workstation/releases/tag/v0.1.0-preview.56',
    'https://github.com/m-bain/whisperX',
    'https://github.com/SYSTRAN/faster-whisper/tree/v1.2.1',
    'https://github.com/OpenNMT/CTranslate2/tree/v4.6.1',
    'https://download.pytorch.org/whl/cu126',
    'https://github.com/nltk/nltk_data/tree/gh-pages/packages/tokenizers',
    'WhisperX 3.8.6, faster-whisper 1.2.1, CTranslate2 4.6.1, Torch 2.8.0+cu126'
)
