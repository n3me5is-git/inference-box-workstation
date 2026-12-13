"use strict";

const id = (name) => document.getElementById(name);
const byId = id;
const words = Intl.NumberFormat("it-IT");
const kinds = {llm:"LLM", embeddings:"Embedding", ocr:"OCR", image:"Immagini", stt:"Trascrizione", tts:"Sintesi vocale",
  music:"Musica", "audio-separation":"Separazione audio", decision:"Decision", ffmpeg:"Transcoding"};
const types = {model:"Base", device:"Dispositivo", context:"Contesto", custom:"Custom", alias:"Alias"};
const descriptions = {
  modelli:"Configura il contesto, la disponibilità e l’avvio di ciascun modello.",
  catalogo:"Gli ID da usare nelle richieste API e da assegnare alle chiavi.",
  endpoint:"Copia l’URL esatto richiesto dalla tua integrazione.",
  chiavi:"Gestisci gli accessi e limita ogni chiave a modelli ed endpoint.",
  stato:"Risorse, tempi e attività per modello.",
  prismml:"Scegli il modello prima di aprire la WebUI del motore.",
  impostazioni:"Configura listener, risorse, ricerca e accesso amministrativo.",
  tunnel:"Gestisci l’accesso remoto a Inference Box tramite Cloudflare."
};
let data;
let editing = null;
let revision = null;
let dirty = false;
let loadSequence = 0;
let variantIndex = null;
let aliasEdit = null;
let keyEdit = null;
let keyIntent = "create";
let keyModels = new Set();
let keyEndpoints = new Set();
let endpointSignature = "";
let publicOrigins = new Set();
const advancedFields = ["title","modes","engine_config","health","endpoint","upstream_model",
  "startup_seconds","timeout_seconds","reasoning","embedding_modalities","gpu_memory","details"];

function make(tag, label, cls) {
  const node = document.createElement(tag);
  if (label !== undefined) node.textContent = label;
  if (cls) node.className = cls;
  return node;
}
function action(label, run, cls, help) {
  const button = make("button", label, cls);
  button.type = "button";
  if (help) button.dataset.help = help;
  button.addEventListener("click", run);
  return button;
}
function field(form, name) { return form.elements.namedItem(name); }
function setNotice(text) {
  id("notice").hidden = !text;
  id("notice").textContent = text || "";
}
function errorText(detail) { return typeof detail === "string" ? detail : "Impossibile completare l’operazione."; }
function run(work, fail = setNotice) { return Promise.resolve().then(work).catch(error => fail(error.message)); }
async function request(path, method = "GET", data) {
  const headers = {"X-Inference-Box":"settings"};
  if (data !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {method, headers, body: data === undefined ? undefined : JSON.stringify(data)});
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(errorText(body.detail || body.error?.message || "HTTP " + response.status));
  }
  return response.status === 204 ? {} : response.json();
}
function showView() {
  const links = [...document.querySelectorAll("nav [data-view]")];
  const selected = links.find(link => link.hash === location.hash) || links[0];
  const page = selected.hash.slice(1);
  links.forEach(link => {
    if (link === selected) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
    id(link.hash.slice(1)).hidden = link !== selected;
  });
  id("page-title").textContent = selected.dataset.view;
  id("page-summary").textContent = descriptions[page];
  id("breadcrumb").textContent = (["stato","impostazioni","tunnel","prismml"].includes(page) ? "Server" : "Workspace") + " / " + selected.dataset.view;
}
window.addEventListener("hashchange", () => { if (location.hash !== "#content") showView(); });

function stateTag(node, available, enabled) {
  node.dataset.state = !available ? "missing" : enabled ? "live" : "off";
  node.textContent = !available ? "File mancanti" : enabled ? "Pubblicato" : "Disattivato";
}
function filterValue(group) {
  return id(group).querySelector('button[aria-pressed="true"]').dataset.filter;
}
function bindFilters(group, render) {
  id(group).addEventListener("click", event => {
    if (!event.target.dataset.filter) return;
    id(group).querySelectorAll("button").forEach(button => button.setAttribute("aria-pressed", String(button === event.target)));
    render();
  });
}
function matches(query, ...parts) { return parts.join(" ").toLowerCase().includes(query.trim().toLowerCase()); }
function contextLabel(tokens) { return tokens ? words.format(tokens) : "—"; }

function updateLanAuthorization() {
  const settings = id("settings");
  field(settings, "lan_empty_bearer").disabled = !field(settings, "lan_bypass").checked;
}

field(id("settings"), "lan_bypass").addEventListener("change", updateLanAuthorization);

function updateCompactionControls() {
  const form = id("settings");
  const trim = field(form, "compaction_trim_enabled").checked;
  const budget = field(form, "compaction_tool_output_bytes");
  const wider = field(form, "compaction_wider_enabled").checked;
  const blocks = field(form, "compaction_chunk_enabled").checked;
  const order = field(form, "compaction_retry_order");
  budget.disabled = !trim;
  field(form, "compaction_wider_profile").required = wider;
  field(form, "chat_wider_on_context_overflow").disabled = !wider;
  order.querySelector('option[value="blocks"]').disabled = !blocks;
  if (!blocks && order.value === "blocks") order.value = "trim";
  order.disabled = [trim && budget.valueAsNumber > 0, wider, blocks].filter(Boolean).length < 2;
}

