"use strict";

const activityControls = ["activityHours", "activitySource", "activityKind", "activityModel"];
const decimal = new Intl.NumberFormat("it-IT", { maximumFractionDigits: 1 });
const countText = value => value == null ? "—" : words.format(value);
const secondsText = value => value == null ? "—" : decimal.format(value) + " s";
const rateText = value => value == null ? "—" : decimal.format(value) + " tok/s";
const percentText = value => value == null ? "—" : decimal.format(value) + "%";
const clock = new Intl.DateTimeFormat("it-IT", { hour:"2-digit", minute:"2-digit", second:"2-digit" });
const shortClock = new Intl.DateTimeFormat("it-IT", { hour:"2-digit", minute:"2-digit" });
const calendar = new Intl.DateTimeFormat("it-IT", { day:"2-digit", month:"short" });
let activitySequence = 0;
let lastReport = null;
let activityModels = new Map();
let activityFeed = null;

function meter(name, value) {
  const meter = id(name);
  meter.hidden = value == null;
  if (value != null) meter.value = value;
}

function renderResources(snapshot = {}) {
  const ram = snapshot.ram;
  const gpu = snapshot.gpus?.[0];
  const gib = bytes => decimal.format(bytes / 2**30);
  id("cpuPercent").textContent = percentText(snapshot.cpu_percent);
  meter("cpuMeter", snapshot.cpu_percent);
  id("ramPercent").textContent = percentText(ram?.percent);
  id("ramDetail").textContent = ram ? gib(ram.used_bytes) + " / " + gib(ram.total_bytes) + " GiB" : "In attesa di misure";
  meter("ramMeter", ram?.percent);
  id("gpuName").textContent = gpu?.name || "Telemetria GPU non disponibile";
  id("gpuPercent").textContent = percentText(gpu?.percent);
  id("vramDetail").textContent = gpu ? words.format(gpu.used_mib) + " / " + words.format(gpu.total_mib) + " MiB VRAM" : "";
  meter("gpuMeter", gpu?.total_mib ? 100 * gpu.used_mib / gpu.total_mib : null);
}

function renderLiveActivity(snapshot) {
  for (const device of ["cpu", "gpu"]) {
    const state = snapshot[device];
    const label = id(device + "Live");
    label.hidden = !state;
    if (!state) continue;
    const model = state.model === id(device).textContent ? "" : state.model;
    const phase = {prefill: "Prefill", generation: "Generazione", inference: "Inferenza"}[state.phase];
    const tokens = state.generated_tokens ?? state.prompt_tokens;
    const count = tokens == null ? "" : countText(tokens) +
      (state.phase === "prefill" && state.prompt_total_tokens ? " / " + countText(state.prompt_total_tokens) : "") + " token";
    const speed = state.tokens_per_second == null ? "" : rateText(state.tokens_per_second);
    label.textContent = [model, phase, count, speed].filter(Boolean).join(" · ");
  }
}

function stopActivityFeed() {
  activityFeed?.close();
  activityFeed = null;
  renderLiveActivity({});
}

function updateActivityFeed() {
  if (location.hash !== "#stato" || document.hidden) {
    stopActivityFeed();
  } else if (!activityFeed) {
    activityFeed = new EventSource("/manage/live");
    activityFeed.onmessage = event => renderLiveActivity(JSON.parse(event.data));
    activityFeed.onerror = () => renderLiveActivity({});
  }
}

function refillActivitySelect(name, options) {
  const select = id(name);
  const old = select.value;
  const signature = JSON.stringify(options);
  if (select.dataset.options === signature) return;
  select.dataset.options = signature;
  select.replaceChildren(...options.map(([value, name]) => new Option(name, value)));
  if (options.some(([value]) => value === old)) select.value = old;
}

function renderActivityChart() {
  if (!lastReport) return;
  const timeline = lastReport.timeline;
  const control = id("activityMeasure");
  const metric = control.value;
  const max = Math.max(1, ...timeline.map(point => point[metric] || 0));
  const when = at => {
    const date = new Date(at * 1000);
    return lastReport.interval_seconds === 3600 ? calendar.format(date) + " · " + shortClock.format(date) : calendar.format(date);
  };
  id("activityChart").replaceChildren(...timeline.map(point => {
    const item = make("li");
    const visible = point[metric];
    const label = when(point.at) + " · " + (metric.endsWith("_seconds") ? secondsText(visible) : countText(visible));
    item.title = label;
    item.setAttribute("aria-label", label);
    item.dataset.empty = String(!visible);
    const bar = make("span");
    bar.style.height = (100 * (visible || 0) / max) + "%";
    item.append(bar);
    return item;
  }));
  id("activityFirst").textContent = timeline.length ? when(timeline[0].at) : "";
  id("activityLast").textContent = timeline.length ? when(timeline.at(-1).at) : "";
}

function modelCell(row, identifier, kind) {
  const cell = row.insertCell();
  cell.textContent = activityModels.get(identifier)?.title || identifier || (kind === "web" ? "Senza modello" : "—");
  if (kind) cell.append(make("small", kinds[kind] || kind));
}
function cells(row, values) {
  for (const value of values) row.insertCell().textContent = value;
}

function webToolCell(row, item, operation) {
  const cell = row.insertCell();
  const calls = item[operation + "_calls"];
  cell.textContent = calls ? countText(calls) : "—";
  if (!calls) return;
  const errors = item[operation + "_errors"];
  cell.append(make("small", secondsText(item[operation + "_average_seconds"]) + " in media" +
    (errors ? " · " + countText(errors) + " errori" : "")));
}

