param(
    [Parameter(Mandatory)] [string] $ProductionRoot,
    [string[]] $Models
)

$ErrorActionPreference = 'Stop'
$runtime = Join-Path $ProductionRoot 'Engines\AudioSeparation'
$models = Join-Path $ProductionRoot 'Models\Audio'
New-Item -ItemType Directory -Force -Path $runtime, $models | Out-Null

$sets = @(
    @{id='roformer-hyperace-v2'; repo='pcunwa/BS-Roformer-HyperACE'; revision='5b1f8283125d5e4a3614d0e3635a636e09c84059'; files=@('v2_voc/bs_roformer_voc_hyperacev2.ckpt','v2_voc/config.yaml')},
    @{id='mel-band-roformer-deux'; repo='becruily/mel-band-roformer-deux'; revision='aec2fffff2ee03d7c0cbde2593276b3172a64757'; files=@('becruily_deux.ckpt','config_deux_becruily.yaml')},
    @{id='roformer-leap-instrumental'; repo='pcunwa/BS-Roformer-Leap'; revision='4e47d6662ae82eaa8b4ac4329fe66099a843b48e'; files=@('bs_roformer_leap_inst.ckpt','bs_leap_inst_conf.yaml')},
    @{id='roformer-denoiser'; repo='oulianov/melband-roformer-denoise'; revision='c4c4308bc23b4274f68c902286a5b838be251a26'; files=@('denoise_mel_band_roformer_aufr33_sdr_27.9959.ckpt','model_mel_band_roformer_denoise.yaml')},
    @{id='mossformer2-se-48k'; repo='audio-cpp/audio.cpp-gguf'; revision='d10b30545a7488e023baf7e34833c26a431734d7'; files=@('MossFormer2-GGUF/mossformer2-se-48k-f32.gguf','MossFormer2-GGUF/LICENSE')},
    @{id='mossformer2-ss-16k'; repo='audio-cpp/audio.cpp-gguf'; revision='d10b30545a7488e023baf7e34833c26a431734d7'; files=@('MossFormer2-GGUF/mossformer2-ss-16k-f32.gguf','MossFormer2-GGUF/LICENSE')}
)

foreach ($set in $sets) {
    if ($Models -and $set.id -notin $Models) { continue }
    $folder = Join-Path $models $set.id
    New-Item -ItemType Directory -Force -Path $folder | Out-Null
    $source = "https://huggingface.co/$($set.repo)/tree/$($set.revision)"
    $metadata = Invoke-RestMethod -Uri "https://huggingface.co/api/models/$($set.repo)/revision/$($set.revision)?blobs=true"
    $references = @($source)
    foreach ($file in $set.files) {
        $asset = $metadata.siblings | Where-Object rfilename -CEQ $file | Select-Object -First 1
        if (!$asset -or (!$asset.lfs.sha256 -and !$asset.blobId)) { throw "No checksum for $file" }
        $url = "https://huggingface.co/$($set.repo)/resolve/$($set.revision)/$file"
        $path = Join-Path $folder (Split-Path -Leaf $file)
        $download = "$path.part"
        $references += $url
        if (Test-Path -LiteralPath $path) {
            if ($asset.lfs.sha256 -and (Get-FileHash -LiteralPath $path).Hash -ieq $asset.lfs.sha256) { continue }
            if (!$asset.lfs.sha256 -and (Get-Item -LiteralPath $path).Length -eq $asset.size) { continue }
        }
        & curl.exe -fL --retry 3 --silent --show-error --output $download $url
        if ($LASTEXITCODE -or (Get-Item -LiteralPath $download).Length -ne $asset.size) { throw "Incomplete download: $file" }
        if ($asset.lfs.sha256 -and (Get-FileHash -LiteralPath $download).Hash -ine $asset.lfs.sha256) {
            throw "Incorrect SHA-256: $file"
        }
        Move-Item -LiteralPath $download -Destination $path -Force
    }
    Set-Content -LiteralPath (Join-Path $folder 'SOURCE.txt') -Value $references -Encoding utf8
}

$python = Join-Path $runtime 'runtime\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python)) {
    & py -3.12 -m venv (Join-Path $runtime 'runtime')
    if ($LASTEXITCODE) { throw 'Virtual environment creation failed' }
}
$cudaWheels = @('torch==2.11.0+cu126', 'torchaudio==2.11.0+cu126', 'torchvision==0.26.0+cu126')
& $python -m pip install --no-cache-dir @cudaWheels --index-url https://download.pytorch.org/whl/cu126
if ($LASTEXITCODE) { throw 'PyTorch installation failed' }
& $python -m pip install --no-cache-dir @cudaWheels audio-separator==0.47.0 librosa==0.11.0 audioread onnxruntime
if ($LASTEXITCODE) { throw 'Audio Separator installation failed' }
& $python -c "import torch; print(torch.__version__, torch.cuda.get_device_name(), torch.cuda.get_arch_list(), (torch.ones(1, device='cuda')+1).item())"
if ($LASTEXITCODE) { throw 'CUDA smoke test failed' }
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'audio_separation_worker.py') -Destination $runtime -Force
$hyperaceUrl = 'https://huggingface.co/pcunwa/BS-Roformer-HyperACE/resolve/76d35e479166ceb7dc07a457a37760de4f7091c1/v2_voc/bs_roformer.py'
$architecture = Join-Path $runtime 'hyperace_architecture.py'
$architectureHash = '48571E20D70EA8F245CFFC6AFBFA279F62042E7BA16FBAA3FE43DD2CBC25E1DB'
if (!(Test-Path -LiteralPath $architecture) -or (Get-FileHash -LiteralPath $architecture).Hash -ne $architectureHash) {
    & curl.exe -fL --retry 3 --silent --show-error --output "$architecture.part" $hyperaceUrl
    if ($LASTEXITCODE -or (Get-FileHash -LiteralPath "$architecture.part").Hash -ne $architectureHash) {
        throw 'HyperACE architecture download failed its SHA-256 check'
    }
    Move-Item -LiteralPath "$architecture.part" -Destination $architecture -Force
}
Set-Content -LiteralPath (Join-Path $runtime 'SOURCE.txt') -Value @(
    'https://github.com/n3me5is-git/inference-box-workstation/blob/main/deploy/audio_separation_worker.py',
    ('Worker SHA-256 ' + (Get-FileHash -LiteralPath (Join-Path $runtime 'audio_separation_worker.py')).Hash.ToLowerInvariant()),
    'https://github.com/nomadkaraoke/python-audio-separator/tree/v0.47.0',
    'https://download.pytorch.org/whl/cu126',
    $hyperaceUrl
) -Encoding utf8
