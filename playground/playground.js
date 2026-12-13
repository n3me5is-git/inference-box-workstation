"use strict";

const byId = (id) => document.getElementById(id);
const storedEndpoint = "inference-box.api";
const managed = location.pathname === "/playground";
const keyName = (endpoint) => "inference-box.key:" + endpoint;
const kinds = { chat: "llm", ocr: "ocr", embeddings: "embeddings", transcription: "stt", speech: "tts", image: "image", music: "music" };
const prompts = {
  chat: "Scrivi una domanda o allega un’immagine.",
  ocr: "Trascrivi il documento conservando tabelle e formule in Markdown.",
  embeddings: "Testo da incorporare, eventualmente con file immagine, audio o video.",
  speech: "Testo da leggere.",
  image: "Descrivi l’immagine da generare.",
  music: "Descrivi stile, strumenti e atmosfera.",
  search: "Cosa vuoi cercare?",
  fetch: "URL pubblico della pagina da leggere."
};
const examples = {
  chat: "Spiega in tre righe perché il cielo è blu.",
  ocr: "Trascrivi la pagina in Markdown. Conserva titoli, tabelle e formule.",
  embeddings: "Il laboratorio di robotica apre alle nove.",
  speech: "Buongiorno. Il prossimo treno per Torino partirà dal binario quattro.",
  image: "Una serra botanica di vetro all'alba, con felci e luce dorata. Fotografia.",
  music: "Jazz acustico strumentale, contrabbasso, pianoforte e spazzole.",
  search: "Python pathlib",
  fetch: "https://docs.python.org/3/library/pathlib.html"
};
let connection = null;
let catalog = [];
let current = null;
let artifactUrl = null;
const conversations = new Map();
let conversationHost = null;
let mediaLoading = Promise.resolve();

const markdown = window.markdownit({html: false, linkify: false}).disable("image");
markdown.validateLink = (href) => {
  try {
    const link = new URL(href);
    return ["http:", "https:"].includes(link.protocol) && !link.username && !link.password;
  } catch {
    return false;
  }
};
const renderLink = markdown.renderer.rules.link_open;
markdown.renderer.rules.link_open = (tokens, index, options, env, self) => {
  tokens[index].attrSet("target", "_blank");
  tokens[index].attrSet("rel", "noopener noreferrer");
  return renderLink ? renderLink(tokens, index, options, env, self) : self.renderToken(tokens, index, options);
};
markdown.renderer.rules.table_open = () => '<div class="table-scroll"><table>';
markdown.renderer.rules.table_close = () => '</table></div>';
const phases = {
  received: "Richiesta ricevuta",
  waiting_for_jobs: "In attesa dei job",
  context_retry: "Aumento della finestra di contesto",
  web_search: "Ricerca sul web",
  web_fetch: "Lettura delle fonti",
  queued: "In coda",
  unloading: "Liberazione memoria",
  loading: "Caricamento del modello in memoria",
  inference: "Inferenza in corso",
  engine_running: "Motore multimediale in esecuzione",
  transcoding: "Conversione FFmpeg in corso",
  prefill: "Elaborazione del prompt (prefill)",
  generation: "Generazione della risposta",
};

function origin(value) {
  const parsed = new URL(value);
  if (!["http:", "https:"].includes(parsed.protocol) || parsed.username || parsed.password ||
      !["/", "/v1", "/v1/"].includes(parsed.pathname) || parsed.search || parsed.hash) {
    throw new Error("Inserisci l’origine API, ad esempio http://192.168.1.10:8780.");
  }
  return parsed.origin;
}

function syncKey() {
  let saved = "";
  try { saved = localStorage.getItem(keyName(origin(byId("api").value))) || ""; } catch {}
  byId("key").value = saved;
  byId("remember").checked = Boolean(saved);
}