function renderActivityReport(report) {
  lastReport = report;
  id("activityReport").hidden = !report;
  id("activityDisabled").hidden = !!report;
  if (!report) return;
  const s = report.summary;
  id("activityRequests").textContent = countText(s.requests);
  id("activityErrors").textContent = countText(s.errors) + " errori";
  id("activityTokens").textContent = countText(s.tokens);
  id("activityTokensDetail").textContent = countText(s.input_tokens) + " in · " + countText(s.output_tokens) + " out"
    + (s.cached_tokens ? " · " + countText(s.cached_tokens) + " da cache" : "");
  id("activityLatency").textContent = secondsText(s.average_seconds);
  id("activityQueue").textContent = s.average_queue_seconds == null ? "" : secondsText(s.average_queue_seconds) + " in coda";
  id("activityDecode").textContent = rateText(s.decode_tps);
  id("activityPrefill").textContent = s.prefill_tps == null ? "" : "Prefill " + rateText(s.prefill_tps);
  id("activityNoData").hidden = !!report.models.length;
  id("activityModelTable").hidden = !report.models.length;
  id("activityModelRows").replaceChildren(...report.models.map(item => {
    const row = make("tr");
    modelCell(row, item.model, item.kind);
    const requests = row.insertCell();
    requests.textContent = countText(item.requests);
    if (item.errors) requests.append(make("small", countText(item.errors) + " errori"));
    cells(row, [countText(item.input_tokens), countText(item.output_tokens), secondsText(item.average_seconds),
      secondsText(item.average_execution_seconds), rateText(item.prefill_tps), rateText(item.decode_tps)]);
    webToolCell(row, item, "web_search");
    webToolCell(row, item, "web_fetch");
    return row;
  }));
  renderActivityChart();
}

function renderLogMonitor(snapshot, labels) {
  const status = id("activityLogState");
  status.textContent = snapshot.logging ? "Attivo" : "Disattivato";
  status.dataset.state = snapshot.logging ? "live" : "off";
  if (!id("activityLog").open) return;
  id("activityLogTable").hidden = !snapshot.logging || !snapshot.logs.length;
  id("activityLogHelp").textContent = !snapshot.logging ? "Attiva «Registra metadati richieste» in Impostazioni."
    : snapshot.log_error ? "Errore durante la scrittura del log."
    : snapshot.logs.length ? "Ultimi " + snapshot.logs.length + " eventi corrispondenti ai filtri."
    : "Nessun evento per questi filtri.";
  id("activityLogRows").replaceChildren(...snapshot.logs.map(item => {
    const row = make("tr");
    const owner = item.owner === "local" ? "Locale" : item.owner === "unkeyed" ? "Senza chiave"
      : labels.get(item.owner) || (item.owner ? "Chiave revocata" : "—");
    cells(row, [clock.format(new Date(item.at * 1000)), owner]);
    modelCell(row, item.model, item.kind);
    const operation = {web_search: "Ricerca web", web_fetch: "Lettura URL"}[item.operation];
    const event = row.insertCell();
    event.textContent = operation || "Richiesta";
    if (item.request_id) {
      const requestId = make("small", item.request_id.slice(0, 8));
      requestId.title = item.request_id;
      event.append(requestId);
    }
    cells(row, [item.endpoint || "—", countText(item.status), operation ? "—" : countText(item.tokens), secondsText(item.seconds)]);
    return row;
  }));
}

async function loadActivity() {
  if (location.hash !== "#stato") return;
  const sequence = ++activitySequence;
  const [hours, source, kind, model] = activityControls.map(name => id(name).value);
  const params = new URLSearchParams({ hours, source, kind, model, logs: id("activityLog").open });
  try {
    const snapshot = await request("/manage/activity?" + params.toString());
    if (sequence !== activitySequence || location.hash !== "#stato") return;
    const labels = new Map(snapshot.keys.map(key => [key.id, key.label]));
    const owners = new Set([...labels.keys(), ...(snapshot.activity?.owners || []), ...snapshot.logs.map(item => item.owner)]);
    const sources = [["all", "Tutte le richieste"], ["local", "Solo locali"], ["unkeyed", "Senza chiave da fuori LAN"]];
    for (const id of owners) if (/^[a-f0-9]{16}$/.test(id || "")) sources.push([id, labels.get(id) || "Chiave revocata " + id.slice(0, 6)]);
    refillActivitySelect("activitySource", sources);
    activityModels = new Map(snapshot.models.map(row => [row.id, row]));
    const models = snapshot.models.filter(row => !kind || row.kind === kind).map(row => [row.id, row.title + " · " + row.id]);
    if (model && !snapshot.models.some(row => row.id === model)) models.unshift([model, model]);
    refillActivitySelect("activityModel", [["", "Tutti i modelli"], ...models]);
    renderResources(snapshot.resources);
    renderActivityReport(snapshot.activity);
    renderLogMonitor(snapshot, labels);
    id("activityRefresh").textContent = snapshot.resources?.at ?
      "Misure delle " + shortClock.format(new Date(snapshot.resources.at * 1000)) : "Aggiornamento automatico";
  } catch (error) {
    if (sequence === activitySequence) id("activityRefresh").textContent = error.message;
  }
}

for (const name of activityControls) id(name).addEventListener("change", () => {
  if (name === "activityKind") id("activityModel").value = "";
  void loadActivity();
});
id("activityReload").addEventListener("click", loadActivity);
id("activityMeasure").addEventListener("change", renderActivityChart);
id("activityLog").addEventListener("toggle", loadActivity);
window.addEventListener("hashchange", loadActivity);
window.addEventListener("hashchange", updateActivityFeed);
document.addEventListener("visibilitychange", updateActivityFeed);
window.addEventListener("pagehide", stopActivityFeed);
window.addEventListener("pageshow", updateActivityFeed);
setInterval(() => { if (!document.hidden) void loadActivity(); }, 5000);
updateActivityFeed();
void loadActivity();
