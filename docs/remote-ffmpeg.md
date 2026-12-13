# FFmpeg remoto

Nell’app che chiama FFmpeg, indica il percorso di `remote_ffmpeg.exe`. Tieni `ffmpeg-local.exe` nella stessa cartella. I percorsi di input e output sono relativi al computer del client.

## Configurazione

Nel file `state/settings.json` di Inference Box, imposta `ffmpeg_bridge` su `true`. Il percorso di default è `Engines/FFmpeg/runtime/ffmpeg.exe`. Il campo `ffmpeg_binary` accetta un percorso assoluto alternativo sul server. L’endpoint WebSocket è `/v1/ffmpeg` e usa le autorizzazioni per chiave di Inference Box. Per HTTPS il proxy deve inoltrare l’upgrade WebSocket.

Accanto agli eseguibili puoi salvare un file `remote_ffmpeg.json`:

```json
{"url":"http://192.168.1.50:8780","token":"local"}
```

Le variabili `REMOTE_FFMPEG_URL` e `REMOTE_FFMPEG_TOKEN` prevalgono sul file. Usa `REMOTE_FFMPEG_LOCAL` per specificare un altro eseguibile locale e `REMOTE_FFMPEG_TRACE=1` per vedere dove viene eseguito il comando. Un eseguibile dal PATH è l’ultima scelta. `REMOTE_FFMPEG_REQUIRE_REMOTE=1` segnala con errore i comandi che richiedono l’esecuzione interamente in locale.

```powershell
& .\remote_ffmpeg.exe -y -ss 00:01:30 -i .\video.mp4 -t 10 -c:v h264_nvenc -c:a aac -progress pipe:1 -movflags +faststart .\clip.mp4
```

## Esecuzione del lavoro

| Operazione | Dove viene eseguita |
| --- | --- |
| Seek, demux e decodifica di un file compatibile | Sul worker, con richieste Range al client |
| Comandi compatibili con più ingressi e uscite, stdin, mappe, filtri CPU o CUDA, codifica | Sul worker, fino a quattro ingressi e quattro uscite per job |
| Finalizzazione di contenitori seekable e segmentazione HLS/DASH | Sul client, in copia diretta dei flussi codificati sul worker |
| Chiamate che dipendono da dispositivi, URL esterni, script, filtri che aprono file, o opzioni fuori dal protocollo | FFmpeg locale riceve gli argomenti originali |

Gli input file vengono serviti a FFmpeg via HTTP su loopback, usando fino a 16 MiB complessivi di cache RAM per job. I flussi in uscita viaggiano durante l’elaborazione. Una transcodifica integrale può richiedere tutti i byte necessari alla decodifica. Il worker evita di salvare su disco i file del job. In caso di timeout, disconnessione o pausa, il processo e la cache vengono liberati.

Il client preserva stdout, stderr e il codice di uscita. Dopo l’avvio sul worker, un errore remoto viene restituito all’app senza rieseguire il job. Alcuni metadati o timestamp possono variare con la finalizzazione locale di flussi frammentati.

Sulla workstation il riferimento è FFmpeg 9.1 con header NVENC 13.0. H.264 e HEVC usano `h264_nvenc` e `hevc_nvenc`. [Build Windows NVENC 13.0](https://github.com/buzlet/ffmpeg-nvenc-legacy/releases/tag/v9.1-nv13.0-r1)

## FFmpeg con upload e job

Usa questo flusso quando vuoi caricare il sorgente una volta e raccogliere i
file generati con richieste HTTP separate. Usa lo stesso FFmpeg della modalità
bidirezionale e accoda l'esecuzione insieme alle inferenze sulla workstation.
La chiave API deve consentire `/v1/ffmpeg/jobs`. Per chiamare i tool occorre anche
il permesso per `/mcp/media`.

| Richiesta | Risultato |
| --- | --- |
| `GET /v1/ffmpeg/uploads` | Limite cumulativo degli input e dimensione massima di ogni blocco |
| `POST /v1/ffmpeg/uploads` | Crea un upload con `format` e `size` in byte |
| `PUT /v1/ffmpeg/uploads/{id}?offset=0` | Carica il blocco binario e restituisce il prossimo offset |
| `GET /v1/ffmpeg/uploads/{id}` | Legge offset, stato e scadenza anche dopo una disconnessione |
| `DELETE /v1/ffmpeg/uploads/{id}` | Elimina un upload che non è stato accodato |
| `POST /v1/ffmpeg/jobs` | Consuma gli upload completi e restituisce subito l'ID del job |
| `GET /v1/ffmpeg/jobs/{id}` | Mostra coda, avanzamento FFmpeg ed elenco degli asset disponibili |
| `GET /v1/ffmpeg/jobs/{id}/assets/{asset}` | Scarica il file con il MIME e il nome richiesti |
| `DELETE /v1/ffmpeg/jobs/{id}` | Annulla il job e rimuove i temporanei |

I limiti predefiniti sono **5.000 MB** per loopback/LAN e **300 MB** per gli
ingressi remoti, compreso il listener del tunnel. Sono impostazioni separate.
Gli upload possono usare blocchi di massimo 64 MB. Il conteggio avanza a
blocco completato. In caso di interruzione, leggi l'offset e ripeti il blocco.

Primo corpo di esempio per creare un upload con la dimensione effettiva.

```json
{"format":"mp4","size":83886080}
```

Invia i byte usando `Content-Type: application/octet-stream`. Quando
`complete` è vero, usa l'ID dell'upload come input del job.

```json
{
  "inputs": ["<upload-id>"],
  "outputs": [
    {"filename":"clip.mp4","format":"mp4"},
    {"filename":"clip.wav","format":"wav"}
  ],
  "device":"auto",
  "args":["-ss","00:00:10","-i","-t","6","-c:v","h264_nvenc","-c:a","aac","@output","-vn","-t","6","@output"]
}
```

Il server assegna i percorsi interni per `-i` e `@output` e valida gli
argomenti con le stesse regole del bridge. La modalità `auto` sceglie
H.264 NVENC per i contenitori video compatibili quando non specifichi un
codec video. Puoi usare `hevc_nvenc` esplicitamente o scegliere `cpu`.
Il seek legge il sorgente caricato su disco. I file MP4 e MOV vengono
finalizzati sul server con `faststart`.

Via MCP usa `ffmpeg_upload` per registrare il file. Fino a 8 MB puoi
passare `data_base64` direttamente al tool. Per input più grandi, invia i
blocchi HTTP alla URL restituita. Usa `ffmpeg_transcode` con il JSON del
job, `job_wait` per attendere e `job_result` per ottenere le URL da scaricare.

Il job rimuove i sorgenti a fine processo, inclusi errore o annullamento.
Ogni output viene rimosso separatamente a download HTTP completo. In
caso di interruzione puoi rifare la richiesta intera entro la scadenza.
Upload inattivi e output non scaricati seguono il TTL degli artefatti,
che parte da cinque minuti. L'avvio rimuove le cartelle temporanee
abbandonate dopo un arresto anomalo.
