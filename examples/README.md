# Esempi di integrazione

Gli esempi si connettono a un Box già avviato. Impostare `INFERENCE_BOX_API_KEY` nell’ambiente se l’endpoint richiede una chiave.

## Catalogo, contesto e chat

```powershell
$api = 'http://192.168.1.50:8780'
$headers = @{}
if ($env:INFERENCE_BOX_API_KEY) { $headers.Authorization = "Bearer $env:INFERENCE_BOX_API_KEY" }
Invoke-RestMethod "$api/v1/catalog?type=llm" -Headers $headers
Invoke-RestMethod "$api/v1/context/qwen4-unsloth" -Method Put -Headers $headers -ContentType 'application/json' -Body '{"context_length":16384}'
$body = @{
    model = 'qwen4-unsloth-custom'
    reasoning_effort = 'none'
    messages = @(@{ role = 'user'; content = 'Riassumi le differenze fra list e tuple in Python.' })
    tools = @(@{ type = 'web_search' })
    web_search_options = @{ query = 'Python official tutorial list tuple docs.python.org' }
} | ConvertTo-Json -Depth 8
Invoke-RestMethod "$api/v1/chat/completions" -Method Post -Headers $headers -ContentType 'application/json' -Body $body
```

## Indicizzazione e recupero

Il client sceglie unità indicizzabili e mantiene una mappa da ID a pagina, file e provenienza. Per l’embedding testuale aggiungere `title: none | text:` a un documento e `task: search result | query:` a una query quando la valutazione sul proprio corpus lo conferma. Per immagini, audio e video usare gli oggetti tipizzati descritti nel [contratto Embeddings](../docs/api.md#embedding-ocr-e-rag). L’esempio vettoriale usa il coseno in memoria. Per un archivio reale si può collegare un indice persistente dal proprio client. [Prompt di EmbeddingGemma 2](https://huggingface.co/docs/transformers/model_doc/embedding_gemma2)

## Prova end-to-end

```powershell
python .\examples\integration_check.py --base-url $api --ffmpeg 'C:\ffmpeg\bin\ffmpeg.exe' --dialogue '.\dialogo.wav' --ocr '.\articolo.jpg'
```

Usare un dialogo italiano WAV PCM di almeno 45 secondi con due parlanti e una scansione di un articolo. Lo script genera anche piccoli campioni immagine, audio e video. Stampa dimensioni dei vettori, tempi osservati, top per similarità, risposta RAG, round di tool calling con Fetch e risultati di tre upload Parakeet concorrenti. `--only multimodal`, `--only rag`, `--only agent` o `--only stt` eseguono un sottoinsieme.

## Playground

Scaricare `InferenceBox-Playground.exe` dalla [release Windows](https://github.com/n3me5is-git/inference-box-workstation/releases/tag/v0.1.0-preview.56) oppure eseguire `python .\playground\launcher.py --base-url $api`. L’app serve HTML, CSS e JavaScript sul loopback 8783, apre il browser predefinito e collega il client all’endpoint configurato. La chiave viene scritta nel local storage solo attivando **Ricorda la chiave su questo PC**. Il pulsante **Dimentica chiave** la rimuove per quell’endpoint.

Scegliere **Chat e vision**, **OCR documenti**, **Embedding**, **Genera immagine**, **Sintesi vocale**, **Trascrizione** o **Genera musica**. I modelli disponibili dipendono dal catalogo e dai permessi della chiave. Il risultato multimediale si può ascoltare, visualizzare o scaricare dal browser. Per i job si può controllare lo stato o annullare una richiesta dalla sezione dedicata.

La tray di Windows contiene **Apri Playground** ed **Esci dal Playground**. Chiudendo la scheda, il client resta disponibile dalla tray. Il comando **Esci** nella pagina ferma il processo. `--no-browser` e `--no-tray` sono disponibili per i test senza interfaccia. Il [codice del companion](../playground/) vive in questo repository e lo [script Windows](../deploy/Build-Playground.ps1) lo compila come EXE autonomo. Il Playground del pannello si apre da `/playground` sulla porta amministrativa.
