# MCP multimediale e continuità degli agenti

Nella console, **Endpoint** mostra URL copiabili per Chat Completions, Responses, WebSocket e MCP. Seleziona un indirizzo IP o l’hostname raggiungibile dal client. Quando Inference Box avvia cloudflared, legge il dominio effimero e le configurazioni dei tunnel nominati da stdout e stderr. Nel caso nominato il dominio compare se una regola pubblica l’ingresso protetto della Box, di default http://127.0.0.1:8782. Il token del tunnel serve ad avviare il connettore.

## Configurazione MCP

Collega il client a **/mcp/media** con trasporto Streamable HTTP. Al di fuori di localhost e della LAN autorizzata, usa Authorization: Bearer con una chiave autorizzata per **/mcp/media** e per i modelli da esporre. Su Cloudflare la chiave è sempre richiesta. Per DuckDuckGo e Fetch usa **/mcp**.

Inizializza il client con una richiesta JSON-RPC e usa il tool help per gli schemi e le opzioni effettivamente disponibili al chiamante.

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"client","version":"1"}}}
```

```json
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"help","arguments":{"tool":"speech"}}}
```

I tool includono OCR, embedding, immagini, musica, sintesi e trascrizione, secondo i profili autorizzati. I file passano tramite il formato allegati dell’[API nativa](native-api.md). Per audio in diretta usa l’endpoint nativo WebSocket.

Immagini e musica restituiscono subito un job ID, anche con GPU occupata. Usa `job_status` per lo stato immediato oppure `job_wait` per attendere fino a 5 secondi per chiamata. Il parametro `timeout_seconds` accetta da 0 a 25 secondi. Se lo stato è `queued` o `running`, usa lo stesso ID per la prossima attesa. La chiusura o la scadenza della chiamata di attesa lascia il job in coda o in esecuzione. Usa `job_result` per il risultato e `job_cancel` per annullarlo. Gli artefatti usano la scadenza configurata nella console, di default cinque minuti dopo la conclusione.

Un client Streamable HTTP può inviare `Accept: application/json, text/event-stream`. Il gateway risponde con JSON per help, invio di immagini o musica e gestione dei job quando il client accetta entrambi i formati. Per i Quick Tunnel chiedi una risposta `application/json`.

## Riprendere dopo un tool

Il client può chiamare un tool per cui serve liberare la GPU e inviare poi un’altra richiesta al modello di chat. Il router ricarica il modello in coda, anche dopo averlo scaricato per eseguire il tool. Per una generazione che restituisce un job asincrono, puoi passare **wait_for_jobs** con gli ID dei job che devono riuscire prima della richiesta successiva. La stessa identità deve possedere i job. Un job fallito o annullato restituisce HTTP 409, oppure un errore SSE se il flusso è già aperto.

- Chat Completions riceve lo storico, le chiamate ai tool e i relativi messaggi tool.
- Responses riceve gli elementi function_call e function_call_output con il medesimo call_id. Puoi inviare lo storico completo oppure inviare store: true nel turno precedente e usare previous_response_id. Lo storico esplicito è il comportamento predefinito. Il salvataggio opzionale dura al massimo 15 minuti in RAM.
- Chat Completions inoltra i token in diretta dopo l’attesa del modello. Responses mantiene aperta la connessione durante l’attesa e consegna testo e chiamate nel flusso SSE a fine turno.