async function request(host, path, body, signal, method, requestId) {
  const headers = {"X-Playground-Method": method || (body ? "POST" : "GET")};
  if (managed) headers["X-Inference-Box"] = "settings";
  else headers["X-Playground-Target"] = host.endpoint;
  const multipart = body instanceof FormData;
  const binary = body instanceof Blob;
  if (host.key) headers.Authorization = "Bearer " + host.key;
  if (requestId && headers["X-Playground-Method"] === "POST") headers["X-Inference-Request-ID"] = requestId;
  if (body && !multipart) headers["Content-Type"] = binary ? "application/octet-stream" : "application/json";
  const response = await fetch((managed ? "/playground/bridge" : "/bridge") + path, {
    method: "POST",
    headers, signal, credentials: managed ? "same-origin" : "omit", redirect: "error", cache: "no-store",
    body: multipart || binary ? body : body ? JSON.stringify(body) : undefined
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.error?.message || error.detail || ("HTTP " + response.status));
  }
  return response;
}

function status(value, element = "run-status") {
  byId(element).textContent = value;
}

function availableModel() {
  return catalog.find((row) => row.id === byId("model").value);
}

function updateModelOptions() {
  const selected = availableModel();
  byId("diar-row").hidden = byId("action").value !== "transcription" || !selected?.id.startsWith("parakeet-v3");
  byId("context").max = selected?.max_context_length || "";
  byId("context").placeholder = selected?.context_length ? String(selected.context_length) : "Default";
  const reasoning = byId("reasoning");
  const previous = reasoning.value;
  const efforts = selected?.reasoning_efforts || [];
  reasoning.replaceChildren(new Option("Default", ""), ...efforts.map((level) => new Option(level, level)));
  if (efforts.includes(previous)) reasoning.value = previous;
  reasoning.disabled = !efforts.length;
  byId("search").disabled = !selected?.web_search;
  byId("file-hint").textContent = selected?.input_modalities?.join(", ") || "";
  if (byId("action").value === "image") {
    const cap = selected?.image_generation;
    const size = byId("size");
    const previousSize = size.value;
    const ratios = Object.entries(cap?.sizes_by_aspect_ratio || {});
    const presets = ratios.length ? ratios.map(([ratio, value]) => new Option(ratio + " · " + value, value)) :
      (cap?.supported_sizes || ["512x512", "512x768", "768x512", "768x768"]).map(value => new Option(value, value));
    size.replaceChildren(new Option("Auto" + (cap?.default_size ? " · " + cap.default_size : ""), "auto"), ...presets);
    if (presets.some(option => option.value === previousSize)) size.value = previousSize;
  }
  mediaLoading = window.inferenceMedia.load(byId("action").value, selected, connection, request);
  renderChat();
}

function updateForm() {
  const action = byId("action").value;
  const model = byId("model");
  const previous = model.value;
  for (const button of document.querySelectorAll("[data-action]")) {
    const active = button.dataset.action === action;
    button.setAttribute("aria-pressed", String(active));
    if (active) byId("task-title").textContent = button.textContent;
  }
  const matching = catalog.filter((row) => row.kind === kinds[action]);
  model.replaceChildren(...matching.map((row) => new Option(row.title + " · " + row.id, row.id)));
  if (matching.some((row) => row.id === previous)) model.value = previous;
  else if (action === "chat" && matching.some((row) => row.id === "chat")) model.value = "chat";
  model.disabled = matching.length === 0;
  byId("model-row").hidden = !kinds[action];
  byId("chat-options").hidden = action !== "chat";
  byId("prompt-row").hidden = ["transcription", "ffmpeg"].includes(action);
  byId("ffmpeg-options").hidden = action !== "ffmpeg";
  byId("prompt-label").textContent = action === "chat" ? "Messaggio" : "Input";
  byId("send").textContent = action === "chat" ? "Invia" : "Esegui";
  byId("prompt").placeholder = prompts[action] || "";
  byId("size-row").hidden = action !== "image";
  byId("duration-row").hidden = action !== "music";
  byId("lyrics-row").hidden = action !== "music";
  byId("language-row").hidden = action !== "transcription";
  byId("diar-row").hidden = action !== "transcription";
  const files = byId("files");
  byId("files-row").hidden = !["chat", "ocr", "embeddings", "transcription", "ffmpeg"].includes(action);
  files.multiple = action === "embeddings";
  files.accept = action === "embeddings" ? "image/*,audio/*,video/*,.mkv,.flac,.wav,.mp3" :
    action === "transcription" ? "audio/*,.wav,.flac,.mp3" :
    action === "ffmpeg" ? "video/*,audio/*,.mkv,.ts,.m4a,.flac" : "image/jpeg,image/png,image/webp";
  byId("send").disabled = !connection || !!current || (!!kinds[action] && !matching.length);
  updateModelOptions();
}

