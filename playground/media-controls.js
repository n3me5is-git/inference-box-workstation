"use strict";

window.inferenceMedia = (() => {
  const byId = id => document.getElementById(id);
  const fields = byId("media-fields");
  const advanced = byId("media-advanced-fields");
  const panel = byId("media-options");
  const extras = byId("media-raw");
  const status = byId("media-options-status");
  const operationLabels = {speech: "Sintetizza", encode_reference: "Estrai l’impronta vocale",
    transcribe: "Trascrivi", diarize: "Rileva solo i parlanti", align: "Allinea un testo esistente"};
  const attachmentLabels = {reference_audio: "Audio di riferimento (WAV)", speaker_embedding: "Impronta vocale (.npy)",
    reference_codes: "Codici del riferimento (.npy)", cfm_noise: "Rumore CFM (.npy)", init_image: "Immagine iniziale",
    mask: "Maschera", reference_images: "Immagini di riferimento", source_audio: "Audio sorgente (WAV)"};
  const labels = {temperature: "Temperatura", top_p: "Top P", top_k: "Top K", loudness: "Loudness (LUFS)",
    speaking_rate_bps: "Ritmo (byte UTF-8/s)", speed: "Velocità", ultimate_clone: "Clonazione con continuazione",
    guidance_scale: "Intensità della guida", num_inference_steps: "Passi di inferenza", seed: "Seed"};
  const hints = {voice: "Scegli uno dei preset configurati nel profilo. Se carichi un riferimento, lascia la voce sul valore predefinito.",
    reference_audio: "Carica un WAV di riferimento per imitare la voce o ottenere l’impronta riutilizzabile.",
    reference_text: "Trascrivi le parole effettivamente pronunciate nell’audio di riferimento.",
    tone: "Descrivi la voce e il modo in cui vuoi che legga il testo.",
    operation: "Seleziona il risultato da produrre. Le operazioni disponibili dipendono dal modello.",
    seed: "Il seed aiuta a ripetere una generazione usando lo stesso modello e le stesse impostazioni.",
    timestamp_granularities: "Scegli quanto devono essere dettagliati i timestamp restituiti.",
    dimensions: "Lascia vuoto per usare le dimensioni native del modello.",
    width: "Imposta anche l’altezza per usare una risoluzione personalizzata.",
    height: "Imposta anche la larghezza per usare una risoluzione personalizzata.",
    source_audio: "Carica il WAV da trasformare con il modello musicale selezionato."};
  let identity;
  let version = 0;
  let controls = [];
  let capabilities;

  function add(container, key, label, {type = "text", values, hint, group, accept, multiple = false, min, max} = {}) {
    const row = document.createElement("label");
    row.textContent = label;
    if (hints[key]) row.dataset.help = hints[key];
    const select = ["choice", "boolean"].includes(type);
    const multiline = type === "json" || type === "multiline";
    const control = document.createElement(select ? "select" : (multiline ? "textarea" : "input"));
    control.dataset.field = group ? group + "." + key : key;
    if (select) {
      control.append(new Option(hint || "Predefinito", ""));
      for (const value of (type === "boolean" ? [["true", "Sì"], ["false", "No"]] : values || [])) {
        const [id, title] = Array.isArray(value) ? value : [value, value];
        control.append(new Option(title, id));
      }
    } else if (!multiline) {
      control.type = type;
      if (type === "number") control.step = "any";
      if (min !== undefined) control.min = min;
      if (max !== undefined) control.max = max;
      if (accept) control.accept = accept;
      control.multiple = multiple;
    } else control.rows = 3;
    if (hint && !select) control.placeholder = hint;
    row.append(control);
    container.append(row);
    controls.push({key, type, group, control});
    return control;
  }

  function attachment(name) {
    const multiple = name === "reference_images";
    const accept = /image|mask/.test(name) ? "image/png,image/jpeg,image/webp" :
      /audio/.test(name) ? ".wav,audio/wav,audio/x-wav" : ".npy";
    add(name === "reference_audio" || name === "source_audio" ? fields : advanced,
      name, attachmentLabels[name] || name, {type:"file", multiple, group:"attachments", accept});
  }

  function specification(item) {
    const option = item.name;
    if (!option || option === "encode_reference_only" || option === "language") return;
    const choices = item.choices || item.values || item.enum;
    const type = Array.isArray(choices) ? "choice" :
      /bool/i.test(item.type) ? "boolean" : /number|int|float|double/i.test(item.type) ? "number" : "text";
    add(labels[option] ? fields : advanced, option, labels[option] || option,
      {group:"options", type, values:choices, min:item.min, max:item.max});
  }

  function render(action, cap) {
    const numeric = (key, title, group, min) => add(fields, key, title, {type:"number", group, min});
    const choice = (key, title, values, hint) => add(fields, key, title, {type:"choice", values, hint});
    const bool = (key, title) => add(fields, key, title, {type:"boolean"});
    if (action === "speech") {
      if (cap.operations.length > 1) {
        const choices = cap.operations.map(item => [item, operationLabels[item] || item]);
        choice("operation", "Operazione", choices, "Sintetizza");
      }
      if (cap.voices?.length) choice("voice", "Voce", cap.voices,
        cap.default_voice ? "Predefinita · " + cap.default_voice : "Predefinita");
      if (cap.languages?.length) choice("language", "Lingua", cap.languages);
      if (cap.voice_design) add(fields, "tone", "Tono e stile", {hint:"es. Voce calma, tono narrativo"});
      if (cap.voice_design) add(fields, "reference_text", "Trascrizione del riferimento");
      for (const item of cap.options || []) specification(item);
    }
    if (action === "transcription") {
      const operation = cap.operations.length > 1
        ? choice("operation", "Operazione", cap.operations.map(item => [item, operationLabels[item]]), "Trascrivi")
        : null;
      if (cap.operations.includes("diarize")) {
        choice("mode", "Modalità rilevamento parlanti", ["offline", "streaming"]);
      }
      if (cap.operations.includes("align")) {
        add(fields, "text", "Testo di riferimento", {type:"multiline", hint:"Inserisci le parole pronunciate nell’audio"});
        add(advanced, "segments", "Segmenti con tempi indicativi (JSON)",
          {type:"json", hint:'[{"text":"Buongiorno","start":0,"end":2}]'});
      }
      choice("response_format", "Formato risposta", ["verbose_json", "json", "text", "srt", "vtt"]);
      if (cap.fields.includes("automatic_punctuation")) bool("automatic_punctuation", "Punteggiatura automatica");
      if (cap.fields.includes("verbatim")) bool("verbatim", "Trascrizione letterale");
      if (cap.fields.includes("max_speaker_count")) numeric("max_speaker_count", "Numero massimo di parlanti", null, 1);
      if (cap.fields.includes("timestamp_granularities[]")) {
        const timestamps = [["word", "Parola"], ["segment", "Segmento"], ["both", "Parola e segmento"]];
        if (cap.timestamp_granularities?.includes("char")) timestamps.push(["all", "Parola, segmento e carattere"]);
        choice("timestamp_granularities", "Timestamp", timestamps);
      }
      if (cap.fields.includes("beam_size")) numeric("beam_size", "Larghezza beam", null, 1);
      if (cap.fields.includes("vad_filter")) bool("vad_filter", "Filtra il silenzio");
      if (cap.fields.includes("prompt")) add(fields, "prompt", "Prompt guida", {type:"multiline", hint:"Nomi e termini utili per la trascrizione"});
      if (cap.fields.includes("hotwords")) add(advanced, "hotwords", "Parole da favorire");
      if (cap.fields.includes("task")) choice("task", "Compito", [["transcribe", "Trascrivi"], ["translate", "Traduci in inglese"]]);
      if (cap.fields.includes("temperature")) numeric("temperature", "Temperatura", null, 0);
      if (cap.fields.includes("condition_on_previous_text")) bool("condition_on_previous_text", "Usa il testo precedente");
      if (cap.fields.includes("speech_contexts")) add(advanced, "speech_contexts", "Frasi da favorire (JSON)",
        {type:"json", hint:'[{"phrases":["Torino"],"boost":5}]'});
      if (operation) {
        const alignFields = new Set(["text", "segments"]);
        const updateOperation = () => {
          for (const {key, control} of controls) {
            if (key === "operation") continue;
            control.parentElement.hidden = operation.value === "align" ? !alignFields.has(key) :
              operation.value === "diarize" ? key !== "mode" : alignFields.has(key) || key === "mode";
          }
        };
        operation.addEventListener("change", updateOperation);
        updateOperation();
      }
    }
    if (action === "image") {
      numeric("seed", "Seed");
      numeric("steps", "Passi di campionamento", "engine_options", 1);
      numeric("cfg-scale", "Intensità CFG", "engine_options", 0);
      add(fields, "negative-prompt", "Prompt negativo", {group:"engine_options"});
      add(fields, "sampling-method", "Campionatore", {group:"engine_options"});
      add(fields, "scheduler", "Scheduler", {group:"engine_options"});
      for (const key of ["width", "height"]) add(advanced, key, key === "width" ? "Larghezza" : "Altezza", {type:"number",min:64});
    }
    if (action === "music") {
      numeric("seed", "Seed");
      if (cap.engine_options?.engine_options?.includes("bpm")) {
        numeric("bpm", "BPM", "engine_options", 1);
        add(fields, "keyscale", "Tonalità", {group:"engine_options"});
        add(fields, "vocal_language", "Lingua del cantato", {group:"engine_options"});
      }
      for (const [group, names] of Object.entries(cap.engine_options || {})) {
        const step = names.find(name => ["steps", "inference_steps"].includes(name));
        if (step) numeric(step, group === "synth_options" ? "Passi di sintesi" : "Passi", group, 1);
        if (names.includes("guidance_scale")) numeric("guidance_scale", "Intensità della guida", group, 0);
      }
    }
    if (action === "ocr") {
      numeric("max_tokens", "Token massimi in uscita", null, 1);
      numeric("temperature", "Temperatura", null, 0);
    }
    if (action === "embeddings") {
      const max = cap.embedding_dimensions;
      const min = cap.embedding_min_dimensions;
      if (!max || min < max) {
        const label = max ? "Predefinita · " + max : "Predefinita";
        const input = add(fields, "dimensions", "Dimensioni dell’embedding", {type:"number", min:min || 1, max, hint:label});
        input.step = "1";
        if (cap.embedding_dimension_presets?.length) {
          const list = document.createElement("datalist");
          list.id = "embedding-dimension-presets";
          for (const size of cap.embedding_dimension_presets) list.append(new Option(size, size));
          fields.append(list);
          input.setAttribute("list", list.id);
        }
      }
    }
    for (const name of cap.attachments || []) if (name !== "audio") attachment(name);
    const supported = action === "speech" ? (cap.options || []).map(item => item.name).join(", ") :
      Array.isArray(cap.engine_options) ? cap.engine_options.join(", ") :
      cap.engine_options ? Object.entries(cap.engine_options).map(([group,names]) => group + " (" + names.join(", ") + ")").join(" · ") :
      (cap.fields || []).join(", ");
    status.textContent = supported ? "Campi aggiuntivi supportati · " + supported : "";
    window.inferenceHelp?.(panel);
    panel.hidden = false;
  }

  async function load(action, model, connection, request) {
    const signature = action + "/" + (model?.id || "");
    if (signature === identity && capabilities) return;
    const ticket = ++version;
    identity = signature;
    capabilities = null;
    controls = [];
    fields.replaceChildren();
    advanced.replaceChildren();
    extras.value = "";
    panel.hidden = true;
    if (!connection || action === "chat" || !model) return;
    const native = model.endpoints?.includes("/v1/native/inference");
    const listVoices = action === "speech" && model.endpoints?.includes("/v1/audio/speech");
    if (!native && !listVoices) return;
    try {
      const id = encodeURIComponent(model.id);
      const reply = await request(connection, native ? "/v1/native/models/" + id : "/v1/audio/voices?model=" + id);
      const data = await reply.json();
      const cap = native ? data : {...data, operations:["speech"], attachments:data.reference_audio ? ["reference_audio"] : []};
      if (ticket !== version) return;
      render(action, cap);
      capabilities = {...cap, native};
    } catch {
      // Older catalogs and scoped keys can still use the standard media forms.
    }
  }

  function readFile(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(",")[1]);
      reader.onerror = () => reject(new Error("Lettura allegato fallita."));
      reader.readAsDataURL(file);
    });
  }

  async function values() {
    if (!capabilities) return null;
    const parameters = extras.value.trim() ? JSON.parse(extras.value) : {};
    if (!parameters || typeof parameters !== "object" || Array.isArray(parameters)) {
      throw new Error("Le opzioni JSON devono essere un oggetto.");
    }
    const attachments = {};
    let uploaded = 0;
    let operation;
    for (const {key, type, group, control} of controls) {
      if (control.parentElement.hidden) continue;
      if (type === "file") {
        const files = [...control.files];
        if (!files.length) continue;
        uploaded += files.reduce((total, file) => total + file.size, 0);
        if (uploaded > 22 * 1024 * 1024) throw new Error("Gli allegati inline superano 22 MiB.");
        const data = await Promise.all(files.map(readFile));
        attachments[key] = control.multiple ? data : data[0];
      } else if (control.value !== "") {
        const value = type === "number" ? Number(control.value) : type === "boolean" ? control.value === "true" :
          type === "json" ? JSON.parse(control.value) : control.value;
        if (key === "operation") operation = value;
        else if (group) parameters[group] = {...parameters[group], [key]:value};
        else parameters[key] = value;
      }
    }
    return {parameters, attachments, operation, native:capabilities.native};
  }

  function reset() { identity = null; }
  return {load, values, readFile, reset};
})();
