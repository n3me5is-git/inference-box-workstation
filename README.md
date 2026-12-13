# Inference Box

Orchestratore Windows per testo, vision, decisioni System One, embedding, immagini, parlato e musica. La piccola app desktop avvia il servizio, apre le impostazioni e si riduce nell’area di notifica. Il browser gestisce profili, chiavi, monitoraggio e tunnel.

[Architettura e codebase](docs/architecture.md) · [API e integrazioni](docs/api.md) · [API native](docs/native-api.md) · [MCP multimediale](docs/media-mcp.md) · [Separazione audio](docs/audio-separation.md) · [Installazione, aggiornamento e layout](docs/installation.md) · [Esempi e Playground](examples/README.md) · [Risultati dei test](docs/validation.md) · [FFmpeg remoto](docs/remote-ffmpeg.md)

## Installazione su Windows

Avvia il wizard PowerShell dalla cartella dei sorgenti. Usa le frecce per navigare, **Spazio** per mettere o togliere la spunta e **Invio** per vedere il piano. Puoi installare, modificare i profili, avviare o rimuovere l’app gestita.

```powershell
.\deploy\Setup-InferenceBox.ps1
```

Usa PowerShell 7.2 o successivo da una copia dei sorgenti della release. Scegli i modelli con l’ID di catalogo. Il seguente esempio mostra il piano e poi installa Bonsai 9B e Qwen3 Embedding sullo stesso disco.

```powershell
$root = Join-Path $env:LOCALAPPDATA 'Inference Box'
.\deploy\Manage-InferenceBox.ps1 -Mode Prepare -List
.\deploy\Manage-InferenceBox.ps1 -Mode Install -Root $root -Release v0.1.0-preview.58 -Models bonsai-9b,qwen3-embedding -Plan
.\deploy\Manage-InferenceBox.ps1 -Mode Install -Root $root -Release v0.1.0-preview.58 -Models bonsai-9b,qwen3-embedding
```

Apri **Inference Box.lnk** nella cartella scelta. Con i valori iniziali la console è su `http://127.0.0.1:8781` e l’API su `http://127.0.0.1:8780`. La console usa inizialmente `admin` / `admin` da loopback. Imposta una password personale prima di abilitarla in LAN.

`Prepare` prepara le directory e scarica i componenti scelti. `Install` aggiunge l’eseguibile e il collegamento. `Update` applica la release indicata e aggiorna le dipendenze in base al catalogo del sorgente usato. `-Models` aggiunge o riabilita profili. `-DisableModels` li disabilita conservandone i pesi. Lo script mostra i modelli che richiedono un pack o asset preparati a parte.

### Cartelle e prestazioni

```text
Inference Box/
  Engines/                          Runtime, DLL e SOURCE.txt
  Models/                           Pesi, proiettori e pack per categoria
  Orchestrator Server/
    InferenceBox/                   InferenceBox.exe e SOURCE.txt
    profiles/workstation.json       Profili installati e modificabili
    state/                          Impostazioni e credenziali locali
  Inference Box.lnk
```

Su un disco solo le directory sono fisiche. Con `-DataRoot` puoi conservare i runtime e la maggior parte dei modelli su un secondo volume. Le junction fanno apparire quei percorsi sotto la radice principale. Con `-FastRoot` tieni i profili Qwen4 con streaming degli esperti sul volume NVMe, inclusi pack e shard PLE. Mantieni le tre radici quando aggiorni. [Layout a uno o più dischi e sorgenti dei modelli](docs/installation.md)

Il pannello **Modelli** consente di modificare contesto e comando del motore. **Catalogo API** mostra i nomi pubblicati e gli alias. **Chiavi API** usa gli stessi ID per le autorizzazioni. I preset Pascal partono dai risultati della configurazione di riferimento con GTX 1070 Ti. [Prove di integrazione](docs/validation.md)

## API