function show(value, format = false) {
  const raw = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  const rendered = byId("result");
  const source = byId("result-source");
  const toggle = byId("toggle-source");
  const rich = !!raw && format && typeof value === "string";
  source.textContent = raw;
  rendered.innerHTML = rich ? markdown.render(raw) : "";
  rendered.hidden = !rich;
  source.hidden = rich || !raw;
  toggle.hidden = !rich;
  toggle.setAttribute("aria-pressed", "false");
  toggle.textContent = "Mostra sorgente Markdown";
  byId("copy-result").disabled = !raw;
  byId("empty-result").hidden = !!raw || !!artifactUrl;
}

function renderProgress(state) {
  const phase = phases[state.phase];
  if (!phase) return;
  const detail = [state.device?.toUpperCase()];
  if (Number.isInteger(state.queue_position)) detail.push("posizione " + state.queue_position);
  if (state.phase === "prefill" && Number.isInteger(state.prompt_tokens)) detail.push(state.prompt_tokens.toLocaleString("it-IT") + " token");
  if (Number.isFinite(state.processed_seconds)) detail.push(state.processed_seconds.toFixed(1) + " s convertiti");
  if (Number.isInteger(state.generated_tokens)) detail.push(state.generated_tokens.toLocaleString("it-IT") + " token");
  if (Number.isFinite(state.tokens_per_second)) detail.push(state.tokens_per_second.toLocaleString("it-IT", {maximumFractionDigits:1}) + " tok/s");
  status([phase, ...detail.filter(Boolean)].join(" · "));
  byId("run-elapsed").textContent = Number.isFinite(state.elapsed_ms) ? (state.elapsed_ms / 1000).toFixed(1) + " s" : "";
  const bar = byId("prompt-progress");
  bar.hidden = state.phase !== "prefill" || !Number.isInteger(state.percent);
  if (!bar.hidden) bar.value = state.percent;
}

async function observe(run) {
  while (current === run && !run.job && !run.abort.signal.aborted) {
    await new Promise(resolve => setTimeout(resolve, 750));
    if (current !== run || run.job || run.abort.signal.aborted) return;
    try {
      const state = await run.json("/v1/requests/" + run.id);
      if (current === run && !run.job) renderProgress(state);
      if (state.http_status) return;
    } catch {
      // The inference response still works on servers without a status endpoint.
    }
  }
}

function referenceItems(rows) {
  const links = [];
  for (const row of rows) {
    const value = typeof row === "string" ? { url: row, title: row } : row;
    try {
      const url = new URL(value.url);
      if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) continue;
      const item = document.createElement("li");
      const link = document.createElement("a");
      link.href = url.href;
      link.textContent = value.title;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      item.append(link);
      links.push(item);
    } catch {}
  }
  return links;
}

function references(rows) {
  byId("references").replaceChildren(...referenceItems(rows));
}

function renderChat(pending = null) {
  const isChat = byId("action").value === "chat";
  const log = byId("chat-log");
  byId("response-heading").textContent = isChat ? "Conversazione" : "Risposta";
  log.hidden = !isChat;
  byId("new-chat").hidden = !isChat;
  byId("copy-result").textContent = isChat ? "Copia ultima risposta" : "Copia testo";
  if (!isChat) return;
  const history = conversations.get(byId("model").value) || [];
  byId("empty-result").hidden = true;
  byId("result-source").textContent = history.at(-1)?.content || "";
  byId("copy-result").disabled = !history.length;
  byId("new-chat").disabled = !!current || !history.length;
  if (!history.length && !pending) {
    const empty = document.createElement("p");
    empty.className = "assist";
    empty.textContent = "Invia un messaggio per iniziare. La conversazione resta in questa scheda.";
    log.replaceChildren(empty);
    return;
  }
  const bubbles = (pending ? [...history, pending] : history).map(message => {
    const bubble = document.createElement("article");
    bubble.className = "chat-turn";
    bubble.dataset.role = message.role;
    const label = document.createElement("strong");
    label.textContent = message.role === "user" ? "Tu" : "Assistente";
    const body = document.createElement("div");
    const content = typeof message.content === "string" ? message.content :
      message.content.filter(part => part.type === "text").map(part => part.text).join("\n");
    if (message.role === "assistant") {
      body.className = "rich";
      body.innerHTML = markdown.render(content);
    } else {
      body.className = "chat-text";
      body.textContent = content;
    }
    bubble.append(label, body);
    if (message.citations?.length) {
      const links = document.createElement("ul");
      links.className = "chat-attachment";
      links.append(...referenceItems(message.citations));
      bubble.append(links);
    }
    if (Array.isArray(message.content) && message.content.some(part => part.type === "image_url")) {
      const attachment = document.createElement("p");
      attachment.className = "chat-attachment";
      attachment.textContent = "Immagine allegata";
      bubble.append(attachment);
    }
    return bubble;
  });
  log.replaceChildren(...bubbles);
  log.scrollTop = log.scrollHeight;
}

