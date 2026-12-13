# Separazione e pulizia audio

I modelli audio sono elencati in `GET /v1/catalog?type=audio-separation`. Per ogni
modello il catalogo pubblica operazione, tracce, formato, frequenza di campionamento
e limite di durata. I checkpoint e le fonti risiedono in `Models\Audio`,
il runtime in `Engines\AudioSeparation`.

| Modello | Operazione | Tracce |
|---|---|---|
| `roformer-hyperace-v2` | `split-music` | `vocals`, `instrumental` |
| `mel-band-roformer-deux` | `split-music` | `vocals`, `instrumental` |
| `roformer-leap-instrumental` | `split-music` | `vocals`, `instrumental` |
| `mossformer2-se-48k` | `denoise` | `clean` |
| `mossformer2-ss-16k` | `split-speakers` | `speaker_1`, `speaker_2` |
| `roformer-denoiser` | `denoise` | `clean` |

## HTTP

`POST /v1/audio/separations` accetta multipart con `model`, `file` e i campi
facoltativi `stem`, `device` e `result_format`. I file possono essere WAV, FLAC o MP3
fino a 900 secondi.
L'upload multipart usa il limite configurato per le trascrizioni. Per le richieste
JSON e MCP vale il limite generale del corpo della richiesta.

```powershell
curl.exe -H "Authorization: Bearer local" -F "model=roformer-hyperace-v2" `
  -F "file=@canzone.flac" -F "result_format=files" http://WORKSTATION-PC:8780/v1/audio/separations
```

In alternativa, questo è il corpo JSON per lo stesso endpoint o per `POST /v1/native/inference`.

```json
{
  "model": "roformer-hyperace-v2",
  "operation": "split-music",
  "device": "gpu",
  "parameters": {"stem": "instrumental", "result_format": "files"},
  "attachments": {"audio": "data:audio/wav;base64,<BASE64>"}
}
```

La risposta HTTP 202 contiene l'ID del job. Usa `GET /v1/jobs/{id}` per ottenere
stato e progresso, `DELETE /v1/jobs/{id}` per annullarlo. Al completamento,
`result_format=files` pubblica un URL WAV in `result.files` per ogni traccia
(`GET /v1/artifacts/{id}/{stem}`). Il formato predefinito restituisce un WAV
per una singola traccia o uno ZIP per più tracce da `GET /v1/artifacts/{id}`.
I risultati scadono secondo il TTL degli
artefatti, gli input vengono rimossi quando il job termina. Usa lo stesso bearer
per tutte le operazioni. Le tracce di MossFormer2 SS identificano due uscite del
separatore. L'associazione tra uscita e persona può cambiare lungo un file.

## MCP

Nel server `/mcp/media`, chiama `help` con `{"tool":"separate_audio"}` per vedere
le capacità dei modelli consentiti dalla chiave. `separate_audio` accetta gli
stessi campi dell'esempio JSON e restituisce subito il job. Usa `job_wait`
e `job_result` per scaricarlo, o `job_cancel` per annullarlo. Con il formato
`files` puoi scegliere una singola traccia in `job_result` con `stem` e
chiederla inline con `inline: true` entro il limite MCP di 16 MiB.

## Runtime e installazione

Sulla workstation esegui `deploy/Install-AudioSeparation.ps1` da una copia dei sorgenti.
Lo script scarica le revisioni fissate e verifica l'hash SHA-256 dei pesi.
FFmpeg usa il runtime in `Engines`. RoFormer usa PyTorch CUDA 12.6, FP32,
batch 1 e overlap 2. HyperACE v2 richiede la variante dell'architettura
pubblicata con il checkpoint. Il worker usa FFmpeg per la decodifica, carica
un modello per job e rilascia GPU e memoria alla fine. MossFormer2 usa
AudioCPP compilato con `AUDIOCPP_MODELS=zonos3,voxcpm2,mossformer2` e
`CMAKE_CUDA_ARCHITECTURES=61`. Entrambi i runtime richiedono CUDA sulla workstation.
