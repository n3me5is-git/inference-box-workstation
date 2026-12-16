# Installazione di Inference Box su una workstation Windows

Occorrono Windows x64, PowerShell 7.2 o successivo, spazio per i modelli selezionati e driver NVIDIA compatibili con le build CUDA riportate nel catalogo. WhisperX, separazione vocale e conversione Qwen4 per Strata richiedono anche Python 3.12 con il launcher `py`. I pesi provengono dai rispettivi autori e seguono le relative licenze. Alcuni possono richiedere condizioni o account separati.

## Wizard da terminale

```powershell
.\deploy\Setup-InferenceBox.ps1
$root = Join-Path $env:LOCALAPPDATA 'Inference Box'
.\deploy\Setup-InferenceBox.ps1 -Root $root
```

Il menu mostra installazione o aggiornamento, riepilogo, avvio e rimozione dell'app. Usa le **frecce** per navigare, **Spazio** per cambiare le spunte, **Invio** per vedere il piano ed **Esc** per annullare. In aggiornamento le spunte partono dalla selezione salvata. Togliendo una spunta disabiliti il profilo e conservi i pesi. La rimozione guidata elimina l'app e i suoi collegamenti dopo conferma. Motori, modelli e configurazione restano disponibili per reinstallarla.

Una nuova installazione dal wizard propone 600 secondi di inattività, fino a due worker GPU residenti e riserve da 300 MiB di VRAM e 1.024 MiB di RAM. Accesso e chiavi seguono le impostazioni iniziali dell'app. Passa `-SkipPascalDefaults` per usare tutti i valori di fabbrica. Il wizard conserva la configurazione delle installazioni esistenti.

`-Action Install -SelectedModels bonsai-9b,whisperx-large-v3 -Plan` simula la selezione senza chiedere input alla console. Per scegliere una release diversa aggiungi `-Release`.

## Installare, modificare e aggiornare

Scarica i sorgenti della stessa release da installare e apri PowerShell nella loro cartella. Per un aggiornamento usa i sorgenti nuovi, così lo script legge anche le ricette e i profili introdotti dalla release.

```powershell
$root = Join-Path $env:LOCALAPPDATA 'Inference Box'
$setup = '.\deploy\Manage-InferenceBox.ps1'

& $setup -Mode Prepare -List
& $setup -Mode Prepare -Root $root -Models bonsai-9b,embeddinggemma-2 -Components ffmpeg -Plan
& $setup -Mode Prepare -Root $root -Models bonsai-9b,embeddinggemma-2 -Components ffmpeg
& $setup -Mode Install -Root $root -Release v0.1.0-preview.60 -Models bonsai-9b,embeddinggemma-2 -Components ffmpeg

# Installazione gestita già presente. Chiudere prima l’app dalla tray.
& $setup -Mode Update -Root $root -Models parakeet-v3 -DisableModels embeddinggemma-2 -Plan
& $setup -Mode Update -Root $root -Models parakeet-v3 -DisableModels embeddinggemma-2
```

- **Prepare** crea il layout, scarica i runtime e i pesi richiesti. Puoi usarlo prima di installare l’app.
- **Install** verifica l’archivio della release con `SHA256SUMS.txt`, valida la configurazione con l’eseguibile e crea `Inference Box.lnk`. L'applicazione si avvia dal collegamento.
- **Update** usa la stessa release se ometti `-Release`. Con un tag nuovo sostituisce l’eseguibile verificato. Mantiene chiavi, impostazioni, alias e le ricette locali modificate. Seleziona un modello esplicitamente con `-Models` o `-DisableModels` per cambiarne la disponibilità. Il flag di disabilitazione conserva i file per una futura riattivazione.
- **Plan** mostra i percorsi, le dipendenze e i modelli da predisporre a mano. Legge il manifest locale senza creare cartelle, scaricare file, lanciare processi o creare collegamenti. **WhatIf** fornisce la stessa anteprima tramite PowerShell.
- **Components** può aggiungere FFmpeg e cloudflared a un’installazione con qualsiasi selezione di modelli. Il tunnel si abilita nella console dopo aver configurato le credenziali.

Il catalogo distingue profili riproducibili, parziali e manuali. Per Qwen4 lo script scarica Strata Pascal, shard, tokenizer e proiettore. Il trunk e il pack vengono generati sul disco veloce e il ranking predefinito proviene da [resources/strata](../resources/strata). La schermata del piano distingue la conversione locale dai download. Durante la prima conversione serve spazio aggiuntivo per conservare shard e trunk.