for (const name of ["compaction_trim_enabled", "compaction_tool_output_bytes", "compaction_wider_enabled", "compaction_chunk_enabled"]) {
  field(id("settings"), name).addEventListener("input", updateCompactionControls);
}

function fillSettings() {
  const fallback = field(id("settings"), "compaction_wider_profile");
  const available = data.models.filter(row => row.kind === "llm" && row.context_length &&
    ["model", "context", "device"].includes(row.variant));
  const options = [new Option("Seleziona un profilo", ""), ...available.map(row =>
    new Option(`${row.name} · ${contextLabel(row.context_length)} token${row.enabled ? "" : " · non pubblicato"}`, row.id))];
  const saved = data.settings.compaction_wider_profile;
  if (saved && !available.some(row => row.id === saved)) options.push(new Option(`${saved} · non disponibile`, saved));
  fallback.replaceChildren(...options);
  for (const control of id("settings").elements) {
    if (!control.name) continue;
    const value = data.settings[control.name];
    if (control.type === "checkbox") control.checked = value;
    else control.value = Array.isArray(value) ? value.join(", ") : value;
  }
  updateLanAuthorization();
  updateCompactionControls();
  id("adminLan").checked = data.settings.admin_host === "0.0.0.0";
  id("adminLan").disabled = data.needs_password;
  id("adminLanHint").textContent = data.needs_password
    ? "Cambia la password amministratore per attivare l’accesso dalla LAN."
    : "L’accesso LAN alla console e il relativo indirizzo si aggiornano al riavvio.";
  id("tunnelAuto").checked = data.tunnel.autostart;
  id("aliasTargets").replaceChildren(...data.models.filter(row => ["model","context","device"].includes(row.variant))
    .map(row => Object.assign(make("option"), {value:row.id, label:row.title})));
  id("chatProfiles").replaceChildren(...data.models.filter(row => row.kind === "llm" && ["model","context"].includes(row.variant))
    .map(row => Object.assign(make("option"), {value:row.id, label:row.title})));
}
async function refresh(full = false) {
  data = await request("/manage/data");
  renderStatus(data);
  if (full) fillSettings();
  renderModels();
  renderCatalog();
  renderKeys();
  if (location.hash === "#prismml") loadPrismaModels();
}
function renderModels() {
  if (!data) return;
  const filter = filterValue("modelFilters");
  const query = id("modelSearch").value;
  const items = data.profiles.filter(row => (filter === "all" || row.kind === filter ||
    (filter === "audio" && ["music", "audio-separation"].includes(row.kind)))
    && matches(query, row.title, row.id, kinds[row.kind]));
  const mobile = id("mobileModel");
  mobile.replaceChildren(new Option("Seleziona un modello", "", false, false),
    ...items.map(row => new Option(row.title, row.id)));
  mobile.options[0].disabled = true;
  mobile.value = items.some(row => row.id === editing?.id) ? editing.id : "";
  id("mobileModels").hidden = !items.length;
  const rows = items.map(row => {
    const button = action(undefined, () => run(() => openProfile(row.id)), "list-button profile-option");
    button.setAttribute("aria-current", String(editing?.id === row.id));
    const status = !row.available ? " · File mancanti" : !row.enabled ? " · Disattivato" : "";
    button.append(make("span", row.title), make("small", (kinds[row.kind] || row.kind) + " · " + row.id + status));
    return button;
  });
  if (["all", "transcoding"].includes(filter) && matches(query, "FFmpeg", "transcoding", "encoding")) {
    const link = make("a", undefined, "list-button service-option");
    link.href = "#impostazioni";
    link.append(make("span", "FFmpeg"), make("small", "Transcoding · Impostazioni"));
    link.addEventListener("click", () => {
      location.hash = link.hash;
      showView();
      id("ffmpegFileJobs").focus();
    });
    rows.push(link);
  }
  id("modelList").replaceChildren(...(rows.length ? rows : [make("p", "Nessun modello corrispondente.", "empty")]));
}
function setProfileTab(tab) {
  id("profileTabs").querySelectorAll("button").forEach(button => button.setAttribute("aria-pressed", String(button.dataset.tab === tab)));
  id("contextEditor").hidden = tab !== "context";
  id("launchEditor").hidden = tab !== "launch";
  id("expertsEditor").hidden = tab !== "experts";
  id("profileFooter").hidden = tab === "experts";
  if (tab === "experts") run(loadExperts);
}

