# Riferimento API

La pagina **Endpoint** della console mostra gli indirizzi da copiare per ogni integrazione. Vedi anche [MCP multimediale e continuità degli agenti](media-mcp.md).

Per una prima connessione impostare l’origine della Box, ad esempio `http://192.168.1.50:8780`. I client OpenAI impostano come base URL la stessa origine seguita da `/v1`. Le richieste con chiave usano `Authorization: Bearer <chiave>`. Una chiave può essere limitata per ID fisico del modello e per operazione.

In **Impostazioni → Runtime e accesso**, **Richiedi Bearer** protegge l’API diretta. Se lo disattivi, qualsiasi client che raggiunge quell’indirizzo può usare tutti i modelli e gli endpoint pubblicati senza inviare `Authorization`. **Esenta LAN e loopback** consente le richieste senza chiave dalle connessioni locali ammesse anche quando **Richiedi Bearer** è attivo. **Accetta Bearer vuoto o local su LAN e loopback** estende l’esenzione a `Authorization: Bearer` senza token e a `Authorization: Bearer local`. In Chatbox puoi scrivere `local` nel campo **API Key**. Le due opzioni LAN sono attive di default. Chi accede attraverso l’eccezione può usare tutti i modelli e gli endpoint pubblicati, senza limitazioni per chiave. Una chiave valida `ibox_…` applica i propri permessi anche dalla LAN. Una chiave errata restituisce HTTP 401.

L’ingresso riservato a **Cloudflared** richiede sempre `Authorization: Bearer <chiave>` con una chiave API valida. La regola vale per tunnel effimeri e per quelli configurati con token, anche con **Richiedi Bearer** disattivato.