Il wizard scarica anche i due binari immagine DP4A usati nella configurazione di riferimento e i modelli immagine con gli asset verificati. Per HOT-Step scarica la release CUDA 12.8, i runtime CUDA e i pacchetti ACE-Step, Stable Audio o MiniMax selezionati. Crea gli hard link nell’indice del motore così che ogni peso occupi spazio una sola volta.

Il wizard scarica anche il GGUF FLUX.2 Klein Q4_K_M verificato tramite SHA-256. L’installazione dei due GGUF causali System One rimane manuale. I nomi, gli SHA-256 verificati e i link ai pesi di origine sono nella [scheda di provenienza](../resources/model-sources.md).

## Avvio prima dell’accesso a Windows

Dal menu della tray o dalla finestra di Inference Box seleziona **Avvia prima dell’accesso**. Windows chiede il consenso amministrativo. Il servizio parte con un account virtuale dedicato di Windows e funziona anche con account Microsoft che accedono soltanto con Windows Hello. Inference Box non acquisisce una password. Se esiste l’attività pianificata della preview precedente, la configurazione la sostituisce con il servizio.

L’API e il pannello possono rispondere prima del login. Restano validi gli indirizzi, i profili dei modelli, le chiavi e le impostazioni del tunnel. Alla prima registrazione Inference Box copia le credenziali protette in `state/service-secrets`, con cifratura DPAPI e accesso NTFS riservato all’account del servizio, al proprietario e agli amministratori. **Avvia con Windows** controlla l’apertura della tray al login. **Esci** ferma il server e chiude la tray, mantenendo le impostazioni di avvio. **Arresta server** ferma solo il server. **Disattiva avvio prima dell’accesso** rimuove il servizio Windows.

Usa percorsi su volumi locali disponibili all’avvio. Per aggiornare arresta il server dalla tray, poi chiudi la tray. Prima di rimuovere l’installazione disattiva l’avvio prima dell’accesso.

## Layout su un solo disco o su più dischi

| Voce logica | Disco singolo | Esempio a due dischi |
|---|---|---|
| `Inference Box.lnk` | Nella radice indicata da `-Root` | Nella radice indicata da `-Root` |
| `Engines` | Nella radice di installazione | Junction verso `Engines` nella radice dati |
| `Orchestrator Server` | Nella radice di installazione | Junction verso `Orchestrator Server` nella radice dati |
| `Models\LLM\qwen4-*` | Dentro `Models\LLM` | Cartelle fisiche sul volume veloce, con shard, pack, PLE e proiettore |
| Altri `Models` | Dentro `Models` | Junction per categoria e per gli altri LLM verso il secondo volume |

```powershell
$dataRoot = Read-Host 'Percorso della cartella dati sul secondo volume'
& $setup -Mode Install -Root $root -DataRoot $dataRoot `
    -FastRoot $root -Release v0.1.0-preview.60 -Models bonsai-9b -Plan