function expertUrl(model) { return "/manage/expert-profiles/" + encodeURIComponent(model); }
async function loadExperts(change) {
  const model = editing?.id;
  const path = expertUrl(model);
  const state = await request(path, change ? "POST" : "GET", change);
  if (editing?.id !== model) return;
  id("captureExperts").checked = state.capture;
  id("saveExperts").disabled = !state.snapshot_at;
  id("expertStatus").textContent = state.snapshot_at
    ? "Snapshot del " + new Date(state.snapshot_at * 1000).toLocaleString("it-IT")
    : state.capture
      ? "In attesa di uno snapshot. Avvia il modello ed esegui più richieste."
      : "Attiva l’acquisizione per salvare il ranking di un modello in uso.";
  const nodes = state.profiles.map(row => {
    const node = make("div", undefined, "section-break");
    const name = make("input");
    name.value = row.name;
    name.maxLength = 80;
    name.setAttribute("aria-label", "Nome profilo " + row.name);
    const status = make("p", [
      state.active === row.id ? "In uso" : null,
      state.selected === row.id && state.active !== row.id ? "Al prossimo caricamento" : null,
      state.default === row.id ? "Predefinito" : null
    ].filter(Boolean).join(" · "), "assist");
    const buttons = make("div", undefined, "quick-context");
    const link = make("a", "Scarica STRP", "quiet");
    link.href = path + "/" + row.id;
    const apply = (actionName, values = {}) => run(() => loadExperts({action: actionName, id: row.id, ...values}));
    buttons.append(
      action("Usa", () => apply("use"), "secondary", "Applica il ranking alla prossima richiesta del modello."),
      action("Predefinito", () => apply("default"), "quiet", "Mantiene questa scelta anche dopo il riavvio."),
      action("Rinomina", () => apply("rename", {name: name.value}), "quiet"),
      link,
      action("Rimuovi", () => {
        if (window.confirm("Rimuovere il profilo " + row.name + "?")) apply("remove");
      }, "quiet")
    );
    node.append(name, status, buttons);
    return node;
  });
  if (!nodes.length) nodes.push(make("p", "Nessun ranking salvato.", "empty"));
  if (state.default || state.selected) {
    nodes.push(action("Usa ranking di produzione", () => run(() => loadExperts({action: "default", id: null})), "quiet"));
  }
  id("expertList").replaceChildren(...nodes);
}
id("refreshExperts").addEventListener("click", () => run(loadExperts));
id("captureExperts").addEventListener("change", (event) => {
  run(() => loadExperts({action: "capture", enabled: event.target.checked}));
});
id("saveExperts").addEventListener("click", () => run(async () => {
  await loadExperts({action: "save", name: id("expertName").value});
  id("expertName").value = "";
}));
async function openProfile(name, force = false) {
  if (editing?.id === name && !force) return;
  if (dirty && !force && !window.confirm("Le modifiche al profilo corrente non sono ancora salvate. Cambiare modello?")) return;
  const sequence = ++loadSequence;
  const payload = await request("/manage/profiles/" + encodeURIComponent(name));
  if (sequence !== loadSequence) return;
  editing = payload.config;
  revision = payload.revision;
  const summary = data.profiles.find(row => row.id === name);
  id("profileEmpty").hidden = true;
  id("profileForm").hidden = false;
  id("profileTitle").textContent = editing.title;
  id("profileKind").textContent = kinds[editing.kind] || editing.kind;
  id("profileId").textContent = editing.id;
  stateTag(id("profileState"), summary.available, summary.enabled);
  const contextual = editing.kind === "llm" && editing.context !== null;
  id("profileTabs").querySelector("[data-tab=context]").hidden = !contextual;
  id("profileTabs").querySelector("[data-tab=experts]").hidden = !summary.expert_profiles;
  id("profileContext").disabled = id("profileMax").disabled = !contextual;
  id("profileContext").value = editing.context ?? "";
  id("profileMax").value = editing.max_context ?? editing.context ?? "";
  id("profilePriority").value = summary.priority;
  id("profileEnabled").checked = summary.enabled;
  id("enginePath").textContent = editing.command[0];
  id("profileCommand").value = editing.command.slice(1).join("\n");
  id("profileEnv").value = JSON.stringify(editing.env, null, 2);
  id("profileCwd").value = editing.cwd ?? "";
  id("profileAdvanced").value = JSON.stringify(Object.fromEntries(advancedFields.map(name => [name, editing[name]])), null, 2);
  id("profileAssets").value = editing.assets.join("\n");
  id("modeEditors").replaceChildren(...editing.modes.map(mode => {
    const wrapper = make("label", "Argomenti aggiuntivi · " + mode.toUpperCase());
    const input = make("textarea", undefined, "code-field");
    input.dataset.mode = mode;
    input.rows = 4;
    input.spellcheck = false;
    input.value = (editing.mode_args[mode] || []).join("\n");
    wrapper.append(input);
    return wrapper;
  }));
  setProfileTab(contextual ? "context" : "launch");
  dirty = false;
  id("profileFeedback").textContent = "";
  renderModels();
  renderVariants();
}
function markDirty() {
  dirty = true;
  id("profileFeedback").textContent = "Modifiche da salvare";
}
function contextArgs(source, tokens, flag = "--ctx-size") {
  const command = [...source];
  const slot = command.indexOf(flag);
  if (slot !== -1 && slot + 1 < command.length) command[slot + 1] = String(tokens);
  return command;
}
function argumentsOf(textarea) { return textarea.value.split(/\r?\n/).filter(line => line.trim()); }
function renderVariants() {
  const rows = editing?.context_variants || [];
  id("contextRows").replaceChildren(...(rows.length ? rows.map((row, i) => {
    const line = make("div", undefined, "variant-row");
    const identity = make("span", undefined, "identity");
    const label = row.title || contextLabel(row.context) + " token";
    identity.append(make("strong", label), make("code", row.id));
    const status = make("span", row.enabled ? "Pubblicato" : "Bozza", "tag");
    if (row.enabled) status.dataset.state = "live";
    const edit = action("Modifica", () => openVariant(i), "quiet");
    edit.setAttribute("aria-label", "Modifica " + row.id);
    line.append(identity, status, edit);
    return line;
  }) : [make("p", "Aggiungi una finestra con un ID API a tua scelta.", "empty")]));
  const limit = Number(id("profileMax").value);
  const suggestions = [16384, 24576, 32768, 65536, 98304, 131072, 196608, 262144]
    .filter(size => size <= limit && !rows.some(row => row.context === size) && Number(id("profileContext").value) !== size);
  id("contextSuggestions").replaceChildren(...(suggestions.length ? [make("span", "Scorciatoie"),
    ...suggestions.map(size => action("+" + (size / 1024) + "K", () => openVariant(null, size)))] : []));
}
function openVariant(index = null, size) {
  variantIndex = index;
  const row = index === null ? {} : editing.context_variants[index];
  const form = id("variantForm");
  form.reset();
  id("variantError").textContent = "";
  id("variantDialogTitle").textContent = index === null ? "Aggiungi contesto virtuale" : "Modifica contesto virtuale";
  id("deleteVariant").hidden = index === null;
  field(form,"identifier").readOnly = Boolean(row.legacy);
  field(form,"identifier").value = row.id || (size ? editing.id + "-" + size / 1024 + "k" : "");
  field(form,"tokens").max = id("profileMax").value;
  field(form,"tokens").value = row.context || size || "";
  field(form,"title").value = row.title || "";
  field(form,"enabled").checked = row.enabled ?? true;
  field(form,"override").checked = Boolean(row.command);
  field(form,"arguments").readOnly = !row.command;
  const currentCommand = row.command || [editing.command[0], ...argumentsOf(id("profileCommand"))];
  field(form,"arguments").value = contextArgs(currentCommand, row.context || size || id("profileContext").value).slice(1).join("\n");
  id("variantDialog").querySelector("details").open = Boolean(row.command);
  id("variantDialog").showModal();
}
id("variantForm").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.target;
  const old = editing.context_variants[variantIndex];
  const newId = field(form,"identifier").value.trim();
  if (editing.context_variants.some((row, i) => row.id === newId && i !== variantIndex)) {
    id("variantError").textContent = "Questo ID è già usato nel profilo.";
    return;
  }
  const tokens = field(form,"tokens").valueAsNumber;
  const command = field(form,"override").checked
    ? contextArgs([editing.command[0], ...argumentsOf(field(form,"arguments"))], tokens) : null;
  const row = {id:newId, context:tokens, title:field(form,"title").value.trim(),
    enabled:field(form,"enabled").checked, legacy:Boolean(old?.legacy), priority:old?.priority ?? null, command};
  if (variantIndex === null) editing.context_variants.push(row);
  else editing.context_variants[variantIndex] = row;
  renderVariants();
  markDirty();
  id("variantDialog").close();
});
field(id("variantForm"),"override").addEventListener("change", event => {
  field(id("variantForm"),"arguments").readOnly = !event.target.checked;
});
id("deleteVariant").addEventListener("click", () => {
  editing.context_variants.splice(variantIndex, 1);
  id("variantDialog").close();
  renderVariants();
  markDirty();
});
id("profileForm").addEventListener("input", event => {
  if (!event.target.closest("#expertsEditor")) markDirty();
});
id("expertsEditor").addEventListener("keydown", event => {
  if (event.key === "Enter" && event.target instanceof HTMLInputElement && event.target.type === "text") {
    event.preventDefault();
    if (event.target === id("expertName") && !id("saveExperts").disabled) id("saveExperts").click();
  }
});
id("profileMax").addEventListener("input", renderVariants);
id("profileContext").addEventListener("input", () => {
  const value = id("profileContext").value;
  if (value) id("profileCommand").value = contextArgs([editing.command[0], ...argumentsOf(id("profileCommand"))], value).slice(1).join("\n");
  renderVariants();
});
id("profileForm").addEventListener("submit", event => {
  event.preventDefault();
  run(async () => {
    const mode_args = {...editing.mode_args};
    id("modeEditors").querySelectorAll("[data-mode]").forEach(area => { mode_args[area.dataset.mode] = argumentsOf(area); });
    const env = JSON.parse(id("profileEnv").value || "{}");
    const advanced = JSON.parse(id("profileAdvanced").value || "{}");
    if (!advanced || Array.isArray(advanced) || Object.keys(advanced).some(name => !advancedFields.includes(name))) {
      throw new Error("La configurazione avanzata contiene un campo sconosciuto.");
    }
    const data = {...advanced, revision, command:[editing.command[0], ...argumentsOf(id("profileCommand"))], mode_args, env,
      cwd:id("profileCwd").value.trim() || null, enabled:id("profileEnabled").checked, priority:id("profilePriority").valueAsNumber};
    if (!id("profileContext").disabled) Object.assign(data, {context:id("profileContext").valueAsNumber,
      max_context:id("profileMax").valueAsNumber, context_variants:editing.context_variants});
    if (data.context !== undefined && data.context !== editing.context &&
        Array.isArray(data.engine_config?.args) && data.engine_config.args.includes("--max-context")) {
      data.engine_config.args = contextArgs(data.engine_config.args, data.context, "--max-context");
    }
    const oldTab = id("profileTabs").querySelector('button[aria-pressed="true"]').dataset.tab;
    const name = editing.id;
    await request("/manage/profiles/" + encodeURIComponent(name), "PUT", data);
    await refresh();
    await openProfile(name, true);
    setProfileTab(oldTab);
    id("profileFeedback").textContent = "Profilo salvato";
  }, text => { id("profileFeedback").textContent = text; setNotice(text); });
});
id("profileTabs").addEventListener("click", event => { if (event.target.dataset.tab) setProfileTab(event.target.dataset.tab); });
id("addContext").addEventListener("click", () => openVariant());
id("mobileModel").addEventListener("change", event => run(async () => {
  await openProfile(event.target.value);
  if (editing) event.target.value = editing.id;
}));

