# API native di Inference Box

Usa `GET /v1/catalog` per scegliere un ID e `GET /v1/native/models/{id}` per leggere le operazioni, gli allegati e i controlli disponibili per quel modello. Il catalogo applica i permessi della chiave anche agli alias e alle varianti CPU/GPU.

`POST /v1/native/inference` accetta `model`, `operation`, `device` facoltativo, `parameters` e `attachments`. L’operazione predefinita è la prima restituita dalla scheda del modello. `parameters` contiene il contratto del backend selezionato. Gli allegati sono stringhe Base64 o data URL. La Box seleziona il worker, applica la coda e fornisce i percorsi temporanei quando il backend richiede un file. La chiave deve avere il permesso `/v1/native/inference`.

| Motore | Operazioni | Controlli |
|---|---|---|
| Audio.cpp con Zonos3 Mini | `speech`, `encode_reference` | `voice`, WAV di riferimento, embedding e codici `.npy` riutilizzabili. La scheda legge dal model spec i parametri, compresi lingua di normalizzazione, intensità LUFS, ritmo in byte UTF-8/s, banda, guida, campionamento e chunking. Il preset di partenza è `ginevra`. La modalità ZAC `reference` richiede i pesi opzionali del codec e del teacher. |
| Audio.cpp con VoxCPM2 | `speech` | WAV di riferimento, `reference_text`, `ultimate_clone`, `tone` descrittivo, guida, step, campionamento e chunking. Il testo da leggere guida la lingua. I transcript del riferimento servono al profilo di clonazione che li usa. |
| NeMo Speech | `transcribe`, `diarize` per Parakeet | Lingua, punteggiatura, verbatim, dizionario di parole e boost, granularità dei timestamp e speaker. `transcribe` supporta JSON, JSON dettagliato, testo e sottotitoli. `diarize` supporta `streaming` e `offline`. |
| WhisperX Large v3 | `transcribe`, `align` | Trascrizione multilingue e allineamento di un testo esistente. Wav2Vec2 per italiano e inglese con timestamp a carattere, parola e segmento. |
| Stable Diffusion.cpp | `image` | `prompt`, `size` oppure `width` e `height`, `seed`, `engine_options`. Le opzioni includono negative prompt, sampler, scheduler, CFG, guida, step, sigma, denoise, cache e controlli dei riferimenti. Invia `init_image`, `mask` o, per FLUX.2 Klein, `reference_images`. Il risultato della generazione viene consegnato come un job PNG. |
| HOT-Step CPP | `music` | Parametri di generazione e campionamento, separati fra pianificazione e sintesi per ACE-Step. Usa `source_audio` per Stable Audio 3 SDEdit o MiniMax audio-to-audio. ACE-Step accetta sorgente e riferimento timbrico. Consulta la scheda per i nomi esatti dei controlli supportati. Il risultato viene consegnato come un job WAV. |
| PrismML LLM e MiniCPM OCR | `chat`, `tokenize`, `detokenize`, `completion` per LLM | JSON di inferenza PrismML, inclusi campionatori e grammatiche. Usa immagini PNG, JPEG o WebP inline nei messaggi. Per un PDF invia le pagine rasterizzate. |
| PrismML Embeddings | `embeddings` | Parametri del backend e input multimediali tipizzati per EmbeddingGemma. |

I percorsi server, i programmi, i plugin, i pesi, l’assegnazione hardware e la configurazione di sessione si impostano nei profili amministrativi. La Box verifica i campi che possono selezionare file o avviare funzioni del motore. Ad esempio `voice_ref` accetta la forma Base64, `speaker_embedding_file` usa l’allegato `speaker_embedding` e i riferimenti immagine usano file caricati. Formati, controlli non disponibili sui pesi installati e opzioni CLI fuori dalla famiglia richiesta vengono respinti.

## Sintesi e clonazione vocale