```

Rimuovi `-Plan` quando hai verificato il piano e puoi scrivere nelle radici scelte. Se `-DataRoot` e `-FastRoot` mancano, entrambi coincidono con `-Root`. Le junction sono collegamenti a directory NTFS, quindi i file hanno una sola copia fisica e i profili continuano a usare percorsi relativi alla radice logica. Imposta `-FastRoot` a una directory su SSD NVMe per i Qwen4 con streaming dal disco, anche se la radice dati è su un disco più lento. Il proiettore condiviso tra Unsloth e AtomicChat rimane sul volume veloce.

Scegli una radice nuova per un’installazione preesistente non gestita dallo script. Lo script rifiuta il riutilizzo di directory reali o junction con una destinazione diversa. Per trasferire una cartella già in uso, arresta il servizio, copia il contenuto sul nuovo volume e verifica i file prima di sostituire il percorso precedente con una junction. Gli hard link fra file sono utili per indici interni sullo stesso volume, come HOT-Step, e richiedono che originale e indice stiano sullo stesso volume.

Le directory degli engine, dei modelli scaricati e dell’app conservano `SOURCE.txt`. Gli archivi di download dei runtime e della release vengono estratti in una directory temporanea e rimossi a fine procedura. La directory `Orchestrator Server\InferenceBox` contiene soltanto l’eseguibile e la provenienza. Il codice sorgente, gli ambienti Python di sviluppo e i risultati di benchmark possono risiedere in una cartella separata.

## Modelli ed engine

Il file [profili](../profiles/workstation.json) contiene i nomi esatti di eseguibili, pesi, proiettori e parametri. Il catalogo API pubblica i profili abilitati i cui asset risultano disponibili.

Con `idle_seconds` maggiore di zero, le richieste immagine compatibili usano `sd-server_DP4a_AVX2.exe` accanto a `sd-cli_DP4a_AVX2.exe`. Il processo con i pesi caricati segue il timeout dello scheduler e può liberare memoria in anticipo se arriva un altro modello. Il binario server è opzionale. I controlli senza equivalente SDAPI e le reference FLUX mantengono il percorso CLI. Stable Audio conserva il worker tra job completati, mentre i job asincroni HOT-Step di ACE-Step e MiniMax chiudono il processo per rimuovere i risultati trattenuti dalla coda interna. La scadenza degli artefatti rimane configurata separatamente.

| Categoria | Modelli e configurazione | Provenienza engine |
|---|---|---|
| LLM e vision | Bonsai 27B 16/24/32K, 64K opzionale. Bonsai 9B e Gemma E4B con preset fino a 96K | [PrismML Pascal](https://github.com/n3me5is-git/pascal-inference-engines/releases/tag/prism-qwen4-pascal-v0.1.1) |
| Qwen4 su Strata | Unsloth UD-IQ2_XXS e AtomicChat Uncensored AD-IQ2_XXS da 16K a 96K. Pesi, pack e PLE sul volume veloce. KV cache Q4_0, proiettore GPU su richiesta con 1 GiB di margine, ripiego su CPU e scaricamento dopo 10 s | [Strata Pascal 0.1.77.1](https://github.com/n3me5is-git/Strata/releases/tag/pascal-unified-v0.1.77.1) |
| Decisioni | Elephant 1 9B e Joey 1 2B, GGUF Q4_K_M, quattro slot da 3.072 token | Lo stesso eseguibile `PrismML/runtime/llama-server.exe`, percorso System One causale testuale |
| Embedding e OCR | EmbeddingGemma 2 più proiettore, Qwen3 Embedding 0.6B, MiniCPM OCR | Stesso PrismML. EmbeddingGemma usa anche FFmpeg e FFprobe per video e WebP |
| STT | Parakeet TDT 0.6B v3 con Nemotron Diarization, Nemotron 3.5 Streaming | [Sorgente NVIDIA NeMo‑Speech.cpp](https://github.com/NVIDIA/NeMo-Speech.cpp) · [Release Pascal usata](https://github.com/n3me5is-git/pascal-inference-engines/releases/tag/nemo-speech-pascal-v0.3.1) |
| TTS | Zonos3 Mini con riferimento vocale italiano Ginevra, VoxCPM2 | [Audio.cpp Pascal e runtime CUDA](https://github.com/n3me5is-git/pascal-media-engines/releases/tag/candidate-49133552322) |
| Immagini | Z‑Image Turbo, SoLordZ v2, Qwen‑Image 2.1 Turbo, Chatr Labs Omni, FLUX.2 Klein 4B | stable-diffusion.cpp Pascal DP4A. Vedere l’inventario engine nel [repo pubblico](https://github.com/n3me5is-git/pascal-inference-engines) |
| Musica | ACE-Step, Stable Audio, MiniMax | HOT-Step CPP 1.6.0 CUDA 12.8 |

La configurazione di riferimento usa `ffmpeg.exe` e `ffprobe.exe` in `Engines\FFmpeg\runtime`, build FFmpeg 9.1 per NVENC 13.0. SHA-256 dello ZIP `09bf5bc61e6c3570c34bc335562eb13c1ff8d228ef3a4bf69737f193469d7c31`. H.264 e HEVC NVENC sono stati provati sulla GTX 1070 Ti. [Distribuzione NVENC 13.0](https://github.com/buzlet/ffmpeg-nvenc-legacy/releases/tag/v9.1-nv13.0-r1)

I profili `qwen4-unsloth` e `qwen4-atomicchat-xxs` espongono gli ID con suffissi `-16k`, `-24k`, `-32k`, `-64k` e `-96k`. I pesi, i pack, i PLE e i profili degli esperti risiedono nelle rispettive sottocartelle di `Models\LLM` sul volume veloce. AtomicChat condivide il proiettore fisico di Unsloth sullo stesso volume. [AtomicChat Uncensored XXS](https://huggingface.co/AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF)

Su tutti i profili Qwen4 Strata il proiettore si avvia quando un'immagine richiede un nuovo embedding. Sulla GTX 1070 Ti della workstation il profilo prova la GPU con almeno 1.024 MiB di VRAM disponibile e passa alla CPU se manca spazio. Dopo 10 secondi senza immagini il processo viene scaricato. La cache degli embedding può servire immagini già elaborate anche a proiettore spento.

Per il confronto di velocità usa `qwen4-unsloth-32k`. I profili Strata usano KV Q4_0, riserva VRAM da 640 MiB, esperti residenti in RAM con cache GPU automatica, PLE in I/O diretto e batch prefill da 4.096. MTP neurale e lookup sono spenti. Il proiettore si carica su richiesta. Lo scheduler scarica gli altri worker Strata prima di assegnare la VRAM a un profilo Strata diverso, così `--expert-cache auto` sceglie la dimensione della cache dopo il rilascio delle risorse.

Unsloth usa il ranking appreso salvato come `expert-profile.bin` nella cartella `strata`. Conserva i ranking di benchmark e le misure fuori dal layout di produzione.

Sui Bonsai l’API può attivare e disattivare il thinking e assegnargli un budget. Il template del 27B accetta `low`, `medium` e `xhigh`. PrismML traduce `high` in `xhigh` conservando il budget associato a `high`. Per il 9B i livelli regolano il budget e il template usa lo stesso interruttore di thinking.

## Configurazione

- `--home` indica la cartella di stato e del file locale `profiles\workstation.json`. `--root` indica la radice con `Models` ed `Engines`. `--profiles` seleziona un file di profili esplicito. Un pacchetto senza profili esterni usa la copia distribuita con l’EXE.
- Ogni profilo dichiara `id`, `kind`, `adapter`, `assets`, `command`, `modes` e `mode_args`. `env` imposta variabili del processo. `engine_config` genera una configurazione del worker se l’engine la richiede. I segnaposto includono `{box}`, `{models}`, `{engines}`, `{port}` e `{engine_config}`. Gli adapter CLI aggiungono segnaposto per output e parametri a seconda della modalità.
- `state\settings.json` contiene porte, autenticazione, origini Playground, registrazione, alias, priorità e attivazione. `state\credentials.json` contiene password e chiavi sotto forma di hash. Il pannello permette di ricaricare i profili senza riavviare. Porte e origini del browser si applicano dal riavvio successivo.
- `state\engine-config` contiene configurazioni generate per alcuni worker, per esempio Audio.cpp. `artifacts` contiene solo gli output temporanei dei job. I file generati scadono dopo 300 secondi per default. `state\tunnel.json` conserva le opzioni del tunnel e l’eventuale token cifrato con DPAPI per l’account Windows che avvia l’app. GitHub ospita codice e release. Modelli, file locali di stato, chiavi, output e venv restano sulla workstation.

### Contesti e comandi dal pannello

**Modelli** raggruppa Bonsai 27B sotto una sola ricetta. **bonsai-24k** resta l’ID di base. **bonsai-16k**, **bonsai-32k** e **bonsai-64k** sono le varianti compatibili con gli ID precedenti. Per pubblicarne una nuova scegliere **Aggiungi contesto**, impostare ID e numero di token, quindi **Salva profilo**. Il file di profilo esterno conserva il cambiamento. La variante può usare argomenti engine dedicati. **Avvio engine** mostra il percorso dell’eseguibile, il vettore degli argomenti in ordine, gli argomenti per dispositivo e la configurazione avanzata. L’eseguibile resta quello installato per il profilo.

In **Catalogo API** si possono filtrare contesti, dispositivi e alias. In **Chiavi API** togliere la spunta a **Tutti i modelli** e scegliere gli ID consentiti. **Modifica** aggiorna i permessi di una chiave esistente senza cambiare il token.

### Pausa quando parte un gioco

In **Impostazioni** si possono elencare eseguibili che sospendono l'inferenza. L'opzione Steam usa il contatore GPU di Windows per rilevare processi di giochi installati in `steamapps\common`, con attività 3D o compute pari ad almeno il 5%. Segue il gioco fino alla chiusura. Durante la pausa l'orchestratore risponde `503` alle nuove richieste, lascia terminare quelle in corso e scarica i worker, inclusi i processi figli. Alla ripresa, la prima richiesta ricarica il modello richiesto.

## Avvio e client

**Avvia con Windows** è disponibile nella finestra nativa e nel menu della tray. Attiva l’avvio all’accesso per l’utente Windows corrente. Inference Box avvia l’API con la finestra chiusa e lascia disponibile l’icona nell’area di notifica.

Il collegamento `Inference Box.lnk` lancia il servizio sul PC server. Sul PC client apri `InferenceBox-Playground.exe` e incolla l’indirizzo base API dalla pagina **Endpoint** della console. La porta 8783 del Playground ascolta solo in loopback sul PC client. Il menu nella tray riapre il browser o termina il client. Il Playground integrato è disponibile sulla porta del pannello al percorso `/playground`. Il pannello della workstation usa per impostazione predefinita la porta 8781. La porta 8782 sul server è l’ingresso loopback per Cloudflared e richiede una chiave API. Per un tunnel nominale, configura questa origine e abilita **Salva token** e **Avvia con Inference Box** nel pannello per l’avvio automatico. Il token è utilizzabile dallo stesso account Windows.