function clearResult() {
  if (artifactUrl) URL.revokeObjectURL(artifactUrl);
  artifactUrl = null;
  byId("artifact").replaceChildren();
  byId("references").replaceChildren();
  show("");
}

function renderArtifact(blob) {
  artifactUrl = URL.createObjectURL(blob);
  byId("empty-result").hidden = true;
  const element = document.createElement(blob.type.startsWith("image/") ? "img" : "audio");
  element.alt = "Immagine generata";
  element.controls = true;
  element.src = artifactUrl;
  const download = document.createElement("a");
  download.href = artifactUrl;
  const extensions = {"image/jpeg":"jpg", "image/webp":"webp", "audio/mpeg":"mp3",
    "audio/ogg":"ogg", "audio/flac":"flac", "audio/mp4":"m4a"};
  download.download = element.tagName === "IMG" ? "immagine." + (extensions[blob.type] || "png") :
    "audio." + (extensions[blob.type] || "wav");
  download.textContent = "Scarica il file";
  byId("artifact").replaceChildren(element, download);
}

const mimeByExt = { jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png", webp: "image/webp", gif: "image/gif", bmp: "image/bmp",
  wav: "audio/wav", mp3: "audio/mpeg", flac: "audio/flac", mp4: "video/mp4", mov: "video/quicktime", mkv: "video/x-matroska", avi: "video/x-msvideo" };

function filePart(file) {
  return new Promise((resolve, reject) => {
    const mime = mimeByExt[file.name.split(".").pop().toLowerCase()] || file.type;
    if (!/^(image|audio|video)\//.test(mime)) return reject(new Error("Tipo di file non riconosciuto."));
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("Lettura file fallita."));
    reader.onload = () => {
      const data = String(reader.result).split(",")[1];
      if (mime.startsWith("image/")) resolve({type: "image_url", image_url: {url: "data:" + mime + ";base64," + data}});
      else if (mime.startsWith("audio/")) resolve({type: "input_audio", input_audio: {data}});
      else resolve({type: "input_video", input_video: {data}});
    };
    reader.readAsDataURL(file);
  });
}

async function queued(run, endpoint, body) {
  const created = await run.json(endpoint, body);
  if (!/^[a-f0-9]{32}$/.test(created.id)) throw new Error("Identificativo job non valido.");
  run.job = created.id;
  const jobPath = "/v1/jobs/" + run.job;
  while (true) {
    const job = await run.json(jobPath);
    if (job.progress) renderProgress(job.progress);
    else status("Job " + job.status);
    if (job.status === "completed") {
      const file = await run.send("/v1/artifacts/" + run.job);
      renderArtifact(await file.blob());
      await request(run.host, jobPath, null, undefined, "DELETE");
      return;
    }
    if (["failed", "cancelled"].includes(job.status)) throw new Error(job.error || job.status);
    await new Promise((resolve) => setTimeout(resolve, 900));
  }
}


const videoFormats = new Set(["mp4", "matroska", "webm"]);
byId("ffmpeg-format").addEventListener("change", () => {
  const format = byId("ffmpeg-format").value;
  byId("ffmpeg-codec-row").hidden = !videoFormats.has(format) || format === "webm";
  byId("ffmpeg-wav-row").hidden = !videoFormats.has(format);
});

