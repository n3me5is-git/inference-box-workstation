# Architettura di Inference Box

Inference Box è un gateway Windows per una macchina con CPU e una GPU. L’app desktop avvia e ferma il processo di servizio e apre il pannello nel browser. Il Playground è un secondo eseguibile e può girare su un altro computer. Il processo locale del Playground inoltra le richieste all’origine API scelta nel modulo. Il pannello offre anche `/playground`, con gli stessi componenti frontend e un bridge autenticato verso l’API dell’orchestratore.

| Componente | Responsabilità |
|---|---|
| [Avvio e blocco istanza](../box/__main__.py), [tray](../box/tray.py) | Selezione root e home, avvio desktop o headless, arresto |
| [Runtime](../box/service.py) | Listener API, listener amministrativo, ingresso del tunnel e arresto coordinato |
| [API](../box/api.py) | Autorizzazione, cataloghi, alias, traduzione delle richieste e streaming |
| [Configurazione](../box/config.py), [chiavi](../box/security.py) | Profili, controlli delle impostazioni, hash delle credenziali |
| [Scheduler](../box/engine.py) | Code prioritarie, gestione dei processi engine, salute e scaricamento |
| [Job](../box/media.py) | Generazione immagine e musica, file temporanei e cancellazione |
| [Embedding multimodali](../box/embeddings.py) | Validazione dell’input inline ed esclusione dei riferimenti a file o URL |
| [Ricerca e Fetch](../box/web_tools.py) | Server MCP upstream riutilizzati dall’API Web e dalla chat |
| [Pannello](../ui/), [Playground](../playground/) | Gestione amministrativa e client demo indipendente |

## Ciclo di una richiesta

1. L’API identifica la chiave Bearer o il client LAN ammesso. Risolve il modello fisico dall’ID, dall’alias o dal suffisso del dispositivo.
2. Lo scheduler seleziona la coda CPU o GPU. All’interno di una coda precede la priorità maggiore e, a parità di priorità, la richiesta più vecchia. Una coda ha al massimo una richiesta in esecuzione. Le due code possono lavorare contemporaneamente. Prima di caricare un secondo worker sulla GPU, il router campiona VRAM e RAM libere e le confronta con il budget `gpu_memory` del profilo e le riserve configurate. Scarica i worker inattivi meno recenti se lo spazio non basta. I profili senza stima restano isolati sulla GPU. Un worker residente riutilizzato evita il caricamento dei pesi.
3. La Box riusa un worker compatibile. Quando cambia modello, dispositivo o profilo di contesto scarica il worker assegnato alla coda e ne avvia uno locale. Per alcuni worker genera prima un file di configurazione con i percorsi dei pesi.
4. L’API inoltra la richiesta e restituisce JSON, binario o SSE. I job media possono essere interrogati e cancellati. Una richiesta chat con ricerca esplicita esegue ricerca e Fetch prima di acquisire il worker di inferenza.
5. Il timer d’inattività scarica i modelli. Una pausa da pannello locale o da un processo monitorato fa rispondere le nuove richieste con HTTP 503. Le richieste attive terminano prima che la Box scarichi i loro worker.

## Perimetro e dati

- L’API ha un listener configurabile. Inference Box ammette l’uso senza Bearer da loopback e dalla LAN 192.168/16. L’origine loopback dedicata al tunnel richiede sempre un Bearer.
- Il pannello amministrativo usa un listener distinto. La configurazione iniziale dell’account è disponibile in loopback. Per metterla in LAN occorre impostare una nuova password. La pausa via API resta disponibile solo in loopback.
- Il Playground usa un’origine browser locale, verifica che le richieste provengano da essa e inoltra solo gli endpoint di inferenza ammessi dal client. Il collegamento HTTP all’origine scelta resta diretto, senza inoltro attraverso servizi di terzi o redirect automatici. Per altri client browser le origini esterne vanno elencate espressamente in `playground_origins`. La chiave viene ricordata nel local storage solo su scelta esplicita ed è associata all’origine API.
- Il servizio non salva prompt, conversazioni o query. Il Playground tiene i turni della chat nella memoria della scheda e li invia con la richiesta successiva. Le impostazioni persistono e contengono metadati dei profili. Inference Box salva le chiavi come hash e può conservarne una copia cifrata su richiesta. Le statistiche aggregate sono opzionali e in memoria. I file dei job restano sul server fino a scadenza, cancellazione o arresto. Caricando un documento in un altro indicizzatore, la conservazione di quell’indice dipende dal client.
- La ricerca invia al provider Web la query scelta dal client. Impostare `web_search_options.query` permette di inviare una query dedicata, ad esempio in una richiesta che contiene anche dati di progetto.

## Sviluppo e rilascio

Un cambio di contratto API va aggiornato in [riferimento API](api.md) e in [esempi](../examples/). Per un modello nuovo, aggiornare il profilo e la [tabella dei runtime](installation.md), verificare gli asset richiesti e provare almeno una richiesta sul dispositivo previsto. Un cambio di binario engine va accompagnato dall’identità del sorgente, dai parametri di build e dal link all’asset distribuito.

I test veloci si eseguono con `python -m pytest -q`. Le integrazioni sulla workstation usano [integration_check.py](../examples/integration_check.py). Il workflow Windows compila i due eseguibili e pubblica il gateway con tag `v*` e il Playground con tag `playground-v*` nello stesso repository. Entrambi gli eseguibili Windows includono il runtime e hanno uno script di build in `deploy`.

## Attività e caricamento PrismML

La console legge lo stato hardware e i filtri di utilizzo da GET /manage/activity con l’autenticazione amministratore. Il processo campiona CPU e RAM e, su sistemi NVIDIA con nvidia-smi, VRAM e utilizzo GPU. Le statistiche opzionali aggregano per ora, modello e identità della chiave. Le richieste LAN senza credenziali formano un gruppo separato senza memorizzare l’IP. Prefill e decode sono rapporti tra token e tempo misurato dal motore. Il tempo totale può includere coda, caricamento e ricerca, mentre l’esecuzione media misura il lavoro dopo l’assegnazione del worker. Per un motore CLI comprende anche la fase di inizializzazione del processo.

Lo stato dello scheduler include `resident.cpu` e `resident.gpu`. Il limite iniziale è due worker residenti sulla GPU, con 512 MiB di riserva VRAM e 1.024 MiB di riserva RAM. La configurazione avanzata del profilo accetta `gpu_memory` con `vram_mib`, `ram_mib` e, per i modelli con contesto variabile, `max_context` per delimitare la stima. Un profilo oltre la finestra misurata usa il percorso a worker unico. Le query brevi di embedding in Auto restano su CPU. Per i batch più lunghi, Auto può scegliere la GPU se è libera o se l’embedder rientra insieme ai worker residenti.

Il log facoltativo registra gli stessi metadati essenziali, esito ed endpoint. I file ruotano a 5 MB e il monitor mostra gli ultimi 100 eventi del filtro nella coda recente dei file. Il log non contiene credenziali, prompt, risposte o allegati.

La WebUI di PrismML passa dalla route /prisma/{model}/. Il gateway instrada solo gli asset e le operazioni richieste dalla WebUI con il worker del profilo scelto. La console e l’ingresso diretto applicano i rispettivi controlli di accesso; la WebUI rimane esclusa dal listener Cloudflare.
