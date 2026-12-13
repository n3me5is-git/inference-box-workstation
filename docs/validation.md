# Prove di integrazione sulla workstation

## Decisioni System One e Strata

Sulla GTX 1070 Ti, `/v1/decisions` ha caricato Elephant 1 e Joey 1 in GGUF Q4_K_M tramite PrismML. Entrambe le risposte hanno riportato `output_tokens: 0`. In una prova separata di tre quesiti per richiesta, con quattro slot da 3.072 token e senza cache RAM, queste sono le mediane su otto richieste per lunghezza, dopo il warm-up.

| Modello Q4_K_M | 410 token logici | 4.442 token logici | VRAM totale a server pronto |
|---|---:|---:|---:|
| Elephant 1 | 587 ms | 2.779 ms | 5.951 MiB |
| Joey 1 | 162 ms | 730 ms | 1.931 MiB |

La prova usa attenzione causale e quattro casi sintetici ripetuti. Il test di controllo del carico ha ricevuto `503` dopo la pausa manuale. Un nuovo POST dopo la riattivazione ha caricato Qwen4 Unsloth 32K via Strata e ha restituito «Terra». Il catalogo ha pubblicato anche il profilo Strata da 98.304 token.

Con la preview.32 installata, i due Qwen4 Strata a 96K hanno elaborato gli stessi prompt con MTP e ricerca web disattivati e 256 token generati. Entrambi i backbone erano su C. I tempi totali includono il gateway e lo streaming.

| Modello | Prompt | Prefill | Decode | Totale |
|---|---:|---:|---:|---:|
| Unsloth UD-IQ2_XXS | 11.525 token | 493,7 tok/s | 41,6 tok/s | 29,54 s |
| Unsloth UD-IQ2_XXS | 25.029 token | 473,7 tok/s | 39,6 tok/s | 59,34 s |
| SC117 UD-IQ2_XS | 11.525 token | 362,3 tok/s | 26,0 tok/s | 41,72 s |
| SC117 UD-IQ2_XS | 25.029 token | 431,8 tok/s | 33,0 tok/s | 65,82 s |

Una richiesta vision con SC117 96K è terminata in 16,76 s e ha lasciato aperto il processo del proiettore. Dopo 12 s di inattività il processo era terminato. Il secondo invio della stessa immagine ha riusato l'embedding, ha processato cinque token nuovi e ha completato la risposta in 0,92 s. Subito dopo, EmbeddingGemma 2 su CPU ha restituito 768 dimensioni. Il PID CUDA di Strata è rimasto lo stesso. Una prova separata di pausa manuale ha scaricato il worker Strata.

## Prove del 6 dicembre

GTX 1070 Ti 8 GB, Ryzen 5 1600, 16 GB di RAM e Windows 10. Esecuzione del 6 dicembre 2026 con gli engine indicati in [installazione](installation.md). I tempi sono misure di singole richieste attraverso il gateway. Servono a verificare il flusso e il costo del primo caricamento.

| Prova | Risultato osservato |
|---|---|
| EmbeddingGemma 2 GPU | 768 dimensioni per testo, PNG, JPEG, WebP, WAV PCM, FLAC finito, MP3, MP4 e WebM. Verificati anche un singolo vettore da testo, immagine, audio e video insieme e un batch di tre input eterogenei |
| Lavoro agentico Qwen4 | La query breve «Python pathlib» ha restituito cinque fonti. Qwen4 ha chiamato una function tool, il client ha consultato la documentazione Python con Fetch MCP e ha inviato la risposta al modello. Il codice finale passa il parsing AST e usa `encoding="utf-8"` |
| OCR MiniCPM | Una pagina di articolo reale con testo e tabelle ha restituito 1.150 caratteri, includendo il riferimento FCCU. Due esecuzioni hanno richiesto 38–42 s, con il caricamento incluso |
| RAG | Quattro passaggi testuali, incluso il testo OCR, e due immagini indicizzati con Gemma GPU. Query e recupero con Gemma CPU. Qwen4 ha restituito 42 ore e il ticket AR-17, citando `[procedura]` |
| Trascrizione a blocchi | Tre WAV PCM italiani da 15 s inviati a Parakeet GPU con richieste sovrapposte. Completati in 7,84 s dal primo invio. I blocchi hanno restituito 39, 39 e 40 parole, con timestamp ed etichette dei parlanti |
| Playground Windows | Il PC client ha letto 51 voci dal catalogo della workstation via LAN. Una richiesta GPU ha restituito un vettore da 768 dimensioni. La chat dall’EXE pubblicato ha risposto «Marte» in 14,4 s, con avvio dell’engine incluso. Fetch MCP ha restituito 1.500 caratteri di Markdown passando dall’EXE pubblicato e dal gateway 0.1.0-preview.6 |