async function transcode(run, file) {
  if (!file?.size) throw new Error("Allega un file da convertire.");
  const policy = await run.json("/v1/ffmpeg/uploads");
  if (file.size > policy.max_input_bytes) throw new Error("Il file supera il limite di " + policy.max_input_bytes / 1e6 + " MB.");
  const format = byId("ffmpeg-format").value;
  const extension = file.name.split(".").at(-1).toLowerCase();
  const base = file.name.slice(0, -(extension.length + 1)).replace(/[^a-zA-Z0-9_-]+/g, "_").slice(0, 76);
  const name = /^[a-zA-Z0-9]/.test(base) ? base : "convertito";
  const outputs = [{format, filename: name + "-convertito." + (format === "matroska" ? "mkv" : format)}];
  const start = byId("ffmpeg-start").value;
  const duration = byId("ffmpeg-duration").value;
  const codec = byId("ffmpeg-codec-row").hidden ? "" : byId("ffmpeg-codec").value;
  const args = [...(start ? ["-ss", start] : []), "-i",
    ...(duration ? ["-t", duration] : []), ...(codec ? ["-c:v", codec] : []), "@output"];
  if (videoFormats.has(format) && byId("ffmpeg-wav").checked) {
    outputs.push({format:"wav", filename:name + "-audio.wav"});
    args.push("-vn", ...(duration ? ["-t", duration] : []), "@output");
  }
  const created = await run.json("/v1/ffmpeg/uploads", {format:extension, size:file.size});
  const uploadPath = "/v1/ffmpeg/uploads/" + created.id;
  run.jobPath = uploadPath;
  try {
    let offset = 0;
    while (offset < file.size) {
      status("Caricamento del file · " + Math.floor(100 * offset / file.size) + "%");
      const next = Math.min(file.size, offset + Math.min(policy.max_chunk_bytes, 8_000_000));
      const reply = await run.send(uploadPath + "?offset=" + offset, file.slice(offset, next), "PUT");
      const state = await reply.json();
      if (state.offset !== next) throw new Error("L’upload ha restituito un offset inatteso.");
      offset = next;
    }
    const job = await run.json("/v1/ffmpeg/jobs", {inputs:[created.id], outputs, args});
    run.job = job.id;
    run.jobPath = "/v1/ffmpeg/jobs/" + job.id;
  } finally {
    if (!run.job) await request(run.host, uploadPath, null, undefined, "DELETE").catch(() => {});
  }
  while (true) {
    const job = await run.json(run.jobPath);
    if (job.status === "completed") return renderTranscodeAssets(run.host, job.result.files);
    if (["failed", "cancelled"].includes(job.status)) throw new Error(job.error || "Conversione annullata.");
    if (job.progress) renderProgress(job.progress);
    await new Promise(resolve => setTimeout(resolve, 750));
  }
}

function renderTranscodeAssets(host, assets) {
  const list = document.createElement("ul");
  for (const asset of assets) {
    const row = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "quiet small";
    button.textContent = "Scarica " + asset.filename;
    row.append(button);
    list.append(row);
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        if (window.showSaveFilePicker) {
          const handle = await window.showSaveFilePicker({suggestedName: asset.filename});
          const output = await handle.createWritable();
          try {
            const response = await request(host, asset.url);
            await response.body.pipeTo(output);
          } catch (error) {
            await output.abort().catch(() => {});
            throw error;
          }
        } else {
          if (asset.size > 128 * 2**20) throw new Error("Per questo file grande usa un browser che supporta il salvataggio su disco o l’API.");
          const response = await request(host, asset.url);
          const url = URL.createObjectURL(await response.blob());
          const link = document.createElement("a");
          link.href = url;
          link.download = asset.filename;
          document.body.append(link);
          link.click();
          link.remove();
          setTimeout(() => URL.revokeObjectURL(url), 30000);
        }
        row.textContent = asset.filename + " · scaricato";
      } catch (error) {
        button.disabled = false;
        if (error.name !== "AbortError") status(error.message);
      }
    });
  }
  byId("artifact").replaceChildren(list);
  byId("empty-result").hidden = true;
}