| Percorso | Uso |
|---|---|
| `GET /health`, `GET /v1/models`, `GET /v1/models/{id}` | Stato e modelli abilitati visibili con la chiave corrente |
| `GET /v1/catalog`, `GET /models?type=image` | Catalogo comune, con filtri come `image`, `audio`, `music`, `tts` e `stt` |
| `GET /v1/context`, `PUT /v1/context` | Contesto del profilo virtuale `custom` per il titolare della richiesta |
| `POST /v1/chat/completions`, `/v1/completions` | Completions PrismML, anche SSE |
| `POST /v1/responses` | Sottoinsieme testuale senza streaming con tool opzionale `web_search` |
| `POST /v1/embeddings` | Vettori via PrismML |
| `POST /v1/audio/transcriptions` | Multipart NeMo. Usare `verbose_json` con Parakeet per la diarizzazione |
| `POST /v1/audio/speech` | Zonos o Vox, uscita WAV |
| `POST /v1/images/generations` | Una immagine, `b64_json` o URL a scadenza |
| `POST /image/queue`, `/audio/queue` | Job immagine o musica, con `queue_id` |
| `GET /v1/jobs/{id}`, `DELETE /v1/jobs/{id}` | Stato e cancellazione |
| `POST /image/retrieve`, `/audio/retrieve`, `/image/complete`, `/audio/complete` | Controllo e rilascio del job in stile Venice |
| `POST /augment/search`, `/v1/search` | DuckDuckGo con campo `query` |
| `POST /mcp`, `/mcp/duckduckgo`, `/mcp/fetch` | MCP Streamable HTTP stateless con DuckDuckGo e Fetch, insieme o separati |