function modelDetail(row) {
  return [types[row.variant], row.device?.toUpperCase(), row.context_length ? contextLabel(row.context_length) + " token" : ""].filter(Boolean).join(" · ");
}
function renderCatalog() {
  if (!data) return;
  const filter = filterValue("catalogFilters");
  const query = id("catalogSearch").value;
  const rows = data.models.filter(row => (filter === "all" || row.variant === filter)
    && matches(query, row.id, row.title, modelDetail(row), kinds[row.kind]));
  id("catalogRows").replaceChildren(...rows.map(row => {
    const tr = make("tr");
    tr.insertCell().append(make("strong", row.title), make("small", row.id));
    tr.insertCell().textContent = types[row.variant];
    tr.insertCell().textContent = contextLabel(row.context_length);
    tr.insertCell().textContent = row.devices.map(mode => mode.toUpperCase()).join(" / ");
    const tag = make("span", undefined, "tag");
    stateTag(tag, row.available, row.enabled);
    tr.insertCell().append(tag);
    const buttons = tr.insertCell();
    if (row.variant === "alias" && Object.hasOwn(data.settings.model_aliases, row.id)) {
      buttons.append(action("Modifica", () => openAlias(row.id), "quiet"));
    }
    return tr;
  }));
  const published = rows.filter(row => row.available && row.enabled).length;
  id("catalogCount").textContent = rows.length
    ? (rows.length === 1 ? "1 voce" : rows.length + " voci") + " · " + published + (published === 1 ? " pubblicata" : " pubblicate")
    : "Nessuna voce corrispondente.";
}
function openAlias(name = null) {
  aliasEdit = name;
  const form = id("aliasForm");
  form.reset();
  field(form,"identifier").value = name || "";
  field(form,"target").value = name ? data.settings.model_aliases[name] : "";
  id("deleteAlias").hidden = !name;
  id("aliasError").textContent = "";
  id("aliasDialog").showModal();
}
async function saveAlias(remove = false) {
  const form = id("aliasForm");
  const aliases = {...data.settings.model_aliases};
  const name = field(form,"identifier").value.trim();
  if (!remove && name !== aliasEdit && Object.hasOwn(aliases, name)) throw new Error("Questo ID è già assegnato a un alias.");
  if (aliasEdit) delete aliases[aliasEdit];
  if (!remove) aliases[name] = field(form,"target").value.trim();
  await request("/manage/aliases", "PUT", aliases);
  id("aliasDialog").close();
  await refresh();
  setNotice(remove ? "Alias rimosso." : "Alias salvato.");
}
id("addAlias").addEventListener("click", () => openAlias());
id("aliasForm").addEventListener("submit", event => {
  event.preventDefault();
  run(() => saveAlias(), text => { id("aliasError").textContent = text; });
});
id("deleteAlias").addEventListener("click", () => run(() => saveAlias(true), text => { id("aliasError").textContent = text; }));

