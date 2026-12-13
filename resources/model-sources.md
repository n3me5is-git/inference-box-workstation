# Provenienza dei pesi di riferimento

| File atteso sotto `Models` | SHA-256 del GGUF di riferimento | Fonte |
| --- | --- | --- |
| `Image/flux2-klein-4b/flux-2-klein-4b-Q4_K_M.gguf` | `0b25d143c8469b342bc5af3bce92b783bf6b0636d285f7b2f75e38af63af9a15` | [GGUF Unsloth verificato](https://huggingface.co/unsloth/FLUX.2-klein-4B-GGUF/blob/a09d5bb51ac4000ccd9643d10e9db3ed14200508/flux-2-klein-4b-Q4_K_M.gguf) |
| `Decision/elephant-1/elephant-1.Q4_K_M.openjev-causal.gguf` | `3c6e5d458ed1d02a2f954fa91bf51855c8a85aab91d4e79d48073384c1c82d7a` | [Pesi originali](https://huggingface.co/baselabs/elephant-1), [GGUF standard Q4_K_M](https://huggingface.co/mradermacher/elephant-1-GGUF/blob/c7bf9e934378f1cefb24bb1dee08107d15c3f77d/elephant-1.Q4_K_M.gguf), [patch di conversione OpenJEV](https://huggingface.co/PsychoLogic/elephant-1-Q8_0-GGUF/blob/main/patches/0001-conversion-add-elephant-1-detector-openjev-slot-lett.patch) |
| `Decision/joey-1/joey-1.Q4_K_M.openjev-causal.gguf` | `679053b11c8cbbd7b8a4ab0e771571b277b5345bf16232ef8741f257e2f267cc` | [Pesi originali e runtime OneJev](https://huggingface.co/baselabs/joey-1) |

Il wizard scarica FLUX da una revisione immutabile e controlla dimensione e hash. Per Elephant e Joey gli SHA-256 identificano gli artefatti causali usati nella configurazione di riferimento. I link indicano i pesi di origine e, dove disponibile, il codice di conversione. Serve ancora un file GGUF causale compatibile per attivare i relativi profili.
