# Profili esperti Strata per Pascal

Questi ranking sono i file da 81.944 byte usati dai due profili Qwen4 Pascal della workstation di riferimento. Contengono le priorità di residenza delle coppie di esperti.

| Profilo | Asset | SHA-256 |
|---|---|---|
| Qwen4 Unsloth UD-IQ2_XXS | [qwen4-unsloth-expert-profile.bin](qwen4-unsloth-expert-profile.bin) | `f51e3cf4cc9abb725f765a58c0035e601f9121df73dad0b7729edbbf9599f463` |
| Qwen4 AtomicChat AD-IQ2_XXS | [qwen4-atomicchat-xxs-expert-profile.bin](qwen4-atomicchat-xxs-expert-profile.bin) | `ff1b29cc590c77a18b53e98be6c4df166377c3a9c87631dd9ce089c466be94b7` |

L'installer copia il ranking predefinito quando il percorso di destinazione è vuoto. Il catalogo scarica gli shard GGUF e il tokenizer dalle fonti indicate e costruisce localmente il trunk e l'indice con gli strumenti Strata della release Pascal. Il secondo shard resta intero e serve come PLE. Per una nuova installazione il proiettore riproducibile è il BF16 pubblicato da Unsloth. Se il proiettore Q8_0 atteso dal profilo è già presente, viene usato quello. [Origini, revisioni e checksum](../../deploy/pascal-catalog.json) · [Procedura di conversione Strata](https://github.com/Niko1221/Strata/blob/main/docs/QWEN4_35B.md#2-the-trunk-view-and-the-pack)