function openKey(entry = null, intent = entry ? "edit" : "create") {
  if (id("keySubmit").disabled) return;
  keyEdit = entry;
  keyIntent = intent;
  const form = id("createKey");
  form.reset();
  const rotating = intent === "rotate";
  id("keyError").textContent = "";
  id("keyDialogTitle").textContent = rotating ? "Ruota chiave API" : entry ? "Modifica chiave API" : "Genera chiave API";
  id("keySubmit").textContent = rotating ? "Ruota chiave" : entry ? "Salva permessi" : "Genera chiave";
  id("keyRotationNotice").hidden = !rotating;
  id("keyPermissionGrid").hidden = rotating;
  field(form,"label").value = entry?.label || "";
  field(form,"label").readOnly = rotating;
  id("keyRecoveryRow").hidden = intent === "edit" && !entry?.recoverable;
  const recovery = id("keyRecoverable");
  recovery.disabled = !data.key_recovery_available;
  recovery.checked = Boolean(entry?.recoverable);
  id("keyRecoveryHint").textContent = data.key_recovery_available
    ? "La copia cifrata si può rivelare da questa console."
    : rotating && entry.recoverable
      ? "La rotazione richiede la protezione Windows per conservare la copia recuperabile."
      : "Disponibile con una password amministratore personale e la protezione Windows della workstation.";
  const modelSelection = entry?.models || ["*"];
  const endpointSelection = entry?.endpoints || ["*"];
  id("allModels").checked = modelSelection.includes("*");
  id("allEndpoints").checked = endpointSelection.includes("*");
  keyModels = new Set(modelSelection.filter(name => name !== "*"));
  keyEndpoints = new Set(endpointSelection.filter(name => name !== "*"));
  if (entry && entry.model_scope !== "exact" && !id("allModels").checked) {
    for (const row of data.models) {
      if (modelSelection.includes(row.permission_model)) keyModels.add(row.id);
      else keyModels.delete(row.id);
    }
  }
  renderPermissions();
  if (rotating) id("keySelection").textContent = "";
  id("keyDialog").showModal();
}
function permission(idValue, strong, detail, selected, disabled, update) {
  const item = make("label", undefined, "permission-item");
  const input = Object.assign(make("input"), {type:"checkbox", checked:selected.has(idValue), disabled});
  const text = make("span", strong);
  if (detail) text.append(make("small", detail));
  item.append(input, text);
  input.addEventListener("change", () => { if (input.checked) selected.add(idValue); else selected.delete(idValue); update(); });
  return item;
}
function permissionCount() {
  const a = id("allModels").checked ? "Tutti i modelli" : keyModels.size + (keyModels.size === 1 ? " modello" : " modelli");
  const b = id("allEndpoints").checked ? "tutti gli endpoint" : keyEndpoints.size + " endpoint";
  id("keySelection").textContent = a + " · " + b;
}
function renderPermissions() {
  const allModels = id("allModels").checked;
  const list = id("keyModels");
  const query = id("keySearch").value;
  const rows = data.models.filter(row => matches(query, row.id, row.title, modelDetail(row)));
  list.setAttribute("aria-disabled", String(allModels));
  const choices = rows.map(row => permission(row.id, row.id,
    row.title + " · " + modelDetail(row) + (row.enabled && row.available ? "" : " · Non pubblicato"),
    keyModels, allModels, permissionCount));
  for (const name of keyModels) {
    if (!data.models.some(row => row.id === name) && matches(query, name)) {
      choices.push(permission(name, name, "ID rimosso dal catalogo", keyModels, allModels, permissionCount));
    }
  }
  list.replaceChildren(...(choices.length ? choices : [make("p", "Nessun modello corrispondente.", "empty")]));
  const allEndpoints = id("allEndpoints").checked;
  id("keyEndpoints").setAttribute("aria-disabled", String(allEndpoints));
  id("keyEndpoints").replaceChildren(...data.endpoints.map(path => permission(path, path, "", keyEndpoints, allEndpoints, permissionCount)));
  permissionCount();
}
function renderKeys() {
  const keys = data.keys;
  id("keys").replaceChildren(...(keys.length ? keys.map(entry => {
    const row = make("div", undefined, "key-row");
    const title = make("div", undefined, "identity");
    const scope = entry.models.includes("*") ? "Tutti i modelli" : entry.models.length + " modelli";
    const endpoints = entry.endpoints.includes("*") ? "Tutti gli endpoint" : entry.endpoints.length + " endpoint";
    title.append(make("strong", entry.label), make("small", scope + " · " + endpoints +
      (entry.recoverable ? " · Recuperabile" : "")));
    const actions = make("div", undefined, "key-actions");
    if (entry.recoverable && data.key_recovery_available) {
      actions.append(action("Rivela", () => run(async () => {
        const result = await request("/manage/keys/" + entry.id + "/reveal", "POST");
        showKeySecret(result.token, entry.label, "Chiave API recuperata", true);
      }), undefined, "Mostra la chiave recuperabile in questa console. La copia cifrata resta nello stato di Inference Box."));
    }
    actions.append(action("Modifica", () => openKey(entry), undefined, "Cambia i permessi della chiave già in uso."),
      action("Ruota chiave", () => openKey(entry, "rotate"), undefined, "Sostituisce il token e conserva i permessi. I client dovranno usare il nuovo token."),
      action("Revoca", () => run(async () => {
        if (!window.confirm("Revocare questa chiave API?")) return;
        await request("/manage/keys/" + entry.id, "DELETE");
        await refresh();
        setNotice("Chiave revocata.");
      }), "danger", "Elimina la chiave e impedisce nuove richieste con quel token."));
    row.append(title, actions);
    return row;
  }) : [make("p", "Non ci sono ancora chiavi API.", "empty")]));
}
id("addKey").addEventListener("click", () => openKey());
for (const name of ["keySearch","allModels","allEndpoints"]) id(name).addEventListener("input", renderPermissions);
id("createKey").addEventListener("submit", event => {
  event.preventDefault();
  const submit = id("keySubmit");
  if (submit.disabled) return;
  submit.disabled = true;
  run(async () => {
    const models = id("allModels").checked ? ["*"] : [...keyModels];
    const endpoints = id("allEndpoints").checked ? ["*"] : [...keyEndpoints];
    const rotating = keyIntent === "rotate";
    if (!rotating && (!models.length || !endpoints.length)) throw new Error("Seleziona almeno un modello e un endpoint.");
    const label = field(event.target, "label").value;
    const recovery = id("keyRecoverable");
    const path = keyEdit ? "/manage/keys/" + keyEdit.id : "/manage/keys";
    let result;
    if (rotating) {
      const body = recovery.disabled ? {} : {recoverable: recovery.checked};
      result = await request(path + "/rotate", "POST", body);
    } else {
      const body = {label, models, endpoints, model_scope:"exact"};
      if (!recovery.disabled && !id("keyRecoveryRow").hidden) body.recoverable = recovery.checked;
      result = await request(path, keyEdit ? "PUT" : "POST", body);
    }
    id("keyDialog").close();
    if (result.token) showKeySecret(result.token, result.label,
      rotating ? "Chiave API ruotata" : "Chiave API generata", result.recoverable);
    else setNotice("Permessi aggiornati.");
    await refresh();
  }, text => {
    if (id("keyDialog").open) id("keyError").textContent = text;
    else setNotice(text);
  }).finally(() => { submit.disabled = false; });
});