async function execute(run) {
  const action = byId("action").value;
  const model = byId("model").value;
  const prompt = byId("prompt").value.trim();
  const files = [...byId("files").files];
  if (action === "ffmpeg") return transcode(run, files[0]);
  if (action !== "chat") await mediaLoading;
  const media = action === "chat" ? null : await window.inferenceMedia.values();
  const params = media?.parameters || {};
  const nativeRoute = "/v1/native/inference";
  const nativeBody = (operation, parameters, attachments = media?.attachments || {}) => ({
    model, operation, parameters, attachments
  });
  if (["embeddings", "chat", "ocr"].includes(action) && files.reduce((total, file) => total + file.size, 0) > 22 * 1024 * 1024) {
    throw new Error("Gli allegati inline superano 22 MiB.");
  }
  if (action === "chat" || action === "ocr") {
    let content = prompt;
    if (action === "ocr" && !files.length) throw new Error("Allega un’immagine del documento.");
    if (files.length) content = [{type: "text", text: prompt || prompts[action]}, await filePart(files[0])];
    if (!content) throw new Error("Scrivi un messaggio o allega un’immagine.");
    const user = {role: "user", content};
    const chat = action === "chat";
    const history = chat ? conversations.get(model) || [] : [];
    const body = {model, messages: [...history.map(({role, content}) => ({role, content})), user]};
    if (action === "chat" && !byId("reasoning").disabled && byId("reasoning").value) body.reasoning_effort = byId("reasoning").value;
    if (action === "chat" && byId("context").value) body.context_length = Number(byId("context").value);
    if (action === "chat" && !byId("search").disabled && byId("search").checked) body.web_search_options = {};
    if (chat) renderChat(user);
    if (new Blob([JSON.stringify(body)]).size > 30 * 1024 * 1024) {
      throw new Error("La conversazione supera 30 MiB con gli allegati. Avvia una nuova chat.");
    }
    const reply = media
      ? await run.json(nativeRoute, nativeBody("chat", {...params, messages: body.messages}))
      : await run.json("/v1/chat/completions", body);
    const answer = reply.choices?.[0]?.message?.content;
    if (chat) {
      if (typeof answer !== "string") throw new Error("Il modello non ha restituito un messaggio di testo.");
      conversations.set(model, [...history, user, {role: "assistant", content: answer, citations: reply.citations}]);
      byId("prompt").value = "";
      byId("files").value = "";
      renderChat();
    } else {
      show(answer || reply, true);
      references(reply.citations || []);
    }
    return;
  }
  if (action === "embeddings") {
    const parts = await Promise.all(files.map(filePart));
    if (prompt) parts.unshift({type: "text", text: prompt});
    if (!parts.length) throw new Error("Scrivi del testo o allega file.");
    const input = files.length ? {content: parts} : prompt;
    const reply = media
      ? await run.json(nativeRoute, nativeBody("embeddings", {...params, input}))
      : await run.json("/v1/embeddings", {model, input});
    show({model: reply.model, usage: reply.usage, data: reply.data.map((row) =>
      Array.isArray(row.embedding) ? {index: row.index, dimensions: row.embedding.length, preview: row.embedding.slice(0, 12)} :
        {index: row.index, preview: typeof row.embedding === "string" ? row.embedding.slice(0, 40) : row.embedding})});
    return;
  }
  if (action === "transcription") {
    if (!files.length) throw new Error("Allega il file audio da trascrivere.");
    const diarize = media?.operation === "diarize";
    const align = media?.operation === "align";
    const wav = /\.(wav|wave)$/i.test(files[0].name) || /^audio\/(x-)?wav$/i.test(files[0].type);
    const {mode, ...controls} = params;
    const language = byId("language").value;
    const options = align ? {language: language || "it", ...Object.fromEntries(
      Object.entries(controls).filter(([key]) => ["text", "segments"].includes(key))
    )} : diarize ? (mode ? {mode} : {}) : {
      ...(language ? {language} : {}), response_format: "verbose_json",
      ...(model.startsWith("parakeet-v3") ? {diarization: byId("diar").checked} : {}), ...controls
    };
    if (options.timestamp_granularities === "both") options.timestamp_granularities = ["word", "segment"];
    else if (options.timestamp_granularities === "all") options.timestamp_granularities = ["word", "segment", "char"];
    else if (typeof options.timestamp_granularities === "string") options.timestamp_granularities = [options.timestamp_granularities];
    let response;
    const compatible = align ? "/v1/audio/alignments" :
      diarize ? "/v1/audio/diarizations" : "/v1/audio/transcriptions";
    if (media && (wav || !availableModel()?.endpoints?.includes(compatible))) {
      if (!wav) throw new Error("Per questa operazione con la chiave corrente, carica un file WAV.");
      if (files[0].size > 22 * 1024 * 1024) throw new Error("Il WAV inline supera 22 MiB.");
      response = await run.send(nativeRoute, nativeBody(align ? "align" : diarize ? "diarize" : "transcribe", options,
        {audio: await window.inferenceMedia.readFile(files[0])}));
    } else {
      const form = new FormData();
      form.set("file", files[0]);
      form.set("model", model);
      for (const [key, value] of Object.entries(options)) {
        if (key === "timestamp_granularities") {
          for (const item of value) form.append("timestamp_granularities[]", item);
        } else form.set(key, typeof value === "object" ? JSON.stringify(value) : String(value));
      }
      response = await run.send(compatible, form);
    }
    show(response.headers.get("content-type").includes("json") ? await response.json() : await response.text());
    return;
  }
  if (!prompt && media?.operation !== "encode_reference") throw new Error("Completa il campo di input.");
  if (action === "speech") {
    const parameters = {...params, ...(prompt ? {input:prompt} : {})};
    const reply = media?.native
      ? await run.send(nativeRoute, nativeBody(media.operation || "speech", parameters))
      : await run.send("/v1/audio/speech", {model, ...parameters, ...(media ? {attachments:media.attachments} : {})});
    const mime = reply.headers.get("content-type") || "";
    if (mime.includes("json")) show(await reply.json());
    else if (mime.startsWith("text/")) show(await reply.text());
    else renderArtifact(await reply.blob());
  } else if (action === "image") {
    const parameters = {prompt, ...(params.width !== undefined || params.height !== undefined ? {} : {size:byId("size").value}), ...params};
    if (media) await queued(run, nativeRoute, nativeBody("image", parameters));
    else await queued(run, "/image/queue", {model, ...parameters});
  } else if (action === "music") {
    const parameters = {prompt, duration:Number(byId("duration").value), lyrics:byId("lyrics").value, ...params};
    if (media) await queued(run, nativeRoute, nativeBody("music", parameters));
    else await queued(run, "/audio/queue", {model, ...parameters});
  } else if (action === "search") {
    const reply = await run.json("/v1/search", {query: prompt});
    show(reply.results.map((row) => row.title + " [" + row.provider + "]\n" + row.snippet).join("\n\n"));
    references(reply.results);
  } else if (action === "fetch") {
    const reply = await run.json("/mcp/fetch", {
      jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "fetch", arguments: {url: prompt}}
    });
    const value = reply.result?.content?.[0]?.text;
    if (reply.result?.isError) throw new Error(value);
    show(value ? JSON.parse(value).text : reply, true);
  }
}