`GET /v1/audio/voices?model=zonos3-mini` elenca i preset configurati. Un client compatibile OpenAI può usare `POST /v1/audio/speech` con `model`, `input` e `voice`. Lo stesso endpoint accetta le estensioni Audio.cpp previste, incluse `options`, `voice_ref` Base64 e `attachments`. Per aggiungere voci nominate alla libreria, configura `voice_presets` e `default_voice_preset` nella configurazione dell’engine del profilo.

```json
{
  "model": "zonos3-mini-gpu",
  "operation": "speech",
  "parameters": {
    "input": "Il treno per Torino parte dal binario quattro.",
    "language": "it",
    "options": {"speaking_rate_bps": 14, "loudness": -23, "temperature": 0.7}
  },
  "attachments": {"reference_audio": "<WAV Base64, massimo 5 MiB>"}
}
```

Per VoxCPM2, usa `model: "voxcpm2-gpu"`, `parameters.tone` per la descrizione della voce e `parameters.reference_text` con `options.ultimate_clone: true` se vuoi usare il riferimento come prompt di continuazione. Per Zonos, `encode_reference` restituisce un artefatto NumPy in Base64. Puoi riutilizzarlo inviandolo come `attachments.speaker_embedding`. Le sorgenti vocali sono alternative. Le opzioni acustiche e di campionamento di Zonos sono indipendenti dalla scelta della voce.

Per lo streaming TTS usa `stream_format: "sse"` per gli eventi oppure `"audio"` per PCM. Il gateway avvia il worker in modalità streaming. Le frequenze native sono 44,1 kHz per Zonos3 Mini e 48 kHz per VoxCPM2. Le cache delle voci calcolate e dei prompt audio nelle due sessioni sono disattivate. Il riferimento WAV resta in memoria durante la richiesta. Le altre risorse caricate vengono rimosse a fine operazione.

## Trascrizione e job

`POST /v1/audio/transcriptions` accetta WAV multipart. Puoi passare più `timestamp_granularities[]`. Il nativo usa `attachments.audio` e `parameters.timestamp_granularities` come array. Parakeet supporta anche `POST /v1/audio/diarizations` e `operation: "diarize"`.

Per WhisperX usa `model=whisperx-large-v3`, `response_format=verbose_json` e
`timestamp_granularities[]=char`. Puoi chiedere anche `word` e `segment`.
Il nativo e il tool MCP `transcribe` accettano questi valori in
`parameters.timestamp_granularities`. La risposta contiene `characters` con
gli intervalli disponibili. Alcuni caratteri, come gli spazi e la punteggiatura,
possono essere privi di intervallo. Gli allineatori installati sono `it` ed
`en`. Whisper Large v3 può rilevare e trascrivere altre lingue. Se chiedi
i caratteri per una lingua senza allineatore, ricevi HTTP 422. I profili
`whisperx-large-v3-gpu` e `whisperx-large-v3-cpu` fissano il dispositivo.

Per trascrivere puoi specificare `prompt` o `initial_prompt`, `hotwords`, `beam_size`, `vad_filter`,
`condition_on_previous_text` e `temperature`. Il prompt aiuta il riconoscimento di nomi e termini.
`task=translate` traduce in inglese con tempi di segmento.

Per allineare un testo esistente usa `POST /v1/audio/alignments` con i campi multipart `file`,
`model=whisperx-large-v3-gpu`, `language=it` e `text`. Per audio oltre 60 secondi passa
`segments` come array JSON con `text`, `start` ed `end` in secondi, al posto di `text`.
La risposta contiene `characters`, `words` e `segments`. Punteggiatura o caratteri senza
evidenza acustica possono comparire senza intervallo. La stessa operazione è disponibile nel
nativo e nel tool MCP `transcribe` come `operation=align`, passando `text` o `segments` in
`parameters` e il WAV in `attachments.audio`.

Parakeet V3 accetta `timestamp_granularities[]=char` nelle trascrizioni JSON in italiano e inglese
quando l'allineatore WhisperX è installato. Il riconoscimento, le parole originali e l'eventuale
diarizzazione restano di Parakeet. Wav2Vec2 aggiunge i caratteri in un secondo passaggio.