function showKeySecret(token, label, title, recoverable) {
  id("keySecretTitle").textContent = title;
  id("keySecretLabel").textContent = label;
  id("keySecretHint").textContent = recoverable
    ? "Puoi rivederla da questa console con Rivela."
    : "Copiala prima di chiudere. Verrà mostrata solo ora.";
  id("keySecretStatus").textContent = "";
  id("keySecret").value = token;
  id("keySecretDialog").showModal();
}
function forgetVisibleKey() {
  id("keySecret").value = "";
  id("keySecretStatus").textContent = "";
}
id("keySecretDialog").addEventListener("close", forgetVisibleKey);
window.addEventListener("pagehide", () => {
  id("keySecretDialog").close();
  forgetVisibleKey();
});
id("copyKey").addEventListener("click", () => run(async () => {
  const input = id("keySecret");
  if (navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(input.value);
      if (id("keySecretDialog").open) id("keySecretStatus").textContent = "Chiave copiata.";
      return;
    } catch { /* Try selection and copying below. */ }
  }
  if (!id("keySecretDialog").open) return;
  input.focus();
  input.select();
  input.setSelectionRange(0, input.value.length);
  id("keySecretStatus").textContent = document.execCommand("copy")
    ? "Chiave copiata."
    : "La chiave è selezionata. Usa Copia dal menu del dispositivo.";
}, text => { id("keySecretStatus").textContent = text; }));