async function connect(event) {
  event?.preventDefault();
  if (current) return;
  status("Caricamento del catalogo…", "connection-status");
  try {
    const host = managed ? {} : {endpoint: origin(byId("api").value), key: byId("key").value.trim()};
    const response = await request(host, "/v1/catalog");
    catalog = (await response.json()).data;
    if (conversationHost && (conversationHost.endpoint !== host.endpoint || conversationHost.key !== host.key)) {
      conversations.clear();
      clearResult();
      window.inferenceMedia.reset();
    }
    conversationHost = {...host};
    connection = host;
    if (!managed) {
      localStorage.setItem(storedEndpoint, host.endpoint);
      if (host.key && byId("remember").checked) localStorage.setItem(keyName(host.endpoint), host.key);
      else localStorage.removeItem(keyName(host.endpoint));
      byId("connection").open = false;
    }
    status(catalog.length + " modelli e profili disponibili", "connection-status");
  } catch (error) {
    catalog = [];
    connection = null;
    status("Connessione fallita. " + error.message, "connection-status");
  }
  updateForm();
}
byId("connect").addEventListener("submit", connect);

byId("api").addEventListener("change", syncKey);
byId("forget").addEventListener("click", () => {
  if (current) return;
  try { localStorage.removeItem(keyName(origin(byId("api").value))); } catch {}
  byId("key").value = "";
  byId("remember").checked = false;
  if (connection) connection.key = "";
  conversations.clear();
  conversationHost = null;
  clearResult();
  window.inferenceMedia.reset();
  updateModelOptions();
});
byId("model").addEventListener("change", updateModelOptions);
byId("new-chat").addEventListener("click", () => {
  if (current) return;
  conversations.delete(byId("model").value);
  clearResult();
  renderChat();
  status("Nuova chat.");
  byId("prompt").focus();
});
function switchTask() {
  byId("files").value = "";
  byId("prompt").value = "";
  clearResult();
  status("Pronto.");
  updateForm();
}
byId("action").addEventListener("change", switchTask);
for (const button of document.querySelectorAll("[data-action]")) {
  button.addEventListener("click", () => {
    if (byId("action").value === button.dataset.action || current) return;
    byId("action").value = button.dataset.action;
    switchTask();
  });
}
byId("toggle-source").addEventListener("click", (event) => {
  const showSource = event.currentTarget.getAttribute("aria-pressed") !== "true";
  event.currentTarget.setAttribute("aria-pressed", String(showSource));
  event.currentTarget.textContent = showSource ? "Mostra anteprima" : "Mostra sorgente Markdown";
  byId("result").hidden = showSource;
  byId("result-source").hidden = !showSource;
});
byId("copy-result").addEventListener("click", async () => {
  const result = byId("result-source");
  try {
    if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(result.textContent);
    else {
      const field = document.createElement("textarea");
      field.value = result.textContent;
      field.readOnly = true;
      field.className = "copy-buffer";
      document.body.append(field);
      field.select();
      try {
        if (!document.execCommand("copy")) throw new Error();
      } finally {
        field.remove();
        byId("copy-result").focus();
      }
    }
    status("Testo copiato.");
  } catch {
    if (byId("action").value === "chat") {
      status("Seleziona il testo del messaggio e usa Ctrl+C.");
    } else {
      if (result.hidden) byId("toggle-source").click();
      result.focus();
      status("Seleziona il risultato e usa Ctrl+C.");
    }
  }
});
byId("example").addEventListener("click", () => {
  byId("prompt").value = examples[byId("action").value] || "";
  byId("prompt").focus();
});
byId("request").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!connection || current) return;
  clearResult();
  const abort = new AbortController();
  const requestId = [...crypto.getRandomValues(new Uint8Array(16))].map(byte => byte.toString(16).padStart(2, "0")).join("");
  const run = {host: {...connection}, abort, job: null, id: requestId};
  run.send = (path, body, method) => request(run.host, path, body, abort.signal, method, run.id);
  run.json = async (path, body) => (await run.send(path, body)).json();
  current = run;
  byId("action").disabled = true;
  byId("model").disabled = true;
  byId("new-chat").disabled = true;
  byId("send").disabled = true;
  byId("cancel").disabled = false;
  status("Invio della richiesta…");
  byId("run-elapsed").textContent = "";
  byId("prompt-progress").hidden = true;
  void observe(run);
  const started = performance.now();
  try {
    await execute(run);
    status("Completato in " + ((performance.now() - started) / 1000).toFixed(1) + " s");
  } catch (error) {
    status(abort.signal.aborted ? "Richiesta annullata." : error.message);
  } finally {
    current = null;
    byId("action").disabled = false;
    byId("cancel").disabled = true;
    byId("run-elapsed").textContent = "";
    byId("prompt-progress").hidden = true;
    updateForm();
  }
});
byId("prompt").addEventListener("keydown", event => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing && !byId("send").disabled) {
    event.preventDefault();
    byId("request").requestSubmit();
  }
});
byId("cancel").addEventListener("click", () => {
  if (!current) return;
  current.abort.abort();
  const target = current.jobPath || (current.job && "/v1/jobs/" + current.job);
  if (target) void request(current.host, target, null, undefined, "DELETE").catch(() => {});
});
byId("quit").addEventListener("click", async () => {
  await fetch("/session/quit", {method: "POST", headers: {"X-Playground-Action": "quit"}});
  status("Playground arrestato. Puoi chiudere questa scheda.", "connection-status");
  connection = null;
  updateForm();
});

if (managed) {
  byId("connection").hidden = true;
  byId("quit").hidden = true;
  byId("back").hidden = false;
  connect();
} else {
  byId("api").value = new URLSearchParams(location.search).get("api") || localStorage.getItem(storedEndpoint) || "";
  syncKey();
}
updateForm();