Con `web_search_options` o il tool `web_search`, Chat Completions invia la query al provider web e consegna al modello estratti e link. L’app impacchetta [DuckDuckGo MCP](https://github.com/nickclyde/duckduckgo-mcp-server) e il server di riferimento [Fetch MCP](https://github.com/modelcontextprotocol/servers/tree/main/src/fetch). L’endpoint di ricerca e la ricerca del modello usano gli stessi componenti. In modalità Auto, la Box prova DuckDuckGo MCP, poi Yahoo, Mojeek e Wikipedia, infine DuckDuckGo Instant Answers. Per impostazione iniziale effettua fino a due tentativi per query e usa solo provider senza chiave. Per la vision passare una data URL JPEG, PNG o WebP inline. La UI PrismML è attivabile nel pannello sotto `/prisma/`.

Gli alias virtuali si impostano dal pannello. Per esempio `chat-fast` punta a `bonsai-9b`. Il modello `custom` parte da Qwen4 Unsloth con 32.768 token. Una chiave con permesso `/v1/context` può cambiarlo con `{"profile":"qwen4-unsloth","context_length":65536}`. Gli alias fissi come `qwen4-unsloth-64k` scelgono il profilo senza modificare `custom`. Ogni LLM ha anche un alias indipendente con suffisso `-custom`, configurabile con `PUT /v1/context/{id}`. Una singola richiesta può indicare `context_length` entro il limite del catalogo.

Su Chat Completions usare `reasoning_effort` con `none`, `low`, `medium` o `high`. Su Responses usare `reasoning.effort`. La Box traduce i livelli in budget del backend per i modelli che dichiarano supporto. Per un limite esplicito, Chat Completions accetta anche `reasoning_budget_tokens` fino a 8.192.

## Accesso, risorse e retention

Le chiavi vengono mostrate una sola volta e salvate come hash. Possono essere limitate per modello e per endpoint. L’esenzione LAN riconosce `192.168.0.0/16` e loopback dall’indirizzo della connessione. Porte e indirizzi si applicano al prossimo avvio.

La scheda **Attività** mostra risorse, richieste e prestazioni. I filtri per periodo, origine, categoria e modello si applicano anche al log. Le statistiche aggregate sono facoltative e rimangono in RAM fino a sette giorni durante la vita del processo. Il log è un’opzione separata e conserva solo metadati in due file a rotazione.

Con **Playground PrismML** attivo, la voce **PrismML** apre un selettore dei profili abilitati per chat o visione nel motore. Il profilo predefinito per custom viene proposto quando disponibile. Scegli un profilo e apri la WebUI in una nuova scheda. Ogni scheda conserva il proprio modello nell’URL e usa la stessa coda dell’API.

Il pannello **Endpoint** genera indirizzi copiabili per Chat Completions, Responses, MCP e le altre API. Si può passare tra IP LAN, hostname, Tailscale e domini rilevati nell’output di cloudflared mentre il connettore è in esecuzione. Il pannello desktop mostra l’URL base dell’API e l’indirizzo della console. In **Impostazioni → Runtime e accesso**, **Consenti impostazioni dalla LAN** abilita l’accesso alla console sulla porta amministrativa dopo il riavvio e richiede una password amministratore personalizzata. L’opzione è spenta di default. La console ammette il loopback e, quando abilitata, gli indirizzi privati IPv4 della LAN.

Il tunnel usa un ingresso loopback separato, inizialmente sulla porta **8782**, che richiede sempre una chiave e presenta solo il servizio di inferenza. Con un tunnel nominale, configurare l’origine Cloudflare per la porta di ingresso e fornire il token nel pannello. È possibile salvarlo cifrato per l’account Windows con DPAPI e attivare l’avvio automatico a ogni apertura di Inference Box. Il tunnel richiede almeno una chiave API attiva. Inference Box legge il dominio effimero o gli hostname concreti direttamente da stdout e stderr di cloudflared. Mostra i domini configurati per l’ingresso protetto; per un tunnel con più servizi, i domini delle altre app restano fuori dall’elenco. I Quick Tunnels Cloudflare supportano le richieste senza SSE. [Documentazione Cloudflare](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)

Il server esegue un lavoro per dispositivo alla volta. La GPU può mantenere più worker residenti se il budget del nuovo profilo e il margine di VRAM e RAM lo consentono. Il timer di inattività li scarica. È possibile indicare più nomi di gioco o invocare localmente `POST /manage/pause` dal pannello autenticato. Le nuove richieste ricevono `503` durante la pausa. Le richieste già in esecuzione completano il lavoro prima dello scaricamento.

Il log opzionale contiene metadati, senza prompt o file inviati. Le statistiche aggregate sono opzionali e in RAM. La cache del prefisso del modello, le statistiche e il log partono disattivati. I job sono in RAM. I file multimediali sono visibili al titolare del job per 5 minuti per impostazione iniziale e vengono rimossi quando si cancella il job, allo spegnimento o alla ripartenza dopo uno stop anomalo. Un timeout d’inattività a zero fa scaricare il modello dopo ogni richiesta.

## Engine e sviluppo

| Categoria | Engine Windows |
|---|---|
| LLM, vision, embeddings | [PrismML Pascal, CUDA 12.4.1](https://github.com/n3me5is-git/pascal-inference-engines/releases/tag/prism-qwen4-pascal-v0.1.1) |
| STT e diarizzazione | [NeMo‑Speech.cpp, build CUDA nativa sm_61](https://github.com/n3me5is-git/pascal-inference-engines/releases/tag/nemo-speech-pascal-v0.3.1) |
| TTS | [Audio.cpp Pascal, CUDA 12.4, build `candidate-49133552322`](https://github.com/n3me5is-git/pascal-media-engines/releases/tag/candidate-49133552322) |
| Immagini | stable-diffusion.cpp Pascal DP4A |
| Musica | HOT-Step CPP 1.6.0 CUDA 12.8 |

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt pytest
python -m pytest -q
```

`deploy/Build-Windows.ps1` e `deploy/Build-Playground.ps1` usano PyInstaller. Il [workflow Windows](.github/workflows/windows.yml) compila orchestratore e Playground nello stesso repository. I tag `v*` pubblicano insieme lo ZIP dell’orchestratore, il Playground e `remote_ffmpeg.exe`. I tag `playground-v*` possono pubblicare il Playground separatamente. Vedere [uso del Playground](examples/README.md#playground), [uso del companion FFmpeg](docs/remote-ffmpeg.md) e [installazione](docs/installation.md). Pesi, archivi degli engine, venv, credenziali e output rimangono sulla macchina di inferenza.

## Verifica sulla workstation

Le prove di riferimento hanno verificato chat Bonsai, Gemma e Qwen4, WAV Zonos e Vox, PNG Z-Image, un job ACE-Step e l’ingresso tunnel autenticato. Per RAG, embedding multimodali, OCR, tool calling e diarizzazione concorrente vedere le [prove di integrazione](docs/validation.md).

Audio.cpp Pascal usa CUDA Graphs per i profili TTS. Sui due campioni italiani le mediane a modello residente sono migliorate del 12–14% per Zonos e del 3–5% per Vox. Attraverso il gateway, il campione breve ha prodotto 4,67 s di audio con Zonos in 0,66 s a caldo e 7,20 s di audio con Vox in 3,32 s a caldo.