Sulla workstation `deploy/Install-WhisperX.ps1` installa i tre checkpoint sotto
`Models\STT\whisperx-large-v3` su D, con i riferimenti in `SOURCE.txt`.
Il profilo GPU usa CTranslate2 `int8_float32` nella trascrizione e CUDA FP32
per gli allineatori Wav2Vec2. Entrambi i Playground mostrano le granularità
disponibili per il profilo selezionato.

Gli endpoint multipart di trascrizione e diarizzazione usano `stt_request_limit_mib` (512 MiB di default, modificabile in **Impostazioni**). Il gateway legge l’upload a blocchi e inoltra lo stream multipart dal file temporaneo. Per registrazioni lunghe usa WAV PCM16 mono a 16 kHz. Durata, timeout e memoria del motore si applicano anche entro il limite di upload. Gli allegati JSON/Base64 usano il limite generale delle richieste.

`WS /v1/audio/transcriptions/realtime?model=nemotron-streaming-gpu` usa il protocollo NeMo. Invia PCM16 in frame binari oppure eventi `input_audio_buffer.append`, con `session.update` facoltativo e `input_audio_buffer.commit` per chiudere il segmento. La chiave Bearer si passa nell’header e richiede il permesso dedicato `/v1/audio/transcriptions/realtime`. Mantieni aperta la connessione per leggere gli eventi parziali e finali del motore. La stessa opzione di configurazione del modello stabilisce la durata massima della sessione.

Le operazioni immagine e musica rispondono con HTTP `202` e un ID. Leggi `GET /v1/jobs/{id}` per lo stato, `DELETE /v1/jobs/{id}` per cancellare e `GET /v1/artifacts/{id}` per scaricare il file prima della scadenza. Proprietà, permessi e scadenza coincidono con quelli dei job compatibili.

Gli allegati che richiedono un percorso locale e i temporanei degli upload STT vengono scritti sotto `state/uploads` e rimossi dopo la richiesta. Al riavvio il gateway rimuove gli input abbandonati dalla sessione prima del crash. Gli artefatti rimasti sul disco vengono eliminati allo scadere della retention configurata.

### SoLordZ e Chatr Labs

`z-image-solordz-v2` usa il checkpoint SoLordZ e il suo encoder testuale con il VAE di Z-Image. Parte con otto step e CFG 1. `qwen-image-chatrlabs` usa il modello Omni con l’adattamento già incorporato nel checkpoint. La scheda del modello e l’help MCP pubblicano `sampling_presets` con i preset `base`, `turbo-8` (predefinito) e `turbo-4`. I preset Turbo usano le rispettive LoRA. `lora_strength` controlla il moltiplicatore dell’adattatore Turbo (0–2, valore iniziale 1).

```json
{
  "model": "qwen-image-chatrlabs",
  "operation": "image",
  "parameters": {
    "prompt": "A red ceramic cup on a wooden counter",
    "size": "512x512",
    "seed": 42,
    "engine_options": {"sampling_preset": "turbo-4", "lora_strength": 1}
  }
}
```

Il tool `image` di `/mcp/media` accetta lo stesso oggetto. Per `/v1/images/generations` invia i campi di `parameters` accanto a `model`. Per `/v1/images/edits` i campi `sampling_preset` e `lora_strength` sono campi multipart. Un preset modifica il campionamento e l’eventuale adattatore Turbo.

[Audio.cpp, revisione installata](https://github.com/0xShug0/audio.cpp/blob/04a37f2e80ff2dbcdd84cc67848a970bd02a73e0/app/server/api.md) · [NeMo Speech, revisione installata](https://github.com/NVIDIA/NeMo-Speech.cpp/blob/abb0523d8c9cd47737ebf0f6cbe389e5537ff0f8/docs/api.md) · [CLI Stable Diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp/tree/master/examples/cli) · [HOT-Step CPP, revisione installata](https://github.com/scragnog/HOT-Step-CPP/tree/335e378dca17c253a4a55dc612e9e1bc885e0aaa/engine/docs)