Con un **tunnel effimero**, usa `"stream": false` oppure ometti `stream` in Chat Completions e Responses. L’API consegna la risposta completa in JSON, comprese le chiamate ai tool. Una richiesta con `"stream": true` riceve HTTP 400. Il catalogo segnala `streaming: false` per i modelli serviti via Quick Tunnel. Per richieste lunghe, Cloudflare può restituire HTTP 524 se il proxy esaurisce il tempo di attesa prima che arrivi la risposta. [Limiti di Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/#limitations) · [Timeout Cloudflare](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-524/)

In **Chiavi API**, attiva **Salva una copia recuperabile** al momento di generare o ruotare una chiave per salvarla con Windows DPAPI. L’opzione è disattivata per le nuove chiavi. La generazione della copia e **Rivela** sono disponibili nel pannello amministrativo con una password personale, anche dalla LAN se hai abilitato i settings in rete locale. Inference Box decifra la copia sulla workstation con l’account Windows che l’ha protetta. Con **Modifica** puoi eliminare la copia lasciando valido il token. Per rendere recuperabile una chiave salvata solo come hash, usa **Ruota chiave** e attiva la copia. La rotazione invalida il token precedente per le nuove richieste e conserva ID, nome e permessi.

Il pannello usa `POST /manage/keys/{id}/reveal` e `POST /manage/keys/{id}/rotate` sulla porta amministrativa, con autenticazione amministratore e `X-Inference-Box: settings`. La rotazione accetta un oggetto JSON con il booleano opzionale `recoverable`. Se omesso, mantiene l’impostazione della chiave precedente. I token vengono restituiti solo alla generazione, alla rotazione o alla rivelazione esplicita, in risposte `Cache-Control: no-store`.

Per voci, clonazione, streaming e controlli dei singoli motori vedere le [API native](native-api.md).

## Cronologia attività

In **Impostazioni**, **Statistiche aggregate** e **Registra metadati richieste** abilitano la raccolta per la pagina Stato. **Conservazione statistiche** e **Conservazione log richieste** scelgono separatamente la durata su disco. Il default **Solo in memoria** azzera la cronologia della sessione quando riavvii Inference Box. Con una durata attiva, pannello e API usano la cronologia salvata. Tornare a **Solo in memoria** rimuove il relativo archivio persistente. I log contengono modello, endpoint, esito, tempi, token e ID della chiave. Prompt, risposte e token di accesso non fanno parte degli archivi.

La tabella **Per modello** distingue ricerche web e letture URL, con numero di operazioni, durata media ed errori. Le letture automatiche degli estratti contano come operazioni separate. Nel **Log richieste**, ogni operazione web ha la propria riga, con ora, esito, durata e lo stesso ID della richiesta che l'ha avviata. La categoria **Web senza modello** raccoglie le operazioni dirette e MCP. Gli archivi escludono query, URL e contenuti recuperati.

## Stato in tempo reale

Genera un ID univoco di 32 caratteri esadecimali minuscoli (ad esempio UUID senza trattini) e invialo nell’header **X-Inference-Request-ID** con la richiesta di inferenza. Mentre il POST è ancora in corso, interroga **GET /v1/requests/{id}** con la stessa chiave Bearer o dalla stessa identità LAN. Puoi usare polling ogni 750–1000 ms, anche per risposte non streaming. HTTP 404 può indicare che il POST non è ancora arrivato, che è scaduto o che l’ID appartiene a un altro chiamante.

Il risultato include phase, elapsed_ms, phase_elapsed_ms e steps. Durante l’attesa del dispositivo è disponibile queue_position, a partire da 1. Le fasi includono received, waiting_for_jobs, web_search, web_fetch, queued, unloading, loading, inference, prefill, generation, engine_running, completed, failed e cancelled. Device e model compaiono dopo la selezione del worker. Quando il motore invia misure, prefill include percent e prompt_tokens e generation può includere generated_tokens e tokens_per_second. Per lavori multimediali asincroni usa il campo progress di **GET /v1/jobs/{id}**, che segue il lavoro dopo la risposta 202.

Con Strata le misure aggiornano lo stato anche durante una risposta JSON con `stream: false`. In prefill `prompt_tokens` è la posizione raggiunta nel prompt, `prompt_total_tokens` la lunghezza totale e `cached_tokens` il prefisso riusato. In generazione `tokens_per_second` è la velocità recente di Strata e `mean_tokens_per_second` la media della richiesta. I valori compaiono quando il motore li ha misurati. A fine richiesta `timings` contiene le misure finali rese dal motore, quando disponibili. **Attività** aggiorna le richieste in corso ogni secondo e gli aggregati ogni cinque secondi.

Lo stato è facoltativo e rimane in RAM per circa due minuti dopo il completamento. Contiene metadati delle fasi, senza prompt, risposte, ricerche o allegati. I motori privi di telemetria di dettaglio riportano inferenza o esecuzione del motore.


## Modelli, contesto e reasoning

| Metodo e percorso | Contratto |
|---|---|
| GET `/health` | Stato di disponibilità. 503 durante una pausa |
| GET `/v1/models` | Registro compatibile OpenAI. Il filtro del registro può limitare la lista senza query a LLM ed embeddings |
| GET `/v1/models/{id}` | Scheda del singolo modello, inclusi ID multimediali, se visibile alla chiave |
| GET `/v1/catalog` | Catalogo completo. Filtro `?type=` con `llm`, `ocr`, `embeddings`, `decision`, `stt`, `tts`, `image`, `music` e raggruppamento `audio` |
| GET `/v1/chatbox/config` | Configurazione JSON da importare in Chatbox con i tipi `chat`, `embedding` e `image` |
| GET e PUT `/v1/context` | Alias globale `custom`. PUT accetta `profile` e `context_length` |
| GET e PUT `/v1/context/{id}` | Alias `{id}-custom` del singolo LLM. PUT accetta `context_length` |

Ogni alias personalizzato ha uno stato indipendente per chiave. Sulla LAN senza chiave lo stato è per indirizzo client. Il cambio vale fino al riavvio e applica il nuovo contesto al prossimo utilizzo. L’alias globale parte da Qwen4 Unsloth 32K. Gli alias per modello partono dal contesto nativo di ogni profilo. `context_length` nella singola richiesta sovrascrive temporaneamente il valore. Per gli alias dinamici le lunghezze sono multipli di 256. Nel pannello **Modelli** si possono invece creare contesti fissi con un ID a scelta e qualsiasi numero intero fra 2.048 e il limite configurato del modello. Il motore può arrotondare l’allocazione interna. Il contesto fisso rimane pubblicato fra i riavvii e il motore viene caricato a richiesta.

Gli alias fissi `qwen4-unsloth-16k`, `qwen4-unsloth-24k`, `qwen4-unsloth-32k` e `qwen4-unsloth-64k` selezionano una finestra di contesto senza alterare lo stato di `custom`. La stessa serie esiste per `qwen4-nanoplus-abliterated` quando il modello è abilitato. Il catalogo elenca i preset con `context_presets`. I preset condividono i pesi con il modello di base. I nuovi permessi si assegnano per ID API, anche per alias, contesti e dispositivi come **embeddinggemma-2-cpu**. Le chiavi legacy continuano a usare i propri permessi per profilo. Le chiavi create o modificate nel pannello usano la selezione esatta. Un client deve usare un alias dinamico per sovrascrivere il valore di un contesto fisso.

| Metodo e percorso | Contratto |
|---|---|
| POST `/v1/chat/completions` | `model`, `messages`, `stream`, parametri di campionamento, tool function OpenAI e reasoning. Vision con PNG, JPEG o WebP inline |
| POST `/v1/completions` | Completamento da `prompt` |
| POST `/v1/responses` | Testo, immagini, reasoning, tool e ricerca. Con `stream: true` invia gli eventi SSE mentre il modello genera |

Per Chat Completions invia `reasoning_effort`. Per Responses usa `reasoning.effort`. Consulta `reasoning_efforts` nella scheda modello per i livelli disponibili. Qwen4 su Strata espone anche `xhigh`, con un budget predefinito di 8.192 token. L’API accetta `max` come alias di `xhigh` sui profili compatibili. Il valore `medium` usa il livello nativo `high` di Qwen4 con un budget più basso. Puoi impostare `reasoning_budget_tokens` fra 0 e 8.192. Per i tool function, il client esegue la funzione e restituisce il risultato in un messaggio `role: tool` con il corrispondente `tool_call_id`.

In entrambi gli endpoint l’opzione `stream: true` indica al server di inviare SSE. Chat Completions usa `delta.reasoning_content` con il formato `deepseek`. Il formato `deepseek-legacy` è disponibile per client che leggono i tag `<think>`. Responses trasmette il reasoning locale tramite `response.reasoning_summary_text.delta` per i client che visualizzano quel formato. Questi frammenti contengono il testo prodotto dal modello locale. Per ricevere anche la risposta, imposta un limite di output maggiore del budget di reasoning. [Eventi SSE di Responses](https://developers.openai.com/api/reference/resources/responses/streaming-events)

Un profilo PrismML configurato con `--loop-dynamic --loop-passes 2` o `3` espone le profondità disponibili in `loop_passes` nella scheda del modello. Invia `loop_passes` come intero nella singola richiesta chat o Responses. I preset `low-looped`, `medium-looped`, `high-looped` e, sui profili compatibili, `xhigh-looped` usano il budget del livello corrispondente e selezionano due passaggi. Un valore esplicito di `loop_passes` può scegliere una profondità looped diversa entro il limite del profilo.

Sulla workstation sono disponibili come configurazioni sperimentali `qwen4-unsloth-loop2` e `qwen4-unsloth-loop-dynamic`, con preset da 16K, 24K, 32K e 64K. Restano disattivati per impostazione predefinita. Condividono i GGUF di Qwen4 Unsloth e il sidecar v2.2 T2. Usano il binario PrismML Pascal preview.2, sono configurati per testo e partono da 24K. Solo il profilo dinamico aggiunge i livelli di reasoning con suffisso `-looped`.

Il template nativo Qwen4 Unsloth usa `high` quando il client sceglie `medium` o `medium-looped`. Inference Box mantiene il budget del livello richiesto, pari a 512 token con `medium` quando il client lascia il valore predefinito.

Le schede modello includono `architecture`, `supported_parameters` e `capabilities`. Gli LLM espongono `tool_use` quando il profilo lo dichiara e la chiave consente Chat Completions o Responses. Un proiettore visivo attivo abilita `vision` per quel profilo. Le modalità dei modelli di embedding sono elencate in `input_modalities`. Nei settings, **Esponi capabilities modelli nel registro API** è attivo di default. **Esponi solo modelli LLM ed embeddings** è disattivato di default. Entrambe le opzioni agiscono sul registro OpenAI. Il catalogo nativo e l’export Chatbox applicano i permessi della chiave e conservano i propri tipi e metadati.

Per Agent Mode e il filtro per tipo in Chatbox, importa il JSON di `/v1/chatbox/config` da **Impostazioni → Provider → Importa**. Il **Fetch** di Chatbox può rilevare vision e reasoning, assegna il tipo chat e omette `tool_use`. Può anche conservare i campi di una voce già salvata. Se conservi il provider già configurato, aggiorna **Model Type** e **Tool use** nelle impostazioni dei singoli modelli. Per filtrare l’esportazione usa la stessa chiave del client nell’header `Authorization`. Il JSON omette la chiave. Inseriscila nel campo **API Key** dopo l’importazione, oppure usa `local` con l’esenzione LAN attiva. [Codice del Fetch](https://github.com/chatboxai/chatbox/blob/main/src/shared/models/openai-compatible.ts) · [Importazione provider](https://github.com/chatboxai/chatbox-docs/blob/main/en/guides/providers/import-config.md)

Chatbox decide se mostrare il menu dei livelli usando le proprie regole per provider e ID del modello. Se il menu è assente, imposta `{"reasoning_effort":"xhigh"}` in **Extra request JSON** per Chat Completions, oppure `{"reasoning":{"effort":"xhigh","summary":"auto"}}` per Responses. Sostituisci `xhigh` con il livello scelto fra quelli esposti dal profilo. [Controlli di reasoning in Chatbox](https://github.com/chatboxai/chatbox/blob/main/src/shared/utils/reasoning-control.ts)

In Chatbox mobile imposta **API Host** sull’indirizzo della Box seguito da `/v1` e scegli `/responses` o `/chat/completions` come **API Path**. Il catalogo usa `GET /v1/models`. Il listener diretto accetta le origini WebView locali di Capacitor quando la connessione proviene dalla LAN o da loopback, con le normali regole Bearer.

## Ricerca Web e MCP

La ricerca ha un limite complessivo di 30 secondi. Dopo HTTP 429 il gateway sospende le chiamate a quel provider per il tempo indicato da `Retry-After`, oppure 60 secondi se il provider omette il valore. La risposta HTTP di ricerca restituisce 429 con il tempo di attesa residuo se i provider disponibili sono limitati e mancano risultati. Durante lo streaming la chat invia commenti SSE di keep-alive mentre attende il provider o il modello. Se il modello termina il passaggio web senza testo né chiamate utilizzabili, il gateway restituisce un errore esplicito.

- `POST /v1/search` e `POST /augment/search` accettano `query` e `count` fra 1 e 10. Restituiscono `results` con `title`, `url`, `snippet`, `provider`. Per chiavi con permessi espliciti, la voce da abilitare è `/augment/search` anche quando il client usa `/v1/search`.
- **Ricerca web nelle chat** offre tre modalità. **Cerca quando serve** (default) rende disponibile un tool interno ai modelli chat capaci di function calling. Inference Box contatta il provider di ricerca solo se il modello lo chiama. **Cerca a ogni richiesta** cerca prima di avviare l’inferenza. **Solo endpoint e MCP** disabilita la ricerca nelle chat e impedisce al client di riattivarla. L’interruttore generale **Ricerca web e MCP** controlla anche gli endpoint dedicati. Per una chiamata chat autenticata, la chiave deve consentire `/augment/search` per il modello.
- Da un client Chat Completions come Chatbox puoi impostare `{"web_search_options":{"mode":"auto"}}` in **Extra request JSON** e attivare **Use provider native web search**. Puoi usare `"always"` per cercare prima della risposta, oppure `"off"` per disattivare la ricerca in quella richiesta. `web_search_options: {}` mantiene la compatibilità con la modalità `always`. In modalità `always`, `web_search_options.query` può sostituire il testo dell’ultimo messaggio. Il campo `mode` preserva gli altri tool client presenti in `tools`.
- In **Impostazioni**, **Fonti web nel contesto (byte)** limita la ricerca e la lettura di pagine gestite dal gateway durante Chat Completions e Responses. Il valore predefinito è 4.096 byte UTF-8. Il gateway lo riduce in base alla finestra del profilo, lasciando margine per la risposta. Il client può chiedere un limite inferiore con `{"web_search_options":{"mode":"auto","max_result_bytes":2048}}`.
- **Risultati web API e MCP (byte)** limita i dati di ogni risultato su `/v1/search`, `/augment/search`, `/v1/fetch` e sui tool MCP `duckduckgo_search` e `fetch`. Il valore predefinito è 8.192 byte UTF-8. Il parametro facoltativo di primo livello `max_result_bytes` accetta interi da 256 a 65.536, entro il tetto amministrativo. Per le ricerche il budget copre l’array di risultati. Per `fetch` copre anche i metadati della pagina. Usa `next_start_index` come `start_index` per leggere la pagina successiva mantenendo l’unità in caratteri.
- Un rifiuto del motore per contesto pieno restituisce `context_length_exceeded`, con `prompt_tokens` e `context_length` quando disponibili. Nelle richieste in streaming che hanno già aperto la connessione, Responses emette `response.failed` e Chat Completions emette un evento di errore. I client possono ridurre il contesto prima di inviare una nuova richiesta.
- In **Impostazioni → Recupero compattazione** puoi configurare il recupero dei riepiloghi OpenCodex inoltrati a Chat Completions. Il motore deve restituire un errore riconosciuto come `context_length_exceeded` prima che il gateway tenti il recupero.
  - **Accorcia gli output dei tool** (`compaction_trim_enabled`, attivo di default). `compaction_tool_output_bytes` limita ciascun risultato storico a 4.096 byte UTF-8 di default. Il budget complessivo si adatta alla finestra. Il gateway conserva inizio e fine dei risultati lunghi e mantiene messaggi, ID e associazioni tra chiamate e risultati. Se serve usa un quarto del budget nel tentativo successivo. Il valore 0 disattiva questa strategia anche per le configurazioni precedenti. Il modello riepiloga la cronologia ricevuta e gli output originali restano nel client.
  - **Riprova con un contesto più ampio** (`compaction_wider_enabled`, disattivo di default). `compaction_wider_profile` accetta un ID LLM configurato con un contesto maggiore di quello del tentativo fallito, anche se il profilo è escluso dal catalogo pubblico. Si applicano i permessi della chiave. Il gateway inoltra la richiesta originale al profilo scelto attraverso lo scheduler, che può scaricare quello precedente.
  - **Estendi la finestra anche per le richieste normali** (`chat_wider_on_context_overflow`, disattivo di default). Con il recupero a contesto più ampio attivo, Chat Completions e Responses fanno un solo retry dopo un errore di contesto e prima della risposta del modello. Il profilo più ampio deve appartenere allo stesso modello e la chiave deve consentirlo. Il gateway mantiene messaggi, dichiarazioni dei tool e parametri originali. Se Web Search ha già restituito risultati, riusa quelli nella nuova inferenza.
  - **Compatta la cronologia a blocchi** (`compaction_chunk_enabled`, attivo di default). Per cronologie testuali lunghe il modello richiesto aggiorna un riepilogo per ogni blocco. La richiesta utente più recente, le istruzioni di sistema e la richiesta finale di checkpoint restano integre. Un risultato troppo grande nell'ultimo turno viene riepilogato assieme alla chiamata. Le sintesi intermedie restano in memoria e non hanno accesso ai tool. Il gateway interrompe questa strategia dopo tre minuti e lascia integre immagini e allegati.
  - **Primo tentativo di recupero** (`compaction_retry_order`, `trim` di default oppure `wider` o `blocks`). Con `blocks` il gateway prova subito il recupero a blocchi dopo il rifiuto del motore. Con gli altri ordini lo usa dopo le strategie esistenti, se attivo.
- In Responses, aggiungi `"tools":[{"type":"web_search"}]` al payload. Con `"tool_choice":"auto"` il modello può cercare sul web o aprire un URL pubblico presente nella domanda. `"none"` disattiva il tool, `{"type":"web_search"}` forza una ricerca e `"required"` permette al modello di scegliere fra i tool dichiarati. Inference Box gestisce una chiamata web del modello per risposta. La risposta Chat Completions include `citations` e la risposta Responses include un elemento `web_search_call` con `action.type` uguale a `search` oppure `open_page`. [OpenAI Web search](https://developers.openai.com/api/docs/guides/tools-web-search)
- Durante una ricerca gestita dal gateway, il catalogo dei tool resta identico e il risultato viene aggiunto in coda. Se il modello propone soltanto una seconda chiamata web, il gateway prova a completare la risposta con il risultato già recuperato. In Responses `usage.input_tokens_details.cached_tokens` riporta il riuso dichiarato dal motore, sommato sui passaggi della richiesta quando la ricerca usa più passaggi.
- Per leggere direttamente una pagina, `POST /v1/fetch` accetta `{"url":"https://example.com","max_length":5000,"start_index":0}` e restituisce `url`, `text` e `next_start_index`. Inference Box usa la stessa autorizzazione di `/mcp/fetch` e i controlli del motore Fetch per gli URL pubblici. `/v1/fetch` è un endpoint di Inference Box.
- `POST /mcp`, `/mcp/fetch` e `/mcp/duckduckgo` accettano JSON-RPC stateless Streamable HTTP. Usare `initialize`, `tools/list` e `tools/call`. I tool sono `fetch` e `duckduckgo_search`. Fetch accetta un URL HTTP(S) pubblico, `max_length` e `start_index`. [Server Fetch upstream](https://github.com/modelcontextprotocol/servers/tree/main/src/fetch) · [Server DDG upstream](https://github.com/nickclyde/duckduckgo-mcp-server)
- In modalità Auto, il gateway prova DuckDuckGo tramite MCP, poi Yahoo, Mojeek e Wikipedia in parallelo tramite i rispettivi backend DDGS, infine DuckDuckGo Instant Answers. Ogni risultato riporta il provider effettivo. DuckDuckGo usa la pagina HTML pubblica e il parser del server MCP già integrato. Il gateway consente da uno a tre tentativi e usa due per default, con una breve pausa tra i tentativi. I provider sono accessibili senza chiave. La modalità `mojeek` interroga solo quel backend. [Codice DDGS](https://github.com/deedy5/ddgs/blob/main/ddgs/ddgs.py)

## Embedding, OCR e RAG

`POST /v1/embeddings` accetta `input` testuale OpenAI, una lista di testo, o oggetti tipizzati `{"content":[...]}` per EmbeddingGemma 2. Il campo `input_modalities` del catalogo dichiara la capacità di ciascun profilo.

| Parte del contenuto | Esempio |
|---|---|
| Testo | `{"type":"text","text":"descrizione"}` |
| Immagine | `{"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}` |
| Audio | `{"type":"input_audio","input_audio":{"data":"<base64 WAV>"}}` |
| Video | `{"type":"input_video","input_video":{"data":"<base64 MP4>"}}` |

Un oggetto produce un vettore per tutte le sue parti. Una lista di oggetti produce un vettore per elemento. Con EmbeddingGemma 2 i vettori sono a 768 dimensioni. Il profilo usa una finestra di 8.192 token. La dimensione dell’upload HTTP è 32 MiB di default, inclusa la codifica base64, e si configura con `request_limit_mib`. I contenuti vanno inviati inline. Per i PDF estrarre i passaggi testuali o rasterizzare le pagine. Per i video lunghi, suddividere in clip e indicizzarle separatamente. [Model card di EmbeddingGemma 2](https://gemma.ai/models/embeddinggemma/model-card-v2/)

Gli esempi [embedding HTTP](../examples/embeddings_http.py) inviano un batch con testo, PNG e audio PCM WAV e confrontano i vettori prodotti dalle due route. `/v1/native/inference` riceve `{"model":"embeddinggemma-2","operation":"embeddings","parameters":{...}}`, con gli stessi parametri di `/v1/embeddings` dentro `parameters`. L’API restituisce un elemento indicizzato per ogni input. `encoding_format` accetta `float` o `base64`. Il catalogo riporta `embedding_dimensions` e la revisione del peso in `embedding_revision`. Inference Box restituisce per impostazione predefinita 768 dimensioni con EmbeddingGemma 2 Q8 e 1.024 con Qwen3 Embedding 0.6B Q8. Il campo intero `dimensions` accetta rispettivamente 128–768 e 32–1.024. Il gateway conserva le prime componenti del vettore e le normalizza in L2. Usa la stessa dimensione per la query e per l’indice. Una dimensione fuori intervallo riceve HTTP 400. Nel catalogo `embedding_min_dimensions` e `embedding_dimension_presets` indicano il minimo e le scelte suggerite.

Per OCR inviare la pagina rasterizzata come parte immagine a `/v1/chat/completions`, modello `minicpm-ocr`. Per RAG indicizzare testo estratto, immagini e clip con Identificativo e metadati nel proprio indice. Usare la stessa famiglia di embedding per query e documenti e passare a Qwen4 i risultati recuperati con gli identificativi delle fonti. [Esempio RAG eseguibile](../examples/integration_check.py)

Per un reranker virtuale, inviare a `/v1/chat/completions` la query e i passaggi numerati, con `reasoning_effort: "none"`, e chiedere un oggetto JSON come `{"ranking":[{"index":0,"score":1}]}`. Con `stream: true`, concatenare `choices[0].delta.content` fino a `[DONE]` prima di decodificare il JSON.

## Decisioni System One

`GET /v1/decisions/models` elenca i modelli decisionali disponibili per la chiave. `POST /v1/decisions`, `POST /v1/systemone` e `POST /api/alpha/decisions` accettano lo stesso payload. Per autorizzare l'operazione su una chiave, seleziona `/v1/systemone` e gli ID dei modelli consentiti.

```json
{
  "model": "elephant-1",
  "state": "Ordine 123: pagamento ricevuto, spedizione in attesa.",
  "questions": {
    "paid": {"type": "noul", "instructions": "Il pagamento è stato ricevuto?"}
  }
}
```

`state` accetta testo, oggetti o liste JSON. I profili locali di Elephant e Joey usano il percorso testuale causale e restituiscono le decisioni in `answers` in una sola risposta. `usage.output_tokens` vale zero. [Formato Decisions](https://openrouter.ai/skills/openrouter-decisions)

## Audio, immagini e job

| Metodo e percorso | Contratto |
|---|---|
| POST `/v1/audio/transcriptions` | Multipart `file`, `model`, `language`, `response_format`. Con Parakeet usare `verbose_json` e `diarization=true` |
| POST `/v1/audio/speech` | JSON `model`, `input`, opzionale `seed`. Restituisce WAV |
| POST `/v1/images/generations` | JSON `model`, `prompt`, `size` o `aspect_ratio` facoltativi, `response_format` da `b64_json` o `url` |
| POST `/v1/images/edits` | Multipart `model`, `prompt`, `image` o `image[]`, `size` o `aspect_ratio` facoltativi, `mask` PNG opzionale per i profili compatibili |
| POST `/image/queue` e `/audio/queue` | Accoda immagine o musica. Per musica usare `prompt`, `duration`, opzionale `lyrics` |
| GET e DELETE `/v1/jobs/{id}` | Stato o cancellazione del job del titolare |
| GET `/v1/artifacts/{id}` | File del job completato, soggetto a scadenza e allo stesso Bearer |
| POST `/image/retrieve`, `/audio/retrieve`, `/image/complete`, `/audio/complete` | Controllo e rilascio job in stile Venice con `queue_id` |

La trascrizione quasi real-time a blocchi invia clip PCM successive tramite multipart. Con Parakeet ogni richiesta assegna le etichette degli speaker nel proprio blocco. Per un’identità stabile fra blocchi, serve un client con riconciliazione o una diarizzazione finale sull’audio intero. I risultati vanno ricomposti aggiungendo l’offset del blocco ai timestamp. Il WebSocket nativo di NeMo non è esposto dal gateway.

Per HTTP 429 attendere il tempo indicato da `Retry-After` quando presente. Per HTTP 503 verificare disponibilità e pausa. Le risposte d’errore usano un oggetto `error` con `message`, `type` e `code`.

Per le immagini, usare `image_generation` in `GET /v1/models` per leggere dimensione predefinita, proporzioni, dimensioni suggerite, passo, limite in pixel, MIME e modalità di editing. Omettere `size` o usare `auto` per la dimensione predefinita. Usare `aspect_ratio` (per esempio `16:9`) e il campo `sizes_by_aspect_ratio` per scegliere una risoluzione nativa. Il limite nativo predefinito è 786.432 pixel. `compatible_output_sizes` associa i preset OpenAI più grandi, come `1024x1536`, alla risoluzione usata dal modello. Inference Box genera alla risoluzione nativa indicata e ricampiona il risultato alle dimensioni richieste. Per una maschera PNG con canale alfa, le aree trasparenti sono quelle da modificare.

Il server MCP `/mcp/media` espone `help`, che accetta `tool` e `model` e riporta esempi e limiti del profilo. Le operazioni asincrone restituiscono un ID. Fare polling con `job_status` o `GET /v1/jobs/{id}`; su completamento scaricare `result.url` con la stessa autenticazione e usare il `Content-Type` della risposta. Gli errori e le cancellazioni sono terminali. `job_cancel` e `DELETE /v1/jobs/{id}` annullano il lavoro e rimuovono l’output disponibile. Gli artefatti scadono dopo il tempo configurato, cinque minuti per impostazione predefinita.

Per il transcoding bidirezionale con FFmpeg e NVENC, vedere [FFmpeg remoto](remote-ffmpeg.md).

## Profili degli esperti Strata

`GET /v1/expert-profiles/{model}` restituisce ranking salvati, scelta predefinita, scelta della sessione e snapshot del worker caricato. L’endpoint richiede l’autorizzazione `/v1/expert-profiles` e l’accesso al modello selezionato. È disponibile sui Qwen4 configurati con un ranking Strata.

`POST /v1/expert-profiles/{model}` accetta `action` e i campi seguenti.

| Azione | Campi | Effetto |
|---|---|---|
| `capture` | `enabled` booleano | Attiva l’acquisizione al prossimo avvio del worker. Strata aggiorna lo snapshot fra richieste, con intervallo minimo di circa sei secondi. |
| `save` | `name` | Salva l’ultimo snapshot disponibile per il worker in esecuzione. Restituisce 409 mentre non c’è ancora uno snapshot. |
| `import` | `name`, `strp_base64` | Registra un file STRP compatibile con la geometria del modello. |
| `use` | `id` o `null` | Scelta per la sessione del gateway, al successivo caricamento. |
| `default` | `id` o `null` | Imposta il ranking persistente o ripristina quello del profilo di produzione. |
| `rename` | `id`, `name` | Cambia il nome visualizzato. |
| `remove` | `id` | Rimuove il ranking salvato. |

`GET /v1/expert-profiles/{model}/{id}` scarica il file STRP. Il pannello **Modelli → Profili esperti** gestisce le stesse operazioni sul modello scelto. La registrazione è facoltativa. Il file esportato è il ranking degli esperti, senza testo della conversazione.