document.querySelectorAll("[data-close]").forEach(button => button.addEventListener("click", () => button.closest("dialog").close()));
for (const [control, render] of [["modelSearch",renderModels],["catalogSearch",renderCatalog]]) id(control).addEventListener("input", render);
bindFilters("modelFilters", renderModels);
bindFilters("catalogFilters", renderCatalog);
id("reload").addEventListener("click", () => run(async () => {
  if (dirty && !window.confirm("Ricaricare i profili e perdere le modifiche locali?")) return;
  await request("/manage/profiles/reload", "POST");
  await refresh();
  if (editing) await openProfile(editing.id, true);
  setNotice("Profili ricaricati.");
}));
id("settings").addEventListener("submit", event => {
  event.preventDefault();
  run(async () => {
    const latest = (await request("/manage/data")).settings;
    const next = {...latest};
    for (const control of event.target.elements) {
      if (!control.name) continue;
      if (control.name === "compaction_tool_output_bytes" && control.disabled) continue;
      if (control.type === "checkbox") next[control.name] = control.checked;
      else if (control.type === "number") next[control.name] = control.valueAsNumber;
      else if (Array.isArray(latest[control.name])) next[control.name] = control.value.split(",").map(str => str.trim()).filter(Boolean);
      else next[control.name] = control.value;
    }
    next.admin_host = id("adminLan").checked ? "0.0.0.0" : "127.0.0.1";
    const result = await request("/manage/settings", "PUT", next);
    await refresh(true);
    setNotice(result.restart_required ? "Impostazioni salvate. Riavvia per applicare porte e listener." : "Impostazioni salvate.");
  });
});
function bind(name, event, task) {
  id(name).addEventListener(event, e => {
    e.preventDefault();
    run(() => task(e.currentTarget));
  });
}
bind("password","submit", async form => {
  await request("/manage/password", "PUT", {password:field(form,"password").value});
  form.reset();
  setNotice("Password aggiornata. Aggiorna la pagina e accedi di nuovo.");
});
bind("quick","click", async () => {
  await request("/manage/tunnel", "POST", {mode:"quick"});
  setNotice("Tunnel effimero in avvio.");
});
bind("named","submit", async () => {
  await request("/manage/tunnel", "POST", {mode:"named", token:id("tunnelToken").value.trim() || undefined});
  id("tunnelToken").value = "";
});
bind("saveTunnel","click", async () => {
  await request("/manage/tunnel/config", "PUT", {token:id("tunnelToken").value.trim(), autostart:id("tunnelAuto").checked});
  id("tunnelToken").value = "";
  await refresh(true);
  setNotice("Impostazioni del tunnel salvate.");
});
bind("forgetTunnel","click", async () => {
  await request("/manage/tunnel/config", "PUT", {forget:true});
  id("tunnelToken").value = "";
  await refresh(true);
  setNotice("Token rimosso.");
});
bind("stopTunnel","click", () => request("/manage/tunnel", "DELETE"));
showView();
run(async () => {
  await refresh(true);
  if (data.profiles.length) await openProfile(data.profiles[0].id);
  else id("profileEmpty").textContent = "Nessun profilo configurato.";
});
setInterval(() => request("/manage/status").then(renderStatus).catch(() => { id("status").textContent = "Non raggiungibile"; }), 5000);

const routes = [
  ["OpenAI", [["Base URL SDK", "/v1"], ["Chat Completions", "/v1/chat/completions"],
    ["Completions", "/v1/completions"], ["Responses", "/v1/responses"], ["Registro modelli", "/v1/models"],
    ["Embeddings", "/v1/embeddings"], ["Generazione immagini", "/v1/images/generations"],
    ["Sintesi vocale", "/v1/audio/speech"], ["Trascrizioni", "/v1/audio/transcriptions"]]],
  ["Chatbox", [["Configurazione provider da importare", "/v1/chatbox/config"]]],
  ["MCP", [["Modelli multimediali", "/mcp/media"], ["Ricerca web e Fetch", "/mcp"],
    ["Solo DuckDuckGo", "/mcp/duckduckgo"], ["Solo Fetch", "/mcp/fetch"]]],
  ["API native", [["Catalogo", "/v1/catalog"], ["Stato richiesta · sostituisci request_id", "/v1/requests/{request_id}"], ["Inferenza nativa", "/v1/native/inference"],
    ["System One · Decisioni", "/v1/decisions"], ["Modelli decisionali", "/v1/decisions/models"],
    ["Ricerca web", "/v1/search"], ["Trascrizione in diretta · WebSocket", "/v1/audio/transcriptions/realtime"]]],
];