Nel test RAG, la similarità densa ha messo il passaggio giusto secondo per la domanda di procedura, terzo per il riferimento all’articolo e primo per il rettangolo rosso. Il criterio ibrido ha portato in testa il passaggio procedurale nella seconda esecuzione. L’esempio filtra anche per tipo di documento prima di scegliere i passaggi da fornire alla sintesi. La sintesi osservata ha impiegato circa 50–57 s con Qwen4, dopo il passaggio dalla GPU usata per l’indicizzazione.

La query Web più specifica inizialmente ha restituito HTTP 502. La prova tecnica riuscita usa una query più corta e una seconda lettura della fonte ufficiale. Il decoder ha accettato il FLAC salvato come file. Il campione generato direttamente in pipe senza un conteggio finale dei campioni è stato respinto. I tre upload STT sono una simulazione a blocchi. La valutazione delle identità dei parlanti si limita ai singoli blocchi.

## Playground 0.2.0 e profili virtuali

L’EXE del Playground ha prodotto via LAN un WAV in italiano con Zonos3 Mini in 10,8 s. Il risultato era riproducibile e scaricabile dalla pagina. Il comando **Esci dal Playground** ha fermato l’EXE. Il Playground integrato ha restituito HTTP 200 e un WAV da 264.644 byte con lo stesso modello.

Il catalogo installato ha restituito 65 voci, inclusi i preset 16K, 24K, 32K e 64K dei due Qwen4. Attraverso `qwen4-unsloth-64k`, una richiesta breve ha restituito «Marte» in 36,3 s con caricamento del modello incluso. La finestra era impostata a 65.536 token. Il prompt usato era di una sola frase.

[Script della prova](../examples/integration_check.py) · [Istruzioni](../examples/README.md)

## Contesti e FLUX sulla GTX 1070 Ti

I profili Bonsai 9B e Gemma E4B hanno entrambi risposto «Marte» a una domanda breve con 98.304 token configurati. I tempi osservati, con caricamento incluso, sono 21,3 s e 26,4 s. Questa prova misura l’avvio e la generazione breve a quella configurazione. FLUX.2 Klein ha prodotto un PNG 512×512 in 48,3 s tramite il gateway.

## API native sulla workstation

La versione `0.1.0-preview.11` ha restituito la scheda delle capacità per tutti i 19 profili di base attivi. Le prove usano un riferimento WAV generato per il collaudo.

| Prova | Risultato osservato |
|---|---|
| Zonos3 Mini | Il preset `ginevra` ha prodotto un WAV via API compatibile. La clonazione da WAV è riuscita. L’operazione `encode_reference` ha restituito un artefatto `speaker_embedding`, riutilizzato per una nuova sintesi. La risposta SSE ha emesso cinque eventi audio delta. |
| VoxCPM2 | Sintesi riuscita con WAV di riferimento, transcript di continuazione e descrizione della voce. Via LAN lo stream PCM ha restituito 122.880 byte. |
| NeMo Speech | Parakeet ha restituito 17 parole temporizzate con le opzioni native e una seconda chiamata ha segmentato il parlante. Il WebSocket di Nemotron ha emesso eventi parziali e finali per lo stesso testo italiano. |
| MiniCPM OCR | Il campo nativo `typical_p` ha accompagnato una richiesta con immagine inline. Risposta «STAZIONE TORINO - BINARIO 4». |
| FLUX.2 Klein | PNG 512×512 con step, guida e sampler espliciti. Un secondo test con immagine di riferimento ha restituito un PNG in 39,1 s. |
| ACE-Step | Job HTTP 202 con BPM, temperatura di pianificazione e step di sintesi. Il WAV si è scaricato via API. |
| Stable Audio 3 | Rifinitura con WAV di sorgente, sampler Euler e forza di denoise configurata. Il WAV si è scaricato via API in 40,4 s dal job. |
| MiniMax Music 3 | Generazione da testo con step, CFG e temperatura LM espliciti. Il job ha restituito un WAV tramite API in 57,6 s. |

## Coesistenza GPU e concorrenza CPU sulla workstation

GTX 1070 Ti da 8 GiB, sessione di prova separata, un solo lavoro GPU alla volta. I valori sono l’uso totale della VRAM osservato da `nvidia-smi` dopo la risposta.

| Prova | Worker GPU residenti | VRAM |
|---|---|---:|
| Gemma E4B a 24K | Gemma E4B | 3.965 MiB |
| Sintesi vocale Zonos3 Mini con Gemma caldo | Gemma E4B e Zonos3 Mini | 5.272 MiB |
| EmbeddingGemma 2 su GPU con Gemma caldo | Gemma E4B ed EmbeddingGemma 2 | 6.066 MiB |

Dopo la sintesi, la richiesta successiva a Gemma ha riusato lo stesso processo. Il prompt ripetuto ha impiegato circa 229 ms con il riuso del prefisso abilitato nell’istanza di prova. Entrambe le richieste hanno ricevuto HTTP 200 quando Gemma generava su GPU ed EmbeddingGemma 2 lavorava su CPU. Lo stato del router mostrava le due code attive nello stesso momento.