function endpointRow(label, url) {
  const row = make("div", undefined, "endpoint-row");
  const input = Object.assign(make("input"), {value:url, readOnly:true, spellcheck:false});
  const field = make("label", label);
  field.append(input);
  const copy = action("Copia", () => run(async () => {
    if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(url);
    else {
      input.select();
      if (!document.execCommand("copy")) throw new Error("Seleziona l’indirizzo e usa Ctrl+C.");
    }
    id("endpointCopied").textContent = label + " copiato.";
  }, message => { id("endpointCopied").textContent = message; }), "secondary");
  copy.setAttribute("aria-label", "Copia " + label);
  row.append(field, copy);
  return row;
}

function renderEndpointRoutes() {
  const origin = id("endpointOrigin").value;
  id("endpointCopied").textContent = "";
  id("endpointHint").textContent = publicOrigins.has(origin) ?
    "Cloudflare richiede una chiave Bearer. La console amministrativa usa una porta separata." :
    "Usa un indirizzo raggiungibile dal dispositivo su cui configuri l’integrazione.";
  id("endpointGroups").replaceChildren(...routes.map(([title, entries]) => {
    const section = make("section", undefined, "endpoint-group");
    section.append(make("h2", title), ...entries.map(([label, path]) => {
      const base = label.endsWith("WebSocket") ? origin.replace(/^http/, "ws") : origin;
      return endpointRow(label, base + path);
    }));
    return section;
  }));
}

function renderAddresses(info) {
  const signature = JSON.stringify([info.addresses, info.tunnel.urls]);
  if (signature === endpointSignature) return;
  endpointSignature = signature;
  const external = info.tunnel.urls || [];
  publicOrigins = new Set(external);
  const select = id("endpointOrigin");
  const selected = select.value;
  select.replaceChildren(...[...info.addresses.api, ...external.map(url => ({
    url, label:"Cloudflare · " + new URL(url).hostname
  }))].map(({label, url}) => new Option(label, url)));
  if ([...select.options].some(option => option.value === selected)) select.value = selected;
  id("settingsAddresses").replaceChildren(...info.addresses.settings.map(({label, url}) => endpointRow(label, url + "/")));
  renderEndpointRoutes();
}

id("endpointOrigin").addEventListener("change", renderEndpointRoutes);

function renderStatus(info) {
  const state = info.scheduler;
  byId("status").textContent = state.paused.length ? "In pausa" : "In funzione";
  byId("address").textContent = "API " + info.addresses.api[0].url;
  renderAddresses(info);
  for (const device of ["gpu", "cpu"]) {
    const active = state.active[device];
    const warm = (state.resident?.[device] || [state.loaded[device]].filter(Boolean)).filter(name => name !== active);
    byId(device).textContent = [active, ...warm].filter(Boolean).join(" · ") || "Libera";
    byId(device + "Queue").textContent = `${state.queues[device]} richieste in coda`;
  }
  byId("tunnelState").textContent = info.tunnel.running ? "In funzione" : "Fermo";
  byId("tunnelAddress").textContent = info.tunnel.error || info.tunnel.urls?.join(" · ") ||
    (info.tunnel.running ? "In attesa di un dominio diretto alla porta API del tunnel." : "");
  byId("tunnelStored").textContent = info.tunnel.saved_token ? "Token salvato per questo account Windows." :
    "Token da salvare facoltativamente su questo PC.";
  const prisma = byId("prisma");
  prisma.hidden = !info.settings.prisma_playground;
}

function updatePrismaSelection() {
  const selector = id("prismaModel");
  const option = selector.selectedOptions[0];
  const open = id("prismaOpen");
  open.hidden = !option?.value;
  if (option?.value) {
    open.href = "/prisma/" + encodeURIComponent(option.value) + "/";
    id("prismaInfo").textContent = option.dataset.context
      ? words.format(Number(option.dataset.context)) + " token di contesto" : "";
  }
}

async function loadPrismaModels() {
  const picker = id("prismaModel");
  const previous = picker.value;
  try {
    const result = await request("/manage/prisma");
    picker.replaceChildren(...result.models.map(row => {
      const label = row.title + " · " + row.id + (row.id === result.default ? " (predefinito)" : "");
      const option = new Option(label, row.id);
      option.dataset.context = row.context_length || "";
      return option;
    }));
    picker.disabled = !result.models.length;
    picker.value = result.models.some(row => row.id === previous) ? previous : result.default || "";
    updatePrismaSelection();
    if (picker.disabled) id("prismaInfo").textContent = "Nessun modello PrismML pronto per la chat.";
  } catch {
    picker.disabled = true;
    picker.replaceChildren();
    updatePrismaSelection();
    id("prismaInfo").textContent = "Playground PrismML non disponibile. Controlla l’opzione in Impostazioni.";
  }
}
id("prismaModel").addEventListener("change", updatePrismaSelection);
window.addEventListener("hashchange", () => { if (location.hash === "#prismml") void loadPrismaModels(); });
