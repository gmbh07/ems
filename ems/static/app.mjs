// EMS-Weboberfläche (Preact + htm, ohne Build-Schritt)
import { html, render, useState, useEffect, useLayoutEffect, useRef, useMemo, useCallback, createContext, useContext } from "./vendor/preact-htm.mjs";
import uPlot from "./vendor/uplot.mjs";

// ====================================================================== Hilfen
// Verbindung zum EMS: Scheitert eine Abfrage, wird nachgeprüft (kurze Aussetzer nach dem Aufwachen des Handys zählen
// nicht) und danach alle 4 s neu versucht, bis das EMS wieder antwortet.
const server = { ok: true, checking: false, seen: Date.now() };
const setServer = (ok) => { if (ok) server.seen = Date.now(); if (server.ok !== ok) { server.ok = ok; window.dispatchEvent(new Event("ems-server")); } };
async function checkServer() {
  if (server.checking) return;
  server.checking = true;
  for (let i = 0; ; i++) {
    const c = new AbortController(), t = setTimeout(() => c.abort(), 4000);
    try { await fetch("/api/auth/state", { signal: c.signal, credentials: "same-origin", cache: "no-store" }); server.checking = false; setServer(true); return; }
    catch { if (i > 0 && !document.hidden) setServer(false); }
    finally { clearTimeout(t); }
    await new Promise(r => setTimeout(r, i ? 4000 : 1500));
  }
}
// Als App vom Home-Bildschirm gestartet (ohne Leisten des Browsers)?
const standalone = navigator.standalone === true || matchMedia("(display-mode: standalone)").matches;
const isIOS = /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
if (standalone) {
  document.documentElement.classList.add("app");
  // Dateien in einem eigenen Fenster mit „Fertig“ öffnen: in der App gibt es sonst keinen Weg zurück
  document.addEventListener("click", e => { const a = e.target.closest?.("a[href]"); if (a && a.pathname.startsWith("/api/") && /^https?:$/.test(a.protocol)) a.target = "_blank"; }, true);
}

// Rechte des angemeldeten Benutzers (Berechtigungsmodell). Geprüft wird am Server, hier wird nur passend angezeigt.
let me = null, pageWrite = true;                         // pageWrite: aktuelle Seite darf geändert werden
const mayRead = (id) => !me || me.role === "admin" || !!me.perms?.[id];
const mayWrite = (id) => !me || me.role === "admin" || me.perms?.[id] === "write";
const fullAdmin = () => me?.role === "admin";

const api = async (path, opts = {}) => {
  const o = { method: opts.method || "GET", headers: { "X-Requested-With": "ems" }, credentials: "same-origin" };
  if (opts.body !== undefined) { o.headers["Content-Type"] = "application/json"; o.body = JSON.stringify(opts.body); }
  const slow = setTimeout(checkServer, 8000);            // ohne WLAN hängt eine Abfrage oft lange, statt zu scheitern
  let r;
  try { r = await fetch(path, o); setServer(true); }
  catch (e) { checkServer(); throw new Error("EMS nicht erreichbar"); }
  finally { clearTimeout(slow); }
  if (r.status === 401 && !path.startsWith("/api/auth")) { location.hash = "#/"; window.dispatchEvent(new Event("ems-auth")); }
  const ct = r.headers.get("content-type") || "";
  const data = ct.includes("json") ? await r.json() : await r.text();
  if (!r.ok) throw new Error((data && data.detail) ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : `Fehler ${r.status}`);
  return data;
};

// HTTPS des EMS (aus /api/auth/state): { port, only, http_port } oder null
let webTls = null;
const tlsUrl = () => `https://${location.hostname}${webTls && webTls.port !== 443 ? `:${webTls.port}` : ""}/`;
// Adresse für Geräte und Programme: Sie bleiben bei HTTP, auch wenn diese Seite über HTTPS offen ist
const plainHost = () => location.protocol === "https:" && webTls && Number(location.port || 443) === webTls.port ? `${location.hostname}:${webTls.http_port}` : null;
const deviceBase = () => plainHost() ? `http://${plainHost()}` : location.origin;

let toastSet = null;
const toast = (msg, err = false) => toastSet && toastSet({ msg, err, id: Date.now() });

const nf0 = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 1 });
const W = (v) => v == null ? "–" : Math.abs(v) >= 10000 ? `${nf1.format(v / 1000)} kW` : `${nf0.format(v)} W`;
const kWh = (wh) => wh == null ? "–" : Math.abs(wh) >= 100000 ? `${nf0.format(wh / 1000)} kWh` : `${nf1.format(wh / 1000)} kWh`;
const nf2 = new Intl.NumberFormat("de-DE", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const nf3 = new Intl.NumberFormat("de-DE", { minimumFractionDigits: 3, maximumFractionDigits: 3 });
const money = (v, cur = "€") => v == null ? "–" : `${nf2.format(v)} ${cur}`;
const pct = (v) => v == null ? "–" : `${nf0.format(v)} %`;
const fmtTs = (ts) => ts ? new Date(ts * 1000).toLocaleString("de-DE") : "–";
const cssVar = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const get = (o, p) => p.split(".").reduce((a, k) => (a == null ? undefined : a[k]), o);
const set = (o, p, v) => { const ks = p.split("."); const c = structuredClone(o); let t = c; ks.slice(0, -1).forEach(k => { t[k] = t[k] && typeof t[k] === "object" ? t[k] : {}; t = t[k]; }); t[ks.at(-1)] = v; return c; };

// Gruppen in der Geräteansicht (Reihenfolge = Anzeige); power = Messwerte für die Summe im Kopf (erster vorhandener)
const DEVICE_GROUPS = [
  { key: "pv", name: "Wechselrichter / Erzeuger", kinds: ["inverter"], power: ["ac_power", "pv_power"] },
  { key: "storage", name: "Speicher / Hybrid-Wechselrichter", kinds: ["hybrid"], power: ["pv_power"] },
  { key: "ems", name: "Energiemanager (Fremd-EMS)", kinds: ["ems"], power: ["pv_power"] },
  { key: "meter", name: "Zähler", kinds: ["meter"], power: null },
  { key: "wallbox", name: "Wallboxen", kinds: ["wallbox"], power: ["power"] },
  { key: "consumer", name: "Verbraucher (Heizstäbe, Wärmepumpen, Schalter)", kinds: ["heater", "heatpump", "switch"], power: ["power"] },
];
const KIND = { inverter: "Wechselrichter", hybrid: "Hybrid-Wechselrichter", meter: "Zähler", wallbox: "Wallbox", heater: "Heizstab", heatpump: "Wärmepumpe (SG-Ready)", switch: "Schalter / Relais", ems: "Energiemanager (Fremd-EMS)" };
const ROLE = { grid: "Netzanschlusspunkt", sub: "Unterverteilung / Teilbereich", pv: "Erzeugungszähler", consumer: "Einzelverbraucher" };
const METRIC = {
  pv_power: "PV-Leistung", ac_power: "AC-Leistung", grid_power: "Netzleistung", power: "Leistung", battery_power: "Speicherleistung",
  battery_soc: "Ladezustand", rated_power: "Nennleistung", temperature: "Temperatur", energy_total_wh: "Zählerstand",
  energy_import_wh: "Zählerstand Bezug", energy_export_wh: "Zählerstand Einspeisung", current_l1: "Strom L1", current_l2: "Strom L2",
  current_l3: "Strom L3", voltage_l1: "Spannung L1", voltage_l2: "Spannung L2", voltage_l3: "Spannung L3", power_l1: "Leistung L1",
  power_l2: "Leistung L2", power_l3: "Leistung L3", current_max: "Strom höchste Phase", power_factor: "Leistungsfaktor (cos φ)", reactive_power: "Blindleistung", frequency: "Frequenz", status: "Status", enabled: "Freigegeben", phases: "Phasen",
  max_current: "Ladestrom", session_energy_wh: "Ladung (Sitzung)", max_charge_w: "max. Ladeleistung", max_discharge_w: "max. Entladeleistung",
  battery_voltage: "Speicher Spannung", battery_current: "Speicher Strom", battery_temperature: "Speicher Temperatur", battery_soh: "Speicher Gesundheit (SOH)",
  battery_capacity_wh: "Speicher Kapazität", battery_charge_wh: "Speicher geladen gesamt", battery_discharge_wh: "Speicher entladen gesamt",
  battery_cell_v_min: "Zellspannung min.", battery_cell_v_max: "Zellspannung max.", sg_state: "SG-Ready Zustand",
  import_q15: "Netzbezug 15-min-Mittel", home_q15: "Verbrauch 15-min-Mittel",
  soc: "Ladezustand", grid: "Netz", pv: "PV", battery: "Speicher", home: "Hausverbrauch", ev: "Wallboxen", heater: "Heizstäbe",
};
// Speicherdetails der Hybrid-Wechselrichter: eigener aufklappbarer Bereich in der Geräteansicht
const BATT_DETAIL = ["battery_voltage", "battery_current", "battery_temperature", "battery_soh", "battery_capacity_wh",
  "battery_charge_wh", "battery_discharge_wh", "battery_cell_v_min", "battery_cell_v_max"];
const UNIT = { max_charge_w: "W", max_discharge_w: "W", temperature: "°C", battery_temperature: "°C", battery_soh: "%", battery_voltage: "V", battery_current: "A", battery_cell_v_min: "V", battery_cell_v_max: "V", sg_state: "", battery_soc: "%", soc: "%", frequency: "Hz", max_current: "A", current_max: "A", reactive_power: "var", power_factor: "", phases: "", status: "", enabled: "" };
const fmtMetric = (k, v, unit, kind) => {
  if (v == null) return "–";
  if (typeof v !== "number") return String(v);
  if (k === "status" && kind === "wallbox") return WB_STATUS[v] ?? String(v);
  if (k === "enabled") return v ? "ja" : "nein";
  if (k === "power_factor") return v.toLocaleString("de-AT", { minimumFractionDigits: 2, maximumFractionDigits: 3 });
  const u = unit ?? UNIT[k] ?? (k.startsWith("current") ? "A" : k.startsWith("voltage") ? "V" : k.includes("wh") ? "Wh" : k.includes("power") || k === "power" ? "W" : "");
  if (u === "Wh") return kWh(v);
  if (u === "W") return W(v);
  return `${nf1.format(v)}${u ? " " + u : ""}`;
};
// Farben folgen dem Objekt, nie der Reihenfolge
const COLOR = { grid: "--s1", grid_import: "--s1", pv: "--s2", pv_direct: "--s2", battery: "--s3", battery_charge: "--s3", battery_discharge: "--batt-out", grid_export: "--s4", home: "--s5", ev: "--s6", heater: "--s7", soc: "--s3" };
// Neue Ansicht: Sonne gelb, Haus blau, Netz beerenrot (Bezug kräftig, Einspeisung hell); auch bei Farbsehschwäche unterscheidbar
const COLOR_NEU = { ...COLOR, grid: "--net", grid_import: "--net", grid_export: "--net-out", pv: "--s4", pv_direct: "--s4", home: "--s1", ev: "--s7", heater: "--heat" };
// Bild der neuen Übersicht: haus, strom (Energiestrom) oder schiene (Stromschiene)
let uiPicture = "haus";
// Ansicht des Benutzers: "neu" oder "klassisch"; im Browser gemerkt, damit die Anmeldeseite passt
let uiDesign = "neu";
const setDesign = (d) => {
  uiDesign = d === "klassisch" ? d : "neu"; document.documentElement.dataset.design = uiDesign;
  try { localStorage.setItem("ems-design", JSON.stringify(uiDesign)); } catch { /* privat */ }
  const c = uiDesign === "neu" ? ["#dfe2e0", "#22272a"] : ["#f6f7f9", "#0b0b0b"];
  document.querySelectorAll("meta[name=theme-color]").forEach((m, i) => { m.content = c[i]; });
};
try { setDesign(JSON.parse(localStorage.getItem("ems-design"))); } catch { setDesign("neu"); }
const stdColor = (k) => (uiDesign === "neu" ? COLOR_NEU : COLOR)[k];
// Eigene Farben (System → Farben) haben Vorrang vor den Standardfarben
let colorOverrides = {};
const color = (k, i = 0) => colorOverrides[k] || cssVar(stdColor(k) || `--s${(i % 8) + 1}`);
const COLOR_POINTS = [
  ["pv", "PV-Erzeugung"], ["pv_direct", "PV direkt verbraucht (Energie-Säulen)"], ["home", "Hausverbrauch"],
  ["grid", "Netz (Leistung)"], ["grid_import", "Netzbezug"], ["grid_export", "Einspeisung"],
  ["battery", "Speicher (Leistung)"], ["battery_charge", "Speicher-Ladung"], ["battery_discharge", "Speicher-Entladung"], ["soc", "Speicher-Ladestand"],
  ["ev", "Wallboxen"], ["heater", "Heizstäbe / Wärmepumpe"],
];

// ====================================================================== Zeitbereiche
const pad = (n) => String(n).padStart(2, "0");
const isoLocal = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:00`;
// Stunden-Zeiträume (nur Verlauf): rollierend, enden jetzt
const HOURS = { h1: 1, h6: 6, h12: 12 };
const startOf = (d, unit) => {
  if (HOURS[unit]) { const x = new Date(d); x.setSeconds(0, 0); x.setMinutes(x.getMinutes() - (x.getMinutes() % 5) + 5); return new Date(+x - HOURS[unit] * 3600000); }
  const x = new Date(d);
  x.setHours(0, 0, 0, 0);
  if (unit === "week") x.setDate(x.getDate() - ((x.getDay() + 6) % 7));
  if (unit === "month") x.setDate(1);
  if (unit === "year") { x.setMonth(0); x.setDate(1); }
  return x;
};
const addUnit = (d, unit, n) => {
  if (HOURS[unit]) return new Date(+d + n * HOURS[unit] * 3600000);
  const x = new Date(d);
  if (unit === "day") x.setDate(x.getDate() + n);
  if (unit === "week") x.setDate(x.getDate() + 7 * n);
  if (unit === "month") x.setMonth(x.getMonth() + n);
  if (unit === "year") x.setFullYear(x.getFullYear() + n);
  return x;
};
const RANGE_LABEL = { day: "Tag", week: "Woche", month: "Monat", year: "Jahr" };
const RANGE_LABEL_H = { h1: "1 h", h6: "6 h", h12: "12 h", ...RANGE_LABEL };
const GROUP = { day: "hour", week: "day", month: "day", year: "month" };
const rangeTitle = (unit, start) => {
  if (HOURS[unit]) { const e = addUnit(start, unit, 1), t = (x) => x.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
    return `${start.toLocaleDateString("de-DE", { day: "2-digit", month: "2-digit" })} ${t(start)} – ${t(e)}`; }
  if (unit === "day") return start.toLocaleDateString("de-DE", { weekday: "short", day: "2-digit", month: "2-digit", year: "numeric" });
  if (unit === "week") { const e = addUnit(start, "day", 6); return `${start.toLocaleDateString("de-DE", { day: "2-digit", month: "2-digit" })} – ${e.toLocaleDateString("de-DE", { day: "2-digit", month: "2-digit", year: "numeric" })}`; }
  if (unit === "month") return start.toLocaleDateString("de-DE", { month: "long", year: "numeric" });
  return String(start.getFullYear());
};

function RangePicker({ unit, start, onChange, hours = false }) {
  const today = startOf(new Date(), unit);
  const labels = hours ? RANGE_LABEL_H : RANGE_LABEL;
  return html`<div class="row" style="margin-bottom:16px">
    <div class="seg" role="group" aria-label="Zeitraum">
      ${Object.keys(labels).map(u => html`<button class=${u === unit ? "on" : ""} onClick=${() => onChange(u, startOf(new Date(), u))}>${labels[u]}</button>`)}
    </div>
    <button class="ghost" aria-label="zurück" onClick=${() => onChange(unit, addUnit(start, unit, -1))}>‹</button>
    <strong style="min-width:180px;text-align:center">${rangeTitle(unit, start)}</strong>
    <button class="ghost" aria-label="vor" disabled=${HOURS[unit] ? +start >= +today - 60000 : start >= today} onClick=${() => onChange(unit, HOURS[unit] && +addUnit(start, unit, 1) > +today ? today : addUnit(start, unit, 1))}>›</button>
    ${(HOURS[unit] ? +start < +today - 600000 : start < today) && html`<button class="ghost" onClick=${() => onChange(unit, today)}>${HOURS[unit] ? "Jetzt" : "Heute"}</button>`}
    <input type="date" style="width:auto" aria-label="Datum wählen" value=${`${start.getFullYear()}-${pad(start.getMonth() + 1)}-${pad(start.getDate())}`}
      onChange=${e => e.target.value && onChange(unit, startOf(new Date(e.target.value + "T00:00"), unit))} />
  </div>`;
}

// ====================================================================== Diagramme
function useWidth(ref) {
  // Breite des Elements beobachten – auch wenn es erst später erscheint (z. B. leeres Diagramm, dann Daten)
  const [w, setW] = useState(0);
  const seen = useRef(null), ro = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (el === seen.current) return;
    ro.current?.disconnect(); seen.current = el;
    if (!el) return;
    const upd = (px) => setW(Math.max(240, Math.floor(px)));
    upd(el.clientWidth);
    ro.current = new ResizeObserver(e => upd(e[0].contentRect.width));
    ro.current.observe(el);
  });
  useEffect(() => () => ro.current?.disconnect(), []);
  return w || 600;
}

// Einstellungen im Browser merken (je Gerät)
const lsGet = (k, d) => { try { const v = JSON.parse(localStorage.getItem(k)); return v ?? d; } catch { return d; } };
const lsSet = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* privat */ } };

// Linien-Diagramm (uPlot) mit Fadenkreuz und Werteanzeige für alle Reihen. Neue Messwerte bauen das Diagramm neu auf:
// in der Legende abgewählte Reihen bleiben je Seite abgewählt, bis sie wieder angetippt werden – gespeichert im Browser, also je Gerät.
const HIDDEN_KEY = "ems-hidden-lines";
const savedLines = lsGet(HIDDEN_KEY, []);
const hiddenLines = new Set(Array.isArray(savedLines) ? savedLines : []);
// Schmale Diagramme (Handy): dichte Messreihen zu Mittelwerten zusammenfassen, sonst wird aus der Linie eine Fläche.
// Liefert die Reihen und die verwendete Schrittweite in Sekunden (0 = unverändert).
function thinSeries(series, width, range) {
  const all = series.flatMap(s => s.t.length ? [s.t[0], s.t[s.t.length - 1]] : []);
  if (!all.length) return [series, 0];
  const span = range ? (range[1] - range[0]) / 1000 : Math.max(...all) - Math.min(...all);
  const want = span / (width / 2.5);
  const step = [60, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400].find(x => x >= want);
  if (!step) return [series, 0];
  let used = 0;
  const out = series.map(s => {
    if (s.t.length < 3 || (s.t[s.t.length - 1] - s.t[0]) / (s.t.length - 1) >= step * 0.75) return s;
    const t = [], v = []; let sum = 0, n = 0, cur = null;
    const flush = () => { if (cur != null) { t.push(cur); v.push(n ? sum / n : null); } };
    s.t.forEach((x, i) => { const b = Math.floor(x / step) * step; if (b !== cur) { flush(); cur = b; sum = n = 0; } if (s.v[i] != null) { sum += s.v[i]; n++; } });
    flush(); used = step;
    return { ...s, t, v };
  });
  return [out, used];
}

function LineChart({ series: input, height = 260, unit = "W", range, onPick }) {
  const pick = useRef(); pick.current = onPick;       // Klick auf einen Zeitpunkt (nur Maus, am Handy zeigt Antippen die Werte)
  const ref = useRef(), plot = useRef();
  const width = useWidth(ref);
  const small = width > 0 && width < 520;
  const [series, step] = useMemo(() => small ? thinSeries(input, width, range) : [input, 0], [input, width, small, range?.[0], range?.[1]]);
  useEffect(() => {
    if (!ref.current) return;
    const ts = [...new Set(series.flatMap(s => s.t))].sort((a, b) => a - b);
    const idx = new Map(ts.map((t, i) => [t, i]));
    const cols = series.map(s => { const a = new Array(ts.length).fill(null); s.t.forEach((t, i) => { a[idx.get(t)] = s.v[i]; }); return a; });
    const none = (u) => small && u.cursor.idx == null ? "" : "–";
    const fmt = (v) => v == null ? "–" : unit === "W" ? W(Math.abs(v) < 0.5 ? 0 : v) : unit === "€" ? `${nf0.format(v)} €` : `${nf1.format(v)} ${unit}`;
    const axis = { stroke: cssVar("--text-2"), grid: { stroke: cssVar("--grid"), width: 1 }, ticks: { stroke: cssVar("--grid"), width: 1 } };
    const lineKey = (label) => `${location.hash.slice(2) || "overview"}|${unit}|${label}`;
    const opts = {
      width, height,
      hooks: { setSeries: [(u, i, o) => { if (i && o?.show != null) u.series.forEach((x, k) => { if (k) hiddenLines[x.show ? "delete" : "add"](lineKey(x.label)); }); if (i && o?.show != null) lsSet(HIDDEN_KEY, [...hiddenLines]); }] },
      cursor: { points: { size: 8 }, drag: { x: true, y: false } },
      legend: { live: true, markers: { dash: (u, i) => series[i - 1]?.dash ? "dashed" : "solid" } },
      scales: { x: { time: true, ...(range ? { range: () => [range[0] / 1000, range[1] / 1000] } : {}) } },
      axes: [{ ...axis, values: (u, vals) => { const span = (u.scales.x.max - u.scales.x.min) || 1;
        return vals.map(v => { const d = new Date(v * 1000); return span > 800 * 86400 ? String(d.getFullYear()) : span > 2 * 86400 ? d.toLocaleDateString("de-DE", { day: "2-digit", month: "2-digit" }) : d.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" }); }); } }, { ...axis, size: !small ? 70 : unit === "W" ? 54 : 62, values: (u, vals) => small && unit === "W" && vals.some(v => Math.abs(v) >= 1000)
        ? vals.map(v => `${(v / 1000).toLocaleString("de-DE", { maximumFractionDigits: 2 })} kW`) : vals.map(v => unit === "W" ? (Math.abs(v) >= 10000 ? `${nf0.format(v / 1000)} kW` : `${nf0.format(v)} W`) : unit === "€" ? `${nf0.format(v)} €` : `${nf1.format(v)} ${unit}`) }],
      series: [{ label: "Zeit", value: (u, v) => v == null ? (small && matchMedia("(hover: none)").matches ? "Diagramm antippen" : "–") : unit === "€" ? new Date(v * 1000).toLocaleDateString("de-DE", { month: "2-digit", year: "numeric" }) : new Date(v * 1000).toLocaleString("de-DE", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) },
        ...series.map((s, i) => ({ label: s.label, show: !hiddenLines.has(lineKey(s.label)), stroke: s.color || color(s.key, i), width: s.width || 2, ...(s.dash ? { dash: s.dash } : {}), spanGaps: !!s.span, value: (u, v) => v == null ? none(u) : fmt(v), points: { show: ts.length < 40, size: 6 } }))],
    };
    plot.current?.destroy();
    const u = plot.current = new uPlot(opts, [ts, ...cols], ref.current);
    // Finger: antippen oder seitlich ziehen zeigt die Werte, senkrecht wischen scrollt die Seite
    const touch = (e) => { if (e.touches.length !== 1) return; const b = u.over.getBoundingClientRect(), p = e.touches[0];
      u.setCursor({ left: Math.min(b.width, Math.max(0, p.clientX - b.left)), top: Math.min(b.height, Math.max(0, p.clientY - b.top)) }); };
    u.over.addEventListener("touchstart", touch, { passive: true }); u.over.addEventListener("touchmove", touch, { passive: true });
    if (pick.current && matchMedia("(hover: hover)").matches) {
      let x0 = null; u.over.style.cursor = "pointer";
      u.over.addEventListener("mousedown", (e) => { x0 = e.clientX; });
      u.over.addEventListener("click", (e) => { if (x0 != null && Math.abs(e.clientX - x0) < 4 && u.cursor.idx != null) pick.current?.(ts[u.cursor.idx]); });
    }
    return () => { plot.current?.destroy(); plot.current = null; };
  }, [series, width, height, range?.[0]]);
  if (!series.length || !series.some(s => s.t.length)) return html`<div class="muted" style="padding:40px 0;text-align:center">Noch keine Daten für diesen Zeitraum.</div>`;
  return html`<div><div class=${`chart line${small ? " small-chart" : ""}`} ref=${ref}></div>${step > 0 && html`<div class="muted small" style="text-align:center;margin-top:4px">Mittelwerte je ${step < 3600 ? `${step / 60} min` : `${step / 3600} h`}</div>`}</div>`;
}

// Gestapelte Säulen (Energie): oben Herkunft des Verbrauchs, unten Einspeisung/Speicherladung
// Alle Zeitabschnitte des Bereichs anzeigen, auch ohne Daten (gleiches Format wie der Server)
function fillBuckets(buckets, group, start, unit) {
  if (!start) return buckets;
  const have = Object.fromEntries(buckets.map(b => [b.t, b]));
  const out = [], end = addUnit(start, unit, 1);
  for (let d = new Date(start); d < end;) {
    const t = group === "hour" ? `${isoLocal(d).slice(0, 13)}:00` : group === "day" ? isoLocal(d).slice(0, 10) : isoLocal(d).slice(0, 7);
    out.push(have[t] || { t });
    if (group === "hour") d.setHours(d.getHours() + 1); else if (group === "day") d.setDate(d.getDate() + 1); else d.setMonth(d.getMonth() + 1);
  }
  return out;
}

function EnergyBars({ buckets, group, start, unit, height = 300 }) {
  const ref = useRef();
  const width = useWidth(ref);
  const [hover, setHover] = useState(null);
  const pos = [["grid_import", "Netzbezug"], ["pv_direct", "PV direkt"], ["battery_discharge", "Speicher-Entladung"]];
  const neg = [["grid_export", "Einspeisung"], ["battery_charge", "Speicher-Ladung"]];
  const rows = fillBuckets(buckets, group, start, unit).map(b => {
    const pv = b.pv || 0, exp = b.grid_export || 0, ch = b.battery_charge || 0;
    return { t: b.t, grid_import: b.grid_import || 0, pv_direct: Math.max(0, pv - exp - ch), battery_discharge: b.battery_discharge || 0, grid_export: exp, battery_charge: ch, pv, home: b.home || 0 };
  });
  if (!buckets.length) return html`<div ref=${ref} class="muted" style="padding:40px 0;text-align:center">Noch keine Daten für diesen Zeitraum.</div>`;
  const maxP = Math.max(1, ...rows.map(r => pos.reduce((s, [k]) => s + r[k], 0)));
  const maxN = Math.max(0, ...rows.map(r => neg.reduce((s, [k]) => s + r[k], 0)));
  // Einheitlicher Teilstrich-Abstand (1-2-5) für beide Richtungen, höchstens ~6 Linien
  const niceStep = (v) => { const e = Math.pow(10, Math.floor(Math.log10(v))), f = v / e; return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * e; };
  const showNeg = maxN > maxP * 0.02;
  const step = niceStep(Math.max(1, (maxP + (showNeg ? maxN : 0)) / 4));
  const top = Math.max(step, Math.ceil(maxP / step) * step), bot = showNeg ? Math.ceil(maxN / step) * step : 0;
  const dec = Math.min(3, Math.max(0, Math.ceil(-Math.log10(step / 1000) - 1e-9)));
  const tickLabel = (wh) => `${(wh / 1000).toLocaleString("de-DE", { minimumFractionDigits: dec, maximumFractionDigits: dec })} kWh`;
  const L = 66, R = 8, T = 8, B = 24, ph = height - T - B, pw = width - L - R;
  const y = (v) => T + ph * (top - v) / (top + bot);
  const band = pw / rows.length, bw = Math.min(24, Math.max(3, band * 0.7));
  const label = (t) => group === "hour" ? t.slice(11, 13) : group === "day" ? `${t.slice(8, 10)}.` : group === "month" ? new Date(t + "-01T00:00").toLocaleDateString("de-DE", { month: "short" }) : t;
  const every = Math.ceil(rows.length / Math.max(1, Math.floor(pw / 34)));
  const ticks = []; for (let v = top; v >= -bot - 1e-9; v -= step) ticks.push(Math.abs(v) < step / 2 ? 0 : v);
  const seg = (x, y0, y1, k, roundTop, roundBot) => {
    const h = Math.abs(y1 - y0); if (h < 1.5) return null;
    const yy = Math.min(y0, y1), r = Math.min(4, h / 2, bw / 2);
    const rt = roundTop ? r : 0, rb = roundBot ? r : 0;
    const d = `M${x},${yy + rt} q0,-${rt} ${rt},-${rt} h${bw - 2 * rt} q${rt},0 ${rt},${rt} v${h - rt - rb} q0,${rb} -${rb},${rb} h-${bw - 2 * rb} q-${rb},0 -${rb},-${rb} z`;
    return html`<path d=${d} fill=${color(k)} />`;
  };
  const kw = (wh) => Math.abs(wh) >= 10000 ? `${nf0.format(wh / 1000)} kWh` : Math.abs(wh) >= 1000 ? `${nf1.format(wh / 1000)} kWh` : `${nf0.format(wh)} Wh`;
  return html`<div class="chart" ref=${ref} onMouseLeave=${() => setHover(null)}>
    <div class="legend">${[...pos, ...neg].map(([k, n]) => html`<span><i class="key" style=${`background:${color(k)}`}></i>${n}</span>`)}</div>
    <svg width=${width} height=${height} role="img" aria-label="Energie je Zeitabschnitt">
      ${ticks.map(v => html`<g><line x1=${L} x2=${width - R} y1=${y(v)} y2=${y(v)} stroke=${v === 0 ? cssVar("--axis") : cssVar("--grid")} stroke-width="1" />
        <text x=${L - 6} y=${y(v) + 4} text-anchor="end">${tickLabel(Math.abs(v))}</text></g>`)}
      ${rows.map((r, i) => {
        const x = L + band * i + (band - bw) / 2;
        let acc = 0; const out = [];
        pos.forEach(([k], j) => { const v = r[k]; if (v <= 0) return; const last = !pos.slice(j + 1).some(([kk]) => r[kk] > 0);
          out.push(seg(x, y(acc), y(acc + v), k, last, false)); acc += v + (top + bot) * 2 / ph; });
        let nacc = 0;
        neg.forEach(([k], j) => { const v = r[k]; if (v <= 0 || !bot) return; const last = !neg.slice(j + 1).some(([kk]) => r[kk] > 0);
          out.push(seg(x, y(-nacc), y(-(nacc + v)), k, false, last)); nacc += v + (top + bot) * 2 / ph; });
        return html`<g>${out}
          ${i % every === 0 && html`<text x=${x + bw / 2} y=${height - 6} text-anchor="middle">${label(r.t)}</text>`}
          <rect x=${L + band * i} y=${T} width=${band} height=${ph} fill="transparent" tabindex="0"
            onMouseEnter=${() => setHover(i)} onFocus=${() => setHover(i)} onBlur=${() => setHover(null)} /></g>`;
      })}
    </svg>
    ${hover != null && html`<div class="tip" style=${`left:${Math.max(0, Math.min(width - 236, L + band * hover + band))}px;top:10px`}>
      <div class="t">${rows[hover].t.replace("T", " ")}</div>
      <div class="r"><i class="key line" style=${`background:${color("home")}`}></i>Verbrauch<b>${kw(rows[hover].home)}</b></div>
      <div class="r"><i class="key line" style=${`background:${color("pv")}`}></i>PV-Erzeugung<b>${kw(rows[hover].pv)}</b></div>
      ${[...pos, ...neg].filter(([k]) => k !== "pv_direct").map(([k, n]) => html`<div class="r"><i class="key line" style=${`background:${color(k)}`}></i>${n}<b>${kw(rows[hover][k])}</b></div>`)}
    </div>`}
  </div>`;
}

// Energiefluss (live): Sternansicht mit Gruppen. Klick auf eine Gruppe (PV, Speicher, Wallboxen …) zeigt ihre Geräte
// einzeln, Klick auf ein Gerät seine Messwerte.
const FLOW_ICON = {        // eigene Strichzeichnungen, 24 × 24
  home: "M3.5 11.5 12 4l8.5 7.5M6 10v9.5h12V10M10 19.5V14h4v5.5",
  pv: "M12 8.2a3.8 3.8 0 1 0 0 7.6 3.8 3.8 0 0 0 0-7.6M12 2.5v2.3M12 19.2v2.3M2.5 12h2.3M19.2 12h2.3M5.3 5.3l1.6 1.6M17.1 17.1l1.6 1.6M18.7 5.3l-1.6 1.6M6.9 17.1l-1.6 1.6",
  grid: "M9 3h6l3.5 18M9 3 5.5 21M4 8h16M4.5 8v2M19.5 8v2M8 8l8.3 5.5M16 8l-8.3 5.5M7.2 13.5h9.6M7 13.5l11.5 7.5M17 13.5 5.5 21",
  battery: "M7 5.5h10a1 1 0 0 1 1 1V20a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V6.5a1 1 0 0 1 1-1M10 3h4v2.5h-4zM12.8 9l-3 4.5h4.4l-3 4.5",
  ev: "M4 16.5v-4l2-5h9l3 4.5 2.5 1v3.5h-2M4 16.5h1.5M9.5 16.5h5M7.5 14.7a1.8 1.8 0 1 0 0 3.6 1.8 1.8 0 0 0 0-3.6M16.5 14.7a1.8 1.8 0 1 0 0 3.6 1.8 1.8 0 0 0 0-3.6M6 11.5h11",
  heater: "M9.5 14.2V5.5a2.5 2.5 0 0 1 5 0v8.7a4.3 4.3 0 1 1-5 0M12 9v8.5",
  load: "M9 3v5M15 3v5M6.5 8h11v3.5a5.5 5.5 0 0 1-11 0zM12 17v4",
  inverter: "M4.5 4.5h15v15h-15zM4.5 19.5l15-15M7 8.5h4M13.5 16c.8-1.6 1.6-1.6 2.2 0s1.4 1.6 2.2 0",
  meter: "M5 3.5h14v17H5zM8 7h8v4H8zM9 15h1M14 15h1",
  rest: "M6 12h.01M12 12h.01M18 12h.01",
};
const devIcon = (d) => ({ wallbox: "ev", heater: "heater", heatpump: "heater", switch: "load", meter: "meter" })[d.kind] || "inverter";
// Energiefluss: Farbe und Bewegung, sobald als Leistung nicht „0 W“ dasteht. Am Einspeisepunkt regelt der Speicher oft auf wenige Watt.
const LIVE_W = 0.5;
const flows = (v) => Math.abs(v || 0) >= LIVE_W;
const sumBy = (l, f) => l.reduce((a, x) => a + (f(x) || 0), 0);

// Gruppen aus Anlagenwerten und Geräten. value > 0: Strom fließt zum Haus (in), sonst vom Haus weg
function flowGroups(site, devices) {
  const flow = devices.filter(d => d.function !== "monitor"), monitor = devices.filter(d => d.function === "monitor");
  const item = (d, v, extra) => ({ id: d.id, dev: d, name: d.name, icon: devIcon(d), v: d.online ? v : null, offline: !d.online, ...extra });
  const pvOf = (d) => d.values.pv_power ?? (d.kind === "inverter" ? d.values.ac_power : null);
  const batOf = (d) => d.values.battery_power;
  const socOf = (d) => d.online && d.values.battery_soc != null ? { soc: d.values.battery_soc } : {};
  // Fremd-EMS liefert eine Summe: die darin enthaltenen, nur gelesenen Geräte statt der Summe einzeln zeigen
  const split = (list, of, extra = () => ({}), within = () => true) => list.flatMap(d => {
    if (d.kind !== "ems" || !d.online) return [item(d, of(d), extra(d))];
    const inc = monitor.filter(m => ["inverter", "hybrid"].includes(m.kind) && m.online && of(m) != null && within(d, m));
    const total = of(d) ?? 0, part = sumBy(inc, of), rest = total - part, tol = Math.max(100, 0.1 * Math.abs(total));
    if (!inc.length || Math.abs(part) > Math.abs(total) + tol) return [item(d, total, extra(d))];
    return [...inc.map(m => item(m, of(m), { ...extra(m), note: `in ${d.name} enthalten` })),
      ...(Math.abs(rest) > tol ? [item(d, rest, { id: `${d.id}:rest`, name: `${d.name} (übrige)`, icon: "rest" })] : [])];
  });
  const out = [];
  if (site.pv_power != null) out.push({ id: "pv", name: "PV", icon: "pv", v: site.pv_power, dir: 1,
    items: split(flow.filter(d => ["inverter", "hybrid", "ems"].includes(d.kind) && d.flow_pv !== false && (!d.online || pvOf(d) != null)), pvOf, undefined, (e, m) => !(e.pv_excludes || []).includes(m.id)) });
  const g = site.grid_power;
  out.push({ id: "grid", name: g != null && g < 0 ? "Einspeisung" : "Netzbezug", icon: "grid", v: g, dir: 1,
    items: flow.filter(d => d.grid_meter).map(d => item(d, d.values.power ?? d.values.grid_power)) });
  if (site.battery_power != null) out.push({ id: "battery", name: site.battery_power > 20 ? "Speicher lädt" : site.battery_power < -20 ? "Speicher entlädt" : "Speicher", icon: "battery", v: site.battery_power, dir: -1, soc: site.battery_soc,
    items: split(flow.filter(d => d.kind !== "meter" && d.flow_battery !== false && d.values.battery_power != null), batOf, socOf) });
  const kinds = (k) => flow.filter(d => k.includes(d.kind));
  if (site.ev_power != null) out.push({ id: "ev", name: "Wallboxen", icon: "ev", v: site.ev_power, dir: -1, items: kinds(["wallbox"]).map(d => item(d, d.load_power, d.values.vehicle_soc != null ? { soc: d.values.vehicle_soc } : {})) });
  if (site.heater_power != null) out.push({ id: "heater", name: "Heizung", icon: "heater", v: site.heater_power, dir: -1, items: kinds(["heater", "heatpump"]).map(d => item(d, d.load_power)) });
  // Verbraucher: alles, was nicht Wallbox oder Heizung ist. Unterzähler zählen ohne das, was dahinter schon einzeln gemessen wird
  if (site.load_power != null) {
    const v = Math.max(0, site.load_power - (site.ev_power || 0) - (site.heater_power || 0));
    const meters = flow.filter(d => d.kind === "meter" && ["sub", "consumer"].includes(d.role)), pw = (d) => d.online ? d.load_power ?? d.values.power ?? 0 : 0;
    const counted = [...kinds(["switch", "wallbox", "heater", "heatpump"]), ...meters];
    const items = [...kinds(["switch"]).map(d => item(d, d.load_power)), ...meters.map(d => {
      const behind = counted.filter(x => x.id !== d.id && x.parent_meter === d.id);
      return item(d, Math.max(0, pw(d) - sumBy(behind, pw)), behind.length ? { note: `ohne ${behind.map(x => x.name).join(", ")}` } : {}); })];
    const rest = v - sumBy(items, x => x.v);
    out.push({ id: "load", name: "Verbraucher", icon: "load", v, dir: -1,
      items: items.length ? [...items, { id: "rest", name: "Übriger Verbrauch", icon: "rest", v: Math.max(0, rest) }] : [] });
  }
  return out;
}

// Linie mit laufenden Punkten. Die Bewegung läuft unabhängig von den Abfragen durch: neue Werte ändern nur das Ziel für
// Tempo und Richtung, die Punkte beschleunigen, bremsen oder kehren weich um. speed > 0: von 1 nach 2 (Einheiten/s), 0: Ruhe
// Die Punkte sind eine gestrichelte Linie mit runden Enden: je Bild ändert sich nur der Versatz (ein Wert je Linie), der
// Farbverlauf blendet sie an beiden Enden ein und aus. Alle Linien teilen sich einen Takt; ruhende kosten nichts. Die Punkte
// liegen in einer eigenen Ebene über dem Bild, damit der Browser nicht bei jedem Schritt alles neu zeichnet.
const FLOW_DOTS = 4, FRAME_MS = 7;          // bis 120 Bilder/s, damit es auch auf Bildschirmen mit 90 oder 120 Hz gleichmäßig läuft
const flowTick = { lines: new Set(), raf: 0, last: null };
const flowStep = (now) => {
  if (flowTick.last != null && now - flowTick.last < FRAME_MS) { flowTick.raf = requestAnimationFrame(flowStep); return; }
  const dt = flowTick.last == null ? 0 : Math.min(0.1, (now - flowTick.last) / 1000); flowTick.last = now;
  for (const line of [...flowTick.lines]) if (!line(dt)) flowTick.lines.delete(line);
  flowTick.raf = flowTick.lines.size ? requestAnimationFrame(flowStep) : 0;
  if (!flowTick.raf) flowTick.last = null;
};
const flowRun = (line) => { flowTick.lines.add(line); if (!flowTick.raf) flowTick.raf = requestAnimationFrame(flowStep); };
let flowIds = 0;
// „Bewegung reduzieren“ des Betriebssystems (unter Windows: Animationseffekte aus, auch bei Remotedesktop) hält die Punkte
// an. Wer sie trotzdem sehen will, schaltet sie am Energiefluss ein – gespeichert im Browser, also je Gerät.
const calm = matchMedia("(prefers-reduced-motion: reduce)");
const FLOW_MOTION_KEY = "ems-flow-motion";
function FlowDots({ x1, y1, x2, y2, speed, color: c, still }) {
  const dots = useRef(null), st = useRef({ pos: 0, v: 0, a: 0, shown: null }), [id] = useState(() => `flow${++flowIds}`);
  const len = Math.hypot(x2 - x1, y2 - y1), gap = len / FLOW_DOTS;
  useEffect(() => {
    const line = (dt) => {
      const s = st.current, el = dots.current, k = 1 - Math.exp(-dt / 0.6);
      if (!el) return false;
      s.v += (speed - s.v) * k; s.a += ((speed ? 1 : 0) - s.a) * k;
      if (!still) s.pos = (((s.pos + s.v * dt / gap) % 1) + 1) % 1;
      el.style.strokeDashoffset = (-s.pos * gap).toFixed(2);
      const a = s.a.toFixed(2); if (a !== s.shown) { el.style.opacity = a; s.shown = a; }
      return speed !== 0 ? !still || s.a < 0.995 : s.a > 0.005;
    };
    flowRun(line);
    return () => flowTick.lines.delete(line);
  }, [speed, len, still]);
  return html`<g><linearGradient id=${id} gradientUnits="userSpaceOnUse" x1=${x1} y1=${y1} x2=${x2} y2=${y2} style=${`color:${c}`}>
      ${[[0, 0], [0.14, 1], [0.86, 1], [1, 0]].map(([o, a]) => html`<stop key=${o} offset=${o} stop-color="currentColor" stop-opacity=${a} />`)}</linearGradient>
    <path ref=${dots} d=${`M${x1},${y1} L${x2},${y2}`} stroke=${`url(#${id})`} stroke-dasharray=${`0 ${gap}`} /></g>`;
}

// Messwerte eines Geräts (Energiefluss und Stromschiene)
function FlowDevice({ sel }) {
  const detail = Object.entries(sel.dev.values).filter(([k, v]) => v != null && METRIC[k]);
  return html`<div class="flow-detail"><div class="row" style="justify-content:space-between"><strong>${sel.dev.name}</strong><span class="badge"><i class=${`dot ${sel.dev.online ? "good" : "bad"}`}></i>${KIND[sel.dev.kind] || sel.dev.kind}</span></div>
      <div class="muted small">${[sel.dev.model?.startsWith(sel.dev.vendor) ? sel.dev.model : `${sel.dev.vendor || ""} ${sel.dev.model || ""}`.trim(), sel.note, sel.dev.flex?.note].filter(Boolean).join(" · ")}</div>
      ${detail.length ? html`<dl class="flow-vals">${detail.map(([k, v]) => html`<div><dt>${METRIC[k]}</dt><dd>${fmtMetric(k, v, undefined, sel.dev.kind)}</dd></div>`)}</dl>` : html`<p class="muted small">${sel.dev.error || "Keine Messwerte"}</p>`}
      <a class="small" href="#/devices">Zum Gerät</a></div>`;
}

function Flow({ site, devices = [] }) {
  const [reduced, setReduced] = useState(calm.matches), [forced, setForced] = useState(() => lsGet(FLOW_MOTION_KEY, false) === true);
  useEffect(() => { const f = () => setReduced(calm.matches); f(); calm.addEventListener("change", f); return () => calm.removeEventListener("change", f); }, []);
  const force = (v) => { setForced(v); lsSet(FLOW_MOTION_KEY, v); };
  const [path, setPath] = useState([]);                 // [] Haus · [Gruppe] · [Gruppe, Gerät]
  const groups = flowGroups(site, devices), home = site.load_power == null ? null : Math.max(0, site.load_power);
  const grp = groups.find(g => g.id === path[0]), sel = grp?.items.find(x => x.id === path[1] && x.dev);
  const nodes = grp ? grp.items.map(x => ({ ...x, dir: grp.dir })) : groups;
  const mid = grp ? { name: grp.name, v: grp.v == null ? null : Math.abs(grp.v), soc: grp.soc } : { name: "Hausverbrauch", v: home };
  const CX = 320, CY = 222, R = 142, r = 38, many = nodes.length > 6, H = nodes.length === 1 ? 250 : 462, T = nodes[0]?.soc != null ? 18 : 0;
  const max = Math.max(500, ...nodes.map(n => Math.abs(n.v || 0)));   // für die Balken in der Geräteliste
  // Ringfarbe nach Richtung: grün = Erzeugung, Einspeisung, Laden · orange = Verbrauch, Netzbezug, Entladen
  const ring = (n) => { const g = grp?.id || n.id; return !flows(n.v) || g === "pv" && n.v < 0 ? "var(--axis)" : (g === "pv" ? n.v > 0 : g === "grid" ? n.v < 0 : g === "battery" ? n.v > 0 : false) ? "var(--flow-green)" : "var(--flow-orange)"; };
  // Tempo der Punkte: steigt bis 150 W, darüber gleichbleibend ruhig (die Leistung steht als Zahl daneben)
  const lines = nodes.map((n, i) => {
    const a = (-90 + 360 * i / nodes.length) * Math.PI / 180, x = CX + R * 1.2 * Math.cos(a), y = CY + R * Math.sin(a), len = Math.hypot(x - CX, y - CY), ux = (x - CX) / len, uy = (y - CY) / len;
    const on = flows(n.v) && !((grp?.id || n.id) === "pv" && n.v < 0), inward = (n.v || 0) * n.dir > 0;
    return { x, y, uy, x1: CX + ux * 7, y1: CY + uy * 7, x2: x - ux * r, y2: y - uy * r, color: ring(n), speed: on ? (inward ? -1 : 1) * (22 + 18 * Math.sqrt(Math.min(1, Math.abs(n.v) / 150))) : 0 };
  });
  const click = (fn) => ({ role: "button", tabindex: "0", onClick: fn, onKeyDown: e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fn(); } } });
  const open = (n) => setPath(grp ? (n.dev ? [grp.id, sel?.id === n.id ? undefined : n.id].filter(Boolean) : [grp.id]) : [n.id]);
  const can = (n) => grp ? !!n.dev : n.items.length > 0;
  const icon = (k, x, y, size, col) => html`<path class="fi" d=${FLOW_ICON[k]} transform=${`translate(${x - size / 2},${y - size / 2}) scale(${size / 24})`} style=${`stroke:${col}`} />`;
  const cut = (t, n = 20) => t.length > n ? `${t.slice(0, n - 1)}…` : t;
  const imp = Math.max(0, site.grid_power || 0), exp = Math.max(0, -(site.grid_power || 0));
  const share = [home > 50 && site.grid_power != null && ["Autarkie jetzt", Math.max(0, 100 - 100 * imp / home)], site.pv_power > 50 && site.grid_power != null && ["Eigenverbrauch jetzt", Math.max(0, 100 - 100 * exp / site.pv_power)]].filter(Boolean);
  return html`<div class="flow">
    <div class="flow-nav" role="navigation" aria-label="Energiefluss-Ebene">${grp && html`<button class="ghost small" onClick=${() => setPath([])}>‹ Zurück</button>`}
      <strong>${mid.name}</strong><span>${W(mid.v)}${mid.soc != null ? ` · ${pct(mid.soc)}` : ""}</span>${!grp && html`<span class="muted small" style="margin-left:auto">Kreis anklicken: Geräte einzeln</span>`}</div>
    ${!many && html`<div class="flow-pic"><svg viewBox=${`55 ${-T} 530 ${H + T}`} role="group" aria-label=${`Energiefluss ${mid.name}`}>
      ${nodes.map((n, i) => { const { x, y, uy, x1, y1, x2, y2, speed, color: c } = lines[i], up = uy < 0.2, dim = n.offline || n.v == null, stack = !grp && n.items.length > 1;
        const val = n.offline ? "offline" : W(n.v == null ? null : Math.abs(n.v)), name = cut(n.name), soc = n.soc != null;
        return html`<g key=${n.id}><path class=${`fl${speed ? " on" : ""}`} d=${`M${x1},${y1} L${x2},${y2}`} style=${speed ? `stroke:${c}` : ""} />
          <g class=${`node${can(n) ? " can" : ""}${dim ? " dim" : ""}${sel?.id === n.id ? " sel" : ""}`} transform=${`translate(${x},${y})`} ...${can(n) ? click(() => open(n)) : {}} aria-label=${`${n.name} ${val}${soc ? `, ${pct(n.soc)}` : ""}${stack ? `, ${n.items.length} Geräte` : ""}`}>
            <title>${n.name}${n.note ? ` – ${n.note}` : ""}${stack ? ` – ${n.items.length} Einträge` : ""}</title>${stack && html`<circle class="back" cx="8" r=${r - 2} />`}<circle r=${r} style=${`stroke:${c}`} />
            ${icon(n.icon, 0, 0, 38, "var(--text)")}
            ${up ? html`<text class="v" text-anchor="middle" y=${-r - (soc ? 42 : 27)}>${val}</text>${soc && html`<text class="v" text-anchor="middle" y=${-r - 26}>${pct(n.soc)}</text>`}<text class="n" text-anchor="middle" y=${-r - 10}>${name}</text>`
              : html`<text class="n" text-anchor="middle" y=${r + 19}>${name}</text><text class="v" text-anchor="middle" y=${r + 36}>${val}</text>${soc && html`<text class="v" text-anchor="middle" y=${r + 53}>${pct(n.soc)}</text>`}`}</g></g>`; })}
      <circle class="hub" cx=${CX} cy=${CY} r="7" />
    </svg>
    <svg class="flow-dots" viewBox=${`55 ${-T} 530 ${H + T}`} aria-hidden="true">${nodes.map((n, i) => { const { x1, y1, x2, y2, speed, color } = lines[i]; return html`<${FlowDots} key=${n.id} ...${{ x1, y1, x2, y2, speed, color, still: reduced && !forced }} />`; })}</svg></div>
    <div class="flow-key muted small"><span><i style="background:var(--flow-green)"></i>Erzeugung, Einspeisung, Laden</span><span><i style="background:var(--flow-orange)"></i>Verbrauch, Netzbezug, Entladen</span></div>
    ${reduced && html`<div class="flow-key muted small" style="align-items:center;margin-top:6px"><span>${forced ? "Animation läuft, obwohl sie auf diesem Gerät ausgeschaltet ist." : "Animationen sind in den Einstellungen dieses Geräts ausgeschaltet."}</span>
      <button class="ghost small" onClick=${() => force(!forced)}>${forced ? "Animation anhalten" : "Animation einschalten"}</button></div>`}`}
    ${many && html`<div class="flow-list">${nodes.map(n => html`<button key=${n.id} class=${`flow-row${sel?.id === n.id ? " sel" : ""}`} disabled=${!can(n)} onClick=${() => open(n)}>
      <svg viewBox="0 0 24 24" width="26" height="26" aria-hidden="true">${icon(n.icon, 12, 12, 24, n.offline ? "var(--text-2)" : "var(--text)")}</svg>
      <span class="fn">${n.name}${n.note ? html`<span class="muted small"> ${n.note}</span>` : ""}<span class="bar"><i style=${`width:${100 * Math.abs(n.v || 0) / max}%;background:${ring(n)}`}></i></span></span>
      <b>${n.offline ? "offline" : W(n.v == null ? null : Math.abs(n.v))}</b></button>`)}</div>`}
    ${sel && html`<${FlowDevice} sel=${sel} />`}
    ${!grp && share.length > 0 && html`<div class="flow-share">${share.map(([n, v]) => html`<div><span>${n}</span><b>${pct(v)}</b><span class="bar"><i style=${`width:${v}%`}></i></span></div>`)}</div>`}
  </div>`;
}

// ====================================================================== Formulare
// Dezimalzahl-Eingabe: Komma oder Punkt, Zwischenstände („9,“ oder „-“) bleiben beim Tippen stehen
// Tausenderpunkte („1.234,56“, „12.500“ bei mehreren Punkten), Leerzeichen und „€“ werden toleriert
const parseDec = (s) => {
  let t = String(s ?? "").replace(/[\s\u00a0\u202f'€]/g, "");
  if (t === "") return null;
  if (t.includes(",")) t = t.replace(/\./g, "").replace(",", ".");
  else if ((t.match(/\./g) || []).length > 1) t = t.replace(/\./g, "");
  const n = Number(t); return Number.isFinite(n) ? n : undefined;
};
function DecimalInput({ value, onValue, digits, nullable = true, ...rest }) {
  const fmt = (v) => v == null || v === "" || !Number.isFinite(Number(v)) ? "" : digits != null
    ? Number(v).toLocaleString("de-DE", { minimumFractionDigits: digits, maximumFractionDigits: digits, useGrouping: false }) : String(v).replace(".", ",");
  const [txt, setTxt] = useState(() => fmt(value));
  const focused = useRef(false);
  useEffect(() => { if (!focused.current) setTxt(fmt(value)); }, [value, digits]);
  return html`<input type="text" inputmode="decimal" autocomplete="off" ...${rest} value=${txt}
    onFocus=${() => { focused.current = true; }} onBlur=${() => { focused.current = false; setTxt(fmt(value)); }}
    onInput=${e => { const t = e.target.value; setTxt(t); const n = parseDec(t);
      if (n === null) onValue(nullable ? null : 0); else if (n !== undefined) onValue(digits != null ? Math.round(n * 10 ** digits) / 10 ** digits : n); }} />`;
}

// „i“ neben einem Feld: Klick öffnet die Erklärung (Escape, erneuter Klick oder Klick daneben schließt)
function InfoTip({ text, label = "Erklärung" }) {
  const [open, setOpen] = useState(null);           // null oder Position {left, top} (fixiert, wird nicht abgeschnitten)
  const ref = useRef(null);
  useEffect(() => {
    if (!open) return;
    const close = () => setOpen(null);
    window.addEventListener("scroll", close, true); window.addEventListener("resize", close);
    const away = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(null); };
    const esc = (e) => { if (e.key === "Escape") setOpen(null); };
    document.addEventListener("mousedown", away); document.addEventListener("keydown", esc);
    return () => { document.removeEventListener("mousedown", away); document.removeEventListener("keydown", esc);
      window.removeEventListener("scroll", close, true); window.removeEventListener("resize", close); };
  }, [!!open]);
  const toggle = (e) => {
    if (open) return setOpen(null);
    const r = e.currentTarget.getBoundingClientRect(), w = Math.min(340, window.innerWidth * 0.8);
    const left = Math.max(8, Math.min(r.left - 8, window.innerWidth - w - 8));
    const below = r.bottom + 6, top = below + 160 > window.innerHeight && r.top > 200 ? null : below;
    setOpen({ left, width: w, ...(top == null ? { bottom: window.innerHeight - r.top + 6 } : { top }) });
  };
  if (!text) return null;
  const stop = (e) => { e.preventDefault(); e.stopPropagation(); };
  return html`<span class="itip free" ref=${ref}>
    <button type="button" class="itip-i free" aria-label=${label} aria-expanded=${!!open} title=${label} onClick=${e => { stop(e); toggle(e); }}>i</button>
    ${open && html`<span class="itip-pop" role="note" style=${Object.entries(open).map(([k, v]) => `${k}:${v}px`).join(";")} onClick=${stop}>${text}</span>`}</span>`;
}

function Field({ f, value, onChange }) {
  const [path, label, type, o = {}] = f;
  const id = "f_" + path.replace(/\./g, "_");
  if (type === "bool") return html`<label class="check"><input id=${id} type="checkbox" checked=${!!(value ?? o.dflt)} onChange=${e => onChange(path, e.target.checked)} /><span>${label}${o.info && html` <${InfoTip} text=${o.info} label=${`Erklärung: ${label}`} />`}${o.help && html` <span class="muted small">– ${o.help}</span>`}</span></label>`;
  if (type === "multi") { const cur = value || [];
    return html`<div class="f" role="group" aria-label=${label} style="grid-column:1/-1"><span>${label}${o.info && html` <${InfoTip} text=${o.info} label=${`Erklärung: ${label}`} />`}</span>
      ${o.options.map(([v, l]) => html`<label class="check"><input type="checkbox" checked=${cur.includes(v)} onChange=${e => onChange(path, e.target.checked ? [...cur, v] : cur.filter(x => x !== v))} /><span>${l}</span></label>`)}
      ${!o.options.length && html`<span class="muted small">${o.none || "–"}</span>`}${o.help && html`<span class="muted small">${o.help}</span>`}</div>`; }
  let input;
  if (type === "sel") input = html`<select id=${id} value=${value ?? ""} onChange=${e => { const v = e.target.value; onChange(path, o.num ? Number(v) : v === "" && o.nullable ? null : v); }}>
    ${o.nullable && html`<option value="">– keine –</option>`}
    ${o.options.map(([v, l]) => html`<option value=${v}>${l}</option>`)}</select>`;
  else if (type === "num") input = html`<${DecimalInput} id=${id} value=${value} placeholder=${o.placeholder || ""} digits=${o.digits}
    nullable=${o.nullable !== false} onValue=${v => onChange(path, v)} />`;
  else if (type === "list") input = html`<input id=${id} value=${(value || []).join(", ")} placeholder=${o.placeholder || ""}
    onChange=${e => onChange(path, e.target.value.split(/[;, ]+/).filter(Boolean).map(Number).filter(n => !isNaN(n)))} />`;
  else if (type === "date") input = html`<input id=${id} type="date" value=${value ?? ""} onChange=${e => onChange(path, e.target.value || (o.nullable ? null : ""))} />`;
  else input = html`<input id=${id} type=${type === "pw" ? "password" : "text"} value=${value ?? ""} autocomplete="off" placeholder=${o.placeholder || ""}
    onInput=${e => onChange(path, e.target.value === "" && o.nullable ? null : e.target.value)} />`;
  return html`<label class=${`f${o.required && !(value > 0) ? " missing" : ""}`} for=${id}><span>${label}${o.unit ? ` (${o.unit})` : ""}${o.required && html` <span class="req">Pflichtfeld</span>`}${o.info && html` <${InfoTip} text=${o.info} label=${`Erklärung: ${label}`} />`}</span>${input}${o.help && html`<span class="help">${o.help}</span>`}</label>`;
}
const FN_OPTS = ["help", "required"];      // Feldoptionen, die auch von den Eingaben abhängen dürfen
const resolveHelp = (f, data) => FN_OPTS.some(k => typeof f[3]?.[k] === "function")
  ? [f[0], f[1], f[2], { ...f[3], ...Object.fromEntries(FN_OPTS.filter(k => typeof f[3][k] === "function").map(k => [k, f[3][k](data)])) }] : f;
const missingFields = (fields, data) => fields.filter(f => !f[3]?.show || f[3].show(data)).map(f => resolveHelp(f, data)).filter(f => f[3]?.required && !(get(data, f[0]) > 0));
const Fields = ({ fields, data, onChange }) => html`<div class="fields">${fields.filter(f => !f[3]?.show || f[3].show(data)).map(f => html`<${Field} key=${f[0]} f=${resolveHelp(f, data)} value=${get(data, f[0])} onChange=${onChange} />`)}</div>`;

const mailAdmin = d => d.email_enabled && d.smtp_host !== undefined;      // den Mailserver liefert der Server nur dem Administrator
const SETTINGS = {
  site: { title: "Anlage", fields: [
    ["name", "Name der Anlage", "text"],
    ["timezone", "Zeitzone", "text", { help: "z. B. Europe/Berlin oder Europe/Vienna – für Tages- und Monatswerte" }],
    ["max_export_w", "Einspeisegrenze", "num", { unit: "W", help: "leer = keine Grenze, 0 = Nulleinspeisung" }],
    ["export_limit_va", "Einspeisegrenze als Scheinleistung (VA)", "bool", { help: "wenn das Netzanschlusskonzept kVA nennt: Wirkleistung = √(Grenze² − Blindleistung²) mit der Blindleistung des Netzzählers", show: d => d.max_export_w != null && d.max_export_w > 0 }],
    ["export_pf_min", "cos φ, wenn keine Blindleistung gemessen wird", "num", { digits: 2, nullable: false, help: "sichere Annahme ohne Messung; 0,9 entspricht der maximalen Blindleistung nach Q(U) (0,436 · S)", show: d => d.export_limit_va && d.max_export_w > 0 }],
    ["max_import_w", "Bezugsgrenze (Peak Shaving)", "num", { unit: "W", help: "leer = keine Grenze; der Speicher entlädt, Verbraucher werden gedrosselt. Mehr unter Wirtschaftlichkeit → Netzentgelte" }],
    ["peak_quarter", "Bezugsgrenze als 15-Minuten-Mittelwert", "bool", { help: "wie der Netzbetreiber ab 2027 abrechnet: kurze Spitzen sind erlaubt, solange der Viertelstunden-Mittelwert unter der Grenze bleibt", show: d => d.max_import_w != null }],
    ["peak_auto_raise", "Grenze auf bisherige Monatsspitze anheben", "bool", { help: "ist die höchste Viertelstunde des Monats schon höher, spart Drosseln darunter nichts mehr", show: d => d.max_import_w != null }],
    ["control_point_w", "Regelpunkt (Einspeisung)", "num", { unit: "W", placeholder: "20", help: "Auf diese kleine Einspeisung wird geregelt (10–30 W), damit kein Netzbezug entsteht" }],
    ["priority_soc", "Speicher zuerst laden bis SOC", "num", { unit: "%", help: "Phase 1: bis zu diesem Ladestand lädt der Speicher allen Überschuss; Verbraucher bekommen nur, was er nicht mehr aufnehmen kann. Danach Phase 2: Offset aktiv, Verbraucher nach Priorität (Wallbox vor Heizstab vor Schalter)" }],
    ["priority_soc_hysteresis", "Hysterese Speicher-Vorrang", "num", { unit: "%", placeholder: "2", help: "zurück in Phase 1 erst, wenn der SOC so weit unter den Wert fällt" }],
    ["buffer_soc", "Speicher darf Wallbox stützen ab SOC", "num", { unit: "%", help: "Darunter entlädt der Speicher nicht ins Auto" }],
    ["surplus_offset_w", "Regel-Offset ab Speicher-SOC (Mindesteinspeisung)", "num", { unit: "W", help: "Wirkt ab „Speicher zuerst laden bis SOC“: so viel Überschuss geht weiter ins Netz, Wallboxen, Heizstäbe und Schalter bekommen nur den Rest" }],
    ["control_interval_s", "Regelintervall", "num", { unit: "s" }],
    ["island_shed_loads", "Bei Stromausfall (Inselbetrieb) Wallboxen und Heizstäbe abschalten", "bool"],
  ] },
  pv_control: { title: "PV-Regelung", fields: [
    ["mode", "Betriebsart", "sel", { options: [["off", "Aus – Wechselrichter regeln selbst"], ["export_limit", "Einspeisebegrenzung"], ["fixed", "Feste Grenze"], ["external", "Externe Vorgabe (API/MQTT/Modbus)"]] }],
    ["fixed_limit_w", "Feste Gesamtgrenze", "num", { unit: "W", help: "für die Betriebsart „Feste Grenze“ und als Rückfallwert" }],
    ["meter_loss_action", "Bei Ausfall des Netzzählers", "sel", { options: [["limit", "Sichere Grenze setzen"], ["hold", "Letzten Wert halten"]], show: d => d.mode === "export_limit" }],
    ["meter_loss_wait_s", "… Wartezeit davor", "num", { unit: "s", nullable: false, help: "so lange bleibt die letzte Grenze bestehen; 0 = sofort", show: d => d.mode === "export_limit" && d.meter_loss_action !== "hold" }],
    ["failsafe_limit_w", "Sichere Grenze bei Ausfall des Netzzählers", "num", { unit: "W", help: "leer = Einspeisegrenze" }],
    ["stop_action", "Beim Beenden des EMS", "sel", { options: [["release", "Wechselrichter freigeben"], ["failsafe", "sichere Grenze setzen"]], help: "sichere Grenze = Einspeisegrenze als Erzeugungsgrenze. Bei einer Einspeisebegrenzung laut Netzanschlusskonzept: sichere Grenze – zusammen mit Rückfallzeit 0 im Gerät bleibt sie auch ohne EMS bestehen", show: d => d.mode === "export_limit" }],
    ["gain", "Reglerverstärkung (0–1)", "num", { step: 0.05 }],
    ["ramp_up_w", "Max. Anstieg je Zyklus für Speicher", "num", { unit: "W" }],
    ["deadband_w", "Totband", "num", { unit: "W" }],
    ["refresh_s", "Vorgabe auffrischen alle", "num", { unit: "s" }],
  ] },
  grid_operator: { title: "Netzbetreibervorgaben", fields: [
    ["enabled", "Netzbetreibervorgaben aktiv (höchste Priorität)", "bool", { help: "Die Vorgabe der aktiven Stufe gilt vor allen anderen Einstellungen: Betriebsarten, externe Vorgaben, Logik und Überschussregelung können sie nicht lockern." }],
    ["target", "Wirkleistungsgrenze gilt für", "sel", { options: [["feed_in", "Einspeisung am Netzanschluss"], ["generation", "Erzeugung der Wechselrichter"]], help: "laut Vorgabe des Netzbetreibers (Netzzugangsvertrag / TOR)" }],
    ["rated_w", "Anlagenleistung (Bezug für %)", "num", { unit: "W", help: "leer = Summe der Nennleistungen aller Wechselrichter" }],
    ["debounce_s", "Eingang stabil für", "num", { unit: "s", help: "kurze Schaltflanken des Rundsteuerempfängers ignorieren" }],
    ["release_delay_s", "Lockerung erst nach", "num", { unit: "s", help: "strengere Stufen gelten sofort, Lockerungen erst nach dieser Zeit" }],
    ["fallback", "Wenn ein Eingang nicht lesbar ist", "sel", { options: [["hold", "letzte Stufe halten"], ["stage", "Ersatzstufe aktivieren"], ["release", "freigeben (keine Einschränkung)"]] }],
    ["check_s", "Melden, wenn Grenze überschritten länger als", "num", { unit: "s" }],
  ] },
  envelope: { title: "Hüllkurve (zeitabhängige Einspeisegrenze)", fields: [
    ["enabled", "Hüllkurve aktiv", "bool", { help: "begrenzt die Einspeisung am Netzanschluss nach Tages- und Jahreszeit; braucht PV-Begrenzung „Einspeisebegrenzung“ und einen Netzzähler" }],
    ["season", "Jahreszeit", "sel", { options: [["auto", "automatisch nach Monat"], ["summer", "immer Sommer"], ["trans1", "immer Übergang 1"], ["trans2", "immer Übergang 2"], ["winter", "immer Winter"]] }],
    ["reference_w", "100 % entsprechen", "num", { unit: "W", nullable: true, help: "leer = netzwirksame Leistung aus dem NAK" }],
  ] },
  operator: { title: "Stammdaten für Formulare", fields: [
    ["name", "Netzbetreiber", "text", { help: "wird beim Einlesen der Anschlussregeln automatisch eingetragen" }],
    ["grid_level", "Netzebene", "sel", { num: true, options: [[7, "Netzebene 7 (Niederspannung)"], [6, "Netzebene 6 (Trafostation)"], [5, "Netzebene 5 (Mittelspannung)"]] }],
    ["owner.salutation", "Netzbenutzer: Anrede", "sel", { options: [["", "–"], ["Frau", "Frau"], ["Herr", "Herr"], ["Firma", "Firma"]] }],
    ["owner.title_pre", "Titel vorangestellt", "text"], ["owner.title_post", "Titel nachgestellt", "text"],
    ["owner.first_name", "Vorname", "text"], ["owner.last_name", "Nachname", "text"],
    ["owner.company", "Firmenname, Rechtsform", "text"], ["owner.uid", "UID-Nummer", "text"],
    ["owner.register_no", "Firmenbuchnummer", "text"], ["owner.birth_date", "Geburtsdatum", "text", { placeholder: "TT.MM.JJJJ" }],
    ["owner.street", "Straße, Hausnummer, Tür", "text"], ["owner.zip_city", "Postleitzahl, Ort", "text", { placeholder: "8010 Graz" }],
    ["owner.phone", "Telefon", "text"], ["owner.email", "E-Mail", "text"],
    ["plant.street", "Anlage: Straße, Hausnummer", "text", { help: "leer = Adresse des Netzbenutzers" }],
    ["plant.zip_city", "Anlage: Postleitzahl, Ort", "text", { help: "leer = Adresse des Netzbenutzers" }],
    ["plant.location", "Nähere Standortangabe", "text", { placeholder: "Grundstücksnummer, Katastralgemeinde" }],
    ["plant.system_no", "Anlagennummer", "text", { help: "steht auf der Rechnung bzw. im NAK" }],
    ["plant.feed_mode", "Betriebsweise", "sel", { options: [["surplus", "Überschusseinspeisung"], ["full", "Volleinspeisung"]] }],
    ["plant.start_date", "Gewünschter Beginn der Einspeisung", "text", { placeholder: "TT.MM.JJJJ" }],
    ["plant.module_kwp", "Modulleistung", "num", { unit: "kWp", nullable: true, help: "leer = Summe der Modulflächen der PV-Prognose" }],
    ["plant.annual_kwh", "Prognostizierte Jahresenergie", "num", { unit: "kWh", nullable: true }],
    ["plant.storage_coupling", "Speicher: Kopplung", "sel", { options: [["", "–"], ["AC", "AC"], ["DC", "DC"]] }],
    ["plant.island", "Speicher: inselbetriebsfähig", "bool"],
    ["plant.inverter_types", "Wechselrichter-Typen", "text", { help: "leer = aus den eingebundenen Wechselrichtern" }],
    ["plant.inverter_serials", "Wechselrichter-Seriennummern", "text", { help: "leer = soweit die Geräte sie melden" }],
    ["installer.company", "Errichter: Firma", "text"], ["installer.uid", "Errichter: UID-Nummer", "text"],
    ["installer.register_no", "Errichter: Firmenbuchnummer", "text"],
    ["installer.street", "Errichter: Straße, Hausnummer", "text"], ["installer.zip_city", "Errichter: Postleitzahl, Ort", "text"],
    ["installer.phone", "Errichter: Telefon", "text"], ["installer.email", "Errichter: E-Mail", "text"],
  ] },
  nak: { title: "Netzanschlusskonzept", fields: [
    ["enabled", "NAK-Prüfung aktiv", "bool", { help: "zeigt das Ergebnis auch in der Regelungs-Übersicht" }],
    ["valid_until", "Gültig bis", "date", { nullable: true }],
    ["max_capacity_kva", "Maximalkapazität", "num", { unit: "kVA", help: "Summe der Nennleistungen aller Wechselrichter laut NAK" }],
    ["contract_kva", "Netzwirksame Leistung (Einspeisung)", "num", { unit: "kVA / kW" }],
    ["contract_unit", "Einheit im NAK", "sel", { options: [["kVA", "kVA (Scheinleistung)"], ["kW", "kW (Wirkleistung)"]] }],
    ["relay_required", "NAK verlangt Abschaltung über einen Kontakt (z. B. Relais 1 des Smart Meters)", "bool", { help: "üblich bei Netzanschlusskonzepten ab Mitte 2024: Kontakt geschlossen = 0 %" }],
    ["ev_max_kw", "Ladeeinrichtung: genehmigte Leistung", "num", { unit: "kW", help: "aus dem NAK der Wallbox; leer = kein eigenes NAK für die Ladeeinrichtung" }],
    ["ev_contact_required", "Ladeeinrichtung: Ansteuerung durch den Netzbetreiber verlangt", "bool", { help: "Laden sperren oder auf reduzierte Leistung begrenzen (potenzialfreier Kontakt bzw. digitale Schnittstelle)" }],
    ["inverter_limit", "Einspeisebegrenzung ist zusätzlich im Wechselrichter eingestellt", "bool", { help: "mit dem Zähler des Wechselrichters (z. B. dynamische Leistungsreduzierung) – gilt auch, wenn das EMS ausfällt" }],
  ] },
  peak: { title: "Regelung der Netzspitze", fields: [
    ["enabled", "Netzspitze begrenzen", "bool", { help: "wirkt in der Speicher-Betriebsart „Eigenverbrauch optimieren“" }],
    ["limit_w", "Höchster Netzbezug", "num", { unit: "W", nullable: false, help: "Mittelwert je Viertelstunde, wie er verrechnet wird. Alles darüber deckt der Speicher, danach werden Verbraucher gedrosselt" }],
    ["reserve_soc", "Reserve ab", "num", { unit: "%", nullable: false, help: "ab hier kein Eigenverbrauch mehr aus dem Speicher, nur noch Spitzen; das Haus läuft bis zur Grenze aus dem Netz" }],
    ["recharge_soc", "Nachladen ab", "num", { unit: "%", nullable: false, help: "lädt aus dem Netz bis zur Reserve, höchstens mit Grenze − Verbrauch" }],
    ["floor_soc", "Entladegrenze", "num", { unit: "%", nullable: false, help: "auch bei Spitzen nicht tiefer" }],
    ["auto_raise", "Grenze auf bisherige Monatsspitze anheben", "bool", { help: "ist die Spitze des Monats schon höher, spart eine niedrigere nichts mehr. Schont den Speicher, lässt aber mehr Netzbezug zu" }],
  ] },
  battery_control: { title: "Speicher-Regelung", fields: [
    ["mode", "Betriebsart", "sel", { options: [["off", "Aus – Speicher regelt selbst"], ["self_consumption", "Eigenverbrauch optimieren"], ["fixed", "Feste Leistung"], ["external", "Externe Vorgabe (API/MQTT/Modbus)"]] }],
    ["grid_target_w", "Ziel-Netzleistung (Verschiebung)", "num", { unit: "W", show: () => false }],   // als „Netzregelpunkt“ unter Regelung → Speicher
    ["fixed_power_w", "Feste Leistung (+ laden / − entladen)", "num", { unit: "W" }],
    ["gain", "Reglerverstärkung (0–1)", "num", { step: 0.05 }],
    ["meter_loss_action", "Bei Ausfall des Netzzählers", "sel", { options: [["fixed", "Ersatzwert vorgeben"], ["hold", "Letzten Wert halten"]], show: d => d.mode === "self_consumption" }],
    ["meter_loss_wait_s", "… Wartezeit davor", "num", { unit: "s", nullable: false, help: "so lange bleibt die letzte Leistung bestehen; 0 = sofort", show: d => d.mode === "self_consumption" && d.meter_loss_action !== "hold" }],
    ["meter_loss_power_w", "… Ersatzwert (+ laden / − entladen)", "num", { unit: "W", nullable: false, help: "0 = Speicher ruht", show: d => d.mode === "self_consumption" && d.meter_loss_action !== "hold" }],
    ["balance_soc", "Ladezustände mehrerer Speicher angleichen", "bool"],
    ["low_first_pct", "Fast leeren Speicher zuerst laden bis", "num", { unit: "% über seiner Entladegrenze", nullable: false, help: "schützt ihn davor, sich selbst mit voller Leistung aus dem Netz zu laden; 0 = aus" }],
    ["backup_share_pct", "Anteil Notstromspeicher beim Entladen", "num", { unit: "%", nullable: false, help: "20 = 80 % kommen aus den anderen Speichern; 0 = die anderen zuerst ganz entladen" }],
    ["backup_charge_pct", "Notstromspeicher zuerst laden mit", "num", { unit: "%", nullable: false, help: "Anteil seiner Ladeleistung, sobald die Notstromreserve erreicht ist. Darunter lädt er mit voller Leistung. Der Rest geht in die anderen Speicher" }],
    ["backup_charge_soc", "… bis zum Ladestand", "num", { unit: "%", nullable: false, help: "danach verteilt das EMS die Leistung wieder dynamisch auf alle Speicher" }],
    ["deadband_w", "Totband", "num", { unit: "W" }],
    ["refresh_s", "Vorgabe auffrischen alle", "num", { unit: "s" }],
    ["charge_delay_until", "Netzdienliches Laden: nicht laden vor", "text", { nullable: true, placeholder: "z. B. 11:00", help: "Vormittags geht der PV-Strom ins Netz bzw. an Verbraucher, der Speicher lädt erst danach (schont die Netzspitze zu Mittag, Speicher ist trotzdem abends voll). Leer = aus", show: d => d.mode === "self_consumption" }],
    ["charge_delay_min_soc", "… nur verzögern ab SOC", "num", { unit: "%", help: "darunter wird sofort geladen", show: d => d.mode === "self_consumption" && d.charge_delay_until }],
    ["charge_delay_export_w", "… während der Verzögerung Einspeisung über", "num", { unit: "W", placeholder: "Einspeisegrenze", help: "nur was darüber liegt, geht in den Speicher (z. B. 70-%-Grenze). Leer = Einspeisegrenze am Standort bzw. gar nicht laden", show: d => d.mode === "self_consumption" && d.charge_delay_until }],
    ["tariff", "Dynamischer Stromtarif", "sel", { options: [["none", "Keiner"], ["awattar_at", "aWATTar Österreich (Börsenpreis)"], ["awattar_de", "aWATTar Deutschland (Börsenpreis)"], ["manual", "Feste Niedertarifzeiten"]], show: d => d.mode === "self_consumption" }],
    ["tariff_manual", "Niedertarifzeiten", "text", { placeholder: "22:00-06:00", help: "mehrere mit Komma trennen, z. B. 22:00-06:00, 13:00-15:00", show: d => d.mode === "self_consumption" && d.tariff === "manual" }],
    ["grid_charge_hours", "Aus dem Netz laden in den günstigsten", "num", { unit: "h", help: "Anzahl der billigsten Stunden in den nächsten 24 h; 0 = nur Preisgrenze", show: d => d.mode === "self_consumption" && d.tariff && d.tariff !== "none" }],
    ["grid_charge_max_price_ct", "… oder wenn Preis höchstens", "num", { unit: "ct/kWh", show: d => d.mode === "self_consumption" && d.tariff?.startsWith("awattar") }],
    ["grid_charge_target_soc", "Netzladen bis SOC", "num", { unit: "%", help: "mit PV-Prognose wird ggf. weniger geladen (Platz für Sonnenstrom)", show: d => d.mode === "self_consumption" && d.tariff && d.tariff !== "none" }],
    ["grid_charge_power_w", "Ladeleistung aus dem Netz", "num", { unit: "W", show: d => d.mode === "self_consumption" && d.tariff && d.tariff !== "none" }],
  ] },
  economy: { title: "Investitionen und Annahmen", fields: [
    ["annual_costs", "Laufende Kosten je Jahr", "num", { unit: "€", help: "Wartung, Versicherung, Zählermiete, Rücklage für Wechselrichter …", nullable: false }],
    ["benefit_before", "Vorteil vor der Aufzeichnung", "num", { unit: "€", help: "Ersparnis aus der Zeit, bevor das EMS gemessen hat (z. B. aus einem früheren Portal)", nullable: false }],
    ["expected_benefit", "Erwarteter Vorteil je Jahr", "num", { unit: "€", help: "leer = aus den Messdaten der letzten 365 Tage; sinnvoll nach einer Erweiterung oder im ersten Jahr" }],
    ["price_increase_pct", "Strompreisänderung je Jahr", "num", { unit: "%", help: "für die Prognose, z. B. 2", nullable: false }],
    ["lifetime_years", "Betrachtungszeitraum", "num", { unit: "Jahre", help: "üblich 20–25 Jahre", nullable: false }],
  ] },
  prices: { title: "Strompreise (Kosten- und Ersparnisrechnung)", fields: [
    ["grid_import.source", "Bezug: Quelle", "sel", { options: [["fixed", "Fester Preis"], ["url", "Link zur Tarifseite (wird regelmäßig geprüft)"], ["spot", "Börsenpreis je Stunde (aWATTar)"]] }],
    ["grid_import.fixed_ct", "Bezug: Preis", "num", { unit: "ct/kWh", step: 0.01, nullable: false, help: d => d.grid_import?.source === "fixed" ? "brutto, wie auf der Rechnung" : "Rückfallwert, solange noch kein Preis ermittelt wurde" }],
    ["grid_import.url", "Bezug: Link", "text", { nullable: true, placeholder: "https://…", help: "Seite oder JSON-Adresse, auf der der aktuelle Preis steht", show: d => d.grid_import?.source === "url" }],
    ["grid_import.anchor", "Bezug: Suchtext vor dem Preis", "text", { nullable: true, placeholder: "z. B. Energiepreis", help: "Der erste Preis in ct/kWh bzw. €/kWh nach diesem Text wird genommen. Leer = erster Preis auf der Seite", show: d => d.grid_import?.source === "url" }],
    ["grid_import.pattern", "Bezug: Suchmuster (für Profis)", "text", { nullable: true, placeholder: "leer = automatisch", help: "Regulärer Ausdruck mit einer Klammer um die Zahl, oder json:pfad.zum.wert für JSON-Antworten", show: d => d.grid_import?.source === "url" }],
    ["grid_import.unit", "Bezug: Einheit der Zahl", "sel", { options: [["ct_kwh", "ct/kWh"], ["eur_kwh", "€/kWh"], ["eur_mwh", "€/MWh"]], show: d => d.grid_import?.source === "url" && d.grid_import?.pattern }],
    ["grid_import.market", "Bezug: Börse", "sel", { options: [["awattar_at", "Österreich"], ["awattar_de", "Deutschland"]], show: d => d.grid_import?.source === "spot" }],
    ["grid_import.factor", "Bezug: Faktor", "num", { step: 0.01, nullable: false, help: "z. B. 1,2 wenn die Quelle netto ohne 20 % USt. angibt", show: d => d.grid_import?.source !== "fixed" }],
    ["grid_import.grid_auto", "Bezug: + Netzentgelte & Abgaben automatisch", "bool", { help: "je Stunde aus Wirtschaftlichkeit → Netzentgelte: Netznutzung (mit Nieder-Arbeitspreis in SNAP/WiNAP), Netzverlust, Abgaben, USt. – dann im Aufschlag keine Netzentgelte mehr eintragen" }],
    ["grid_import.add_ct", "Bezug: Aufschlag", "num", { unit: "ct/kWh", step: 0.01, nullable: false, help: "z. B. Netzentgelte, Abgaben, Händleraufschlag – wird zum ermittelten Preis addiert", show: d => d.grid_import?.source !== "fixed" }],
    ["grid_export.source", "Einspeisung: Quelle", "sel", { options: [["fixed", "Fester Preis"], ["url", "Link zur Tarifseite (wird regelmäßig geprüft)"], ["spot", "Börsenpreis je Stunde (aWATTar)"]] }],
    ["grid_export.fixed_ct", "Einspeisung: Preis", "num", { unit: "ct/kWh", step: 0.01, nullable: false, help: d => d.grid_export?.source === "fixed" ? "brutto, wie auf der Rechnung" : "Rückfallwert, solange noch kein Preis ermittelt wurde" }],
    ["grid_export.url", "Einspeisung: Link", "text", { nullable: true, placeholder: "https://…", help: "Seite oder JSON-Adresse, auf der der aktuelle Preis steht", show: d => d.grid_export?.source === "url" }],
    ["grid_export.anchor", "Einspeisung: Suchtext vor dem Preis", "text", { nullable: true, placeholder: "z. B. Energiepreis", help: "Der erste Preis in ct/kWh bzw. €/kWh nach diesem Text wird genommen. Leer = erster Preis auf der Seite", show: d => d.grid_export?.source === "url" }],
    ["grid_export.pattern", "Einspeisung: Suchmuster (für Profis)", "text", { nullable: true, placeholder: "leer = automatisch", help: "Regulärer Ausdruck mit einer Klammer um die Zahl, oder json:pfad.zum.wert für JSON-Antworten", show: d => d.grid_export?.source === "url" }],
    ["grid_export.unit", "Einspeisung: Einheit der Zahl", "sel", { options: [["ct_kwh", "ct/kWh"], ["eur_kwh", "€/kWh"], ["eur_mwh", "€/MWh"]], show: d => d.grid_export?.source === "url" && d.grid_export?.pattern }],
    ["grid_export.market", "Einspeisung: Börse", "sel", { options: [["awattar_at", "Österreich"], ["awattar_de", "Deutschland"]], show: d => d.grid_export?.source === "spot" }],
    ["grid_export.factor", "Einspeisung: Faktor", "num", { step: 0.01, nullable: false, help: "z. B. 1,2 wenn die Quelle netto ohne 20 % USt. angibt", show: d => d.grid_export?.source !== "fixed" }],
    ["grid_export.add_ct", "Einspeisung: Aufschlag", "num", { unit: "ct/kWh", step: 0.01, nullable: false, help: "z. B. Netzentgelte, Abgaben, Händleraufschlag – wird zum ermittelten Preis addiert", show: d => d.grid_export?.source !== "fixed" }],
    ["check_hours", "Links prüfen alle", "num", { unit: "h", help: "Ändert sich der Preis, gilt der neue ab dem Tag der Prüfung; vergangene Tage behalten ihren Preis" }],
    ["currency", "Währung", "text"],
  ] },
  forecast: { title: "PV-Prognose", fields: [
    ["enabled", "PV-Prognose aktivieren", "bool", { help: "Open-Meteo, auf Wunsch GeoSphere Austria und Forecast.Solar – stündlich aktualisiert" }],
    ["efficiency_pct", "Systemwirkungsgrad", "num", { unit: "%", nullable: false, help: "Verluste durch Wechselrichter, Kabel, Verschmutzung; üblich 80–90 %. Nicht der Modulwirkungsgrad – der steht bei der Dachfläche", show: d => d.enabled }],
    ["ac_limit_kw", "Wechselrichter-Leistung gesamt", "num", { unit: "kW", help: "Prognose wird darauf begrenzt; leer = keine Grenze", show: d => d.enabled }],
    ["calibrate", "An gemessener PV-Erzeugung angleichen (letzte 14 Tage)", "bool", { show: d => d.enabled }],
    ["base_load_w", "Grundverbrauch ohne Messdaten", "num", { unit: "W", nullable: false, help: "gilt, bis genug Verbrauchsdaten aufgezeichnet sind; danach zählt der durchschnittliche Verbrauch je Stunde (Werktag/Wochenende)", show: d => d.enabled }],
    ["safety_pct", "Mit diesem Anteil der Prognose planen", "num", { unit: "%", nullable: false, help: "unter 100 % = vorsichtig, damit der Eigenbedarf auch bei schlechterem Wetter gedeckt bleibt", show: d => d.enabled }],
    ["adapt_grid_charge", "Netzladen an Prognose und Verbrauch anpassen", "bool", { help: "lädt aus dem Netz nur so weit, wie der Verbrauch bis zum nächsten PV-Überschuss braucht, und hält Platz für den erwarteten Überschuss frei (höchstens bis „Netzladen bis SOC“)", show: d => d.enabled }],
    ["adapt_charge_delay", "Laden an sonnigen Tagen verzögern", "bool", { help: "solange der restliche Überschuss des Tages den Speicher sicher füllt, geht der Strom zuerst ins Netz bzw. lädt nur über der Einspeisegrenze – weniger Abregelung zu Mittag", show: d => d.enabled }],
    ["delay_margin_pct", "… Reserve", "num", { unit: "%", nullable: false, help: "Überschuss muss die Speicherlücke um so viel übersteigen", show: d => d.enabled && d.adapt_charge_delay }],
  ] },
  external: { title: "Externe Vorgaben", fields: [
    ["timeout_s", "Vorgabe gilt für", "num", { unit: "s", help: "danach greift das Rückfallverhalten" }],
    ["fallback", "Rückfallverhalten", "sel", { options: [["fixed", "Feste Werte verwenden"], ["hold", "Letzten Wert halten"], ["release", "Freigeben"]] }],
  ] },
  mqtt: { title: "MQTT / Home Assistant", fields: [
    ["enabled", "MQTT aktivieren", "bool"],
    ["host", "Broker", "text", { help: "IP-Adresse von Home Assistant, wenn dort das Mosquitto-Add-on läuft", show: d => d.enabled }],
    ["port", "Port", "num", { nullable: false, show: d => d.enabled }],
    ["username", "Benutzer", "text", { nullable: true, show: d => d.enabled }], ["password", "Passwort", "pw", { nullable: true, show: d => d.enabled }],
    ["ha_discovery", "Entitäten in Home Assistant automatisch anlegen", "bool", { show: d => d.enabled }],
    ["ha_setpoints_expire", "Vorgaben aus Home Assistant verfallen nach dem Timeout (Watchdog)", "bool", { show: d => d.enabled && d.ha_discovery }],
    ["topic_prefix", "Topic-Präfix", "text", { show: d => d.enabled }], ["ha_prefix", "Discovery-Präfix", "text", { show: d => d.enabled && d.ha_discovery }],
    ["publish_interval_s", "Sendeintervall", "num", { unit: "s", show: d => d.enabled }],
  ] },
  notify: { title: "Benachrichtigungen", fields: [
    ["notify_offline", "Melden, wenn ein Gerät offline ist", "bool"],
    ["offline_after_s", "… nach", "num", { unit: "s" }],
    ["ntfy_enabled", "ntfy (Push aufs Handy)", "bool"],
    ["ntfy_url", "ntfy-Server", "text", { show: d => d.ntfy_enabled }], ["ntfy_topic", "Topic", "text", { show: d => d.ntfy_enabled }],
    ["ntfy_token", "Token (optional)", "pw", { nullable: true, show: d => d.ntfy_enabled }],
    ["telegram_enabled", "Telegram", "bool"],
    ["telegram_token", "Bot-Token", "pw", { show: d => d.telegram_enabled }], ["telegram_chat_id", "Chat-ID", "text", { show: d => d.telegram_enabled }],
    ["email_enabled", "E-Mail", "bool", { help: "Den Mailserver trägt der Administrator ein" }],
    ["smtp_host", "SMTP-Server", "text", { show: mailAdmin }], ["smtp_port", "Port", "num", { nullable: false, show: mailAdmin }],
    ["smtp_starttls", "STARTTLS", "bool", { show: mailAdmin }],
    ["smtp_user", "Benutzer", "text", { show: mailAdmin }], ["smtp_password", "Passwort", "pw", { show: mailAdmin }],
    ["email_from", "Absender", "text", { show: mailAdmin }], ["email_to", "Empfänger", "text", { show: d => d.email_enabled }],
    ["webhook_enabled", "Webhook (JSON-POST)", "bool"], ["webhook_url", "URL", "text", { show: d => d.webhook_enabled }],
  ] },
  system: { title: "System", fields: [
    ["history_days", "Verläufe aufbewahren", "num", { unit: "Tage", help: "Energiewerte (kWh) werden unbegrenzt aufbewahrt" }],
    ["public_metrics", "Prometheus-Metriken (/metrics) ohne Anmeldung", "bool"],
  ] },
};

// Ausführliche Erklärungen zu Einstellungen: erscheinen als „i“ neben dem Feld (Abschnitt.Feld → Text)
const FIELD_INFO = {
  "site.max_export_w": "Höchstens so viel Leistung darf am Netzanschluss ins Netz fließen – gemessen am Netzzähler. Das EMS hält die Grenze, indem es die Wechselrichter abregelt bzw. den Speicher laden lässt; Eigenverbrauch bleibt immer möglich. Üblich ist die netzwirksame Leistung aus dem Netzanschlusskonzept, 0 bedeutet Nulleinspeisung (netzneutraler Betrieb). Wirkt nur mit der PV-Regelung „Einspeisebegrenzung“.",
  "site.export_limit_va": "Nennt das NAK die Grenze in kVA (Scheinleistung S), zählt auch die Blindleistung Q, die der Wechselrichter nach Q(U) aufnimmt oder abgibt. Erlaubt ist dann nur Wirkleistung P = √(S² − Q²). Beispiel: 18 kVA bei 7,8 kvar ergeben 16,2 kW. Die Blindleistung kommt vom Netzzähler; liefert er keine, rechnet das EMS mit dem cos φ darunter.",
  "site.export_pf_min": "Ersatzwert, wenn der Netzzähler keine Blindleistung misst: Wirkleistung = Grenze × cos φ. 0,9 entspricht der größten Blindleistung, die Q(U) nach TOR verlangen kann (0,436 × S) – damit liegt man immer auf der sicheren Seite.",
  "site.max_import_w": "Peak Shaving: Der Netzbezug soll diese Leistung nicht übersteigen. Dafür entlädt der Speicher, und steuerbare Verbraucher (Wallbox, Heizstab …) werden gedrosselt. Lohnt sich, wenn der Netzbetreiber nach der höchsten Leistung abrechnet.",
  "site.control_point_w": "Auf diesen kleinen Wert Einspeisung regelt das EMS, statt auf genau 0. Weil Messung und Regelung etwas Zeit brauchen, entsteht so bei Lastsprüngen kein ungewollter Netzbezug. 10–30 W sind üblich.",
  "site.priority_soc": "Bis zu diesem Ladestand hat der Speicher Vorrang: Er bekommt jeden Überschuss, Wallbox und Heizstab erst, was er nicht mehr aufnehmen kann. Darüber werden die Verbraucher nach Priorität versorgt. 0 % = Verbraucher haben immer Vorrang.",
  "site.buffer_soc": "Ab diesem Ladestand darf der Speicher eine Wallbox im PV-Modus mit Strom stützen (z. B. wenn eine Wolke kommt). Darunter wird der Speicher nicht ins Auto entladen.",
  "site.surplus_offset_w": "Ab dem Vorrang-Ladestand wird so viel Überschuss weiterhin eingespeist und nicht an Verbraucher verteilt – etwa um eine Mindesteinspeisung für eine Energiegemeinschaft zu halten.",
  "site.island_shed_loads": "Versorgt der Wechselrichter das Haus ohne Netz, schaltet das EMS Wallboxen und Heizstäbe ab – auch in „Sofort“, „Min+PV“ und „Ein“ und auch, wenn die Logik sie steuert. So wird der Notstrom nicht überlastet und der Speicher reicht länger. Kommt das Netz zurück, gelten wieder die eingestellten Betriebsarten. Betrifft nur Geräte, deren Regelung freigegeben ist. Schalter und Wärmepumpen bleiben unverändert.",
  "site.control_interval_s": "Wie oft das EMS alle Geräte liest und neue Vorgaben rechnet. 2 s sind üblich. Kürzer belastet Modbus und Geräte stärker, länger regelt träger.",
  "pv_control.mode": "Aus: Die Wechselrichter laufen frei, das EMS schreibt keine Grenzen. Einspeisebegrenzung: Das EMS regelt so ab, dass am Netzanschluss höchstens die Einspeisegrenze ins Netz geht. Feste Grenze: Alle steuerbaren Wechselrichter zusammen erzeugen höchstens den festen Wert. Externe Vorgabe: Die Grenze kommt über API, MQTT oder Modbus von einem anderen System.",
  "pv_control.meter_loss_action": "Ohne Netzzähler weiß das EMS nicht, wie viel eingespeist wird. Sichere Grenze: Die Erzeugung wird auf den Wert unten begrenzt – immer auf der sicheren Seite, nötig bei einer Einspeisebegrenzung laut NAK. Letzten Wert halten: Die zuletzt berechnete PV-Grenze bleibt, bis der Zähler wieder da ist; sinkt der Verbrauch, kann mehr als erlaubt eingespeist werden. Eine Netzbetreibervorgabe gilt immer sofort. Im Inselbetrieb (Stromausfall) gibt das EMS die Wechselrichter frei.",
  "pv_control.meter_loss_wait_s": "Überbrückt kurze Aussetzer des Zählers. Ein Gerät gilt nach drei fehlenden Antworten (längstens rund 12 s) als ausgefallen, erst dann beginnt die Wartezeit. Bei einer Einspeisebegrenzung laut NAK: 0 s.",
  "battery_control.meter_loss_action": "Gilt für „Eigenverbrauch optimieren“. Ersatzwert: feste Lade- oder Entladeleistung, 0 = der Speicher ruht. Letzten Wert halten: Der Speicher lädt oder entlädt mit der letzten Leistung weiter, bis der Zähler wieder da ist – das passt nur ungefähr zum Verbrauch, es kann Netzbezug oder Einspeisung entstehen. Ladegrenzen (SOC) gelten immer.",
  "battery_control.meter_loss_wait_s": "Überbrückt kurze Aussetzer des Zählers mit der letzten Leistung. Die Wartezeit beginnt, sobald der Zähler als ausgefallen gilt (längstens rund 12 s nach der letzten Antwort).",
  "pv_control.failsafe_limit_w": "Fällt der Netzzähler aus, weiß das EMS nicht mehr, wie viel eingespeist wird. Dann begrenzt es die Erzeugung der Wechselrichter auf diesen Wert – so kann die Einspeisung die Grenze auch ohne Verbrauch nicht überschreiten. Leer = Einspeisegrenze.",
  "pv_control.stop_action": "Was beim Beenden oder Neustart des EMS mit den Wechselrichtern passiert. Freigeben: volle Leistung. Sichere Grenze: Die Erzeugung wird auf die Einspeisegrenze gesetzt – nötig, wenn das NAK eine Begrenzung verlangt. Zusammen mit „Rückfallzeit 0“ in den Geräteeinstellungen hält der Wechselrichter diese Grenze auch, solange das EMS nicht läuft.",
  "pv_control.gain": "Wie stark der Regler je Durchlauf auf eine Abweichung reagiert: 1 = die ganze Abweichung sofort ausgleichen, 0,5 = die Hälfte. Kleiner regelt ruhiger, aber langsamer; größer schneller, kann aber pendeln.",
  "pv_control.ramp_up_w": "Um so viel darf die PV-Grenze je Durchlauf über den aktuellen Bedarf steigen, damit Speicher und Verbraucher erkennen, dass mehr Leistung da ist. Zu groß = kurze Einspeisespitzen über der Grenze.",
  "pv_control.deadband_w": "Ändert sich die berechnete Grenze um weniger als diesen Wert, wird nichts geschrieben. Schont die Wechselrichter und verhindert Pendeln um kleine Werte.",
  "pv_control.refresh_s": "Auch ohne Änderung wird die Vorgabe spätestens nach dieser Zeit erneut geschrieben. So läuft die Rückfallzeit (Watchdog) im Wechselrichter nicht ab, nach der er die Grenze sonst selbst aufheben würde.",
  "grid_operator.target": "Worauf sich die Grenze des Netzbetreibers bezieht. Einspeisung: am Netzanschluss darf höchstens der Wert ins Netz, Eigenverbrauch bleibt erlaubt (netzneutraler Betrieb bei 0 %). Erzeugung: die Wechselrichter dürfen insgesamt höchstens den Wert erzeugen, unabhängig vom Verbrauch. Was gilt, steht im Netzzugangsvertrag bzw. in der TOR.",
  "grid_operator.rated_w": "Worauf sich die Prozentangaben der Stufen beziehen: 30 % sind 30 % dieser Leistung. Laut TOR ist das die Maximalkapazität der Anlage (installierte Wechselrichterleistung). Leer = Summe der Nennleistungen aller Wechselrichter aus den Geräteeinstellungen. Bei einer 0-%-Stufe und bei Stufen in Watt spielt der Wert keine Rolle.",
  "grid_operator.debounce_s": "Ein Eingang muss so lange unverändert anliegen, bevor die Stufe wechselt. Filtert kurze Schaltflanken oder Prellen des Kontakts.",
  "grid_operator.release_delay_s": "Strengere Stufen gelten sofort. Eine Lockerung (z. B. 0 % → 100 %) wird erst übernommen, wenn sie so lange anliegt – verhindert schnelles Hin- und Herschalten.",
  "grid_operator.fallback": "Was gilt, wenn ein Eingang nicht gelesen werden kann (Gerät offline). Letzte Stufe halten ist meist richtig; „freigeben“ hebt eine Abschaltung auf, obwohl der Kontakt vielleicht geschlossen ist.",
  "grid_operator.check_s": "Liegt die gemessene Leistung länger als diese Zeit über der Vorgabe, erscheint eine Meldung (z. B. wenn ein Wechselrichter die Grenze nicht umsetzt).",
  "envelope.season": "Automatisch: Das EMS wählt die Kurve nach den Monaten in der Tabelle. Fest: Es gilt immer die gewählte Kurve, bis Sie umstellen – laut Hüllkurvenkonzept gilt ohne Umstellen die Sommerkurve.",
  "envelope.reference_w": "Die Leistung, die 100 % der Hüllkurve entspricht – in der Regel die netzwirksame Leistung laut NAK. Leer = Wert aus dem Netzanschlusskonzept. Ohne Bezugsgröße wird in den reduzierten Zeiten nichts eingespeist.",
  "nak.max_capacity_kva": "Summe der Ausgangsleistungen aller Wechselrichter, wie sie im NAK genehmigt ist. Sie bestimmt den Anlagentyp (Typ A bis 250 kW) und ob ein zentraler NA-Schutz nötig ist (über 30 kVA). Eine elektronische Begrenzung ändert die Maximalkapazität nicht.",
  "nak.contract_kva": "Höchstens so viel darf am Netzanschluss ins Netz eingespeist werden (Vertragsleistung). Ist sie kleiner als die Maximalkapazität, braucht es eine Einspeisebegrenzung – statisch im Wechselrichter oder dynamisch über einen Zähler am Netzanschluss.",
  "nak.contract_unit": "kVA = Scheinleistung (Wirk- und Blindleistung zusammen), kW = Wirkleistung. Bei kVA zählt auch die Blindleistung nach Q(U) – siehe „Einspeisegrenze als Scheinleistung“ unter Standort.",
  "nak.relay_required": "Neuere NAKs verlangen, dass der Netzbetreiber die Anlage über einen Kontakt abschalten kann, meist Relais 1 im Smart Meter: Kontakt geschlossen = Einspeisung bzw. Leistung auf 0 %. Das EMS liest den Kontakt über einen Digitaleingang (Regelung → Netzbetreiber).",
  "nak.inverter_limit": "Zusätzliche Begrenzung direkt im Wechselrichter, mit dessen eigenem Zähler. Sie wirkt auch, wenn das EMS ausfällt oder neu startet – die sicherste Lösung für eine Einspeisebegrenzung laut NAK.",
  "nak.ev_max_kw": "Ladeleistung, die das NAK für die Ladeeinrichtung genehmigt (z. B. 11 kW). Das EMS prüft, ob die Wallboxen laut Einstellung (Strom × Phasen × Spannung) darunter bleiben.",
  "nak.ev_contact_required": "Ab 3,68 kVA muss der Netzbetreiber die Ladeleistung reduzieren können. Bis Ende 2024 errichtete Ladestationen dürfen dafür einen potenzialfreien Kontakt nutzen, ab 2025 ist eine digitale Schnittstelle vorgeschrieben. Im EMS: Stufe unter Regelung → Netzbetreiber mit „Laden max. W“ oder „Verbraucher sperren“.",
  "battery_control.mode": "Aus: Der Speicher regelt sich selbst (eigene Logik des Wechselrichters). Eigenverbrauch optimieren: Das EMS gibt Lade- und Entladeleistung so vor, dass möglichst wenig Netzbezug und Einspeisung entsteht, mit Tarif und Prognose. Feste Leistung: konstant laden bzw. entladen. Externe Vorgabe: Leistung kommt von einem anderen System.",
  "battery_control.gain": "Wie stark der Speicherregler auf eine neue Abweichung reagiert: 1 = die ganze Abweichung sofort ausgleichen, 0,5 = die Hälfte je Durchlauf. Solange der Speicher eine Vorgabe noch ausführt, regelt das EMS von selbst gedämpft nach, damit die Leistung nicht pendelt. 0,7 passt fast immer.",
  "battery_control.backup_share_pct": "Gilt, wenn mehrere Speicher vom EMS geregelt werden und einer als „notstromfähig“ markiert ist (Geräte → Bearbeiten). Sind die anderen Speicher leer oder reicht ihre Leistung nicht, übernimmt der Notstromspeicher mehr – bis zu seiner Notstromreserve. Das Laden wird eigens eingestellt.",
  "battery_control.backup_charge_pct": "Gilt, wenn mehrere Speicher vom EMS geregelt werden und einer als „notstromfähig“ markiert ist. Beispiel mit 10 kW Ladeleistung und 70 %: Die ersten 7 kW Überschuss gehen in den Notstromspeicher, der Rest in die anderen. Sind die anderen voll oder an ihrer Grenze, bekommt er auch mehr.",
  "battery_control.low_first_pct": "Gilt, wenn mehrere Speicher vom EMS geregelt werden. Fällt ein Speicher durch Eigenverbrauch unter die Grenze seines Wechselrichters, lädt dieser ihn zum Schutz aus dem Netz, oft mit voller Leistung. Darum bekommt ein fast leerer Speicher den PV-Überschuss zuerst, auch vor dem Notstromspeicher (außer der liegt unter seiner Reserve). Am besten hilft zusätzlich eine Entladegrenze im EMS, die einige Prozent über der Grenze im Wechselrichter liegt (Geräte → Bearbeiten → „Speicher nicht entladen unter“).",
  "battery_control.balance_soc": "Bei mehreren Speichern wird die Leistung so verteilt, dass sich ihre Ladezustände angleichen, statt nach Größe.",
  "battery_control.deadband_w": "Kleinere Änderungen der Speicherleistung werden nicht geschrieben – schont das Gerät.",
  "battery_control.refresh_s": "Die Vorgabe wird spätestens nach dieser Zeit erneut geschrieben, damit der Speicher nicht in seine eigene Regelung zurückfällt.",
  "battery_control.charge_delay_until": "Netzdienliches Laden: Vormittags geht der PV-Strom ins Netz bzw. zu den Verbrauchern, der Speicher lädt erst ab dieser Uhrzeit. So wird die Mittagsspitze abgefangen statt gleich am Morgen voll zu laden – sinnvoll bei einer Einspeisegrenze. Abends ist der Speicher trotzdem voll, wenn die Sonne reicht.",
  "battery_control.charge_delay_export_w": "Während der Verzögerung lädt der Speicher nur, was über dieser Einspeisung liegt (z. B. 70 % der Anlagenleistung). Leer = Einspeisegrenze des Standorts.",
  "battery_control.tariff": "Mit einem dynamischen Tarif (Börsenpreis je Stunde) oder festen Niedertarifzeiten kann der Speicher in günstigen Stunden aus dem Netz geladen werden.",
  "battery_control.grid_charge_hours": "In den so vielen billigsten Stunden der nächsten 24 h wird aus dem Netz geladen. 0 = nur nach Preisgrenze.",
  "forecast.efficiency_pct": "Anteil der berechneten Modulleistung, der wirklich am Zähler ankommt – Verluste durch Wechselrichter, Kabel, Verschmutzung. Die Erwärmung der Module rechnet das EMS getrennt (Dachfläche → Module). Mit „angleichen“ korrigiert das EMS den Wert zusätzlich anhand der Messung.",
  "forecast.ac_limit_kw": "Die Wechselrichter können nicht mehr abgeben als ihre Nennleistung. Ist die Modulleistung größer (Überdimensionierung), wird die Prognose darauf gekappt.",
  "forecast.calibrate": "Vergleicht die Prognose der letzten 14 Tage mit der gemessenen PV-Erzeugung und korrigiert sie mit einem Faktor – gleicht Verschattung, Ausrichtung und Wetterdienst-Abweichungen aus.",
  "forecast.safety_pct": "Für Planungen (Netzladen, Ladeverzögerung) wird nur dieser Anteil der Prognose angesetzt. 80 % = vorsichtig, damit es auch bei schlechterem Wetter reicht.",
  "external.timeout_s": "Eine Vorgabe über API, MQTT oder Modbus gilt so lange. Kommt keine neue, greift das Rückfallverhalten – so bleibt keine alte Vorgabe hängen, wenn das andere System ausfällt.",
  "external.fallback": "Was nach Ablauf einer externen Vorgabe gilt: feste Werte aus den Einstellungen, der letzte Wert, oder freigeben.",
  "mqtt.ha_setpoints_expire": "Vorgaben aus Home Assistant verfallen wie andere externe Vorgaben nach dem Timeout. Home Assistant muss sie dann regelmäßig neu senden (Watchdog).",
  "mqtt.topic_prefix": "Alle Werte des EMS erscheinen unter diesem MQTT-Topic, z. B. ems/site/grid_power.",
  "mqtt.ha_prefix": "Topic, unter dem Home Assistant nach neuen Geräten sucht – Standard „homeassistant“.",
  "prices.grid_import.factor": "Der ermittelte Preis wird damit multipliziert, z. B. 1,2, wenn die Quelle netto ohne 20 % USt. angibt.",
  "prices.grid_import.add_ct": "Wird zum ermittelten Preis addiert – z. B. Händleraufschlag, Netzentgelte und Abgaben, falls diese nicht automatisch dazugerechnet werden.",
  "prices.grid_import.grid_auto": "Rechnet je Stunde Netznutzung, Netzverlust, Abgaben und USt. aus den Netzentgelten Ihrer Adresse dazu (Wirtschaftlichkeit → Netzentgelte). Dann im Aufschlag keine Netzentgelte mehr eintragen.",
  "prices.grid_export.factor": "Der ermittelte Preis wird damit multipliziert, z. B. 0,9 für einen Abschlag des Abnehmers.",
  "economy.benefit_before": "Ersparnis aus der Zeit, bevor das EMS aufgezeichnet hat – z. B. aus einem früheren Portal. Wird zur Amortisation dazugezählt.",
  "economy.expected_benefit": "Für die Prognose der Amortisation. Leer = aus den Messwerten der letzten 365 Tage. Ein eigener Wert ist sinnvoll im ersten Jahr oder nach einer Erweiterung.",
  "system.public_metrics": "Stellt Messwerte unter /metrics für Prometheus/Grafana bereit, ohne Anmeldung. Nur einschalten, wenn das EMS nicht aus dem Internet erreichbar ist.",
};
for (const [sec, def] of Object.entries(SETTINGS))
  def.fields = def.fields.map(f => FIELD_INFO[`${sec}.${f[0]}`] ? [f[0], f[1], f[2], { ...(f[3] || {}), info: FIELD_INFO[`${sec}.${f[0]}`] }] : f);

// Schutz vor versehentlichen Änderungen: gespeicherte Eingaben sind gesperrt, „Ändern“ gibt sie frei; nach Speichern
// oder Verwerfen wird wieder gesperrt. Gesperrt: Felder nicht bedienbar, Bearbeiten-Knöpfe ausgeblendet. Reine Aktionen,
// die nichts an den Eingaben ändern (z. B. „jetzt abrufen“, „alle anzeigen“), stehen in einem Element mit class="free".
function useLock(start = true) {
  const [locked, setLocked] = useState(start);
  return [locked, setLocked];
}
const lockTarget = (t) => t?.closest && t.closest("input, select, textarea, button, label") && !t.closest(".free");
const lockBlock = (e) => { if (lockTarget(e.target)) { e.preventDefault(); e.stopPropagation(); } };
// Sperr-Attribute für ein beliebiges Element (div, tr …)
const lockAttrs = (locked, extra = "") => locked
  ? { class: `lock locked ${extra}`.trim(), title: pageWrite ? "Gesperrt – zum Bearbeiten ✎ drücken" : "Nur Leserechte", onClickCapture: lockBlock, onMouseDownCapture: lockBlock,
      onKeyDownCapture: e => e.key !== "Tab" && lockBlock(e), onBeforeInputCapture: lockBlock, onPasteCapture: lockBlock, onDropCapture: lockBlock,
      onChangeCapture: lockBlock, onInputCapture: lockBlock }
  : { class: `lock ${extra}`.trim() };
const LockBox = ({ locked, children }) => html`<div ...${lockAttrs(locked || !pageWrite)}>${children}</div>`;
// Sperre je Zeile in Listen (Investitionen, Tarife, Gemeinschaften): gespeicherte Zeilen sind gesperrt, „✎“ gibt eine
// Zeile frei; neue und geänderte Zeilen sind offen. Ohne SettingsCard im Zeilenmodus (z. B. im Einrichtungsassistenten)
// ist nichts gesperrt.
const RowLockCtx = createContext(null);
function useRowLock(savedList) {
  const ctx = useContext(RowLockCtx);
  const [open, setOpen] = useState(() => new Set());
  useEffect(() => setOpen(new Set()), [ctx?.epoch]);
  const saved = useMemo(() => new Set((savedList || []).map(x => JSON.stringify(x))), [savedList]);
  return {
    locked: (row, i) => !pageWrite || !!ctx && saved.has(JSON.stringify(row)) && !open.has(i),
    canLock: (row, i) => !!ctx && saved.has(JSON.stringify(row)) && open.has(i),
    unlock: (i) => setOpen(o => new Set(o).add(i)),
    lock: (i) => setOpen(o => { const n = new Set(o); n.delete(i); return n; }),
    reset: () => setOpen(new Set()),
  };
}
// ✎ / 🔒 für eine Zeile (✎ bleibt in der gesperrten Zeile bedienbar)
const RowLockBtn = ({ rl, row, i }) => !pageWrite ? null : rl.locked(row, i)
  ? html`<button class="ghost small free" title="Zeile bearbeiten" aria-label="Zeile bearbeiten" onClick=${() => rl.unlock(i)}>✎</button>`
  : rl.canLock(row, i) ? html`<button class="ghost small" title="Zeile wieder sperren" aria-label="Zeile sperren" onClick=${() => rl.lock(i)}>🔒</button>` : null;

function SettingsCard({ section, data, onSaved, children, extra, top, confirmSave, afterSave, title, fields, empty, rows, fieldsTitle }) {
  // rows: Listen in top/extra sperren je Zeile (Hinzufügen jederzeit), die übrigen Felder der Karte gemeinsam
  const [d, setD] = useState(data);
  const [busy, setBusy] = useState(false);
  const [locked, setLocked] = useLock(!empty);     // empty: noch nichts eingetragen → gleich bearbeitbar
  const [epoch, setEpoch] = useState(0);
  useEffect(() => setD(data), [data]);
  const dirty = JSON.stringify(d) !== JSON.stringify(data);
  const save = async () => {
    const warn = confirmSave ? confirmSave(data, d) : [];
    if (warn.length && !confirm(`Folgende Tarife werden geändert bzw. gelöscht:\n\n• ${warn.join("\n• ")}\n\nDie Wirtschaftlichkeit wird damit rückwirkend neu berechnet. Wirklich speichern?`)) return;
    setBusy(true);
    try { const r = await api(`/api/settings/${section}`, { method: "PUT", body: d }); toast("Gespeichert"); setLocked(true); setEpoch(x => x + 1); afterSave && afterSave(data, d); onSaved && onSaved(section, r); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const discard = () => { if (!confirmSave || !confirmSave(data, d).length || confirm("Alle ungespeicherten Änderungen verwerfen?")) { setD(data); setLocked(true); setEpoch(x => x + 1); } };
  const f = fields || SETTINGS[section].fields;
  if (rows) return html`<div class="card"><h2>${title || SETTINGS[section].title}</h2><${RowLockCtx.Provider} value=${{ epoch }}>
    ${top && top(d, setD)}
    ${f.length > 0 && html`<div class="as-head" style="margin-top:16px"><h3 style="flex:1;margin:0">${fieldsTitle}</h3>
        ${!pageWrite ? "" : locked ? html`<button class="small" aria-label=${`${fieldsTitle} ändern`} onClick=${() => setLocked(false)}>✎ Ändern</button>`
          : !dirty && html`<button class="small ghost" title="Eingaben wieder sperren" onClick=${() => setLocked(true)}>🔒 Sperren</button>`}</div>
      <${LockBox} locked=${locked}><${Fields} fields=${f} data=${d} onChange=${(p, v) => setD(set(d, p, v))} /></${LockBox}>`}
    ${extra && extra(d, setD)}</${RowLockCtx.Provider}>
    <div class="row">${pageWrite && html`<button class="primary" disabled=${!dirty || busy} onClick=${save}>Speichern</button>`}
      ${dirty && html`<button class="ghost" onClick=${discard}>Verwerfen</button>`}${children}</div></div>`;
  const long = !locked && dirty && f.length > 6;        // lange Karte: Speichern auch unten
  return html`<div class=${`card${locked ? " is-locked" : ""}`}><${BlockHead} title=${title || SETTINGS[section].title} locked=${locked} setLocked=${setLocked} dirty=${dirty} busy=${busy} onSave=${save} onDiscard=${discard} />
    <${LockBox} locked=${locked}>
    ${top && top(d, setD)}
    ${f.length > 0 && html`<${Fields} fields=${f} data=${d} onChange=${(p, v) => setD(set(d, p, v))} />`}
    ${extra && extra(d, setD)}
    </${LockBox}>
    <${BlockFoot} show=${long} busy=${busy} onSave=${save} onDiscard=${discard} />
    ${children && html`<div class="row" style="margin-top:8px">${children}</div>`}</div>`;
}

// ---------------------------------------------------------------- Hinweise mit „Gelesen und bestätigt“ und Meldungsarchiv
// Bestätigte Hinweise liegen in der Datenbank (für alle Benutzer) und werden ausgeblendet. Ändert sich der Inhalt (sig)
// oder ein Zahlenwert deutlich (über 20 % und 50, oder das Vorzeichen), erscheint der Hinweis wieder.
let noticeList = null;
const noticeSubs = new Set();
const loadNotices = async () => { try { noticeList = await api("/api/notices"); } catch { noticeList = noticeList || []; } noticeSubs.forEach(f => f({})); };
function useNotices() {
  const [, force] = useState({});
  useEffect(() => { noticeSubs.add(force); loadNotices(); return () => noticeSubs.delete(force); }, []);
  return noticeList;
}
const noticeDone = (n, a) => !!a && (a.sig || "") === (n.sig || "") && (n.value == null || a.value == null
  || (Math.sign(n.value) === Math.sign(a.value) && Math.abs(n.value - a.value) <= Math.max(50, 0.2 * Math.abs(a.value))));
function Notices({ items, user }) {
  const list = useNotices();
  const [busy, setBusy] = useState("");
  if (!list || !items.length) return html`<div></div>`;
  const byKey = Object.fromEntries(list.map(a => [a.key, a]));
  const open = items.filter(n => !noticeDone(n, byKey[n.key])), hidden = items.length - open.length;
  const ack = async (n) => {
    setBusy(n.key);
    try { await api("/api/notices", { method: "PUT", body: { key: n.key, title: n.title, text: [n.lead, n.text].filter(Boolean).join(" "), sig: n.sig || "", value: n.value ?? null } }); await loadNotices(); toast("Bestätigt und ins Meldungsarchiv verschoben"); }
    catch (e) { toast(e.message, true); } finally { setBusy(""); }
  };
  return html`<div>${open.map(n => html`<div key=${n.key} class=${`alert ${n.level === "warn" ? "warn" : ""}`}><strong><span aria-hidden="true">${{ warn: "⚠", good: "✓", info: "ℹ" }[n.level] || ""}</span> ${n.title}</strong>
      ${n.lead && html`<div style="margin:4px 0"><strong>${n.lead}</strong></div>`}<div class="small">${n.text}</div>
      ${user?.role === "admin" && html`<label class="check small" style="margin:6px 0 0"><input type="checkbox" checked=${busy === n.key} disabled=${!!busy} onChange=${() => ack(n)} /><span>Gelesen und bestätigt</span></label>`}</div>`)}
    ${hidden > 0 && html`<p class="small muted">${hidden === 1 ? "1 bestätigte Meldung" : `${hidden} bestätigte Meldungen`} im <a href="#/notices">Meldungsarchiv</a>.</p>`}</div>`;
}

function NoticeArchive({ user }) {
  const list = useNotices();
  const back = async (n) => { try { await api(`/api/notices?key=${encodeURIComponent(n.key)}`, { method: "DELETE" }); await loadNotices(); toast("Meldung wird wieder angezeigt, solange sie zutrifft"); } catch (e) { toast(e.message, true); } };
  return html`<h1>Meldungsarchiv</h1><div class="card">
    <p class="muted small">Hinweise, die mit „Gelesen und bestätigt“ abgehakt wurden. Sie werden für alle Benutzer nicht mehr angezeigt. Ändert sich ihr Inhalt deutlich, erscheinen sie wieder.</p>
    ${!list ? html`<p class="muted">Lade …</p>` : !list.length ? html`<p class="muted">Noch keine bestätigten Meldungen.</p>` : html`<div class="scroll"><table><thead><tr><th>Bestätigt</th><th>Meldung</th><th></th></tr></thead><tbody>
      ${list.map(n => html`<tr key=${n.key}><td class="small num" style="white-space:nowrap">${fmtTs(n.ts)}${n.username && html`<div class="muted">${n.username}</div>`}</td><td><strong>${n.title}</strong><div class="muted small">${n.text}</div></td>
        <td class="r">${user.role === "admin" && html`<button class="ghost small" onClick=${() => back(n)}>Wieder anzeigen</button>`}</td></tr>`)}</tbody></table></div>`}</div>`;
}

function Dialog({ title, onClose, children, footer }) {
  const ref = useRef();
  useEffect(() => { ref.current.showModal(); }, []);
  return html`<dialog ref=${ref} onCancel=${e => { e.preventDefault(); onClose(); }}>
    <div class="dlg-h"><h2>${title}</h2><button class="ghost" aria-label="Schließen" onClick=${onClose}>✕</button></div>
    <div class="dlg-b">${children}</div>${footer && html`<div class="dlg-f">${footer}</div>`}</dialog>`;
}

// fn alle ms ausführen – nicht in verdeckten Tabs (beim Zurückkehren sofort) und nicht, solange die letzte Abfrage noch läuft
function repeat(fn, ms) {
  let busy = 0, due = false;
  const run = async () => {
    if (document.hidden) { due = true; return; }
    if (busy && Date.now() - busy < 20000) return;
    const t = busy = Date.now();
    try { await fn(); } finally { if (busy === t) busy = 0; }
  };
  const back = () => { if (!document.hidden && due) { due = false; run(); } };
  const timer = setInterval(run, ms);
  document.addEventListener("visibilitychange", back);
  return () => { clearInterval(timer); document.removeEventListener("visibilitychange", back); };
}

function usePoll(fn, ms, deps = []) {
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const seq = useRef(0);                                // überholte Antworten (z. B. nach Zeitraumwechsel) verwerfen
  const load = useCallback(async () => {
    const n = ++seq.current;
    try { const d = await fn(); if (n === seq.current) { setData(d); setErr(null); } } catch (e) { if (n === seq.current) setErr(e.message); }
  }, deps);
  useEffect(() => { load(); return ms ? repeat(load, ms) : undefined; }, [load]);
  return [data, load, err];
}

// ====================================================================== Neue Übersicht: Stromschiene und Tagesbogen
const PW = (v) => v == null ? "–" : Math.abs(v) >= 9995 ? `${nf1.format(v / 1000)}\u00a0kW` : Math.abs(v) >= 1000 ? `${nf2.format(v / 1000)}\u00a0kW` : `${nf0.format(v)}\u00a0W`;

// Farben mischen (#rrggbb)
const soft = (t) => t * t * (3 - 2 * t);                                   // weicher Übergang 0…1 ohne Knick
const mix = (a, b, t) => /^#[0-9a-f]{6}$/i.test(a) && /^#[0-9a-f]{6}$/i.test(b) ? "#" + [1, 3, 5].map(i => Math.round(parseInt(a.slice(i, i + 2), 16) * (1 - t) + parseInt(b.slice(i, i + 2), 16) * t).toString(16).padStart(2, "0")).join("") : a;
// Schriftfarbe auf einer Farbfläche
// Farbverlauf zwischen zwei Farben über die benachbarten Farbtöne, als Liste gleichmäßig verteilter Farben. Gerade gemischt (RGB)
// würde die Mitte zwischen Gelb und Blau grau. Liegen sich zwei Farben gegenüber, geht es über Violett statt über Oliv.
const SHADES = 24, shadeCache = new Map();
function shades(a, b) {
  const key = a + b, hex = /^#[0-9a-f]{6}$/i, turn = 2 * Math.PI; if (shadeCache.has(key)) return shadeCache.get(key);
  if (!hex.test(a) || !hex.test(b)) return [a, b];
  const lch = (h) => {                                                  // OKLCH: Helligkeit, Buntheit, Farbton
    const [r, g, bl] = [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16) / 255).map(c => c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4);
    const l = Math.cbrt(.4122214708 * r + .5363325363 * g + .0514459929 * bl), m = Math.cbrt(.2119034982 * r + .6806995451 * g + .1073969566 * bl), s = Math.cbrt(.0883024619 * r + .2817188376 * g + .6299787005 * bl);
    const A = 1.9779984951 * l - 2.428592205 * m + .4505937099 * s, B = .0259040371 * l + .7827717662 * m - .808675766 * s;
    return [.2104542553 * l + .793617785 * m - .0040720468 * s, Math.hypot(A, B), Math.atan2(B, A)];
  };
  const css = (L, A, B) => { const l = (L + .3963377774 * A + .2158037573 * B) ** 3, m = (L - .1055613458 * A - .0638541728 * B) ** 3, s = (L - .0894841775 * A - 1.291485548 * B) ** 3;
    return `rgb(${[4.0767416621 * l - 3.3077115913 * m + .2309699292 * s, -1.2684380046 * l + 2.6097574011 * m - .3413193965 * s, -.0041960863 * l - .7034186147 * m + 1.707614701 * s].map(c => Math.max(0, Math.min(1, c))).map(c => Math.round(255 * (c <= .0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - .055))).join()})`; };
  const [L1, C1, h1] = lch(a), [L2, C2, h2] = lch(b), up = (((h2 - h1) % turn) + turn) % turn, viol = (((5.4 - h1) % turn) + turn) % turn;   // up: Weg mit steigendem Farbton
  const dh = Math.abs(up - Math.PI) < .7 ? (viol < up ? up : up - turn) : up < Math.PI ? up : up - turn;
  const out = Array.from({ length: SHADES + 1 }, (_, i) => { const t = soft(i / SHADES), to = (x, y) => x + (y - x) * t, C = to(C1, C2) * .55, h = h1 + dh * t;
    return css(to(L1, L2) + .03 * Math.sin(Math.PI * t), .45 * to(C1 * Math.cos(h1), C2 * Math.cos(h2)) + C * Math.cos(h), .45 * to(C1 * Math.sin(h1), C2 * Math.sin(h2)) + C * Math.sin(h)); });
  shadeCache.set(key, out); return out;
}
const inkOn = (c) => /^#[0-9a-f]{6}$/i.test(c) && [1, 3, 5].reduce((s, i, n) => s + [0.299, 0.587, 0.114][n] * parseInt(c.slice(i, i + 2), 16), 0) > 120 ? "#14181c" : "#fff";

// Sonnenstand für den Himmel im Bild. Die Mitte Österreichs genügt, die Regelung rechnet nicht damit.
function sunNow(date = new Date()) {
  const R = Math.PI / 180, lat = 47.6 * R, day = Math.floor((date - Date.UTC(date.getUTCFullYear(), 0, 0)) / 864e5);
  const dec = 23.44 * R * Math.sin(2 * Math.PI * (284 + day) / 365), B = 2 * Math.PI * (day - 81) / 364, eot = 9.87 * Math.sin(2 * B) - 7.53 * Math.cos(B) - 1.5 * Math.sin(B);
  const ha = ((date.getUTCHours() * 60 + date.getUTCMinutes() + 4 * 14.5 + eot) / 4 - 180), half = Math.acos(-Math.tan(lat) * Math.tan(dec)) / R;
  return { el: Math.asin(Math.sin(lat) * Math.sin(dec) + Math.cos(lat) * Math.cos(dec) * Math.cos(ha * R)) / R, a: (ha + half) / (2 * half) };   // a: 0 Aufgang, 1 Untergang
}

// Das gezeichnete Haus als SVG-Text (nur Zahlen und feste Farben). Gezeichnet wird nur, was die Anlage hat.
function houseScene({ W, H, G, RT, RB, P, nar, sun, has, soc, heat, car, wbOn }) {
  const day = Math.max(0, Math.min(1, (sun.el + 3) / 11)), dusk = Math.max(0, 1 - Math.abs(sun.el - 1.5) / 6), dark = (c) => mix(mix(c, "#141c36", .62), c, day);
  const hw = P.h1 - P.h0, tx = P.tx, cx = P.ev, big = nar ? 0 : 1, lit = mix("#ffdc7a", "#d9f0fb", day), wood = dark("#8a6d52"), sx = W * (.05 + .9 * sun.a), sy = G - 60 - (G - 102) * Math.sin(Math.max(0, Math.min(1, sun.a)) * Math.PI);
  const grad = (id, a, b, x = 0) => `<linearGradient id="${id}" x2="${x}" y2="1"><stop stop-color="${a}"/><stop offset="1" stop-color="${b}"/></linearGradient>`;
  const tree = (x, q) => `<path d="M${x - 4 * q},${G}v${-50 * q}h${8 * q}v${50 * q}Z" fill="${dark("#7a5236")}"/><circle cx="${x}" cy="${G - 78 * q}" r="${36 * q}" fill="${dark("#2f8a51")}"/><circle cx="${x - 10 * q}" cy="${G - 88 * q}" r="${20 * q}" fill="${dark("#4cab69")}"/>`;
  const trees = nar ? (has.ev ? [] : [[430, .8], [468, .6]]) : [...(has.battery ? [[238, .7]] : [[238, .7], [312, .95]]), ...(has.ev ? [[935, 1], [972, .72]] : [[740, .7], [830, 1], [900, .8]])];
  const panel = [0, 1, 2, 3, 4].map(i => { const u = i / 5 + .012, v = (i + 1) / 5 - .012, X = (t, q) => P.h0 - 12 + (hw + 24) * t + (30 - 60 * t) * q, Y = (q) => RT + (RB - RT) * q;
    return [[.06, .47], [.53, .94]].map(([q, r]) => `<path d="M${X(u, 1 - q)},${Y(q)}L${X(v, 1 - q)},${Y(q)}L${X(v, 1 - r)},${Y(r)}L${X(u, 1 - r)},${Y(r)}Z" fill="url(#hs-pan)" stroke="#8fb4d8" stroke-width=".8"/>`).join(""); }).join("");
  const stars = day < .25 ? Array.from({ length: 46 }, (_, i) => `<circle cx="${(i * 173.7) % W}" cy="${(i * 67.3) % (G - 130)}" r="${.8 + i % 3 * .5}"/>`).join("") : "";
  const mast = big ? [28, 48, 38, 24, 16] : [18, 34, 28, 16, 12], win = big ? 52 : 46, wx = P.h1 + (big ? 23 : 20);
  // Speicher als Batterie: Pluspol, Gehäuse und fünf Ladebalken, der oberste füllt sich anteilig
  const battery = () => {
    const w = big ? 58 : 36, h = big ? 100 : 78, e = big ? 5 : 3.5, gap = big ? 4 : 3, bw = w - 2 * e - 2 * gap, bh = (h - 2 * e - 6 * gap) / 5, shell = dark("#e9eef1"), edge = dark("#7d8a93");
    const cell = (i) => { const y = -e - (i + 1) * (bh + gap), f = soc == null ? 0 : Math.max(0, Math.min(1, soc / 20 - i)), r = `x="${-bw / 2}" width="${bw}" rx="2"`;
      return `<rect ${r} y="${y}" height="${bh}" fill="#fff" opacity=".1"/>${f > .04 ? `<rect ${r} y="${y + bh * (1 - f)}" height="${bh * f}" fill="${color("battery")}"/>` : ""}`; };
    return `<g transform="translate(${P.battery},${G})"><rect x="${-w * .2}" y="${-h - (big ? 10 : 7)}" width="${w * .4}" height="14" rx="3" fill="${shell}" stroke="${edge}" stroke-width="1.5"/><rect x="${-w / 2}" y="${-h}" width="${w}" height="${h}" rx="${big ? 9 : 6}" fill="${shell}" stroke="${edge}" stroke-width="1.5"/><rect x="${-w / 2 + e}" y="${-h + e}" width="${w - 2 * e}" height="${h - 2 * e}" rx="${big ? 5 : 3}" fill="#2d363d"/>${[0, 1, 2, 3, 4].map(cell).join("")}</g>`;
  };
  return `<defs>${grad("hs-sky", mix(mix("#101a3a", "#4fb0ee", day), "#7a5fa8", dusk * .5), mix(mix("#2c3f74", "#d3effb", day), "#ffb27a", dusk * .8))}${grad("hs-pan", mix("#16294d", "#3f7cc4", day), mix("#0f1c38", "#1c3f78", day), 1)}${grad("hs-car", dark("#ff7a5a"), dark("#c93a22"))}</defs>
    <rect width="${W}" height="${H}" fill="url(#hs-sky)"/>${stars && `<g fill="#fff" opacity="${((.25 - day) * 3.2).toFixed(2)}">${stars}</g><path d="M${W * .84},52a24,24 0 1 0 26,34a20,20 0 1 1 -26,-34" fill="#fdf3cf" opacity="${1 - day * 4}"/>`}
    ${sun.a > -.02 && sun.a < 1.02 ? `<circle cx="${sx}" cy="${sy}" r="42" fill="#fff3b0" opacity=".35"/><circle cx="${sx}" cy="${sy}" r="29" fill="${mix("#ff9a3d", "#ffd21f", day)}"/>` : ""}
    <g fill="#fff" opacity="${(.15 + day * .7).toFixed(2)}"><path d="M${W * .1 + sun.a * 60},112a18,18 0 0 1 34,-8a22,22 0 0 1 40,6a13,13 0 0 1 4,26h-74a12,12 0 0 1 -4,-24z"/><path d="M${W * .72 + sun.a * 40},70a14,14 0 0 1 27,-6a18,18 0 0 1 32,5a10,10 0 0 1 3,20h-60a10,10 0 0 1 -2,-19z"/></g>
    <path d="M0,${G - 70}C${W * .2},${G - 150} ${W * .34},${G - 60} ${W * .55},${G - 105}S${W * .88},${G - 140} ${W},${G - 80}V${G}H0Z" fill="${dark("#8cc7a5")}"/><path d="M0,${G - 26}C${W * .25},${G - 70} ${W * .5},${G - 10} ${W * .72},${G - 46}S${W},${G - 40} ${W},${G - 30}V${G + 2}H0Z" fill="${dark("#5fae6a")}"/>
    ${trees.map(([x, q]) => tree(x, q)).join("")}<rect y="${G}" width="${W}" height="${H - G}" fill="${mix("#2b2230", "#5b4033", day)}"/><rect y="${G}" width="${W}" height="9" fill="${dark("#4a9a55")}"/>
    ${has.grid ? `<g stroke="${dark("#50606e")}" fill="none" stroke-width="${3 + big}"><path d="M${P.grid - mast[0]},${G}L${P.grid - 6},${G - 215}h12L${P.grid + mast[0]},${G}M${P.grid - mast[1]},${G - 178}h${2 * mast[1]}M${P.grid - mast[2]},${G - 140}h${2 * mast[2]}M${P.grid - mast[3]},${G - 30}L${P.grid + mast[4]},${G - 95}L${P.grid - 9},${G - 140}M${P.grid + mast[3]},${G - 30}L${P.grid - mast[4]},${G - 95}L${P.grid + 9},${G - 140}"/><path stroke-width="1.6" d="M0,${G - 158}Q${P.grid / 3},${G - 160} ${P.grid - mast[1]},${G - 172}M0,${G - 120}Q${P.grid / 3},${G - 122} ${P.grid - mast[2]},${G - 134}"/></g>` : ""}
    ${has.ev ? `<path d="M${P.h1 - 4},${G - 108}H${P.g1}V${G}H${P.h1 - 4}Z" fill="${dark("#e4dccb")}"/><path d="M${P.h1 - 4},${G - 122}H${P.g1 + 8}V${G - 104}H${P.h1 - 4}Z" fill="${dark("#4b5561")}"/><rect x="${P.h1 + 10}" y="${G - 90}" width="${P.g1 - P.h1 - 20}" height="90" fill="${mix("#6b5a48", "#5a636d", day)}"/>
    ${car ? `<g transform="translate(${cx + (big ? 8 : 2)},${G}) scale(${big ? 1 : .54})"><path d="M-78,-12V-32Q-76,-42 -58,-45L-38,-68Q-34,-72 -26,-72H20Q28,-72 34,-66L54,-45Q76,-42 78,-30V-12Z" fill="url(#hs-car)"/><path d="M-46,-46L-30,-64H-4V-46ZM3,-46V-64H20L38,-46Z" fill="${dark("#cfe8f5")}"/>${[-46, 46].map(x => `<circle cx="${x}" cy="-12" r="13" fill="#1b1f24"/><circle cx="${x}" cy="-12" r="5" fill="#aab4bc"/>`).join("")}</g><path d="M${wx},${G - 50}q2,34 ${big ? 22 : 16},${big ? 22 : 28}" fill="none" stroke="#111" stroke-width="3"/>` : ""}
    <rect x="${P.h1 + 14}" y="${G - 78}" width="${big ? 18 : 12}" height="${big ? 28 : 20}" rx="3" fill="#fff"/><circle cx="${wx}" cy="${G - 70}" r="3" fill="${wbOn ? "#00c48f" : "#9aa4ac"}"/>` : ""}
    <rect x="${P.h0}" y="${RB}" width="${hw}" height="${G - RB}" fill="${dark("#fbf4e6")}"/>
    <rect x="${P.h0 + hw * .08}" y="${RB + 26}" width="${hw * .38}" height="${win}" fill="${lit}" stroke="${wood}" stroke-width="4"/><path d="M${P.load},${RB + 26}v${win}" stroke="${wood}" stroke-width="3"/>
    ${has.heater ? `<rect x="${P.h0 + hw * .58}" y="${RB + 20}" width="${hw * .36}" height="${G - RB - 20}" fill="${mix("#4a3b46", "#cdb99b", day)}"/><rect x="${tx - hw * .11}" y="${G - 104}" width="${hw * .22}" height="98" rx="${hw * .09}" fill="#eef2f4"/><rect x="${tx - hw * .11}" y="${G - 78}" width="${hw * .22}" height="72" rx="${hw * .09}" fill="${heat || "#c3ccd2"}"/><path d="M${tx - hw * .05},${G - 30}h${hw * .1}m${-hw * .1},-9h${hw * .1}m${-hw * .1},-9h${hw * .1}" stroke="#fff" stroke-width="3.5" stroke-linecap="round"/>`
      : `<rect x="${P.h0 + hw * .64}" y="${G - 92}" width="${hw * .2}" height="92" fill="${dark("#a5452f")}" stroke="${wood}" stroke-width="4"/><circle cx="${P.h0 + hw * .8}" cy="${G - 44}" r="3" fill="#fff"/>`}
    <path d="M${P.h0 - 12},${RB}L${P.h0 + 18},${RT}H${P.h1 - 18}L${P.h1 + 12},${RB}Z" fill="${dark("#a5452f")}"/>${has.pv ? panel : ""}<rect x="${P.h0 - 14}" y="${RB - 1}" width="${hw + 28}" height="7" fill="${dark("#6d2c1e")}"/>
    ${has.battery ? battery() : ""}`;
}

// Bewegte Ebene über einem Bild: eine Zeichenfläche mit einem Takt. frame(ctx, dt) zeichnet ein Bild; außerhalb des
// sichtbaren Bereichs ruht sie. Bei „Bewegung reduzieren“ steht das Bild (dt = 0) und wird nur bei neuen Werten neu gezeichnet.
function Motion({ w, h, still, frame }) {
  const el = useRef(null), fn = useRef(frame), draw = useRef(null); fn.current = frame;
  useEffect(() => {
    const c = el.current, ctx = c.getContext("2d"), q = Math.min(2, window.devicePixelRatio || 1); let raf = 0, last = null, seen = true;
    c.width = Math.round(w * q); c.height = Math.round(h * q);
    const paint = (dt) => { ctx.setTransform(q, 0, 0, q, 0, 0); ctx.clearRect(0, 0, w, h); ctx.globalAlpha = 1; fn.current(ctx, dt, still); };
    const step = (now) => { raf = seen ? requestAnimationFrame(step) : 0; if (last != null && now - last < FRAME_MS) return; paint(last == null ? 0 : Math.min(0.1, (now - last) / 1000)); last = seen ? now : null; };
    draw.current = () => still && paint(0);
    if (still) { paint(0); return; }
    const io = new IntersectionObserver(([e]) => { seen = e.isIntersecting; if (seen && !raf) { last = null; raf = requestAnimationFrame(step); } }); io.observe(c);
    raf = requestAnimationFrame(step);
    return () => { cancelAnimationFrame(raf); io.disconnect(); };
  }, [w, h, still]);
  useEffect(() => { draw.current?.(); });
  return html`<canvas ref=${el} class="motion" aria-hidden="true" />`;
}

// Kabelnetz als Baum: jedes Gerät hängt mit einem Stich an der Sammelleitung. Aus den Leistungen folgt für jedes Teilstück der
// echte Fluss samt Richtung, und welche Quelle ihn speist (Farbe). taps: { id, x, y, p, c } von links nach rechts, p > 0 speist ein.
// Messwerte passen nie ganz genau zusammen; der Rest wird beim Hausverbrauch (hub) ausgeglichen.
function cableNet(taps, y, hub, round) {
  const at = Math.max(0, taps.findIndex(t => t.id === hub)), segs = [], sum = (l) => sumBy(l, t => t.p);
  taps.forEach((t, i) => {
    const p = i === at ? -(sum(taps) - t.p) : t.p;
    segs.push({ id: t.id, a: `g:${t.id}`, b: `k:${i}`, x1: t.x, y1: t.y, x2: t.x, y2: y, v: flows(t.p) ? (p * t.p > 0 ? p : t.p) : 0, c: t.c });
    if (i) segs.push({ id: `s:${i}`, a: `k:${i - 1}`, b: `k:${i}`, x1: taps[i - 1].x, y1: y, x2: t.x, y2: y, v: i <= at ? sum(taps.slice(0, i)) : -sum(taps.slice(i)) });
  });
  for (const s of segs) { s.on = flows(s.v); s.dir = s.v < 0 ? -1 : 1; s.from = s.dir > 0 ? s.a : s.b; s.to = s.dir > 0 ? s.b : s.a; s.len = Math.hypot(s.x2 - s.x1, s.y2 - s.y1); }
  const main = taps.filter(t => t.c && t.p > 0).sort((a, b) => b.p - a.p)[0]?.c || "#ffffff";          // Rest aus Messungenauigkeit: Farbe der größten Quelle
  const hexOf = (c) => c[0] === "#" ? c : "#" + c.match(/\d+/g).slice(0, 3).map(v => (+v).toString(16).padStart(2, "0")).join("");
  const tint = (s, deep = 0) => {                                       // Farbe der Quelle; speisen mehrere, überwiegt die größte deutlich, sonst würde es grau
    if (s.from.startsWith("g:") || deep > 20) return s.c || main;
    let c = null, w = 0;
    for (const x of segs) if (x !== s && x.on && x.to === s.from) { const p = Math.abs(x.v), k = tint(x, deep + 1); c = c ? hexOf(shades(c, k)[Math.round(SHADES * p ** 3 / (w ** 3 + p ** 3))]) : k; w += p; }
    return c || s.c || main;
  };
  for (const s of segs) if (s.on) s.tint = tint(s);
  // Zum Knoten hin läuft jedes Teilstück in die Farbe, die dort weitergeht; Ecken werden rund (e.a / e.b: Punkt auf dem anderen Teilstück)
  for (const s of segs) if (s.on) s.tint2 = segs.find(x => x.on && x !== s && x.from === s.to)?.tint || s.tint;
  const away = (s, n, d) => { const k = d / s.len, b = s.b === n; return [b ? s.x2 + (s.x1 - s.x2) * k : s.x1 + (s.x2 - s.x1) * k, b ? s.y2 + (s.y1 - s.y2) * k : s.y1 + (s.y2 - s.y1) * k]; };
  const bend = (l, key) => { for (const s of l) s[key] = {}; taps.forEach((t, i) => { const n = `k:${i}`, at = l.filter(s => s.a === n || s.b === n), [p, q] = at; if (at.length !== 2 || (p.x1 === p.x2) === (q.x1 === q.x2)) return;
    const r = Math.min(round, p.len / 2, q.len / 2); if (r >= 2) for (const [s, o] of [[p, q], [q, p]]) s[key][s.a === n ? "a" : "b"] = { r, p: away(o, n, r) }; }); };
  bend(segs, "e0"); for (const s of segs) s.e = {}; bend(segs.filter(s => s.on), "e");                                                                       // e0: alle Leitungen, e: nur die leuchtenden
  return segs;
}
// Punkt d Pixel nach dem Anfang (a) eines Teilstücks; in runden Ecken auf dem Bogen
function cablePoint(s, d, E = s.e) {
  const e = E.a && d < E.a.r ? E.a : E.b && d > s.len - E.b.r ? E.b : null, on = (q) => [s.x1 + (s.x2 - s.x1) * q / s.len, s.y1 + (s.y2 - s.y1) * q / s.len];
  if (!e) return on(d);
  const near = e === E.a, c = near ? [s.x1, s.y1] : [s.x2, s.y2], q = on(near ? e.r : s.len - e.r), t = .5 + .5 * (near ? d : s.len - d) / e.r, u = 1 - t;
  return [0, 1].map(i => u * u * e.p[i] + 2 * u * t * c[i] + t * t * q[i]);
}
// Teilstück als Pfad: gerade, an runden Ecken bis zur Mitte des Bogens
function cablePath(s, E = s.e) {
  const f = (p) => p.map(v => v.toFixed(2)).join(), pts = [], arc = (from, to) => { for (let i = 0; i <= 6; i++) pts.push(f(cablePoint(s, from + (to - from) * i / 6, E))); };
  if (E.a) arc(0, E.a.r); else pts.push(f([s.x1, s.y1]));
  if (E.b) arc(s.len - E.b.r, s.len); else pts.push(f([s.x2, s.y2]));
  return "M" + pts.join("L");
}

// Helligkeit einer weichen Lichtwelle, u = 0…1 vom Kopf nach hinten: steigt schneller als sie ausklingt, daran erkennt man die Richtung
const wave = (u) => soft(u < .44 ? u / .44 : (1 - u) / .56), WAVE = Array.from({ length: 25 }, (_, i) => wave(i / 24));

// Licht im Kabelnetz: ein weicher Schein mit Schweif läuft durch die Leitung, um Ecken und über Abzweigungen, und blendet an Geräten
// ein und aus. Alles läuft gleich schnell. Jeder Knoten hat eine feste Phase (gerechnet ab root, dem Hausanschluss), darum kommt das
// Licht aus allen Leitungen gleichzeitig an und läuft ohne Sprung weiter. Kehrt ein Teilstück um, blendet es kurz aus; was dahinter
// liegt, gleitet in die neue Phase.
const PULSE = 150, FADE = 22, DOTS = 30, TAIL = Array.from({ length: DOTS }, (_, i) => { const u = i / DOTS; return u < .22 ? soft(u / .22) : u < .84 ? soft((.84 - u) / .62) : 0; });
let glowDot = null;
function dot() {                                                          // ein Lichtpunkt, nach außen weich auslaufend
  if (glowDot) return glowDot;
  const c = document.createElement("canvas"), x = c.getContext("2d"), g = x.createRadialGradient(32, 32, 0, 32, 32, 32); c.width = c.height = 64;
  for (let i = 0; i <= 12; i++) g.addColorStop(i / 12, `rgba(255,255,255,${((Math.exp(-3.2 * (i / 12) ** 2) - Math.exp(-3.2)) / (1 - Math.exp(-3.2))).toFixed(3)})`);
  x.fillStyle = g; x.fillRect(0, 0, 64, 64); return glowDot = c;
}
function CableMotion({ segs, root, thick, w, h, still }) {
  const mem = useRef({ pos: 0, speed: 60, m: new Map() });
  const frame = (ctx, dt, fixed) => {
    const { m } = mem.current, total = segs.reduce((a, s) => a + (s.a[0] === "g" && s.on && s.dir > 0 ? Math.abs(s.v) : 0), 0), seen = new Path2D();
    mem.current.speed += (52 + 58 * Math.min(1, total / 8000) - mem.current.speed) * (1 - Math.exp(-dt / 0.8));
    const pos = mem.current.pos += mem.current.speed * dt, wrap = (x) => ((x % PULSE) + PULSE) % PULSE, at = new Map([[root, 0]]), R = thick * 1.05;
    for (let grow = true; grow;) { grow = false; for (const s of segs) if (at.has(s.a) !== at.has(s.b)) { grow = true; if (at.has(s.a)) at.set(s.b, at.get(s.a) + s.dir * s.len); else at.set(s.a, at.get(s.b) - s.dir * s.len); } }
    for (const s of segs) {
      let o = m.get(s.id); if (!o) m.set(s.id, o = { a: 0, dir: 0, off: 0 });
      const to = at.get(s.a) || 0; if (fixed || (s.on && o.dir !== s.dir && o.a < 0.03)) { o.dir = s.dir; o.off = to; }
      if (o.dir === s.dir) o.off += (wrap(to - o.off + PULSE / 2) - PULSE / 2) * (1 - Math.exp(-dt / 1.2));
      const want = s.on && o.dir === s.dir ? 1 : 0; o.a = fixed ? want : o.a + (want - o.a) * (1 - Math.exp(-dt / 0.22));
      if (o.a < 0.02 || !o.dir || s.len < 1) continue;
      seen.addPath(new Path2D(cablePath(s)));
      const fwd = o.dir > 0, head = wrap(pos - (fwd ? o.off : o.off - s.len)), tap = s.a[0] === "g";
      // treffen sich mehrere, teilen sie sich das Licht am Knoten (fa, fb: Anteil am Anfang und am Ende)
      for (const [end, f] of [["a", "fa"], ["b", "fb"]]) { const n = s[end], role = s.from === n ? "from" : "to", part = 1 / Math.max(1, segs.filter(x => x.on && x[role] === n).length); o[f] = o[f] == null || fixed ? part : o[f] + (part - o[f]) * (1 - Math.exp(-dt / 0.3)); }
      for (let k = Math.ceil((s.len - head) / PULSE); k >= 0; k--) for (let i = 0; i < DOTS; i++) {
        const d = head + (k - i / DOTS) * PULSE; if (!TAIL[i] || d < 0 || d >= s.len) continue;
        const x = fwd ? d : s.len - d, [px, py] = cablePoint(s, x);
        ctx.globalAlpha = .3 * TAIL[i] * o.a * (tap ? soft(Math.min(1, x / FADE)) : 1) * (o.fa + (1 - o.fa) * Math.min(1, x / R / 1.5)) * (o.fb + (1 - o.fb) * Math.min(1, (s.len - x) / R / 1.5)); ctx.drawImage(dot(), px - R, py - R, 2 * R, 2 * R);
      }
    }
    ctx.globalAlpha = 1; ctx.globalCompositeOperation = "destination-in"; ctx.lineWidth = thick; ctx.lineCap = "round"; ctx.lineJoin = "round"; ctx.strokeStyle = "#000"; ctx.stroke(seen);     // Licht nur in der Leitung
    ctx.globalCompositeOperation = "source-over";
  };
  return html`<${Motion} w=${w} h=${h} still=${still} frame=${frame} />`;
}

// Gleitet ohne Ruck und ohne Überschwingen zum neuen Wert (o: { x, v }). Gleichzeitig geänderte Werte bleiben dabei im
// selben Verhältnis: Bänder und Kästen des Energiestroms hängen auch während der Bewegung zusammen.
function glide(o, to, dt, jump) {
  const W = 4.5, d = o.x - to, c = (o.v + W * d) * dt, e = Math.exp(-W * dt);
  if (jump || Math.abs(d) + Math.abs(o.v) < .002) { o.x = to; o.v = 0; } else { o.x = to + (d + c) * e; o.v = (o.v - W * c) * e; }
  return o.x;
}

// Energiestrom: Bänder im Farbverlauf mit weichen Lichtwellen von der Quelle zum Verbraucher. Neue Werte lassen Bänder und Kästen
// (place) gemeinsam gleiten, neue Bänder wachsen und verblassen, statt zu springen. bands: { id, y1, y2 (Mitte), t (Stärke), a, b (Farben) }
function BandMotion({ bands, x1, x2, w, h, still, place }) {
  const mem = useRef({ pos: 0, n: 0, m: new Map() });
  const frame = (ctx, dt, fixed) => {
    const o = mem.current, span = x2 - x1, L = Math.max(160, Math.min(320, span * .4)), fade = Math.min(48, span * .2), now = new Map(bands.map(b => [b.id, b]));
    o.pos += 95 * dt; place(dt, fixed);
    for (const b of bands) if (!o.m.has(b.id)) o.m.set(b.id, { a: { x: 0, v: 0 }, t: { x: 0, v: 0 }, y1: { x: b.y1, v: 0 }, y2: { x: b.y2, v: 0 }, off: o.n++ * .37 % 1 });
    for (const [id, s] of o.m) {
      const b = now.get(id); if (b) s.b = b;
      const a = Math.min(1, glide(s.a, b ? 1 : 0, dt, fixed)), t = Math.max(2, glide(s.t, b ? b.t : 0, dt, fixed)) / 2, y1 = glide(s.y1, s.b.y1, dt, fixed), y2 = glide(s.y2, s.b.y2, dt, fixed);
      if (!b && a < .01) { o.m.delete(id); continue; }
      const key = [s.b.a, s.b.b, x1, x2].join();
      if (s.key !== key) { s.key = key; s.fill = ctx.createLinearGradient(x1, 0, x2, 0); shades(s.b.a, s.b.b).forEach((c, i, l) => s.fill.addColorStop(i / (l.length - 1), c)); }
      ctx.beginPath(); ctx.moveTo(x1 - 1, y1 - t); ctx.lineTo(x1, y1 - t); ctx.bezierCurveTo(w / 2, y1 - t, w / 2, y2 - t, x2, y2 - t); ctx.lineTo(x2 + 1, y2 - t);          // 1 px unter die Kästen
      ctx.lineTo(x2 + 1, y2 + t); ctx.lineTo(x2, y2 + t); ctx.bezierCurveTo(w / 2, y2 + t, w / 2, y1 + t, x1, y1 + t); ctx.lineTo(x1 - 1, y1 + t); ctx.closePath();
      ctx.globalAlpha = .72 * a; ctx.fillStyle = s.fill; ctx.fill();
      const g = ctx.createLinearGradient(x1, 0, x2, 0), head = (o.pos + s.off * L) % L, edge = (x) => soft(Math.max(0, Math.min(1, x / fade, (span - x) / fade)));
      g.addColorStop(0, "rgba(255,255,255,0)");                          // Die Stützstellen wandern mit der Welle, ihre Form bleibt dadurch in jedem Bild gleich
      for (let k = Math.ceil((span - head) / L); k >= 0; k--) WAVE.forEach((f, i) => { const x = head + k * L - i / 24 * L; if (x > 0 && x < span) g.addColorStop(x / span, `rgba(255,255,255,${(.27 * f * edge(x)).toFixed(4)})`); });
      g.addColorStop(1, "rgba(255,255,255,0)");
      ctx.globalAlpha = a; ctx.fillStyle = g; ctx.fill();
    }
  };
  return html`<${Motion} w=${w} h=${h} still=${still} frame=${frame} />`;
}

// Pendelt eine kleine Leistung um null, zeigt der Zähler zwischendurch genau 0 W: Der Pfad bleibt dann noch kurz an, statt zu blinken.
// Geht ein größerer Verbraucher aus, ist er sofort dunkel.
function useHeldPower() {
  const mem = useRef({});
  return (n) => {
    const m = mem.current[n.id], now = Date.now();
    if (flows(n.v)) mem.current[n.id] = { v: n.v, t: now };
    return n.v != null && !flows(n.v) && m && Math.abs(m.v) < 100 && now - m.t < 8000 ? Math.sign(m.v) * LIVE_W : n.v || 0;
  };
}

// Ansicht „Haus“: Strom läuft in Erdkabeln zwischen Dach, Netz, Speicher und Verbrauchern
function HousePicture({ nodes, w, still, open, pick }) {
  const [now, setNow] = useState(() => new Date()), held = useHeldPower();
  useEffect(() => { const t = setInterval(() => setNow(new Date()), 60000); return () => clearInterval(t); }, []);
  const by = Object.fromEntries(nodes.map(n => [n.id, n])), nar = w < 620, W = nar ? 500 : 1000, k = w / W, on = (id) => Math.abs(by[id]?.v || 0) > 20;
  const G = Math.round((nar ? 334 : 344) + 62 / k), H = G + 48 + 88 / k, RT = G - (nar ? 232 : 250), RB = G - (nar ? 140 : 150), BY = G + 40;
  const P = nar ? { grid: 45, battery: 141, h0: 172, h1: 382, g1: 496 } : { grid: 130, battery: 318, h0: 375, h1: 655, g1: 880 }, hw = P.h1 - P.h0;
  P.load = P.h0 + hw * .27; P.tx = P.heater = P.h0 + hw * .76; P.ev = (P.h1 + P.g1) / 2;
  const has = Object.fromEntries(["pv", "grid", "battery", "ev", "heater"].map(id => [id, !!by[id]])), wx = P.h1 + (nar ? 20 : 23), mx = P.h0 + hw / 2;
  const cars = (by.ev?.items || []).map(x => x.dev?.values.status), scene = { W, H, G, RT, RB, P, nar, sun: sunNow(now), has, soc: by.battery?.soc == null ? null : Math.max(0, Math.min(100, by.battery.soc)), heat: on("heater") ? color("heater") : null, car: on("ev") || !cars.length || cars.some(x => x !== 0), wbOn: on("ev") };
  const key = JSON.stringify([scene, color("battery")]), art = useMemo(() => houseScene(scene), [key]);
  // Ein Netz mit Sammelleitung unter dem Haus; die Farbe eines Kabels zeigt, woher sein Strom kommt
  const src = (id) => mix(color(id), "#ffffff", .22), taps = [["grid", P.grid, G, 1], ["battery", P.battery, G, -1], ["load", P.load, RB + (nar ? 74 : 80), -1], ["pv", mx, RB + 4, 1], ["heater", P.tx, G - 6, -1], ["ev", wx, G - 50, -1]]
    .filter(([id]) => by[id]).map(([id, x, y, sign]) => ({ id, x: Math.round(x * k), y: Math.round(y * k), p: id === "pv" ? (by.pv.dark ? 0 : Math.max(0, held(by[id]))) : sign * held(by[id]), c: ["grid", "battery", "pv"].includes(id) ? src(id) : null }));
  const hub = by.load ? "load" : "grid", root = `k:${Math.max(0, taps.findIndex(t => t.id === hub))}`, thick = nar ? 7 : 10, net = cableNet(taps, Math.round(BY * k), hub, thick * 1.8);                 // alle Kabel gleich stark, die Leistung steht als Zahl daneben
  const pipe = net.map(s => cablePath(s, s.e0)).join(""), paint = (s) => `url(#cb-${s.id.replace(":", "-")})`, hue = useRef({});
  const cable = (cls, extra) => net.map(s => html`<path key=${cls + s.id} class=${cls} d=${cablePath(s)} stroke=${paint(s)} style=${`stroke-width:${thick + extra}px;opacity:${s.on ? 1 : 0}`} />`);
  // Verlauf je Teilstück: erst die eigene Farbe, zum Knoten hin die Farbe dahinter. Dunkle Teilstücke behalten ihre letzte Farbe zum Ausblenden
  const blend = (s) => { const c = s.on ? hue.current[s.id] = [s.tint, s.tint2, s.dir] : hue.current[s.id] || ["#888888", "#888888", 1], from = 1 - Math.min(1, 170 * k / s.len), list = shades(c[0], c[1]), [a, b] = c[2] > 0 ? [1, 2] : [2, 1];
    return html`<linearGradient key=${s.id} id=${`cb-${s.id.replace(":", "-")}`} gradientUnits="userSpaceOnUse" x1=${s[`x${a}`]} y1=${s[`y${a}`]} x2=${s[`x${b}`]} y2=${s[`y${b}`]}>${list.filter((_, i) => i % 3 === 0).map((v, i, l) => html`<stop key=${i} offset=${(from + (1 - from) * i / (l.length - 1)).toFixed(3)} style=${`stop-color:${v}`} />`)}</linearGradient>`; };
  const cols = ["grid", "battery", "load", "heater", "ev"].filter(id => by[id]), cap = nar ? 62 : 104;
  const spot = (id) => { const i = cols.indexOf(id), x = P[id], l = Math.max(x - cap, i ? (P[cols[i - 1]] + x) / 2 : 0), r = Math.min(x + cap, i < cols.length - 1 ? (P[cols[i + 1]] + x) / 2 : W), h = Math.min(x - l, r - x), y = id === "grid" ? G - 215 : id === "load" ? RB + 8 : G - 124; return `left:${(x - h) * k}px;width:${2 * h * k}px;top:${y * k}px;bottom:4px`; };
  const label = (n, style, cls = "") => { const id = n.id, name = id === "pv" ? "Sonne" : id === "load" ? "Haus" : id === "ev" ? (n.items.length > 1 ? "Wallboxen" : "Wallbox") : id === "heater" ? (n.items.length === 1 && n.items[0].dev?.kind === "heater" ? "Heizstab" : "Heizung")
      : nar && id === "grid" ? (n.v <= -LIVE_W ? "Ins Netz" : "Netz") : nar ? "Speicher" : n.name;
    return html`<button type="button" key=${id} class=${`hl ${cls}${open === id ? " sel" : ""}`} style=${style} disabled=${!n.items.length} aria-expanded=${open === id} onClick=${() => pick(id)}><span>${name}</span><b>${PW(n.v == null ? null : Math.abs(n.v))}</b>${id !== "pv" && html`<small>${n.soc != null ? `${pct(n.soc)} voll` : "\u00a0"}</small>`}</button>`; };
  return html`<div class=${`house${scene.sun.el < 3 ? " night" : ""}`} style=${`height:${H * k}px`}>
    <svg viewBox=${`0 0 ${W} ${H}`} aria-hidden="true"><g dangerouslySetInnerHTML=${{ __html: art }} /></svg>
    <svg viewBox=${`0 0 ${w} ${H * k}`} aria-hidden="true"><defs>${net.map(blend)}</defs><path class="cb off" d=${pipe} style=${`stroke-width:${thick}px`} /></svg>
    <svg class="cb-glow" viewBox=${`0 0 ${w} ${H * k}`} aria-hidden="true">${cable("cb", 6)}</svg><svg viewBox=${`0 0 ${w} ${H * k}`} aria-hidden="true">${cable("cb", 0)}</svg>
    <${CableMotion} segs=${net} root=${root} thick=${thick} w=${w} h=${Math.round(H * k)} still=${still} />
    ${by.pv && label(by.pv, `left:${(mx - 130) * k}px;width:${260 * k}px;top:${RT * k - 62}px;height:${(RB - RT) * k + 62}px`, "top")}${cols.map(id => label(by[id], spot(id)))}</div>`;
}

// Ansicht „Energiestrom“: links die Quellen, rechts die Verbraucher, die Bänder so breit wie die Leistung. Wer welchen Strom
// bekommt, ist gerechnet: zuerst die Sonne, dann Speicher, dann Netz – der Reihe nach an Haus, Geräte, Speicher, Einspeisung.
function StreamPicture({ top, low, w, still, open, pick }) {
  const nar = w < 620, bw = nar ? Math.min(118, w * .32) : 200, pos = (x) => Math.max(0, x || 0), by = Object.fromEntries(top.map(n => [n.id, n]));
  const src = [by.pv && { ...by.pv, name: "Sonne", p: by.pv.dark ? 0 : pos(by.pv.v), c: "pv" }, by.battery && { ...by.battery, name: "Speicher", p: pos(-by.battery.v), c: "battery" }, by.grid && { ...by.grid, name: "Netz", p: pos(by.grid.v), c: "grid" }].filter(Boolean);
  const dst = [...low.map(n => ({ ...n, p: pos(n.v), c: { ev: "ev", heater: "heater" }[n.icon] || "home" })), by.battery && { ...by.battery, name: "Speicher", p: pos(by.battery.v), c: "battery" }, by.grid && { ...by.grid, name: "Einspeisung", p: pos(-by.grid.v), c: "grid" }].filter(Boolean);
  const MIN = nar ? 70 : 60, GAP = 12, rows = Math.max(src.length, dst.length), tot = Math.max(3000, sumBy(src, x => x.p), sumBy(dst, x => x.p)), H = Math.max(nar ? 420 : 460, rows * (MIN + GAP) + 110);
  const fit = (l, K) => l.reduce((a, x) => a + Math.max(MIN, x.p * K), 0) + GAP * (l.length - 1) <= H;
  let K = H / tot, lo = 0;                                               // größter Maßstab, der Platz hat – stufenlos, sonst springt das Bild
  if (!(fit(src, K) && fit(dst, K))) { for (let i = 0; i < 24; i++) { const m = (lo + K) / 2; if (fit(src, m) && fit(dst, m)) lo = m; else K = m; } K = lo; }
  const lay = (l) => { const hs = l.map(x => Math.max(MIN, x.p * K)), sum = hs.reduce((a, b) => a + b, 0), gap = Math.min(28, (H - sum) / Math.max(1, l.length - 1)); let y = (H - sum - gap * (l.length - 1)) / 2;
    return l.map((n, i) => { const o = { n, y, h: hs[i], at: y + (hs[i] - n.p * K) / 2, left: n.p }; y += hs[i] + gap; return o; }); };
  const A = lay(src), B = lay(dst), bands = [];
  for (const a of A) for (const b of B) {
    const v = Math.min(a.left, b.left); if (v < LIVE_W || a.n.id === b.n.id) continue;
    const t = v * K, y1 = a.at + t / 2, y2 = b.at + t / 2; a.at += t; b.at += t; a.left -= v; b.left -= v;
    bands.push({ id: `${a.n.id}-${b.n.id}`, v, t, y1, y2, a: color(a.n.c), b: color(b.n.c) });
  }
  // Höhe und Lage der Kästen setzt der Takt der Bänder, nicht das Neuzeichnen; neue Kästen stehen sofort richtig
  const els = useRef({}), geo = useRef({}), spots = [...A.map(x => ["l" + x.n.id, x]), ...B.map(x => ["r" + x.n.id, x])];
  const place = (dt, jump) => { for (const [id, { y, h }] of spots) {
    const el = els.current[id]; if (!el) continue;
    const g = geo.current[id]?.el === el ? geo.current[id] : geo.current[id] = { el, y: { x: y, v: 0 }, h: { x: h, v: 0 } }, top = `${glide(g.y, y, dt, jump).toFixed(2)}px`, high = `${glide(g.h, h, dt, jump).toFixed(2)}px`;
    if (g.top !== top) el.style.top = g.top = top; if (g.high !== high) el.style.height = g.high = high;
  } };
  useLayoutEffect(() => place(0, false));
  const box = ({ n }, right) => { const act = flows(n.p), c = color(n.c), id = (right ? "r" : "l") + n.id;
    return html`<button type="button" key=${id} class=${`sb${act ? " on" : ""}${open === n.id ? " sel" : ""}`} disabled=${!n.items.length} aria-expanded=${open === n.id} onClick=${() => pick(n.id)}
      ref=${(el) => { if (el) els.current[id] = el; else delete els.current[id]; }} style=${{ [right ? "right" : "left"]: "0px", width: `${bw}px`, ...(act ? { backgroundColor: c, color: inkOn(c) } : {}) }}>
      <span>${n.name}</span><b>${n.offline ? "offline" : act ? PW(n.p) : n.dark && flows(n.v) ? PW(n.v) : "ruht"}${n.soc != null && (!right || !nar) ? html`<small> ${pct(n.soc)}</small>` : ""}</b></button>`; };
  return html`<div class="stream" style=${`height:${H}px`}><${BandMotion} bands=${bands} x1=${bw} x2=${w - bw} w=${w} h=${Math.round(H)} still=${still} place=${place} />
    ${A.map(x => box(x, false))}${B.map(x => box(x, true))}</div>`;
}

// Energiefluss der neuen Übersicht: Bild nach Wahl, darunter Messwerte und Bedienung.
// Stromschiene (view "schiene") als Einlinienschema: oben PV, Netz und Speicher, unten die Verbraucher. Die Breite der Leitung zeigt die Leistung, der Pfeil
// die Richtung. Passen nicht alle Verbraucher nebeneinander, stehen unten die Gruppen und die Bedienung darunter.
function Busbar({ st, devs, loads, admin, view }) {
  const box = useRef(null), w = useWidth(box);
  const [reduced, setReduced] = useState(calm.matches), [forced, setForced] = useState(() => lsGet(FLOW_MOTION_KEY, false) === true);
  useEffect(() => { const f = () => setReduced(calm.matches); calm.addEventListener("change", f); return () => calm.removeEventListener("change", f); }, []);
  const [open, setOpen] = useState(null), [dev, setDev] = useState(null);
  const s = st.site, groups = flowGroups(s, devs), by = Object.fromEntries(groups.map(g => [g.id, g]));
  const rail = view === "schiene", single = view === "haus" ? false : view === "strom" ? loads.length <= 6 : loads.length + 1 <= (w < 600 ? 3 : Math.min(7, Math.floor(w / 165))), under = rail && single && w >= (loads.length + 1) * 245;
  // Nach Sonnenuntergang melden Wechselrichter oft noch ein paar Watt: Die Leitung der PV bleibt dann in allen Bildern dunkel (an ab 40 W, aus unter 20 W)
  const sunny = useRef(true); sunny.current = sunNow().el >= 0 || (by.pv?.v || 0) >= (sunny.current ? 20 : 40);
  const top = ["pv", "grid", "battery"].map(k => by[k]).filter(Boolean).map(g => ({ ...g, down: (g.v || 0) * g.dir > 0, dark: g.id === "pv" && !sunny.current,
    note: g.id === "pv" ? (st.pv_braked ? `begrenzt auf ${PW(st.targets.pv_limit_total_w)}` : null) : g.id === "battery" ? st.battery_note : null }));
  let low = groups.filter(g => !["pv", "grid", "battery"].includes(g.id));
  if (single) {
    const own = new Set(loads.map(d => d.id)), rest = by.load && by.load.items.filter(x => !own.has(x.id));
    low = [...(by.load ? [{ ...by.load, name: loads.length ? "Haushalt" : "Hausverbrauch", icon: "home", items: rest.some(x => x.dev) ? rest : [],
        v: Math.max(0, by.load.v - sumBy(loads.filter(d => d.kind === "switch" && d.online), d => d.load_power)) }] : []),
      ...loads.map(d => ({ id: d.id, ctl: d, name: d.name, icon: devIcon(d), offline: !d.online, v: d.online ? d.load_power ?? d.values.power ?? 0 : null, items: [{ id: d.id, dev: d, name: d.name }] }))];
  }
  if (!single) low = low.map(n => n.id === "load" && !rail ? { ...n, name: "Haus" } : n);
  low = low.map(n => ({ ...n, down: (n.v || 0) >= 0 }));
  const all = [...top, ...low], max = Math.max(5000, ...all.map(n => Math.abs(n.v || 0)));
  const H = 176, by0 = H / 2, X = (i, n) => w * (i + 0.5) / n, xs = [...top.map((_, i) => X(i, top.length)), ...low.map((_, i) => X(i, low.length))];
  const line = (n, i, list, up) => {
    const x = X(i, list.length), a = Math.abs(n.v || 0), on = flows(a) && !n.dark && !(n.id === "pv" && n.v < 0), b = on ? 3 + 33 * a / max : 2, y0 = up ? 4 : by0 + 7, y1 = up ? by0 - 7 : H - 4;
    const q = Math.max(9, b / 2 + 6), tip = n.down ? y1 : y0, k = n.down ? -1 : 1;                     // Pfeilspitze am Ziel
    return { n, x, b, on, y0, y1, arrow: `M${x - q},${tip + k * 15}H${x + q}L${x},${tip}Z`, s0: n.down ? y0 : tip + 14, s1: n.down ? tip - 14 : y1 };
  };
  const lines = [...top.map((n, i) => line(n, i, top, true)), ...low.map((n, i) => line(n, i, low, false))];
  const sel = all.find(n => n.id === open), items = sel?.items || [], cur = items.length === 1 ? items[0] : items.find(x => x.id === dev);
  const icon = (k) => html`<svg class="bi" viewBox="0 0 24 24" width="34" height="34" aria-hidden="true"><path d=${FLOW_ICON[k]} /></svg>`;
  const pick = (id) => { setOpen(open === id ? null : id); setDev(null); }, still = reduced && !forced;
  const notes = [st.pv_braked && by.pv && `PV begrenzt auf ${PW(st.targets.pv_limit_total_w)}`, by.battery && st.battery_note && `Speicher: ${st.battery_note}`].filter(Boolean);
  const head = (n, up) => {
    const can = n.items.length > 0, txt = html`<span class="bn">${n.name}</span><b>${n.offline ? "offline" : PW(n.v == null ? null : Math.abs(n.v))}</b>
      ${n.soc != null && html`<span class="bs"><span class="meter"><i style=${`width:${Math.max(0, Math.min(100, n.soc))}%`}></i></span>${pct(n.soc)}</span>`}${n.note && html`<span class="bx">${n.note}</span>`}`;
    const inner = up ? [txt, icon(n.icon)] : [icon(n.icon), txt];
    return can ? html`<button type="button" class=${`bh${open === n.id ? " sel" : ""}`} aria-expanded=${open === n.id} title="Messwerte anzeigen" onClick=${() => pick(n.id)}>${inner}</button>` : html`<div class="bh">${inner}</div>`;
  };
  const cols = (n) => `grid-template-columns:repeat(${n},minmax(0,1fr))`;
  const motion = reduced && html`<p class="motion-off"><span>${forced ? "Dieses Gerät meldet „Animationen aus“, die Bewegung läuft trotzdem." : "Das Bild steht still, weil auf diesem Gerät Animationen ausgeschaltet sind. Die Werte sind aktuell."}</span>
      <button class=${forced ? "ghost small" : "small"} onClick=${() => { setForced(!forced); lsSet(FLOW_MOTION_KEY, !forced); }}>${forced ? "Animation anhalten" : "Animation einschalten"}</button></p>`;
  return html`<section class="bus" ref=${box} aria-label="Energiefluss">
    ${motion}
    ${!rail && w > 0 && html`${view === "haus" ? html`<${HousePicture} nodes=${all} w=${w} still=${still} open=${open} pick=${pick} />` : html`<${StreamPicture} top=${top} low=${low} w=${w} still=${still} open=${open} pick=${pick} />`}
      ${notes.length > 0 && html`<p class="pic-note">${notes.map(x => html`<span>${x}</span>`)}</p>`}`}
    ${rail && html`<div class="bus-row top" style=${cols(top.length || 1)}>${top.map(n => html`<div key=${n.id}>${head(n, true)}</div>`)}</div>
    <div class="bus-pic" style=${`height:${H}px`} aria-hidden="true"><svg viewBox=${`0 0 ${w} ${H}`} width=${w} height=${H}>
        ${lines.map(l => html`<g key=${l.n.id}><path class=${`bl${l.on ? " on" : ""}`} d=${`M${l.x},${l.on ? l.s0 : l.y0}V${l.on ? l.s1 : l.y1}`} style=${`stroke-width:${l.b}px`} />${l.on && html`<path class="ba" d=${l.arrow} />`}</g>`)}
        ${xs.length > 0 && html`<rect class="bb" x=${Math.max(0, Math.min(...xs) - 46)} y=${by0 - 7} width=${Math.min(w, Math.max(...xs) + 46) - Math.max(0, Math.min(...xs) - 46)} height="14" />`}</svg>
      <svg class="flow-dots" viewBox=${`0 0 ${w} ${H}`}>${lines.map(l => html`<g key=${l.n.id} class=${l.b > 8 ? "in" : ""}><${FlowDots} x1=${l.x} y1=${l.n.down ? l.y0 : l.y1} x2=${l.x} y2=${l.n.down ? l.y1 : l.y0} color=${l.b > 8 ? "var(--page)" : "var(--live)"}
        speed=${l.on ? 16 + 14 * Math.sqrt(Math.min(1, Math.abs(l.n.v) / 150)) : 0} still=${still} /></g>`)}</svg></div>
    <div class="bus-row" style=${cols(low.length || 1)}>${low.map(n => html`<div key=${n.id}>${head(n, false)}${under && n.ctl && html`<div class="bc"><${LoadControl} d=${n.ctl} admin=${admin} /></div>`}</div>`)}</div>`}
    ${sel && items.length > 0 && html`<div class="bus-det"><div class="row"><strong style="flex:1">${sel.name}</strong><button class="ghost small" onClick=${() => setOpen(null)}>Schließen</button></div>
      ${items.length > 1 && html`<div class="flow-list">${items.map(x => html`<button key=${x.id} class=${`flow-row${cur?.id === x.id ? " sel" : ""}`} disabled=${!x.dev} onClick=${() => setDev(dev === x.id ? null : x.id)}><span class="fn">${x.name}${x.note ? html`<span class="muted small"> ${x.note}</span>` : ""}</span>
        ${x.soc != null && html`<span class="muted">${pct(x.soc)}</span>`}<b>${x.offline ? "offline" : PW(x.v == null ? null : Math.abs(x.v))}</b></button>`)}</div>`}
      ${cur?.dev && html`<${FlowDevice} sel=${cur} />`}</div>`}
    ${!under && loads.length > 0 && html`<div class="bus-ctl">${loads.map(d => html`<div key=${d.id}><div class="row"><strong style="flex:1">${d.name}</strong>${single ? "" : html`<b>${d.online ? PW(d.load_power ?? d.values.power ?? 0) : "offline"}</b>`}</div><${LoadControl} d=${d} admin=${admin} /></div>`)}</div>`}</section>`;
}

// Der Tag als Bild: über der Linie die PV-Erzeugung mit der Prognose dahinter, darunter der Verbrauch im selben Maßstab
function DayArc({ hist, fc, today }) {
  const box = useRef(null), w = useWidth(box), [at, setAt] = useState(null);
  const t0 = +startOf(new Date(), "day") / 1000, t1 = +addUnit(startOf(new Date(), "day"), "day", 1) / 1000, H = w > 700 ? 330 : 290, L = 44;
  const m = useMemo(() => {
    const get = (k) => { const x = hist?.series?.[k]; return x ? thinSeries([{ key: k, t: x.t, v: x.avg }], w, [t0 * 1000, t1 * 1000])[0][0] : { t: [], v: [] }; };
    const pv = get("site:pv"), home = get("site:home"), f = (fc?.enabled ? fc.series : []).filter(x => x.t >= t0 && x.t < t1), F = { t: f.map(x => x.t + 1800), v: f.map(x => x.pv_w) };
    const top = (a) => a.v.reduce((x, v) => Math.max(x, v || 0), 0), up = Math.max(500, top(pv), top(F)), dn = Math.max(500, top(home));
    const k = (H - 26 - 30) / (up + dn), y0 = 26 + up * k, x = (t) => L + (w - L) * (t - t0) / (t1 - t0);
    const area = (a, dir) => { let d = "", run = []; const gap = a.t.length > 2 ? 4 * (a.t[a.t.length - 1] - a.t[0]) / (a.t.length - 1) : 1e9;
      const flush = () => { if (run.length > 1) d += `M${run[0][0]},${y0}` + run.map(p => `L${p[0]},${p[1]}`).join("") + `L${run[run.length - 1][0]},${y0}Z`; run = []; };
      a.t.forEach((t, i) => { if (a.v[i] == null || (i && t - a.t[i - 1] > gap)) flush(); if (a.v[i] != null) run.push([x(t).toFixed(1), (y0 - dir * Math.max(0, a.v[i]) * k).toFixed(1)]); }); flush(); return d; };
    const step = [500, 1000, 2000, 5000, 10000, 20000, 50000].find(q => q * k >= 34) || 100000, ticks = [];
    for (let v = step; v <= up; v += step) ticks.push([v, y0 - v * k]); for (let v = step; v <= dn; v += step) ticks.push([v, y0 + v * k]);
    return { pv, home, F, k, y0, x, ticks, dF: area(F, 1), dP: area(pv, 1), dH: area(home, -1) };
  }, [hist, fc, w, t0]);
  const near = (a, t, tol) => { let b = null; a.t.forEach((x, i) => { if (a.v[i] != null && Math.abs(x - t) <= tol && (b == null || Math.abs(x - t) < Math.abs(a.t[b] - t))) b = i; }); return b == null ? null : a.v[b]; };
  const now = Date.now() / 1000, last = m.pv.v[m.pv.v.length - 1], sun = last > 20 ? [m.x(m.pv.t[m.pv.t.length - 1]), m.y0 - last * m.k] : null;
  const move = (e) => { const r = e.currentTarget.getBoundingClientRect(), t = t0 + (t1 - t0) * (e.clientX - r.left - L) / (r.width - L); setAt(t < t0 || t > t1 ? null : t); };
  const got = today?.site?.pv, on = fc?.enabled && fc.today_kwh != null;
  const read = at == null ? null : [["Erzeugung", near(m.pv, at, 900)], ["Prognose", near(m.F, at, 1800)], ["Verbrauch", near(m.home, at, 900)]].filter(x => x[1] != null);
  return html`<section class="arc"><h2>${got != null ? `Heute bisher ${kWh(got)} von der Sonne` : "Der Tag heute"}${on ? `, erwartet werden noch ${nf1.format(fc.remaining_kwh)} kWh` : ""}</h2>
    <p class="arc-read" aria-live="off">${read ? html`<b>${hm(at)}</b>${read.map(([n, v]) => html`<span>${n} ${PW(v)}</span>`)}` : on ? `Morgen sind ${nf1.format(fc.tomorrow_kwh)} kWh zu erwarten.` : "Mit der Maus oder dem Finger über das Bild fahren zeigt die Werte."}</p>
    <div ref=${box}><svg viewBox=${`0 0 ${w} ${H}`} width=${w} height=${H} role="img" aria-label="PV-Erzeugung, Prognose und Verbrauch über den Tag" onPointerMove=${move} onPointerDown=${move} onPointerLeave=${() => setAt(null)}>
      ${m.ticks.map(([v, y]) => html`<g><path class="ag" d=${`M${L},${y}H${w}`} /><text x=${L - 6} y=${y + 5} text-anchor="end">${nf1.format(v / 1000).replace(",0", "")}</text></g>`)}
      <text x=${L - 6} y=${m.y0 + 5} text-anchor="end">kW</text>
      <path d=${m.dF} fill=${color("pv")} opacity=".32" /><path d=${m.dP} fill=${color("pv")} /><path d=${m.dH} fill=${color("home")} />
      <path class="a0" d=${`M${L},${m.y0}H${w}`} />
      ${[3, 6, 9, 12, 15, 18, 21].map(h => { const d = startOf(new Date(), "day"); d.setHours(h); return html`<text x=${m.x(+d / 1000)} y=${H - 6} text-anchor="middle">${w > 500 ? `${h}:00` : h}</text>`; })}
      <path class="an" d=${`M${m.x(now)},14V${H - 24}`} />${sun && html`<circle class="as" cx=${sun[0]} cy=${sun[1]} r="13" fill=${color("pv")} />`}
      ${at != null && html`<path class="ac" d=${`M${m.x(at)},14V${H - 24}`} />`}</svg></div>
    <div class="legend"><span><i class="key" style=${`background:${color("pv")}`}></i>Erzeugung</span>${m.dF && html`<span><i class="key" style=${`background:${color("pv")};opacity:.4`}></i>Prognose</span>`}<span><i class="key" style=${`background:${color("home")}`}></i>Verbrauch</span></div></section>`;
}

function BusOverview({ st, devs, loads, limits, sensors, admin, hist, fc, today, series }) {
  const s = st.site, home = Math.max(0, s.load_power || 0), imp = Math.max(0, s.grid_power || 0), exp = Math.max(0, -(s.grid_power || 0)), [lines, setLines] = useState(false), [view, setView] = useState(uiPicture);
  const choose = (v) => { uiPicture = v; setView(v); api("/api/auth/design", { method: "PUT", body: { picture: v } }).catch(e => toast(e.message, true)); };
  const lim = (name, v, max) => [name, `${PW(v)} von ${PW(max)}`, max > 0 ? 100 * v / max : v > 100 ? 100 : 0, v > max + Math.max(100, max * 0.02)];
  const facts = [
    s.grid_power != null && st.modes.max_export_w != null && lim("Einspeisegrenze", exp, st.modes.max_export_w),
    s.grid_power != null && st.modes.max_import_w != null && lim("Bezugsgrenze", imp, st.modes.max_import_w),
    s.grid_power != null && home > 50 && ["Autarkie jetzt", `${pct(Math.max(0, 100 - 100 * imp / home))} bei ${PW(home)} Verbrauch`, 100 - 100 * imp / home],
    s.grid_power != null && s.pv_power > 50 && ["Eigenverbrauch jetzt", pct(Math.max(0, 100 - 100 * exp / s.pv_power)), 100 - 100 * exp / s.pv_power],
    today?.kpi.self_sufficiency != null && ["Autarkie heute", `${pct(today.kpi.self_sufficiency)}, Netzbezug ${kWh(today.site.grid_import)}`, today.kpi.self_sufficiency],
    st.tariff?.price_ct != null && ["Strompreis jetzt", `${nf1.format(st.tariff.price_ct)} ct`, null, false, st.tariff.cheap_now ? "günstige Stunde – Netzladen erlaubt" : st.tariff.min_ct != null ? `heute ab ${nf1.format(st.tariff.min_ct)} ct/kWh` : ""],
    ...sensors.map(({ d, m, c }) => [c.label || METRIC[m] || d.raw_meta?.[m]?.label || m, fmtMetric(m, d.values[m] ?? d.raw[m], c.unit ?? d.raw_meta?.[m]?.unit ?? undefined), null, false, d.name]),
  ].filter(Boolean);
  return html`${s.load_power < -50 && html`<div class="alert warn">⚠ Messwerte passen nicht zusammen: ${W(-s.grid_power)} Einspeisung bei ${W(s.inverter_ac_power)} Erzeugung – Erzeuger fehlt oder Vorzeichen des Netzzählers prüfen</div>`}
    <h1 class="sr">Übersicht</h1>
    <div class="pic-pick" role="group" aria-label="Bild wählen">${[["haus", "Haus"], ["strom", "Energiestrom"], ["schiene", "Stromschiene"]].map(([k, n]) => html`<button type="button" key=${k} aria-pressed=${view === k} onClick=${() => choose(k)}>${n}</button>`)}</div>
    <${Busbar} view=${view} st=${st} devs=${devs} loads=${loads} admin=${admin} />
    ${facts.length > 0 && html`<div class="facts">${facts.map(([n, v, p, over, sub]) => html`<div key=${n}><span>${n}</span><b>${v}</b>${p != null && html`<div class=${`meter${over ? " over" : ""}`}><div style=${`width:${Math.max(0, Math.min(100, p))}%`}></div></div>`}${sub && html`<span class="muted small">${sub}</span>`}</div>`)}</div>`}
    ${limits.length > 0 && html`<div class="facts lim">${limits.map(([id, l]) => html`<${LimitRow} key=${id} l=${l} dev=${devs.find(d => d.id === id)} />`)}</div>`}
    <${DayArc} hist=${hist} fc=${fc} today=${today} />
    <details class="arc-more" onToggle=${e => setLines(e.target.open)}><summary>Alle Leistungen als Linien, auch Netz und Speicher</summary>${lines && html`<${LineChart} series=${series} height=${250} range=${[+startOf(new Date(), "day"), +addUnit(startOf(new Date(), "day"), "day", 1)]} />`}</details>`;
}

// Speicher freigegeben, die Speicher-Regelung steht aber auf „Aus“: das EMS gibt nichts vor
const BatteryIdle = ({ names, here }) => names?.length > 0 && html`<div class="alert warn">⚠ <strong>Speicher-Regelung ist aus.</strong> ${names.join(" und ")} ${names.length > 1 ? "sind" : "ist"} für die Regelung freigegeben, ${names.length > 1 ? "bekommen" : "bekommt"} vom EMS aber keine Lade- oder Entladeleistung.${" "}
  ${here ? "Zum Einschalten unten die Betriebsart „Eigenverbrauch optimieren“ wählen. " : html`Einschalten: ${mayRead("control-battery") ? html`<a href="#/control-battery">Regelung → Speicher</a>` : "Regelung → Speicher"}, Betriebsart „Eigenverbrauch optimieren“. `}
  Soll der Speicher sich selbst regeln, beim Gerät unter Bearbeiten den Haken „EMS darf den Speicher steuern“ entfernen.</div>`;

// ====================================================================== Seiten
function Overview({ user }) {
  const [st] = usePoll(() => api("/api/status"), 2000);
  const [today] = usePoll(() => api("/api/energy?group=hour"), 60000);
  const [hist] = usePoll(() => api(`/api/history?keys=site:pv,site:grid,site:battery,site:home&start=${isoLocal(startOf(new Date(), "day"))}`), 60000);
  const [fc] = usePoll(() => api("/api/forecast").catch(() => null), 300000);
  // nur bei neuen Verlaufsdaten neu zeichnen, nicht bei jedem Status – sonst verschwinden angetippte Werte
  const series = useMemo(() => {
    const out = hist ? Object.entries(hist.series).map(([k, v]) => ({ key: k.slice(5), label: METRIC[k.slice(5)], t: v.t, v: v.avg })) : [];
    const fcDay = fc?.enabled ? fc.series.filter(x => x.t < +addUnit(startOf(new Date(), "day"), "day", 1) / 1000) : [];
    if (fcDay.length && out.length) out.push({ key: "pv", label: "PV-Prognose", t: fcDay.map(x => x.t + 1800), v: fcDay.map(x => x.pv_w), dash: [6, 4], span: true });
    return out;
  }, [hist, fc]);
  if (!st) return html`<p class="muted">Lade …</p>`;
  const s = st.site, admin = user.role === "admin";
  const devs = st.devices;
  const loads = devs.filter(d => ["wallbox", "heater", "heatpump", "switch"].includes(d.kind) && d.function !== "monitor");
  const limits = Object.entries(st.flex?.limits || {});
  const sensors = devs.flatMap(d => Object.entries(d.sensors || {}).filter(([, c]) => c.dashboard).map(([m, c]) => ({ d, m, c })));
  const alerts = html`
    ${(st.flow_warnings || []).map(w => html`<div class="alert warn">⚠ ${w} <a href="#/devices">Geräte</a></div>`)}
    <${BatteryIdle} names=${st.battery_idle} />
    ${st.alerts_active?.length > 0 && html`<div class="alert err">⚠ ${st.alerts_active.length} aktive Alarme: ${st.alerts_active.map(a => a.name || a.metric).join(", ")}</div>`}
    ${devs.length > 0 && devs.every(d => d.function === "monitor") && html`<div class="alert">Alle Geräte sind auf „Nur Monitoring“ – die Übersicht bleibt leer, bis geprüfte Geräte in den Energiefluss aufgenommen werden. <a href="#/devices">Geräte</a></div>`}
    ${!s.devices_online && html`<div class="alert">${devs.length ? "Kein Gerät liefert derzeit Werte" : "Noch keine Geräte eingerichtet"} – die Aufzeichnung beginnt, sobald ein Gerät oder die API Werte liefert.${admin && !devs.length ? html` <a href="#/devices">Gerät hinzufügen</a>` : ""}</div>`}
    ${st.island && html`<div class="alert warn">Stromausfall: Inselbetrieb${st.island.length ? ` – ${st.island.join(" und ")} ${st.island.length > 1 ? "versorgen" : "versorgt"} das Haus` : ""}. Das EMS hat PV und Speicher freigegeben, ${st.island_shed ? "Wallboxen und Heizstäbe sind abgeschaltet" : "Überschussladen ist aus"}.</div>`}
    ${s.grid_power == null && !st.island && s.devices_online > 0 && html`<div class="alert warn">Netzleistung unbekannt – ${devs.some(d => d.role === "grid" && d.function !== "monitor") ? html`der Netzzähler antwortet nicht.${st.meter_loss?.pv ? ` PV: ${st.meter_loss.pv}.` : ""}${st.meter_loss?.battery ? ` Speicher: ${st.meter_loss.battery}.` : ""}` : devs.some(d => d.role === "grid") ? html`der Netzzähler ist auf „Nur Monitoring“. <a href="#/assign">Zuordnung</a>` : html`es ist noch kein Zähler als Netzanschlusspunkt eingerichtet. ${admin && html`<a href="#/devices">Gerät hinzufügen</a>`}`}</div>`}
  `;
  const table = html`<div class="card"><h2>Geräte</h2><div class="scroll"><table class="devtab"><thead><tr><th>Gerät</th><th>Typ</th><th class="r">Leistung</th><th>Vorgabe</th><th>Status</th></tr></thead><tbody>
      ${devs.map(d => html`<tr><td>${d.name}${d.model !== d.name && html`<div class="muted small">${d.model?.startsWith(d.vendor) ? d.model : `${d.vendor} ${d.model}`}</div>`}</td><td>${KIND[d.kind] || d.kind}${d.function === "monitor" ? html`<div class="muted small">nur Monitoring</div>` : ""}${d.role ? html`<div class="muted small">${ROLE[d.role]}</div>` : ""}</td>
        <td class="r">${W(d.kind === "meter" ? (d.values.power ?? d.values.grid_power) : d.kind === "hybrid" || d.kind === "inverter" || d.kind === "ems" ? d.values.ac_power ?? d.values.pv_power : d.values.power)}
          ${d.values.battery_soc != null && html`<div class="muted small">SOC ${pct(d.values.battery_soc)}</div>`}</td>
        <td class=${`small${d.setpoints.pv_limit_w == null && d.setpoints.battery_power_w == null && !d.flex?.note ? " none" : ""}`}>${[d.setpoints.pv_limit_w != null && `PV ≤ ${W(d.setpoints.pv_limit_w)}`, d.setpoints.battery_power_w != null && `Speicher ${W(d.setpoints.battery_power_w)}`, d.flex?.note].filter(Boolean).join(" · ") || "–"}</td>
        <td>${d.online ? html`<span class="badge"><i class="dot good"></i>online</span>` : html`<span class="badge" title=${d.error || ""}><i class="dot bad"></i>offline</span>`}</td></tr>`)}
    </tbody></table></div></div>`;
  if (uiDesign === "neu") return html`${alerts}<${BusOverview} ...${{ st, devs, loads, limits, sensors, admin, hist, fc, today, series }} />${table}`;
  return html`${alerts}
    <div class="tiles">
      <div class="tile"><div class="label"><i class="key" style=${`background:${color("pv")}`}></i>PV-Erzeugung</div><div class="value">${W(s.pv_power)}</div>
        <div class="sub">${st.pv_braked ? `begrenzt auf ${W(st.targets.pv_limit_total_w)}` : "unbegrenzt"}</div></div>
      <div class="tile"><div class="label"><i class="key" style=${`background:${color("grid")}`}></i>${s.grid_power != null && s.grid_power < 0 ? "Einspeisung" : "Netzbezug"}</div>
        <div class="value">${W(s.grid_power == null ? null : Math.abs(s.grid_power))}</div><div class="sub">${st.modes.max_export_w != null ? `Einspeisegrenze ${W(st.modes.max_export_w)}` : ""}</div></div>
      <div class="tile"><div class="label"><i class="key" style=${`background:${color("battery")}`}></i>Speicher</div><div class="value">${pct(s.battery_soc)}</div>
        <div class="sub">${s.battery_power == null ? "kein Speicher" : s.battery_power > 20 ? `lädt ${W(s.battery_power)}` : s.battery_power < -20 ? `entlädt ${W(-s.battery_power)}` : "Ruhe"}${st.battery_note ? html`<br/>${st.battery_note}` : ""}</div></div>
      <div class="tile"><div class="label"><i class="key" style=${`background:${color("home")}`}></i>Verbrauch</div><div class="value">${W(s.load_power == null ? null : Math.max(0, s.load_power))}</div>
        <div class="sub">${s.load_power < -50 ? html`<span>⚠ Messwerte passen nicht zusammen: ${W(-s.grid_power)} Einspeisung bei ${W(s.inverter_ac_power)} Erzeugung – Erzeuger fehlt oder Vorzeichen des Netzzählers prüfen</span>` : [s.ev_power != null && `Wallbox ${W(s.ev_power)}`, s.heater_power != null && `Heizung ${W(s.heater_power)}`].filter(Boolean).join(", ").replace(/^./, m => `davon ${m}`)}</div></div>
      ${st.tariff?.price_ct != null && html`<div class="tile"><div class="label">Strompreis jetzt</div><div class="value">${nf1.format(st.tariff.price_ct)} ct</div>
        <div class="sub">${st.tariff.cheap_now ? "günstige Stunde – Netzladen erlaubt" : st.tariff.min_ct != null ? `heute ab ${nf1.format(st.tariff.min_ct)} ct/kWh` : ""}</div></div>`}
      ${fc?.enabled && fc.today_kwh != null && html`<div class="tile"><div class="label"><i class="key" style=${`background:${color("pv")}`}></i>PV-Prognose</div><div class="value">${nf1.format(fc.today_kwh)} kWh</div>
        <div class="sub">heute noch ${nf1.format(fc.remaining_kwh)} kWh · morgen ${nf1.format(fc.tomorrow_kwh)} kWh</div></div>`}
      ${today && today.kpi.self_sufficiency != null && html`<div class="tile"><div class="label">Autarkie heute</div><div class="value">${pct(today.kpi.self_sufficiency)}</div>
        <div class="sub">PV ${kWh(today.site.pv)} · Bezug ${kWh(today.site.grid_import)}</div></div>`}
    </div>
    <div class="grid g2">
      <div class="card"><h2>Energiefluss</h2><${Flow} site=${s} devices=${devs} /></div>
      <div class="card"><h2>Leistung heute</h2><${LineChart} series=${series} height=${250} range=${[+startOf(new Date(), "day"), +addUnit(startOf(new Date(), "day"), "day", 1)]} /></div>
    </div>
    ${loads.length > 0 && html`<h2 style="margin-top:8px">Steuerbare Verbraucher</h2><div class="grid g3" style="margin-bottom:16px">${loads.map(d => html`<${LoadCard} key=${d.id} d=${d} admin=${admin} />`)}</div>`}
    ${limits.length > 0 && html`<div class="card"><h2>Lastmanagement</h2>${limits.map(([id, l]) => html`<${LimitRow} key=${id} l=${l} dev=${devs.find(d => d.id === id)} />`)}</div>`}
    ${sensors.length > 0 && html`<div class="tiles">${sensors.map(({ d, m, c }) => html`<div class="tile"><div class="label">${c.label || METRIC[m] || d.raw_meta?.[m]?.label || m}</div>
      <div class="value">${fmtMetric(m, d.values[m] ?? d.raw[m], c.unit ?? d.raw_meta?.[m]?.unit ?? undefined)}</div><div class="sub">${d.name}</div></div>`)}</div>`}
    ${table}`;
}

const MODES = {
  wallbox: [["off", "Aus"], ["pv", "PV"], ["minpv", "Min+PV"], ["now", "Sofort"]],
  heater: [["off", "Aus"], ["pv", "PV"], ["on", "Ein"]],
  heatpump: [["lock", "Sperre"], ["normal", "Normal"], ["pv", "PV"], ["on", "Anlauf"]],
  switch: [["off", "Aus"], ["pv", "PV"], ["on", "Ein"], ["manual", "Manuell"]],
};
const SG_NAMES = { 1: "Sperre", 2: "Normalbetrieb", 3: "Einschaltempfehlung", 4: "Anlaufbefehl" };
const WB_STATUS = ["kein Fahrzeug", "verbunden", "lädt", "Fehler"];

// Betriebsart und Hinweise eines regelbaren Verbrauchers
function LoadControl({ d, admin }) {
  const [busy, setBusy] = useState(false);
  const [want, setWant] = useState(null);           // gerade gewählt, bis das Gerät den neuen Stand meldet
  const logic = !!d.logic?.active;
  const locked = d.controllable && !d.control_active;
  const cur = logic ? "logic" : d.mode;
  useEffect(() => { if (want && want === cur) setWant(null); }, [cur, want]);
  const mode = want || cur;
  const modes = [...(MODES[d.kind] || []), ...(d.logic ? [["logic", "Logik"]] : [])];
  const setMode = async (m) => {
    if (m === cur) return;
    if (logic && !confirm(`${d.name} wird vom Logik-Baustein „${d.logic.name}“ gesteuert. Diesen Baustein ausschalten und auf „${modes.find(x => x[0] === m)[1]}“ wechseln? Mit „Logik“ lässt er sich hier wieder einschalten.`)) return;
    setBusy(true); setWant(m);
    try { await api(`/api/devices/${d.id}/mode`, { method: "PUT", body: { mode: m, take_over: logic } }); setTimeout(() => setWant(null), 8000); }
    catch (e) { setWant(null); toast(e.message, true); } finally { setBusy(false); }
  };
  const v = d.values;
  return html`<div class="muted small lc-note">
      ${d.kind === "wallbox" && html`${WB_STATUS[v.status] ?? "–"}${v.phases ? ` · ${v.phases}-phasig` : ""}${v.max_current ? ` · ${nf1.format(v.max_current)} A` : ""}${v.vehicle_soc != null ? ` · SOC ${pct(v.vehicle_soc)}` : ""}<br/>`}
      ${d.flex?.vehicle && html`<a href="#/vehicles">🚗 ${d.flex.vehicle}</a><br/>`}
      ${d.kind === "heater" && v.temperature != null && html`Temperatur ${nf1.format(v.temperature)} °C<br/>`}
      ${d.kind === "heatpump" && v.sg_state != null && html`SG-Ready Zustand ${v.sg_state} – ${SG_NAMES[v.sg_state] || "?"}<br/>`}
      ${locked ? html`<span style="color:var(--warning)">Regelung nicht freigegeben – die Betriebsart wirkt erst nach der Freigabe (<a href="#/devices">Geräte → Regelung freigeben</a>)</span>`
        : html`${logic && html`<a href="#/control-logic">Gesteuert von Logik: ${d.logic.name}</a><br/>`}${d.flex?.note || ""}`}</div>
    ${MODES[d.kind] && html`<div class="seg" role="group" aria-label="Betriebsart">${modes.map(([m, l]) => html`<button class=${m === mode ? "on" : ""} aria-pressed=${m === mode} disabled=${!admin || busy} onClick=${() => setMode(m)}>${l}</button>`)}</div>`}`;
}

function LoadCard({ d, admin }) {
  return html`<div class="card" style="margin:0">
    <div class="row" style="justify-content:space-between"><strong>${d.name}</strong>${d.online ? html`<span class="badge"><i class="dot good"></i>${KIND[d.kind]}</span>` : html`<span class="badge"><i class="dot bad"></i>offline</span>`}</div>
    <div style="font-size:1.6rem;font-weight:600;margin:6px 0">${W(d.values.power ?? 0)}</div>
    <${LoadControl} d=${d} admin=${admin} /></div>`;
}

const hm = (ts) => ts ? new Date(ts * 1000).toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" }) : "";
function LimitDaily({ l }) {
  const [rows, setRows] = useState(null);
  const load = async () => { try { const k = l.today.keys;
      const [c, p] = await Promise.all([l.limit_a ? api(`/api/history/daily?key=${encodeURIComponent(k.current)}&days=31`) : [], api(`/api/history/daily?key=${encodeURIComponent(k.power)}&days=31`)]);
      const by = {}; c.forEach(r => (by[r.date] = { ...by[r.date], date: r.date, c: r })); p.forEach(r => (by[r.date] = { ...by[r.date], date: r.date, p: r }));
      setRows(Object.values(by).sort((a, b) => b.date.localeCompare(a.date))); } catch (e) { toast(e.message, true); } };
  const A = (x) => x == null ? "–" : `${nf1.format(x)} A`;
  return html`<details onToggle=${e => e.target.open && !rows && load()} style="margin-top:6px"><summary class="small">Tageswerte (Min/Max, 31 Tage)</summary>
    ${!rows ? html`<p class="muted small">Lade …</p>` : !rows.length ? html`<p class="muted small">Noch keine Aufzeichnung.</p>` : html`<div class="scroll"><table class="small"><thead><tr><th>Tag</th>
      ${l.limit_a && html`<th class="r">Strom min</th><th class="r">Strom max</th>`}<th class="r">Leistung min</th><th class="r">Leistung max</th></tr></thead><tbody>
      ${rows.map(r => html`<tr><td>${fmtDate(r.date)}</td>
        ${l.limit_a && html`<td class="r num">${A(r.c?.min)}</td><td class="r num" style=${r.c && r.c.max > l.limit_a ? "color:var(--critical-text)" : ""}>${A(r.c?.max)}${r.c ? html` <span class="muted">${hm(r.c.max_ts)}</span>` : ""}</td>`}
        <td class="r num">${W(r.p?.min)}</td><td class="r num" style=${r.p && l.limit_w && r.p.max > l.limit_w ? "color:var(--critical-text)" : ""}>${W(r.p?.max)}${r.p ? html` <span class="muted">${hm(r.p.max_ts)}</span>` : ""}</td></tr>`)}</tbody></table></div>
      <p class="muted small">Min/Max aus den einzelnen Messungen (Regelzyklus); Uhrzeit = 5-Minuten-Intervall des Höchstwerts. Verlauf: Verlauf → ${l.name}.</p>`}</details>`;
}

function LimitRow({ l, dev }) {
  if (l.state === "offline") return html`<p>${l.name}: <span class="muted">Zähler offline – keine Lastbegrenzung möglich</span></p>`;
  const rows = [];
  const t = l.today || {};
  if (l.limit_w) rows.push(["Leistung", l.power, l.limit_w, W, t.power]);
  if (l.limit_a && dev) { const i = Math.max(...[1, 2, 3].map(k => dev.values[`current_l${k}`] ?? 0)); rows.push(["Strom (höchste Phase)", i, l.limit_a, (x) => `${nf1.format(x)} A`, t.current]); }
  return html`<div style="margin-bottom:12px"><div class="row" style="justify-content:space-between"><strong>${l.name}</strong>
    ${l.limiting ? html`<span class="badge"><i class="dot warn"></i>begrenzt Verbraucher</span>` : html`<span class="badge"><i class="dot good"></i>innerhalb der Grenze</span>`}</div>
    ${rows.map(([n, v, lim, f, ex]) => html`<div class="small muted" style="margin-top:6px">${n}: ${f(v)} von ${f(lim)}</div>
      <div class=${`meter ${v > lim ? "over" : ""}`} role="meter" aria-valuenow=${v} aria-valuemax=${lim}><div style=${`width:${Math.min(100, Math.max(0, 100 * v / lim))}%`}></div></div>
      <div class="small muted" style="margin-top:3px">Heute: ${ex ? html`min ${f(ex.min)} <span aria-hidden="true">·</span> max <strong style=${ex.max > lim ? "color:var(--critical-text)" : ""}>${f(ex.max)}</strong> um ${hm(ex.max_ts)}` : "noch keine Aufzeichnung"}</div>`)}
    ${t.keys && html`<${LimitDaily} l=${l} />`}</div>`;
}

// ---------------------------------------------------------------- historische Daten importieren (z. B. Fronius Solar.web)
function HistoryImport({ onDone }) {
  const [pv, setPv] = useState(null);          // Vorschau
  const [cols, setCols] = useState([]);
  const [comm, setComm] = useState({});        // Spalte → { community, new }
  const [opt, setOpt] = useState({ replace: false, end_stamp: false, community_overwrite: false, grid_included: true });
  const [busy, setBusy] = useState("");
  const [list, reload] = usePoll(() => api("/api/history/imports"), 0);
  const pick = async (e) => {
    const f = e.target.files?.[0]; e.target.value = "";
    if (!f) return;
    setBusy("lesen");
    try {
      const r = await fetch("/api/history/import/preview", { method: "POST", body: f, credentials: "same-origin",
        headers: { "X-Requested-With": "ems", "Content-Type": "application/octet-stream", "X-Filename": encodeURIComponent(f.name).slice(0, 200) } });
      const j = await r.json(); if (!r.ok) throw new Error(j.detail || r.statusText);
      setPv(j); setCols(j.columns.map(c => ({ index: c.index, key: c.key || "", unit: c.unit })));
      // Anteile der Energiegemeinschaften: bekannte Gemeinschafts-ID → Gemeinschaft vorschlagen
      const pre = {};
      j.columns.filter(c => c.community_id).forEach(c => { const m = (j.communities || []).find(x => (x.meter_ids || []).includes(c.community_id)); pre[c.index] = { community: m ? m.name : "", new: false }; });
      setComm(pre);
    } catch (err) { toast(err.message, true); } finally { setBusy(""); }
  };
  const run = async () => {
    setBusy("import");
    try {
      const communities = Object.entries(comm).filter(([, v]) => v.community.trim()).map(([index, v]) => ({ index: Number(index), community: v.community.trim(), new: v.new }));
      const r = await api("/api/history/import", { method: "POST", body: { token: pv.token, columns: cols.filter(c => c.key), communities, ...opt } });
      const cs = r.communities, ts = r.tariffs;
      toast(["Importiert", energyUsed.length && `${r.energy} Stundenwerte${r.skipped ? `, ${r.skipped} schon vorhanden und beibehalten (${impKeys(r.skipped_keys)})` : ""}`,
        ts && `Tarife: ${ts.import} Bezug, ${ts.export} Einspeisung${ts.replaced ? ` (${ts.replaced} vom letzten Import ersetzt)` : ""}`,
        cs && `Gemeinschaften: ${cs.months} Monate neu, ${cs.updated} aktualisiert${cs.skipped ? `, ${cs.skipped} aus Portal/Abrechnung beibehalten` : ""}`].filter(Boolean).join(" · ").replace(" · ", ": "));
      setPv(null); reload(); onDone && onDone();
    } catch (err) { toast(err.message, true); } finally { setBusy(""); }
  };
  const undo = async (i) => { if (!confirm(`Import „${i.name}“ rückgängig machen? Die importierten Werte werden gelöscht.`)) return;
    try { await api(`/api/history/imports/${i.id}`, { method: "DELETE" }); toast("Import entfernt"); reload(); onDone && onDone(); } catch (err) { toast(err.message, true); } };
  const ivl = (s) => s >= 27 * 86400 ? "Monatswerte" : s >= 86400 ? "Tageswerte" : s >= 3600 ? `${Math.round(s / 3600)}-Stunden-Werte` : `${Math.round(s / 60)}-Minuten-Werte`;
  const used = cols.filter(c => c.key).map(c => c.key);
  const isPrice = (k) => (pv?.price_keys || []).includes(k);
  const isDev = (k) => !!pv?.device_keys?.[k];
  const isCounter = (u) => (pv?.counter_units || []).includes(u);
  const energyUsed = used.filter(k => !isPrice(k));
  const dup = used.length !== new Set(used).size;
  const setKey = (i, key) => setCols(cols.map((x, j) => j !== i ? x : { ...x, key,
    unit: isCounter(x.unit) && (isDev(key) || !key) ? x.unit : isDev(key) && isCounter(pv.columns[i].unit) ? pv.columns[i].unit : isCounter(x.unit) && !isPrice(key) ? x.unit.replace("-Stand", "") : isPrice(key) === (pv.price_units || []).includes(x.unit) ? x.unit : isPrice(key) ? "ct/kWh" : "kWh" }));
  const shareCols = (pv?.columns || []).filter(c => c.community_id);
  const commUsed = Object.values(comm).filter(v => v.community.trim()).length;
  return html`<div class="card"><h2>Dateien (Fronius Solar.web, Smart-Meter-Export des Netzbetreibers)</h2>
    <p class="small">In Solar.web unter <strong>Analyse</strong> den Zeitraum wählen und <strong>Daten exportieren</strong> (Excel oder CSV) – am besten mit 5-Minuten-Werten (Tagesansicht bzw. „Detail“), dann stimmen auch Stundenkosten, Nieder-Arbeitspreis und die höchste Viertelstunde für die Netzentgelte. Tages- oder Monatswerte gehen auch; sie werden auf die Stunden verteilt. Ebenso der Viertelstunden-Export aus dem Smart-Meter-Portal des Netzbetreibers (Zählpunkt; Von; Bis; Wert) – je Zählpunkt bzw. Messreihe eine Spalte. Bei Daten mit Energiegemeinschaft (OBIS-Kennzahlen G.01, P.01, G.03) wird der Gesamtwert automatisch gebildet und vorgeschlagen.</p>
    <label class="btn"><input type="file" accept=".csv,.txt,.xlsx" style="display:none" onChange=${pick} />${busy === "lesen" ? "Lese …" : "Datei wählen …"}</label>
    ${pv && html`<div style="margin-top:10px">
      <p class="small"><strong>${pv.name}</strong>: ${pv.rows} Zeilen, ${(pv.intervals?.length > 1 ? pv.intervals : [pv.interval_s]).map(ivl).join(" und ")}, ${pv.start.replace("T", " ")} bis ${pv.end.replace("T", " ")}${pv.own_hours ? html` · <strong>${pv.own_hours} Stunden</strong> hat das EMS schon selbst gemessen` : ""}</p>
      <div class="scroll"><table><thead><tr><th>Spalte in der Datei</th><th>Beispiel</th><th>Summe</th><th>Übernehmen als</th><th>Einheit</th></tr></thead><tbody>
        ${pv.columns.map((c, i) => html`<tr><td>${c.derived ? html`<strong>${c.name}</strong> <span class="badge">berechnet</span>` : c.name}</td><td class="small muted">${c.sample.map(v => nf1.format(v)).join(" · ")}</td><td class="r small">${isPrice(cols[i].key) || isCounter(cols[i].unit) ? "–" : nf1.format(c.sum)}</td>
          <td><select aria-label=${`Zuordnung ${c.name}`} value=${cols[i].key} onChange=${e => setKey(i, e.target.value)}><option value="">– nicht übernehmen –</option>${Object.entries(pv.keys).map(([k, n]) => html`<option value=${k}>${n}</option>`)}${Object.keys(pv.device_keys || {}).length > 0 && html`<optgroup label="Verbrauch eines Geräts">${Object.entries(pv.device_keys).map(([k, n]) => html`<option value=${k}>${n}</option>`)}</optgroup>`}</select></td>
          <td><select aria-label=${`Einheit ${c.name}`} value=${cols[i].unit} onChange=${e => setCols(cols.map((x, j) => j === i ? { ...x, unit: e.target.value } : x))}>${(isPrice(cols[i].key) ? pv.price_units || [] : isDev(cols[i].key) || isCounter(cols[i].unit) ? [...pv.units, ...pv.counter_units] : pv.units).map(u => html`<option value=${u}>${isCounter(u) ? `${u.replace("-Stand", "")} (Zählerstand)` : isPrice(cols[i].key) ? `${u} (Preis)` : u === "W" || u === "kW" ? `${u} (Leistung)` : `${u} (Energie)`}</option>`)}</select></td></tr>`)}
      </tbody></table></div>
      ${pv.columns.some(c => isCounter(c.unit)) && html`<p class="muted small">Zählerstand erkannt: unter „Verbrauch eines Geräts“ das passende Gerät wählen, der Verbrauch je Stunde wird aus dem Zuwachs berechnet.${Object.keys(pv.device_keys || {}).length ? "" : " Dafür das Gerät zuerst unter Geräte anlegen."}</p>`}
      ${dup && html`<div class="alert warn">Jede Größe nur einer Spalte zuordnen.</div>`}
      ${pv.columns.some(c => c.derived) && html`<p class="muted small">„berechnet“: gesamte Menge laut Zähler; vor dem Beitritt zu einer Energiegemeinschaft bzw. wo die Gesamtreihe fehlt, aus „ins Netz“ + Anteile der Gemeinschaften. Die Einzelreihen nicht zusätzlich übernehmen, sonst zählt die Energie doppelt.</p>`}
      ${used.some(isPrice) && html`<p class="muted small">Preisspalten (brutto, je kWh) werden als Tarife eingetragen – je Zeitraum mit gleichem Preis ein manueller Tarif unter Wirtschaftlichkeit → Strompreise & Tarife bzw. Einspeisevergütung, Bezeichnung „Import: Dateiname“. Ein erneuter Import derselben Datei ersetzt diese Tarife; „Rückgängig“ entfernt nur die Energiewerte, die Tarife bleiben. Leere Zellen = kein Preis.</p>`}
      ${used.includes("price_import") && html`<label class="check"><input type="checkbox" checked=${opt.grid_included} onChange=${e => setOpt({ ...opt, grid_included: e.target.checked })} /><span>Bezugspreise sind Gesamtpreise mit Netzentgelten und Abgaben <span class="muted small">– wie auf der Stromrechnung je kWh; dann wird die Netzentgelt-Ersparnis nicht doppelt gezählt. Abhaken, wenn die Spalte nur den Energiepreis enthält.</span></span></label>`}
      ${!used.includes("home") && used.includes("pv") && html`<p class="muted small">Ohne Verbrauchsspalte wird der Verbrauch aus PV + Bezug − Einspeisung (± Speicher) berechnet.</p>`}
      <label class="check"><input type="checkbox" checked=${opt.replace} onChange=${e => setOpt({ ...opt, replace: e.target.checked })} /><span>Auch Stunden überschreiben, die das EMS selbst gemessen hat <span class="muted small">– sonst nur Lücken füllen</span></span></label>
      ${!pv.has_end && html`<label class="check"><input type="checkbox" checked=${opt.end_stamp} onChange=${e => setOpt({ ...opt, end_stamp: e.target.checked })} /><span>Zeitstempel ist das Ende des Intervalls</span></label>`}
      ${shareCols.length > 0 && html`<h3 style="margin-top:14px">Energiegemeinschaften</h3>
        <p class="small muted" style="margin-top:0">Die Anteile je Gemeinschaft als Monatswerte (kWh) in Wirtschaftlichkeit → Energiegemeinschaften eintragen. Die Gemeinschafts-ID wird gespeichert und beim nächsten Import wieder erkannt.</p>
        <div class="scroll"><table><thead><tr><th>Gemeinschafts-ID</th><th>Richtung</th><th class="r">Summe</th><th>Eintragen bei</th></tr></thead><tbody>
          ${shareCols.map(c => { const v = comm[c.index] || { community: "", new: false }; const set1 = (x) => setComm({ ...comm, [c.index]: { ...v, ...x } });
            return html`<tr><td class="small">${c.community_id}</td><td>${c.direction === "export" ? "Einspeisung an" : "Bezug aus"} der Gemeinschaft</td><td class="r small" style="white-space:nowrap">${nf1.format(c.sum)} kWh</td>
              <td><select aria-label=${`Gemeinschaft für ${c.community_id}`} value=${v.new ? "#new" : v.community} onChange=${e => e.target.value === "#new" ? set1({ new: true, community: `Gemeinschaft …${c.community_id.slice(-6)}` }) : set1({ new: false, community: e.target.value })}>
                <option value="">– nicht eintragen –</option>${(pv.communities || []).map(x => html`<option value=${x.name}>${x.name}</option>`)}<option value="#new">+ neue Gemeinschaft …</option></select>
                ${v.new && html`<input aria-label="Name der neuen Gemeinschaft" style="margin-left:6px" value=${v.community} onInput=${e => set1({ community: e.target.value })} />`}</td></tr>`; })}
        </tbody></table></div>
        <label class="check"><input type="checkbox" checked=${opt.community_overwrite} onChange=${e => setOpt({ ...opt, community_overwrite: e.target.checked })} /><span>Auch Monate überschreiben, die aus dem Portal, einer Abrechnung oder von Hand stammen <span class="muted small">– nur die kWh, Beträge bleiben</span></span></label>`}
      <div class="row"><button class="primary" disabled=${(!used.length && !commUsed) || dup || !!busy} onClick=${run}>${busy === "import" ? "Importiere …" : "Importieren"}</button><button class="ghost" onClick=${() => setPv(null)}>Abbrechen</button></div></div>`}
    ${list?.length > 0 && html`<h3 style="margin-top:14px">Bisherige Importe</h3><div class="scroll"><table><thead><tr><th>Datei</th><th>Zeitraum</th><th class="r" title="je Stunde und Größe (PV, Verbrauch, Einspeisung, Bezug …) ein Wert">Stundenwerte</th><th></th></tr></thead><tbody>
      ${list.map(i => html`<tr><td>${i.name}<div class="muted small">${new Date(i.ts * 1000).toLocaleString("de-DE")}</div></td><td class="small">${(i.start || "").slice(0, 10)} – ${(i.end || "").slice(0, 10)}</td><td class="r">${i.energy}${i.skipped ? html`<div class="muted small" title=${i.skipped_keys ? `schon vorhanden und beibehalten: ${impKeys(i.skipped_keys)}` : "schon vorhanden (EMS-Messung oder früherer Import) und beibehalten"}>${i.skipped} schon vorhanden</div>` : ""}
          ${i.written && html`<div class="muted small">${impKeys(i.written)}</div>`}</td>
        <td class="r"><button class="ghost small" onClick=${() => undo(i)}>Rückgängig</button></td></tr>`)}</tbody></table></div>`}
  </div>`;
}

// InfluxDB 2.x (z. B. ioBroker-Adapter „influxdb“): Datenpunkte zuordnen und Verlauf/Energie rückwirkend übernehmen
const INFLUX_GUESS = [   // [Muster im Datenpunkt, Rolle, Einheit, umkehren] – Fronius powerflow: P_Akku + = entladen, P_Load − = Verbrauch
  [/p_grid|grid.?power|netz.?leistung/i, "grid", "W", false], [/p_pv|pv.?power|pv.?leistung/i, "pv", "W", false],
  [/p_akku|battery.?power|batterie.?leistung|speicher.?leistung/i, "battery", "W", true], [/p_load|load.?power|verbrauch.?leistung/i, "home", "W", true],
  [/\bsoc\b|state.?of.?charge|ladestand/i, "soc", "%", false],
  [/e_total|energy.?total|pv.?ertrag/i, "pv_total", "Wh", false]];
function InfluxConn({ c, onSaved, onDelete }) {
  const [f, setF] = useState({ id: c.id, name: c.name || "", url: c.url || "", org: c.org || "", token: "" });
  const [busy, setBusy] = useState(false);
  const save = async () => { setBusy(true);
    try { const r = await api("/api/history/influx/connections", { method: "PUT", body: f }); setF({ ...f, id: r.saved, token: "" });
      const cc = r.config.connections.find(x => x.id === r.saved); toast(`Verbunden – ${cc?.buckets ?? 0} Buckets`); onSaved(r); }
    catch (err) { toast(err.message, true); } finally { setBusy(false); } };
  const inp = (k, label, attrs = {}) => html`<label class="small" style="display:flex;flex-direction:column;gap:2px">${label}<input aria-label=${label} value=${f[k]} onInput=${e => setF({ ...f, [k]: e.target.value })} ...${attrs} /></label>`;
  return html`<div class="card rw" style="padding:10px;margin:8px 0"><div class="row" style="gap:10px;flex-wrap:wrap;align-items:flex-end">
    ${inp("name", "Name", { placeholder: "z. B. ioBroker", style: "width:9em" })}
    ${inp("url", "Adresse", { placeholder: "http://192.0.2.10:8086", style: "min-width:15em" })}
    ${inp("org", "Organisation", { style: "width:9em" })}
    ${inp("token", "Token", { type: "password", autocomplete: "off", placeholder: c.token_set ? "gespeichert – leer lassen" : "" })}
    <button class="primary" disabled=${busy || !f.url || !f.org || (!f.token && !c.token_set)} onClick=${save}>${busy ? "Verbinde …" : "Verbinden und speichern"}</button>
    ${c.id && html`<button class="ghost small" title="Verbindung löschen" onClick=${() => confirm(`Verbindung „${c.name}“ samt ihrer Zuordnungen löschen? Bereits importierte Werte bleiben.`) && onDelete(c.id)}>✕</button>`}
  </div></div>`;
}

function InfluxImport({ onDone }) {
  const [st, setSt] = useState(null);
  const [mapping, setMapping] = useState(null);
  const [newConn, setNewConn] = useState(false);
  const [buckets, setBuckets] = useState({});        // Verbindung → Buckets
  const [meas, setMeas] = useState({});              // "Verbindung|Bucket" → Datenpunkte
  const [info, setInfo] = useState({});
  const [browse, setBrowse] = useState({ conn: "", bucket: "" });
  const [range, setRange] = useState({ start: "", end: isoToday(), replace: false });
  const [busy, setBusy] = useState("");
  const load = async () => { try { const r = await api("/api/history/influx"); setSt(r); return r; } catch (err) { toast(err.message, true); } };
  useEffect(() => { load().then(r => r && setMapping(r.config.mapping)); }, []);
  const running = st?.job?.running;
  useEffect(() => { if (!running) return; const t = setInterval(async () => { const r = await load(); if (r && !r.job.running) { clearInterval(t);
    r.job.error ? toast(r.job.error, true) : (toast(`InfluxDB importiert: ${r.job.result.energy} Stundenwerte, ${nf0.format(r.job.result.series)} Verlaufswerte`), onDone && onDone()); } }, 1500);
    return () => clearInterval(t); }, [running]);
  const getBuckets = async (conn) => { if (!conn || buckets[conn]) return;
    try { const l = await api(`/api/history/influx/buckets?conn=${encodeURIComponent(conn)}`); setBuckets(o => ({ ...o, [conn]: l })); } catch (err) { toast(err.message, true); } };
  const getMeas = async (conn, bucket) => { const k = `${conn}|${bucket}`; if (!conn || !bucket || meas[k]) return meas[k];
    try { const l = await api(`/api/history/influx/measurements?conn=${encodeURIComponent(conn)}&bucket=${encodeURIComponent(bucket)}`); setMeas(o => ({ ...o, [k]: l })); return l; } catch (err) { toast(err.message, true); } };
  useEffect(() => { (mapping || []).forEach(m => { getBuckets(m.conn); getMeas(m.conn, m.bucket); }); }, [mapping?.length]);
  if (!st || !mapping) return null;
  const roles = st.roles, cfg = st.config, conns = cfg.connections;
  const connName = (id) => conns.find(c => c.id === id)?.name || "?";
  const onConn = (r) => { setSt(r); setNewConn(false); setBuckets(o => { const n = { ...o }; delete n[r.saved]; return n; }); getBuckets(r.saved); };
  const delConn = async (id) => { try { const r = await api(`/api/history/influx/connections/${encodeURIComponent(id)}`, { method: "DELETE" }); setSt(r); setMapping(r.config.mapping); } catch (err) { toast(err.message, true); } };
  const saveMap = async () => { setBusy("zuordnen"); try { const r = await api("/api/history/influx/mapping", { method: "PUT", body: { mapping } });
    setSt(r); setMapping(r.config.mapping); toast("Zuordnung gespeichert"); } catch (err) { toast(err.message, true); } finally { setBusy(""); } };
  const setRow = (i, patch) => setMapping(mapping.map((x, j) => j === i ? { ...x, ...patch } : x));
  const probe = async (m) => { if (!m.measurement || !m.bucket) return; const k = `${m.conn}|${m.bucket}|${m.measurement}`;
    try { const r = await api(`/api/history/influx/info?conn=${encodeURIComponent(m.conn)}&bucket=${encodeURIComponent(m.bucket)}&measurement=${encodeURIComponent(m.measurement)}`);
      setInfo(o => ({ ...o, [k]: r }));
      if (r.first) setRange(x => { const d = new Date(r.first * 1000 - new Date(r.first * 1000).getTimezoneOffset() * 60000).toISOString().slice(0, 10);
        return !x.start || d < x.start ? { ...x, start: d } : x; }); } catch (err) { toast(err.message, true); } };
  const suggest = async () => { const { conn, bucket } = browse; const list = await getMeas(conn, bucket) || [];
    const have = new Set(mapping.map(x => `${x.conn}|${x.bucket}|${x.measurement}`)), add = [];
    for (const m of list) { if (have.has(`${conn}|${bucket}|${m}`)) continue; const g = INFLUX_GUESS.find(([re]) => re.test(m));
      if (g && !mapping.some(x => x.role === g[1]) && !add.some(x => x.role === g[1])) add.push({ conn, bucket, measurement: m, role: g[1], unit: g[2], invert: g[3] }); }
    if (!add.length) toast("Keine passenden Datenpunkte erkannt – bitte von Hand zuordnen", true);
    setMapping([...mapping, ...add]); add.forEach(probe); };
  const run = async () => { setBusy("start"); try { setSt(await api("/api/history/influx/run", { method: "POST", body: range })); } catch (err) { toast(err.message, true); } finally { setBusy(""); } };
  const dirtyMap = JSON.stringify(mapping) !== JSON.stringify(cfg.mapping);
  const incomplete = mapping.some(m => !m.conn || !m.bucket || !m.measurement);
  const fmt = (t) => t ? new Date(t * 1000).toLocaleDateString("de-DE") : "–";
  const job = st.job || {};
  const bsel = (conn, value, onChange, label) => html`<select aria-label=${label} style="width:auto;min-width:9em" value=${value} onFocus=${() => getBuckets(conn)} onChange=${onChange}>
    <option value="">– Bucket –</option>${[...new Set([...(buckets[conn] || []), ...(value ? [value] : [])])].map(b => html`<option value=${b}>${b}</option>`)}</select>`;
  const csel = (value, onChange, label) => html`<select aria-label=${label} style="width:auto;min-width:9em" value=${value} onChange=${onChange}><option value="">– Verbindung –</option>${conns.map(c => html`<option value=${c.id}>${c.name}</option>`)}</select>`;
  return html`<div class="card"><h2>InfluxDB 2.x (z. B. ioBroker)</h2>
    <p class="small">Das EMS fragt Ihre InfluxDB-Server direkt im Heimnetz ab – auch mehrere Server und beliebig viele Buckets. Je Server wird ein <strong>Token mit Leserecht</strong> benötigt (InfluxDB-Oberfläche → Load Data → API Tokens → Read; für mehrere Buckets einen Token mit Leserecht auf alle). ioBroker legt je Datenpunkt eine Measurement mit der Objekt-ID an, z. B. <code>fronius.0.powerflow.P_Grid</code>.</p>
    <h3>Verbindungen</h3>
    ${conns.map(c => html`<${InfluxConn} key=${c.id} c=${c} onSaved=${onConn} onDelete=${delConn} />`)}
    ${(newConn || !conns.length) ? html`<${InfluxConn} key=${"neu" + conns.length} c=${{}} onSaved=${onConn} onDelete=${() => {}} />`
      : html`<button class="small" onClick=${() => setNewConn(true)}>+ Verbindung</button>`}
    ${conns.length > 0 && html`<h3 style="margin-top:14px">Datenpunkte zuordnen</h3>
      <p class="muted small" style="margin-top:0">Leistungen werden als 5-Minuten-Mittel für den Verlauf übernommen und zu Stundenenergie summiert; Zählerstände (kWh) sind für die Energie genauer und haben Vorrang. Vorzeichen wie im EMS: Netz + Bezug, Speicher + laden – sonst „umkehren“. Mehrere Datenpunkte mit derselben Rolle (z. B. zwei Wechselrichter, auch aus verschiedenen Buckets) werden addiert. Ohne Verbrauch wird er aus Netz + PV − Speicher berechnet.</p>
      <div class="row" style="gap:8px;margin-bottom:6px;flex-wrap:wrap;align-items:center"><span class="small">Vorschläge aus</span>
        ${csel(browse.conn, e => { setBrowse({ conn: e.target.value, bucket: "" }); getBuckets(e.target.value); }, "Verbindung für Vorschläge")}
        ${browse.conn && bsel(browse.conn, browse.bucket, e => { setBrowse({ ...browse, bucket: e.target.value }); getMeas(browse.conn, e.target.value); }, "Bucket für Vorschläge")}
        <button class="small" disabled=${!browse.conn || !browse.bucket} onClick=${suggest}>Vorschläge (Fronius, SOC …)</button>
        ${browse.bucket && meas[`${browse.conn}|${browse.bucket}`] && html`<span class="muted small">${meas[`${browse.conn}|${browse.bucket}`].length} Datenpunkte im Bucket</span>`}</div>
      <div class="scroll"><table><thead><tr><th>Verbindung</th><th>Bucket</th><th>Datenpunkt (Measurement)</th><th>Rolle</th><th>Einheit</th><th>umkehren</th><th>Daten</th><th></th></tr></thead><tbody>
        ${mapping.map((m, i) => { const k = `${m.conn}|${m.bucket}`, inf = info[`${k}|${m.measurement}`]; return html`<tr>
          <td>${csel(m.conn, e => { setRow(i, { conn: e.target.value, bucket: "" }); getBuckets(e.target.value); }, "Verbindung")}</td>
          <td>${m.conn ? bsel(m.conn, m.bucket, e => { setRow(i, { bucket: e.target.value }); getMeas(m.conn, e.target.value); }, "Bucket") : ""}</td>
          <td><input aria-label="Datenpunkt" list=${`influx-meas-${i}`} style="min-width:16em" value=${m.measurement} onFocus=${() => getMeas(m.conn, m.bucket)}
            onInput=${e => setRow(i, { measurement: e.target.value })} onChange=${e => probe({ ...m, measurement: e.target.value })} />
            <datalist id=${`influx-meas-${i}`}>${(meas[k] || []).map(x => html`<option value=${x} />`)}</datalist></td>
          <td><select aria-label="Rolle" style="width:auto;min-width:15em" value=${m.role} onChange=${e => setRow(i, { role: e.target.value, unit: roles[e.target.value].units[0] })}>${Object.entries(roles).map(([r, x]) => html`<option value=${r}>${x.name}</option>`)}</select></td>
          <td><select aria-label="Einheit" style="width:auto;min-width:5em" value=${m.unit} onChange=${e => setRow(i, { unit: e.target.value })}>${roles[m.role].units.map(u => html`<option value=${u}>${u}</option>`)}</select></td>
          <td><input type="checkbox" aria-label="Vorzeichen umkehren" checked=${!!m.invert} disabled=${roles[m.role].kind !== "power"} onChange=${e => setRow(i, { invert: e.target.checked })} /></td>
          <td class="small muted">${inf ? html`${fmt(inf.first)} – ${fmt(inf.last)}${inf.last_value != null ? ` · zuletzt ${inf.last_value}` : ""}` : html`<button class="ghost small" disabled=${!m.measurement || !m.bucket} onClick=${() => probe(m)}>prüfen</button>`}</td>
          <td><button class="ghost small" title="Zeile löschen" onClick=${() => setMapping(mapping.filter((_, j) => j !== i))}>✕</button></td></tr>`; })}
      </tbody></table></div>
      <div class="row" style="gap:8px;margin:6px 0"><button class="small" onClick=${() => { const last = mapping[mapping.length - 1];
          setMapping([...mapping, { conn: last?.conn || browse.conn || conns[0].id, bucket: last?.bucket || browse.bucket || "", measurement: "", role: "grid", unit: "W", invert: false }]); }}>+ Datenpunkt</button>
        <button class="primary small" disabled=${!dirtyMap || incomplete || !!busy} onClick=${saveMap}>Zuordnung speichern</button>
        ${incomplete && html`<span class="muted small">Je Zeile Verbindung, Bucket und Datenpunkt wählen.</span>`}</div>
      ${cfg.mapping.length > 0 && html`<h3 style="margin-top:14px">Importieren</h3>
        <p class="muted small" style="margin-top:0">Quellen: ${[...new Set(cfg.mapping.map(m => `${connName(m.conn)} / ${m.bucket}`))].join(" · ")}</p>
        <div class="row" style="gap:10px;flex-wrap:wrap;align-items:flex-end">
        <label class="small" style="display:flex;flex-direction:column;gap:2px">von<input type="date" aria-label="Import von" value=${range.start} onInput=${e => setRange({ ...range, start: e.target.value })} /></label>
        <label class="small" style="display:flex;flex-direction:column;gap:2px">bis<input type="date" aria-label="Import bis" value=${range.end} onInput=${e => setRange({ ...range, end: e.target.value })} /></label>
        <button class="primary" disabled=${!range.start || !range.end || running || dirtyMap || !!busy} onClick=${run}>${running ? "Importiere …" : "Aus InfluxDB importieren"}</button></div>
        <p class="muted small">Stunden, die bisher nur aus Tages- oder Monatswerten geschätzt waren (z. B. Solar.web-Tagesexport), werden durch die genaueren Werte ersetzt. Gemessene Werte (EMS, Smart-Meter des Netzbetreibers) bleiben.</p>
        <label class="check"><input type="checkbox" checked=${range.replace} onChange=${e => setRange({ ...range, replace: e.target.checked })} /><span>Auch gemessene Stunden überschreiben <span class="muted small">– normalerweise nicht nötig</span></span></label>
        ${running && html`<div class="small" style="margin-top:6px">Abfrage ${job.done} von ${job.total || "…"}${job.current ? ` · ${job.current}` : ""}<progress style="width:100%" max=${job.total || 1} value=${job.done}></progress></div>`}
        ${!running && job.error && html`<div class="alert warn">${job.error}</div>`}
        ${!running && job.result && html`<p class="small">Letzter Import: ${job.result.energy} Stundenwerte${job.result.estimates ? `, davon ${job.result.estimates} geschätzte ersetzt` : ""}${job.result.skipped ? `, ${job.result.skipped} gemessene beibehalten` : ""}, ${nf0.format(job.result.series)} Verlaufswerte (${impKeys(job.result.keys)} kWh). Rückgängig oben unter „Bisherige Importe“.</p>`}`}`}
  </div>`;
}

// Energie → Datenimport: Dateien, InfluxDB; Hinweise auf Portal-Importe
function EnergyImport() {
  const [n, setN] = useState(0);
  return html`<h1>Datenimport</h1>
    <p class="muted">Ältere Messwerte nachtragen, damit Energie, Verlauf und Wirtschaftlichkeit auch für die Zeit vor dem EMS stimmen. Eigene Messungen des EMS bleiben immer erhalten; jeder Import lässt sich rückgängig machen.</p>
    <${HistoryImport} key=${n} />
    <${InfluxImport} onDone=${() => setN(x => x + 1)} />
    <div class="card"><h2>Weitere Quellen</h2><ul class="small">
      <li>smart1-Portal: <a href="#/api">API & Schnittstellen</a> → smart1-Portal</li>
      <li>Energiegemeinschaften (EG-Austria, eg.info, PDF-Abrechnungen): <a href="#/economy-communities">Wirtschaftlichkeit → Gemeinschaften</a></li>
      <li>OeMAG-Gutschriften: <a href="#/economy-feedin">Wirtschaftlichkeit → Einspeisevergütung</a></li></ul></div>`;
}

const IMP_KEYS = { pv: "PV", home: "Verbrauch", grid_import: "Bezug", grid_export: "Einspeisung", battery_charge: "Speicher +", battery_discharge: "Speicher −" };
const impKeys = (m) => Object.entries(m || {}).filter(([, n]) => n).map(([k, n]) => `${IMP_KEYS[k] || (k.startsWith("dev:") ? "Geräteverbrauch" : k)} ${nf0.format(n)}`).join(", ");

// Monate, in denen die Beträge der Energiegemeinschaften noch fehlen oder nur berechnet sind (list: Aufteilungen je Zeitraum)
function CommunityNotice({ list, until = "der Einspeise- bzw. Bezugstarif" }) {
  const l = list.filter(Boolean), uniq = (x) => [...new Set(x)].sort();
  const mon = (m) => m.slice(0, 3).map(x => `${x.slice(5)}/${x.slice(0, 4)}`).join(", ") + (m.length > 3 ? ` und ${m.length - 3} weitere` : "");
  const pend = l.flatMap(e => e.pending), calc = uniq(l.flatMap(e => e.calculated));
  if (!pend.length && !calc.length) return null;
  return html`<div class="alert small"><strong>Energiegemeinschaften vorläufig:</strong>
    ${pend.length > 0 && html`<div>Werte fehlen noch: ${mon(uniq(pend.map(m => m.month)))} (${uniq(pend.flatMap(m => m.names)).join(", ")}) – bis dahin zählt ${until}.</div>`}
    ${calc.length > 0 && html`<div>Ohne Abrechnungsbetrag: ${mon(calc)} – aus kWh und dem eingetragenen Preis berechnet.</div>`}
    <div class="muted">Die Beträge ändern sich rückwirkend, sobald die Werte eingetragen sind.</div></div>`;
}

function Energy({ user }) {
  const [unit, setUnit] = useState("day");
  const [start, setStart] = useState(startOf(new Date(), "day"));
  const [data, setData] = useState(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let live = true; setBusy(true);
    api(`/api/energy?start=${isoLocal(start)}&end=${isoLocal(addUnit(start, unit, 1))}&group=${GROUP[unit]}`)
      .then(d => live && setData(d)).catch(e => toast(e.message, true)).finally(() => live && setBusy(false));
    return () => { live = false; };
  }, [unit, start]);
  const s = data?.site || {}, k = data?.kpi || {}, pr = data?.prices || {}, eg = data?.communities;
  const ct = (v) => `Ø ${nf2.format(v)} ct/kWh`;
  const DEV_E = { pv: "Erzeugung", import: "Bezug", export: "Einspeisung", charge: "Ladung", discharge: "Entladung", in: "Verbrauch" };
  return html`<h1>Energie</h1>
    <${RangePicker} unit=${unit} start=${start} onChange=${(u, d) => { setUnit(u); setStart(d); }} />
    <div style=${busy ? "opacity:.5" : ""}>
    <div class="tiles">
      <div class="tile"><div class="label"><i class="key" style=${`background:${color("pv")}`}></i>PV-Erzeugung</div><div class="value">${kWh(s.pv)}</div></div>
      <div class="tile"><div class="label"><i class="key" style=${`background:${color("home")}`}></i>Verbrauch</div><div class="value">${kWh(s.home)}</div></div>
      <div class="tile"><div class="label"><i class="key" style=${`background:${color("grid_import")}`}></i>Netzbezug</div><div class="value">${kWh(s.grid_import)}</div></div>
      <div class="tile"><div class="label"><i class="key" style=${`background:${color("grid_export")}`}></i>Einspeisung</div><div class="value">${kWh(s.grid_export)}</div></div>
      <div class="tile"><div class="label">Autarkie</div><div class="value">${pct(k.self_sufficiency)}</div><div class="sub">Anteil Verbrauch ohne Netz</div></div>
      <div class="tile"><div class="label">Eigenverbrauch</div><div class="value">${pct(k.self_consumption)}</div><div class="sub">Anteil PV selbst genutzt</div></div>
    </div>
    ${data?.costs && html`<div class="tiles">
      <div class="tile"><div class="label">Stromkosten (Bezug)</div><div class="value">${money(data.costs.import_cost, data.currency)}</div>${pr.import_ct != null && html`<div class="sub">${ct(pr.import_ct)}</div>`}${eg?.import_kwh > 0 && html`<div class="sub">mit ${kWh(eg.import_kwh * 1000)} aus Gemeinschaften (${eg.import_saving < 0 ? "Mehrkosten" : "Ersparnis"} ${money(Math.abs(eg.import_saving), data.currency)})</div>`}<div class="sub">abzüglich Einspeisung ${money(data.costs.net, data.currency)}</div></div>
      <div class="tile"><div class="label">Einspeiseerlös</div><div class="value">${money(data.costs.export_revenue, data.currency)}</div>${eg ? html`${pr.export_ct != null && html`<div class="sub">${ct(pr.export_ct)}</div>`}
        <div class="sub">Einspeisetarif ${money(eg.export_grid, data.currency)} + <a href="#/economy-communities">Gemeinschaften</a> ${money(eg.export_community, data.currency)}</div>${pr.export_source && html`<div class="sub">Einspeisetarif: ${pr.export_source}</div>`}`
        : html`${pr.export_ct != null && html`<div class="sub">${ct(pr.export_ct)}${pr.export_source ? ` · ${pr.export_source}` : ""}</div>`}${pr.communities && html`<div class="sub">ohne Vergütung der <a href="#/economy-communities">Energiegemeinschaften</a> (nur je Monat bekannt)</div>`}`}</div>
      <div class="tile"><div class="label">Ersparnis Eigenverbrauch</div><div class="value">${money(data.costs.pv_savings, data.currency)}</div><div class="sub">vermiedener Netzbezug × Bezugspreis</div></div>
      <div class="tile"><div class="label">Vorteil durch PV + Speicher</div><div class="value">${money(data.costs.benefit, data.currency)}</div><div class="sub">ohne Anlage hätte der Verbrauch ${money(data.costs.without_pv, data.currency)} gekostet</div></div>
    </div>`}
    <${CommunityNotice} list=${[eg]} />
    ${pr.missing?.length > 0 && html`<div class="alert warn small">Preisangaben fehlen, die Beträge sind unvollständig: ${pr.missing.slice(0, 3).map(m => `${m.month.slice(5)}/${m.month.slice(0, 4)} (${m.text})`).join(", ")}${pr.missing.length > 3 ? ` und ${pr.missing.length - 3} weitere Monate` : ""}. Tarife: <a href="#/economy-tariffs">Bezug</a>, <a href="#/economy-feedin">Einspeisevergütung</a></div>`}
    <div class="card"><${EnergyBars} buckets=${data?.buckets || []} group=${GROUP[unit]} start=${start} unit=${unit} /></div>
    <div class="grid g2">
      <div class="card"><h2>Anlage</h2><table><tbody>
        ${[["PV-Erzeugung", s.pv], ["Netzbezug", s.grid_import], ["Einspeisung", s.grid_export], ["Speicher geladen", s.battery_charge], ["Speicher entladen", s.battery_discharge],
           ["Verbrauch gesamt", s.home], ["davon Wallboxen", s.ev], ["davon Heizstäbe", s.heater], ["davon Schalter", s.switch]].map(([n, v]) => html`<tr><td>${n}</td><td class="r">${kWh(v)}</td></tr>`)}
      </tbody></table></div>
      <div class="card"><h2>Geräte</h2>${!data?.devices?.length ? html`<p class="muted">Keine Gerätewerte im Zeitraum.</p>` : html`<table><thead><tr><th>Gerät</th><th>Wert</th><th class="r">Energie</th></tr></thead><tbody>
        ${data.devices.flatMap(d => Object.entries(d.energy).map(([kk, v], i) => html`<tr><td>${i === 0 ? html`${d.name}${d.deleted ? html` <span class="badge">archiviert</span>` : ""}` : ""}</td><td>${DEV_E[kk] || kk}</td><td class="r">${kWh(v)}</td></tr>`))}
      </tbody></table>`}<p class="muted small">Ersetzte und entfernte Geräte bleiben in der Statistik erhalten.</p></div>
    </div>
    <details class="card"><summary>Tabelle (${data?.buckets?.length || 0} Zeilen)</summary><div class="scroll"><table><thead><tr><th>Zeit</th><th class="r">PV</th><th class="r">Bezug</th><th class="r">Einspeisung</th><th class="r">Speicher +</th><th class="r">Speicher −</th><th class="r">Verbrauch</th></tr></thead><tbody>
      ${(data?.buckets || []).map(b => html`<tr><td>${b.t.replace("T", " ")}</td>${["pv", "grid_import", "grid_export", "battery_charge", "battery_discharge", "home"].map(k => html`<td class="r">${kWh(b[k] || 0)}</td>`)}</tr>`)}
    </tbody></table></div></details>
    ${user?.role === "admin" && html`<p class="muted small">Ältere Daten nachtragen (Solar.web, Netzbetreiber, InfluxDB): <a href="#/energy-import">Energie → Datenimport</a></p>`}
    </div>`;
}

// ---------------------------------------------------------------------- Vergleich & Analyse
const MONTH_NAMES = ["Jänner", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"];
const MONTH_SHORT = ["Jän", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"];
const isoD = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const CMP_ROWS = [
  ["pv", "PV-Erzeugung", "kwh"], ["home", "Verbrauch", "kwh"], ["grid_import", "Netzbezug", "kwh"], ["grid_export", "Einspeisung", "kwh"],
  ["self_used", "Eigenverbrauch (PV selbst genutzt)", "kwh"], ["battery_charge", "Speicher geladen", "kwh"], ["battery_discharge", "Speicher entladen", "kwh"],
  ["autarky", "Autarkie", "pct"], ["self_consumption", "Eigenverbrauchsquote", "pct"],
  ["avg_import", "Ø Bezugspreis (für Eigenverbrauch)", "ct"], ["avg_export", "Ø Einspeisevergütung", "ct"],
  ["import_cost", "Bezugskosten", "eur"], ["without_pv", "Kosten ohne Anlage", "eur"], ["pv_savings", "Ersparnis Eigenverbrauch", "eur"],
  ["export_revenue", "Einspeiseerlös", "eur"], ["benefit", "Vorteil durch PV + Speicher", "eur"],
];
const CMP_SHORT = { self_used: "Eigenverbrauch", benefit: "Vorteil PV + Speicher", export_revenue: "Einspeiseerlös", avg_import: "Ø Bezugspreis",
  pv_savings: "Ersparnis Eigenverbr.", without_pv: "Kosten ohne Anlage" };
// Wert aus Energie (kWh) und Kosten (€) eines Zeitraums bzw. Abschnitts; Ø-Preise in ct/kWh daraus abgeleitet
const cmpVal = (e, c, k) => {
  if (k === "avg_import") return c?.pv_savings != null && e.self_used > 0.05 ? 100 * c.pv_savings / e.self_used : null;
  if (k === "avg_export") return c?.export_revenue != null && e.grid_export > 0.05 ? 100 * c.export_revenue / e.grid_export : null;
  if (k in e) return e[k];
  return c?.[k] ?? null;
};
// bei diesen Größen ist weniger besser (Änderung grün/rot umgekehrt)
const CMP_LOWER_BETTER = new Set(["grid_import", "import_cost"]);
const CMP_DEFAULT = ["pv", "home", "grid_import", "grid_export", "self_used", "autarky", "import_cost", "pv_savings", "export_revenue", "benefit"];
const valColor = (k) => color(["import_cost", "avg_import", "without_pv"].includes(k) ? "grid_import" : ["export_revenue", "avg_export"].includes(k) ? "grid_export" : ["benefit", "self_used", "pv_savings"].includes(k) ? "pv" : k === "autarky" ? "home" : k === "self_consumption" ? "battery" : k);
function useStored(key, init) {
  const [v, setV] = useState(() => lsGet(key, init));
  return [v, (x) => { setV(x); lsSet(key, x); }];
}
// Farbe je Zeitraum folgt dem Jahr (bzw. der Position bei freien Zeiträumen), ab der 9. Reihe gestrichelt statt neuer Farbe
const periodStyle = (i) => ({ color: cssVar(`--s${(i % 8) + 1}`), dash: i >= 8 });
const fmtVal = (v, t, cur = "€") => v == null ? "–" : t === "kwh" ? (Math.abs(v) < 10 && v !== 0 ? `${nf1.format(v)} kWh` : `${nf0.format(v)} kWh`) : t === "pct" ? `${nf0.format(v)} %`
  : t === "ct" ? `${nf2.format(v)} ct/kWh` : t === "kw" ? `${nf2.format(v)} kW` : Math.abs(v) < 100 ? `${nf2.format(v)} ${cur}` : `${nf0.format(v)} ${cur}`;

// Gruppierte Säulen oder Linien je Kategorie (Monat/Tag/Jahr), eine Reihe je Zeitraum, Werte ab 0
// mark: { value, label } zeichnet eine Grenzlinie, onPick(i) macht die Kategorien anklickbar
function CmpChart({ cats, series, type = "bar", unit = "kwh", height = 240, label = "Diagramm", mark, onPick }) {
  const ref = useRef();
  const width = useWidth(ref);
  const [hover, setHover] = useState(null);
  const all = series.flatMap(s => s.values).filter(v => v != null);
  if (!cats.length || !all.length) return html`<div ref=${ref} class="muted" style="padding:30px 0;text-align:center">Keine Daten in diesem Zeitraum.</div>`;
  const niceStep = (v) => { const e = Math.pow(10, Math.floor(Math.log10(v))), f = v / e; return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * e; };
  const mx = Math.max(...all, mark ? mark.value : 0, unit === "pct" ? 1 : 0.001);
  const step = unit === "pct" ? (mx > 50 ? 25 : niceStep(mx / 4)) : niceStep(mx / 4);
  const top = unit === "pct" && mx > 50 ? 100 : Math.max(step, Math.ceil(mx / step - 1e-9) * step);
  const L = 62, R = 8, T = 8, B = 22, ph = height - T - B, pw = width - L - R;
  const y = (v) => T + ph * (1 - v / top);
  const band = pw / cats.length, n = series.length;
  const grp = Math.min(band * 0.8, n * 28), gap = n > 1 ? 2 : 0, bw = Math.max(1, (grp - gap * (n - 1)) / n);
  const ticks = []; for (let v = 0; v <= top + 1e-9; v += step) ticks.push(v);
  const tick = (v) => `${(step < 0.1 ? nf2 : step < 1 ? nf1 : nf0).format(v)} ${{ pct: "%", eur: "€", ct: "ct", kw: "kW" }[unit] || "kWh"}`;
  const every = Math.ceil(cats.length / Math.max(1, Math.floor(pw / 38)));
  const bar = (x, v, c) => { const yy = y(v), h = T + ph - yy; if (h < 0.5) return null; const r = Math.min(4, bw / 2, h);
    return html`<path d=${`M${x},${T + ph} v-${h - r} q0,-${r} ${r},-${r} h${bw - 2 * r} q${r},0 ${r},${r} v${h - r} z`} fill=${c} />`; };
  const cx = (i) => L + band * i + band / 2;
  const lines = type === "line" && series.map(s => {
    const segs = []; let cur = [];
    s.values.forEach((v, i) => { if (v == null) { if (cur.length) segs.push(cur); cur = []; } else cur.push(`${cx(i)},${y(v)}`); });
    if (cur.length) segs.push(cur);
    return html`<g>${segs.map(p => p.length > 1 ? html`<polyline points=${p.join(" ")} fill="none" stroke=${s.color} stroke-width="2" stroke-linejoin="round" stroke-dasharray=${s.dash ? "6 4" : ""} />` : null)}
      ${(cats.length <= 40 || segs.some(p => p.length === 1)) && s.values.map((v, i) => v == null ? null : html`<circle cx=${cx(i)} cy=${y(v)} r=${hover === i ? 5 : 4} fill=${s.color} stroke=${cssVar("--surface")} stroke-width="2" />`)}</g>`;
  });
  // Hinweis auf die Seite mit mehr Platz, mindestens 280 px breit im Bild
  const tipAt = (x) => Math.max(0, Math.min(width - 280, x + 12));
  const tipX = hover == null ? "" : cx(hover) > width / 2 ? `right:${tipAt(width - cx(hover))}px` : `left:${tipAt(cx(hover))}px`;
  return html`<div class="chart" ref=${ref} onMouseLeave=${() => setHover(null)}>
    ${n > 1 && html`<div class="legend">${series.map(s => html`<span><i class=${`key${type === "line" ? " line" : ""}`} style=${`background:${s.color}${s.dash ? ";opacity:.6" : ""}`}></i>${s.label}</span>`)}</div>`}
    <svg width=${width} height=${height} role="img" aria-label=${label}>
      ${ticks.map(v => html`<g><line x1=${L} x2=${width - R} y1=${y(v)} y2=${y(v)} stroke=${v === 0 ? cssVar("--axis") : cssVar("--grid")} stroke-width="1" />
        <text x=${L - 6} y=${y(v) + 4} text-anchor="end">${tick(v)}</text></g>`)}
      ${hover != null && type === "line" && html`<line x1=${cx(hover)} x2=${cx(hover)} y1=${T} y2=${T + ph} stroke=${cssVar("--axis")} stroke-width="1" />`}
      ${cats.map((c, i) => html`<g>
        ${type === "bar" && series.map((s, j) => s.values[i] == null ? null : bar(L + band * i + (band - grp) / 2 + j * (bw + gap), s.values[i], s.color))}
        ${i % every === 0 && html`<text x=${cx(i)} y=${height - 6} text-anchor="middle">${c}</text>`}</g>`)}
      ${lines}
      ${mark && html`<line x1=${L} x2=${width - R} y1=${y(mark.value)} y2=${y(mark.value)} stroke=${cssVar("--text")} stroke-width="1.5" stroke-dasharray="6 4" />
        <text x=${width - R} y=${y(mark.value) - 5} text-anchor="end" style=${`fill:${cssVar("--text")};paint-order:stroke;stroke:${cssVar("--surface")};stroke-width:3px`}>${mark.label}</text>`}
      ${cats.map((c, i) => html`<rect x=${L + band * i} y=${T} width=${band} height=${ph} fill="transparent" tabindex="0" style=${onPick ? "cursor:pointer" : ""} onClick=${() => { if (onPick) { setHover(null); onPick(i); } }} onKeyDown=${e => { if (onPick && e.key === "Enter") { setHover(null); onPick(i); } }} aria-label=${`${c}: ${series.map(s => `${s.label} ${fmtVal(s.values[i], unit)}`).join(", ")}`}
        onMouseEnter=${() => setHover(i)} onFocus=${() => setHover(i)} onBlur=${() => setHover(null)} />`)}
    </svg>
    ${hover != null && html`<div class="tip" style=${`${tipX};top:10px`}>
      ${n === 1 && html`<div class="t">${series[0].sub?.[hover] || cats[hover]}</div>`}
      ${n > 1 && html`<div class="t">${cats[hover]}</div>`}
      ${series.map(s => html`<div class="r"><i class="key line" style=${`background:${s.color}`}></i>${n > 1 ? (s.sub?.[hover] || s.label) : s.label}<b>${fmtVal(s.values[hover], unit)}</b></div>`)}
    </div>`}
  </div>`;
}

// ‹ Bezeichnung › zum Blättern
function Stepper({ label, onPrev, onNext, prevOff, nextOff, what = "Zeitraum" }) {
  return html`<div class="row" style="gap:6px" onKeyDown=${e => { if (e.key === "ArrowLeft" && !prevOff) { e.preventDefault(); onPrev(); } if (e.key === "ArrowRight" && !nextOff) { e.preventDefault(); onNext(); } }}>
    <button class="ghost" aria-label=${`${what} zurück`} title="zurück (Pfeiltaste links)" disabled=${prevOff} onClick=${onPrev}>‹</button>
    <strong style="min-width:150px;text-align:center" aria-live="polite">${label}</strong>
    <button class="ghost" aria-label=${`${what} vor`} title="vor (Pfeiltaste rechts)" disabled=${nextOff} onClick=${onNext}>›</button></div>`;
}

function ChartTypeToggle({ type, setType, cum, setCum }) {
  return html`<div class="row" style="gap:8px">
    <div class="seg" role="group" aria-label="Diagrammart">${[["bar", "Balken"], ["line", "Linie"]].map(([k, n]) => html`<button class=${type === k ? "on" : ""} aria-pressed=${type === k} onClick=${() => setType(k)}>${n}</button>`)}</div>
    ${setCum && html`<label class="check small"><input type="checkbox" checked=${cum} onChange=${e => setCum(e.target.checked)} />aufsummiert</label>`}</div>`;
}

function ValuePicker({ sel, setSel, types = ["kwh", "pct", "eur"], single = false }) {
  const rows = CMP_ROWS.filter(([, , t]) => types.includes(t));
  if (single) return html`<label>Wert <select value=${sel} onChange=${e => setSel(e.target.value)}>${rows.map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select></label>`;
  return html`<fieldset class="row" style="border:0;padding:0;margin:0;gap:4px 14px"><legend class="small muted" style="padding:0;margin-bottom:4px">Werte</legend>
    ${rows.map(([k, n, t]) => html`<label class="check small"><input type="checkbox" checked=${sel.includes(k)} onChange=${e => setSel(e.target.checked ? CMP_ROWS.map(r => r[0]).filter(x => x === k || sel.includes(x)) : sel.filter(x => x !== k))} />
      <i class="key" style=${`background:${valColor(k)}`}></i>${CMP_SHORT[k] || n}${t === "eur" ? html`<span class="muted"> (€)</span>` : ""}</label>`)}
    <button class="ghost small" onClick=${() => setSel(sel.length ? [] : CMP_DEFAULT)}>${sel.length ? "keine" : "Standard"}</button></fieldset>`;
}

function EnergyCompare({ user }) {
  const [an] = usePoll(() => api("/api/analysis"), 0);
  const today = new Date();
  const [mode, setMode] = useState("years");
  const [years, setYears] = useState(null);
  const [month, setMonth] = useState(today.getMonth() === 0 ? 12 : today.getMonth());
  const [refDay, setRefDay] = useState(isoD(today));
  const [free, setFree] = useState([{ label: "", start: "", end: "" }, { label: "", start: "", end: "" }]);
  const [sel, setSel] = useStored("ems.cmp.values", CMP_DEFAULT);
  const [type, setType] = useStored("ems.cmp.type", "bar");
  const [cum, setCum] = useStored("ems.cmp.cum", false);
  const [res, setRes] = useState(null);
  const [busy, setBusy] = useState(false);
  const allYears = (an?.years || []).map(y => y.year);
  const y0 = allYears[0] ?? today.getFullYear(), yN = allYears[allYears.length - 1] ?? today.getFullYear();
  const chosen = (years || allYears.slice(-4)).filter(y => allYears.includes(y));
  const ref = new Date(refDay + "T00:00");
  const periods = useMemo(() => {
    if (mode === "years") return chosen.map(y => ({ label: String(y), y, start: `${y}-01-01`, end: `${y + 1}-01-01` }));
    if (mode === "month") return allYears.filter(y => new Date(y, month - 1, 1) <= today).map(y => ({ label: `${MONTH_NAMES[month - 1]} ${y}`, y,
      start: isoD(new Date(y, month - 1, 1)), end: isoD(new Date(y, month, 1)) }));
    if (mode === "ytd") return allYears.filter(y => y <= ref.getFullYear()).map(y => ({ label: `${y} (1.1.–${ref.getDate()}.${ref.getMonth() + 1}.)`, y, start: `${y}-01-01`,
      end: isoD(new Date(y, ref.getMonth(), ref.getDate() + 1)) }));
    return free.filter(f => f.start && f.end && f.end >= f.start).map((f, i) => ({ label: f.label || `Zeitraum ${i + 1}`, y: i, start: f.start,
      end: isoD(new Date(new Date(f.end + "T00:00").getTime() + 86400000 * 1.5)) }));
  }, [mode, JSON.stringify(chosen), month, refDay, JSON.stringify(free), an]);
  useEffect(() => {
    if (!periods.length) { setRes(null); return; }
    let live = true; setBusy(true);
    api("/api/analysis/compare", { method: "POST", body: { periods: periods.slice(0, 12).map(({ y, ...p }) => p) } })
      .then(r => live && setRes(r)).catch(e => toast(e.message, true)).finally(() => live && setBusy(false));
    return () => { live = false; };
  }, [JSON.stringify(periods)]);
  // Blättern je Art des Vergleichs
  const nav = (() => {
    if (mode === "years") {
      const lo = Math.min(...chosen), hi = Math.max(...chosen);
      return { label: !chosen.length ? "–" : lo === hi ? String(lo) : `${lo} – ${hi}`, what: "Jahre",
        prevOff: !chosen.length || lo <= y0, nextOff: !chosen.length || hi >= yN,
        go: (n) => setYears(chosen.map(y => y + n)) };
    }
    if (mode === "month") return { label: MONTH_NAMES[month - 1], what: "Monat", go: (n) => setMonth((month + 11 + n) % 12 + 1) };
    if (mode === "ytd") {
      const maxD = isoD(today), next = (n) => { const d = new Date(ref.getFullYear(), ref.getMonth() + n, 1); const last = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();
        return isoD(new Date(d.getFullYear(), d.getMonth(), Math.min(ref.getDate() === new Date(ref.getFullYear(), ref.getMonth() + 1, 0).getDate() ? last : ref.getDate(), last))); };
      return { label: `Stichtag ${ref.getDate()}. ${MONTH_NAMES[ref.getMonth()]}`, what: "Stichtag", nextOff: refDay >= maxD,
        prevOff: ref.getMonth() === 0 && ref.getDate() <= 31 && ref.getFullYear() <= y0,
        go: (n) => { const d = next(n); setRefDay(d > maxD ? maxD : d); } };
    }
    const ok = free.filter(f => f.start && f.end);
    return { label: ok.length ? "alle Zeiträume um ihre Länge" : "–", what: "Zeiträume", prevOff: !ok.length, nextOff: !ok.length,
      go: (n) => setFree(free.map(f => { if (!f.start || !f.end) return f; const a = new Date(f.start + "T00:00"), b = new Date(f.end + "T00:00");
        const len = Math.round((b - a) / 86400000) + 1; const sh = (d) => isoD(new Date(d.getFullYear(), d.getMonth(), d.getDate() + n * len)); return { ...f, start: sh(a), end: sh(b) }; })) };
  })();
  const cur = res?.currency || "€";
  const val = (p, k) => cmpVal({ ...p.kwh, autarky: p.autarky, self_consumption: p.self_consumption }, p.costs, k);
  const rows = res ? CMP_ROWS.filter(([k]) => sel.includes(k) && res.periods.some(p => (val(p, k) || 0) !== 0)) : [];
  const charts = rows;
  const group = res?.periods?.[0]?.group;
  const longest = res ? res.periods.reduce((a, p) => p.series.length > a.series.length ? p : a, res.periods[0]) : null;
  const cats = longest ? longest.series.map(b => group === "month" ? (mode === "free" ? `${MONTH_SHORT[Number(b.t.slice(5, 7)) - 1]} ${b.t.slice(2, 4)}` : MONTH_SHORT[Number(b.t.slice(5, 7)) - 1]) : mode === "free" && res.periods.length > 1 ? `Tag ${longest.series.indexOf(b) + 1}` : `${Number(b.t.slice(8, 10))}.`) : [];
  const subOf = (b) => !b ? "" : group === "month" ? new Date(b.t + "-01T00:00").toLocaleDateString("de-DE", { month: "long", year: "numeric" }) : new Date(b.t + "T00:00").toLocaleDateString("de-DE", { weekday: "short", day: "2-digit", month: "2-digit", year: "numeric" });
  const seriesFor = (k, t) => res.periods.map((p, i) => {
    const per = periods[i];
    const idx = mode === "free" ? i : allYears.indexOf(per?.y ?? i);
    let run = 0;
    const values = cats.map((_, j) => { const b = p.series[j]; if (!b || !b.covered_days) return null;
      const v = cmpVal(b, b, k); if (v == null) return null; if (v < 0) return 0; if (cum && (t === "kwh" || t === "eur")) { run += v; return Math.round(run * 10) / 10; } return v; });
    return { label: p.label, ...periodStyle(Math.max(0, idx)), values, sub: cats.map((_, j) => subOf(p.series[j]) && `${p.label} · ${subOf(p.series[j])}`) };
  });
  const ex = { years: "Kalenderjahre nebeneinander", month: "derselbe Monat in allen Jahren", ytd: "1. Jänner bis zum Stichtag in jedem Jahr – fair für das laufende Jahr", free: "eigene Zeiträume" };
  return html`<h1>Vergleich & Analyse</h1>
    <div class="card"><h2>Zeiträume vergleichen</h2>
      <div class="row" style="justify-content:space-between;gap:10px">
        <div class="row" role="radiogroup" aria-label="Art des Vergleichs">${[["years", "Jahre"], ["month", "Gleicher Monat"], ["ytd", "Jahr bis heute"], ["free", "Frei"]].map(([k, n]) =>
          html`<button role="radio" aria-checked=${mode === k} class=${mode === k ? "primary" : "ghost"} onClick=${() => setMode(k)}>${n}</button>`)}</div>
        <${Stepper} label=${nav.label} what=${nav.what} prevOff=${nav.prevOff} nextOff=${nav.nextOff} onPrev=${() => nav.go(-1)} onNext=${() => nav.go(1)} />
      </div>
      <p class="muted small">${ex[mode]}</p>
      ${mode === "years" && html`<div class="row">${allYears.map(y => html`<label class="check"><input type="checkbox" checked=${chosen.includes(y)}
        onChange=${e => setYears(e.target.checked ? [...chosen, y].sort() : chosen.filter(x => x !== y))} />${y}</label>`)}</div>`}
      ${mode === "month" && html`<label>Monat <select value=${month} onChange=${e => setMonth(Number(e.target.value))}>${MONTH_NAMES.map((n, i) => html`<option value=${i + 1}>${n}</option>`)}</select></label>`}
      ${mode === "ytd" && html`<label>Stichtag <input type="date" style="width:auto" value=${refDay} max=${isoD(today)} onChange=${e => e.target.value && setRefDay(e.target.value)} /></label>`}
      ${mode === "free" && html`<div>${free.map((f, i) => html`<div class="row">
          <input style="max-width:220px" aria-label=${`Bezeichnung Zeitraum ${i + 1}`} placeholder=${`Zeitraum ${i + 1}`} value=${f.label} onInput=${e => setFree(free.map((x, j) => j === i ? { ...x, label: e.target.value } : x))} />
          <label>von <input type="date" value=${f.start} onChange=${e => setFree(free.map((x, j) => j === i ? { ...x, start: e.target.value } : x))} /></label>
          <label>bis <input type="date" value=${f.end} onChange=${e => setFree(free.map((x, j) => j === i ? { ...x, end: e.target.value } : x))} /></label>
          ${free.length > 1 && html`<button class="ghost small" aria-label=${`Zeitraum ${i + 1} entfernen`} onClick=${() => setFree(free.filter((_, j) => j !== i))}>✕</button>`}</div>`)}
        ${free.length < 8 && html`<button class="ghost" onClick=${() => setFree([...free, { label: "", start: "", end: "" }])}>+ Zeitraum</button>`}</div>`}
      <div style="margin:10px 0"><${ValuePicker} sel=${sel} setSel=${setSel} /></div>
      ${!periods.length ? html`<p class="muted">Zeiträume wählen.</p>` : !res ? html`<p class="muted">Lade …</p>` : html`<div style=${busy ? "opacity:.5" : ""}>
      ${charts.length > 0 && html`<div class="row" style="justify-content:space-between;margin:6px 0">
          <span class="muted small">Verlauf je ${group === "month" ? "Monat" : "Tag"} · ${res.periods.length} Zeiträume</span>
          <${ChartTypeToggle} type=${type} setType=${setType} cum=${cum} setCum=${charts.some(([, , t]) => t === "kwh" || t === "eur") ? setCum : null} /></div>
        <div class="grid g2">${charts.map(([k, n, t]) => html`<div><h3 class="small" style="margin:8px 0 4px">${n}${cum && (t === "kwh" || t === "eur") ? " – aufsummiert" : ""}</h3>
          <${CmpChart} cats=${cats} series=${seriesFor(k, t)} type=${type} unit=${t} label=${`${n} je ${group === "month" ? "Monat" : "Tag"}`} height=${220} /></div>`)}</div>`}
      ${rows.length > 0 ? html`<div class="scroll"><table class="cmp">
        <thead><tr><th></th>${res.periods.map(p => html`<th class="r">${p.label}</th>`)}</tr></thead><tbody>
        ${rows.map(([k, n, t]) => { const vs = res.periods.map(p => val(p, k)); const mx = Math.max(...vs.map(v => Math.abs(v || 0)), 1e-9); const base = vs[0];
          return html`<tr><td>${n}</td>${vs.map((v, i) => { const d = i > 0 && base && v != null ? (t === "pct" ? v - base : 100 * (v - base) / Math.abs(base)) : null;
            const better = d == null ? null : (CMP_LOWER_BETTER.has(k) ? d < 0 : d > 0);
            return html`<td class="r" style="min-width:110px"><div>${fmtVal(v, t, cur)}</div>
              ${t !== "pct" && t !== "ct" && html`<div aria-hidden="true" style=${`height:6px;border-radius:3px;margin:3px 0 0 auto;background:${valColor(k)};width:${Math.max(2, 100 * Math.abs(v || 0) / mx)}%`}></div>`}
              ${d != null && Math.abs(d) >= 0.5 && html`<div class="small" style=${`color:var(${better ? "--good-text" : "--text-2"})`}>${d > 0 ? "+" : "−"}${nf0.format(Math.abs(d))}${t === "pct" ? " Pkt." : " %"}</div>`}</td>`; })}</tr>`; })}
        <tr><td class="muted">Tage mit Daten</td>${res.periods.map(p => html`<td class=${`r small ${p.coverage_pct < 90 ? "" : "muted"}`}>${p.covered_days} / ${p.days}${p.coverage_pct < 90 ? " ⚠" : ""}</td>`)}</tr>
      </tbody></table></div>` : html`<p class="muted">Oben Werte auswählen.</p>`}
      ${res.periods.some(p => p.costs) && html`<${BenefitBreakdown} periods=${res.periods} cur=${cur} user=${user} />`}
      <${CompareData} periods=${res.periods} sel=${sel} cur=${cur} />
      <p class="muted small">Änderung jeweils gegenüber der ersten Spalte. Kosten mit den Tarifen unter Wirtschaftlichkeit (ohne Grundgebühren). ${res.periods.some(p => p.communities) ? `Energiegemeinschaften sind in ganzen Kalendermonaten eingerechnet${group === "day" ? ", in den Tageswerten nicht" : ""}${res.periods.some(p => p.communities?.partial.length) ? "; angebrochene Monate rechnen nur mit dem Tarif" : ""}. ` : ""}Zusammensetzung des Vorteils und alle Werte je Abschnitt darunter. Fehlt in einer Stunde der Verbrauch, gilt Bezug + selbst genutzter PV-Strom. Abschnitte ohne Daten bleiben im Diagramm leer. ⚠ = weniger als 90 % der Tage mit Daten – die Summen sind dort zu niedrig.</p></div>`}
    </div>
    <${PlantAnalysis} an=${an} user=${user} />`;
}

// Vorteil = Ersparnis Eigenverbrauch + Einspeiseerlös; Bilanzabweichung (kWh) nur als Hinweis auf unstimmige Daten
const unexplainedBig = (e) => e && Math.abs(e.unexplained_kwh || 0) > Math.max(20, 0.03 * Math.abs(e.home || 0));
// Hinweis zur Bilanzabweichung samt Wirkung auf den Vorteil: gerechnet wird mit Verbrauch − Netzbezug
function gapNotice(p, cur) {
  const u = p.unexplained_kwh, ct = p.kwh.self_used > 0.05 && p.costs?.pv_savings != null ? p.costs.pv_savings / p.kwh.self_used : null;
  const max = ct > 0 ? `höchstens rund ${nf0.format(Math.abs(u) * ct)} ${cur}` : "";
  const effect = u < 0
    ? `Für die Wirtschaftlichkeit eher positiv: Der angezeigte Vorteil ist vorsichtig gerechnet. Tatsächlich ist er gleich hoch oder etwas höher${max ? ` (${max})` : ""}.`
    : `Für die Wirtschaftlichkeit eher negativ: Der angezeigte Vorteil könnte zu hoch sein${max ? ` (${max})` : ""}. Fehlt dagegen nur PV-Erzeugung in den Daten, stimmt er.`;
  return { key: `gap:${p.start}:${p.label}`.slice(0, 300), level: "warn", value: u, title: `Verbrauch passt nicht zur PV-Bilanz: ${p.label} (${u > 0 ? "+" : "−"}${nf0.format(Math.abs(u))} kWh)`, lead: effect,
    text: `Verbrauch − Netzbezug ist ${u > 0 ? "größer" : "kleiner"} als PV-Erzeugung − Einspeisung ± Speicher. Der Vorteil rechnet mit Verbrauch − Netzbezug, wegen der Abweichung wird nichts abgezogen oder dazugezählt. `
      + (u < 0 ? "Häufige Ursachen: Umwandlungsverluste in Wechselrichter und Speicher (dann stimmt der Vorteil genau), zu niedrig erfasster Verbrauch oder Werte aus verschiedenen Quellen."
        : "Häufige Ursachen: fehlende PV- oder Speicherwerte, zu hoch erfasster Verbrauch, unvollständiger Netzbezug oder Werte aus verschiedenen Quellen.")
      + " Unten unter „Daten ausgeben“ steht die Abweichung je Monat bzw. Tag." };
}

function BenefitBreakdown({ periods, cur, user }) {
  const ct = (eur, kwh) => kwh > 0.05 && eur != null ? `${nf2.format(100 * eur / kwh)} ct` : "–";
  const warn = periods.filter(p => unexplainedBig({ ...p.kwh, unexplained_kwh: p.unexplained_kwh }));
  return html`<h3>Zusammensetzung des Vorteils</h3><div class="scroll"><table class="cmp"><thead><tr><th></th>${periods.map(p => html`<th class="r">${p.label}</th>`)}</tr></thead><tbody>
    <tr><td>Ersparnis Eigenverbrauch<div class="small muted">vermiedener Netzbezug (Verbrauch − Bezug) × Bezugspreis</div></td>${periods.map(p => html`<td class="r">${money(p.costs?.pv_savings, cur)}<div class="small muted">${nf0.format(p.kwh.self_used)} kWh × ${ct(p.costs?.pv_savings, p.kwh.self_used)}</div></td>`)}</tr>
    <tr><td>+ Einspeiseerlös<div class="small muted">Einspeisung × Vergütung laut Tarif, OeMAG bzw. Gemeinschaft</div></td>${periods.map(p => html`<td class="r">${money(p.costs?.export_revenue, cur)}<div class="small muted">${nf0.format(p.kwh.grid_export)} kWh × ${ct(p.costs?.export_revenue, p.kwh.grid_export)}</div>${p.communities && html`<div class="small muted">davon Gemeinschaften ${money(p.communities.export_community, cur)}</div>`}</td>`)}</tr>
    ${periods.some(p => p.communities?.import_kwh > 0) && html`<tr><td>+ Ersparnis Gemeinschaftsbezug<div class="small muted">Strom und Netzentgelte gegenüber dem Bezugstarif, negativ = teurer</div></td>${periods.map(p => html`<td class="r">${p.communities?.import_kwh > 0 ? html`${money(p.costs?.community_saving, cur)}<div class="small muted">${nf0.format(p.communities.import_kwh)} kWh</div>` : "–"}</td>`)}</tr>`}
    <tr><td><strong>= Vorteil durch PV + Speicher</strong></td>${periods.map(p => html`<td class="r"><strong>${money(p.costs?.benefit, cur)}</strong></td>`)}</tr>
    <tr><td class="muted small">zum Vergleich: Bezugskosten</td>${periods.map(p => html`<td class="r small muted">${money(p.costs?.import_cost, cur)}</td>`)}</tr>
    <tr><td class="muted small">Kosten ohne Anlage</td>${periods.map(p => html`<td class="r small muted">${money(p.costs?.without_pv, cur)}</td>`)}</tr>
  </tbody></table></div>
  <${CommunityNotice} list=${periods.map(p => p.communities)} />
  <${Notices} user=${user} items=${warn.map(p => gapNotice(p, cur))} />`;
}

// Alle Werte je Abschnitt (Monat bzw. Tag) als Tabelle und CSV
function CompareData({ periods, sel, cur }) {
  const [open, setOpen] = useState(false);
  const cols = CMP_ROWS.filter(([k]) => sel.includes(k));
  const n = periods.reduce((a, p) => a + p.series.length, 0);
  const grp = periods[0]?.group === "month" ? "Monat" : "Tag";
  const label = (b) => grp === "Monat" ? new Date(b.t + "-01T00:00").toLocaleDateString("de-DE", { month: "short", year: "numeric" }) : new Date(b.t + "T00:00").toLocaleDateString("de-DE");
  const csv = () => {
    const num = (v, d) => v == null ? "" : Number(v).toLocaleString("de-DE", { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false });
    const dig = { kwh: 1, pct: 1, ct: 2, eur: 2 };
    const head = ["Zeitraum", grp, "Tage mit Daten", ...CMP_ROWS.map(([, nn, t]) => `${nn} [${{ kwh: "kWh", pct: "%", ct: "ct/kWh", eur: cur }[t]}]`), "Bilanzabweichung [kWh]"];
    const lines = [head];
    periods.forEach(p => {
      p.series.forEach(b => lines.push([p.label, b.t, b.covered_days, ...CMP_ROWS.map(([k, , t]) => num(cmpVal(b, b, k), dig[t])), num(b.unexplained_kwh, 1)]));
      lines.push([p.label, "Summe", p.covered_days, ...CMP_ROWS.map(([k, , t]) => num(cmpVal({ ...p.kwh, autarky: p.autarky, self_consumption: p.self_consumption }, p.costs, k), dig[t])), num(p.unexplained_kwh, 1)]);
    });
    const text = "\ufeff" + lines.map(l => l.map(x => /[;"\n]/.test(String(x)) ? `"${String(x).replace(/"/g, '""')}"` : x).join(";")).join("\r\n");
    const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([text], { type: "text/csv;charset=utf-8" }));
    a.download = `Vergleich_${periods[0].start}_bis_${periods[periods.length - 1].end}.csv`; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  };
  return html`<details class="card" style="margin-top:12px" open=${open} onToggle=${e => setOpen(e.target.open)}>
    <summary>Daten ausgeben – je ${grp} (${n} Zeilen)</summary>
    <div class="row" style="margin:8px 0"><button onClick=${csv}>CSV herunterladen</button><span class="muted small">CSV mit allen Werten (nicht nur den gewählten), je ${grp} und als Summe je Zeitraum – für Excel (Strichpunkt, Dezimalkomma).</span></div>
    ${open && html`<div class="scroll" style="max-height:520px"><table class="small"><thead><tr><th>Zeitraum</th><th>${grp}</th>${cols.map(([k, nn]) => html`<th class="r">${CMP_SHORT[k] || nn}</th>`)}<th class="r" title="Verbrauch − Bezug − (PV − Einspeisung ± Speicher)">Bilanzabw.</th></tr></thead><tbody>
      ${periods.map(p => html`${p.series.map(b => html`<tr class=${b.covered_days ? "" : "muted"}><td>${p.label}</td><td>${label(b)}</td>${cols.map(([k, , t]) => html`<td class="r">${b.covered_days ? fmtVal(cmpVal(b, b, k), t, cur) : "–"}</td>`)}
          <td class="r">${!b.covered_days ? "–" : unexplainedBig(b) ? html`<strong>⚠ ${nf0.format(b.unexplained_kwh)} kWh</strong>` : `${nf0.format(b.unexplained_kwh || 0)} kWh`}</td></tr>`)}
        <tr style="font-weight:600"><td>${p.label}</td><td>Summe</td>${cols.map(([k, , t]) => html`<td class="r">${fmtVal(cmpVal({ ...p.kwh, autarky: p.autarky, self_consumption: p.self_consumption }, p.costs, k), t, cur)}</td>`)}<td class="r">${nf0.format(p.unexplained_kwh || 0)} kWh</td></tr>`)}
    </tbody></table></div>`}
  </details>`;
}

function PlantTrend({ an }) {
  const allYears = an.years.map(y => y.year);
  const [k, setK] = useStored("ems.ana.value", "pv");
  const [type, setType] = useStored("ems.ana.type", "bar");
  const [view, setView] = useStored("ems.ana.view", "months");
  const [prev, setPrev] = useStored("ems.ana.prev", true);
  const [year, setYear] = useState(null);
  const yr = allYears.includes(year) ? year : allYears[allYears.length - 1];
  const t = CMP_ROWS.find(r => r[0] === k)?.[2] || "kwh";
  const name = CMP_ROWS.find(r => r[0] === k)?.[1] || k;
  const byMonth = Object.fromEntries(an.months.map(m => [m.month, m]));
  let cats, series;
  if (view === "years") {
    cats = allYears.map(String);
    series = [{ label: name, color: valColor(k), values: an.years.map(y => y.coverage_pct > 0 ? y[k] ?? null : null),
      sub: an.years.map(y => `${y.year} · ${nf0.format(y.coverage_pct)} % der Tage mit Daten`) }];
  } else {
    cats = MONTH_SHORT;
    const one = (y) => ({ label: String(y), ...periodStyle(allYears.indexOf(y)),
      values: MONTH_SHORT.map((_, i) => { const m = byMonth[`${y}-${String(i + 1).padStart(2, "0")}`]; return m && m.coverage_pct > 0 ? m[k] ?? null : null; }),
      sub: MONTH_SHORT.map((_, i) => { const m = byMonth[`${y}-${String(i + 1).padStart(2, "0")}`]; return `${MONTH_NAMES[i]} ${y}${m ? ` · ${nf0.format(m.coverage_pct)} % der Tage` : ""}`; }) });
    series = [...(prev && allYears.includes(yr - 1) ? [one(yr - 1)] : []), one(yr)];
  }
  return html`<h3>Verlauf</h3>
    <div class="row" style="justify-content:space-between;gap:10px;margin-bottom:6px">
      <div class="row" style="gap:10px">
        <${ValuePicker} single sel=${k} setSel=${setK} types=${["kwh", "pct"]} />
        <div class="seg" role="group" aria-label="Ansicht">${[["months", "Monate eines Jahres"], ["years", "Jahre"]].map(([v, n]) => html`<button class=${view === v ? "on" : ""} aria-pressed=${view === v} onClick=${() => setView(v)}>${n}</button>`)}</div>
        <${ChartTypeToggle} type=${type} setType=${setType} />
      </div>
      ${view === "months" && html`<div class="row" style="gap:10px">
        <label class="check small"><input type="checkbox" checked=${prev} onChange=${e => setPrev(e.target.checked)} />Vorjahr einblenden</label>
        <${Stepper} label=${String(yr)} what="Jahr" prevOff=${yr <= allYears[0]} nextOff=${yr >= allYears[allYears.length - 1]} onPrev=${() => setYear(yr - 1)} onNext=${() => setYear(yr + 1)} /></div>`}
    </div>
    <${CmpChart} cats=${cats} series=${series} type=${type} unit=${t} height=${260} label=${`${name} ${view === "years" ? "je Jahr" : `je Monat ${yr}`}`} />
    <p class="muted small">${view === "years" ? "Angefangene Jahre und Jahre mit Datenlücken haben niedrigere Summen – siehe „Tage mit Daten“ in der Tabelle." : "Monate ohne Daten bleiben leer."} Zeiger auf einen Abschnitt zeigt die Werte; ‹ › oder Pfeiltasten blättern.</p>`;
}

function PlantAnalysis({ an, user }) {
  if (!an) return html`<div class="card"><h2>Analyse der Anlage</h2><p class="muted">Lade …</p></div>`;
  if (!an.years.length) return html`<div class="card"><h2>Analyse der Anlage</h2><p class="muted">Noch keine Energiedaten.</p></div>`;
  const byMonth = {};
  an.months.forEach(m => { byMonth[m.month] = m; });
  const maxPv = Math.max(...an.months.filter(m => m.complete).map(m => m.pv), 1);
  const pvc = color("pv");
  return html`<div class="card"><h2>Analyse der Anlage</h2>
    <p class="muted small" style="margin-top:0">Automatisch aus allen Energiedaten seit ${fmtDate(an.first)} (gemessen und importiert).${an.kwp_known ? "" : " Mit den Modulflächen (kWp) unter Regelung → Prognose wird auch der Ertrag je kWp bewertet."}</p>
    <${Notices} user=${user} items=${an.findings.map(f => ({ key: `analysis:${f.level}:${f.title}`, level: f.level, title: f.title, text: f.text, sig: f.title === "Datenlücken" ? f.text : "" }))} />
    <${PlantTrend} an=${an} />
    <h3>Jahre</h3><div class="scroll"><table><thead><tr><th>Jahr</th><th class="r">PV</th>${an.kwp_known ? html`<th class="r">kWh/kWp</th>` : ""}<th class="r">Verbrauch</th><th class="r">Netzbezug</th><th class="r">Einspeisung</th><th class="r">Eigenverbrauch</th><th class="r">Autarkie</th><th class="r">Eigenverbr.-Quote</th><th class="r">Tage mit Daten</th></tr></thead><tbody>
      ${[...an.years].reverse().map(y => html`<tr><td>${y.year}</td><td class="r">${nf0.format(y.pv)} kWh</td>${an.kwp_known ? html`<td class="r">${y.specific ?? "–"}</td>` : ""}<td class="r">${nf0.format(y.home)} kWh</td><td class="r">${nf0.format(y.grid_import)} kWh</td><td class="r">${nf0.format(y.grid_export)} kWh</td>
        <td class="r">${nf0.format(y.self_used)} kWh</td><td class="r">${pct(y.autarky)}</td><td class="r">${pct(y.self_consumption)}</td><td class="r small">${nf0.format(y.coverage_pct)} %${y.coverage_pct < 90 ? " ⚠" : ""}</td></tr>`)}
    </tbody></table></div>
    <h3>PV-Erzeugung je Monat (kWh)</h3><div class="scroll"><table class="small"><thead><tr><th>Jahr</th>${MONTH_SHORT.map(m => html`<th class="r">${m}</th>`)}</tr></thead><tbody>
      ${[...an.years].reverse().map(y => html`<tr><td>${y.year}</td>${MONTH_SHORT.map((_, i) => { const m = byMonth[`${y.year}-${String(i + 1).padStart(2, "0")}`];
        if (!m) return html`<td class="r muted">–</td>`;
        const a = Math.round(55 * m.pv / maxPv);
        return html`<td class="r" title=${`${MONTH_NAMES[i]} ${y.year}: ${nf0.format(m.pv)} kWh PV, ${nf0.format(m.grid_export)} kWh eingespeist, ${nf0.format(m.grid_import)} kWh bezogen · ${nf0.format(m.coverage_pct)} % der Tage mit Daten`}
          style=${`background:color-mix(in srgb, ${pvc} ${a}%, transparent)${m.coverage_pct < 80 ? ";outline:1px dashed var(--warning);outline-offset:-2px" : ""}`}>${nf0.format(m.pv)}</td>`; })}</tr>`)}
    </tbody></table></div>
    <p class="muted small">Je kräftiger, desto mehr Erzeugung. Gestrichelt: weniger als 80 % der Tage mit Daten. Zeiger auf eine Zelle zeigt Einspeisung und Bezug.</p></div>`;
}

function History() {
  const [keys, setKeys] = useState(["site:pv", "site:grid", "site:battery", "site:home"]);
  const [unit, setUnit] = useState("day");
  const [start, setStart] = useState(startOf(new Date(), "day"));
  const [avail] = usePoll(() => api("/api/series"), 0);
  const [data, setData] = useState(null);
  useEffect(() => {
    if (!keys.length) { setData(null); return; }
    const load = () => api(`/api/history?keys=${encodeURIComponent(keys.join(","))}&start=${isoLocal(start)}&end=${isoLocal(addUnit(start, unit, 1))}`).then(setData).catch(e => toast(e.message, true));
    load();
    // laufender Zeitraum: regelmäßig nachladen (Stunden-Ansicht rückt mit)
    if (+addUnit(start, unit, 1) < Date.now() - 60000 && !(HOURS[unit] && +start >= +startOf(new Date(), unit) - 600000)) return;
    return repeat(() => HOURS[unit] && +start >= +startOf(new Date(), unit) - 600000 ? setStart(startOf(new Date(), unit)) : load(), 30000);
  }, [keys, unit, start]);
  const info = Object.fromEntries((avail || []).map(a => [a.key, a]));
  const lbl = (k) => { const a = info[k]; if (!a) return k; const m = METRIC[a.metric] || a.metric; return a.device === "Anlage" ? m : `${a.device}: ${m}`; };
  const unitOf = (k) => { const m = info[k]?.metric || ""; return m === "temperature" ? "°C" : m.endsWith("soc") ? "%" : m.startsWith("current") ? "A" : m.startsWith("voltage") ? "V" : "W"; };
  const groups = {};
  (data ? Object.entries(data.series) : []).forEach(([k, v], i) => { const u = unitOf(k); (groups[u] ||= []).push({ key: k.startsWith("site:") ? k.slice(5) : k, label: lbl(k), t: v.t, v: v.avg, color: k.startsWith("site:") ? undefined : cssVar(`--s${(keys.indexOf(k) % 8) + 1}`) }); });
  const byDev = {};
  (avail || []).forEach(a => (byDev[a.device + (a.deleted ? " (archiviert)" : "")] ||= []).push(a));
  return html`<h1>Verlauf</h1>
    <${RangePicker} hours unit=${unit} start=${start} onChange=${(u, d) => { setUnit(u); setStart(d); }} />
    <div class="grid g-side">
      <div class="card"><h2>Messwerte</h2><p class="muted small">Bis zu 8 Werte gleichzeitig. Je Einheit ein eigenes Diagramm.</p>
        ${Object.entries(byDev).map(([dev, items]) => html`<h3>${dev}</h3>${items.map(a => html`<label class="check small"><input type="checkbox" checked=${keys.includes(a.key)}
          disabled=${!keys.includes(a.key) && keys.length >= 8} onChange=${e => setKeys(e.target.checked ? [...keys, a.key] : keys.filter(x => x !== a.key))} />${METRIC[a.metric] || a.metric}</label>`)}`)}
      </div>
      <div>${Object.entries(groups).map(([u, s]) => html`<div class="card"><h2>${u === "W" ? "Leistung" : u === "°C" ? "Temperatur" : u === "%" ? "Ladezustand" : u}</h2><${LineChart} series=${s} unit=${u} height=${280} range=${[+start, +addUnit(start, unit, 1)]} /></div>`)}
        ${!keys.length && html`<div class="card muted">Links Messwerte auswählen.</div>`}</div>
    </div>`;
}

// ---------------------------------------------------------------------- Geräte
function Devices({ user }) {
  const admin = user.role === "admin";
  const [list, reload] = usePoll(() => api("/api/devices?include_deleted=true"), 3000);
  const [cat] = usePoll(() => api("/api/catalog"), 0);
  const [edit, setEdit] = useState(null);    // {mode: add|edit|replace, dev}
  // Vorbelegung aus dem Modbus-Scanner („Als Gerät anlegen“)
  useEffect(() => { const p = sessionStorage.getItem("ems.addPreset"); if (!p || !admin) return; sessionStorage.removeItem("ems.addPreset");
    try { setEdit({ mode: "add", preset: JSON.parse(p) }); } catch { /* ungültig */ } }, []);
  const [del, setDel] = useState(null);
  const [imp, setImp] = useState(null);      // smart1-Übernahme-Assistent
  const [s1cfg, setS1cfg] = useState(null);  // smart1-Konfiguration übernehmen ({dev} oder {upload: true})
  const [collapsed, setCollapsed] = useState(() => { try { return JSON.parse(localStorage.getItem("ems.devgroups") || "{}"); } catch { return {}; } });
  const toggleGroup = (k) => setCollapsed(c => { const n = { ...c, [k]: !c[k] }; localStorage.setItem("ems.devgroups", JSON.stringify(n)); return n; });
  const [flowWarn, loadFlow] = usePoll(() => api("/api/status").then(x => x.flow_warnings || []), 5000);
  if (!list || !cat) return html`<p class="muted">Lade …</p>`;
  const active = list.filter(d => !d.deleted_at), archived = list.filter(d => d.deleted_at);
  const confirmValues = async (d) => {
    if (!confirm(`Stimmen die angezeigten Werte von „${d.name}“ mit dem Gerät überein? Der Hinweis wird danach ausgeblendet.`)) return;
    try { await api(`/api/devices/${d.id}`, { method: "PUT", body: { config: { ...d.config, values_confirmed: true } } }); toast("Bestätigt"); reload(); } catch (e) { toast(e.message, true); }
  };
  const setControl = async (d, on) => {
    if (on && !confirm(`Regelung für „${d.name}“ freigeben? Das EMS gibt dem Gerät dann Leistungen bzw. Schaltbefehle vor. Bitte vorher die Messwerte prüfen.`)) return;
    try { await api(`/api/devices/${d.id}/control`, { method: "PUT", body: { active: on } }); toast(on ? "Regelung freigegeben" : "Regelung gesperrt – Vorgaben zurückgenommen"); reload(); } catch (e) { toast(e.message, true); }
  };
  const setFunction = async (d, fn) => {
    if (fn === "monitor" && !confirm(`„${d.name}“ nur noch zum Monitoring lesen? Seine Werte zählen dann nicht mehr in Energiefluss, Statistik und Regelung, und das EMS gibt ihm nichts mehr vor.`)) return;
    try { const r = await api(`/api/devices/${d.id}/function`, { method: "PUT", body: { function: fn } }); toast(fn === "monitor" ? "Nur Monitoring" : "Im Energiefluss"); reload(); loadFlow();
      if (r.warnings?.length) toast(r.warnings[0], true); } catch (e) { toast(e.message, true); }
  };
  const remove = async () => { try { await api(`/api/devices/${del.id}`, { method: "DELETE" }); toast("Gerät entfernt – Messdaten bleiben erhalten"); setDel(null); reload(); } catch (e) { toast(e.message, true); } };
  return html`<div class="topbar"><h1 style="margin:0">Geräte</h1><span class="spacer"></span>
      ${admin && html`<button onClick=${() => setS1cfg({ upload: true })} title="Geräte, Speicher, PV-Felder und Handwerte aus einer smart1-Sicherungsdatei (.s1conf) übernehmen">smart1-Konfiguration …</button>
        <button class="primary" onClick=${() => setEdit({ mode: "add" })}>+ Gerät hinzufügen</button>`}</div>
    ${(flowWarn || []).map(w => html`<div class="alert warn small" style="margin-bottom:10px">⚠ ${w}</div>`)}
    ${!active.length && html`<div class="card"><p>Noch keine Geräte eingerichtet.</p>${admin && html`<p>Mit <strong>Gerät hinzufügen</strong> das Netzwerk automatisch durchsuchen oder ein Gerät aus der Liste wählen.</p>`}</div>`}
    ${DEVICE_GROUPS.map(g => { const items = active.filter(d => g.kinds.includes(d.kind)); if (!items.length) return null;
      const online = items.filter(d => d.live?.online).length;
      const pw = g.power ? items.filter(d => (d.config.function || "flow") !== "monitor").reduce((a, d) => { const v = d.live?.online ? d.live.values || {} : {}; const k = g.power.find(k => v[k] != null); return a + (k ? Math.max(0, Number(v[k]) || 0) : 0); }, 0) : 0;
      const closed = !!collapsed[g.key];
      return html`<section class="devgroup" style="margin-bottom:18px">
      <button class="ghost devgroup-h" aria-expanded=${!closed} onClick=${() => toggleGroup(g.key)} style="display:flex;align-items:center;gap:10px;width:100%;padding:6px 2px;margin-bottom:8px;text-align:left">
        <span aria-hidden="true" style="width:1em">${closed ? "▸" : "▾"}</span><strong style="font-size:1.1em">${g.name}</strong>
        <span class="badge">${items.length} ${items.length === 1 ? "Gerät" : "Geräte"}</span>
        <span class="muted small">${online}/${items.length} online${pw ? ` · ${W(pw)}` : ""}</span></button>
      ${!closed && html`<div class="grid g3">${items.map(d => {
      const live = d.live;
      return html`<div class="card" style="margin:0">
        <div class="row" style="justify-content:space-between"><strong>${d.name}</strong>
          ${d.error ? html`<span class="badge"><i class="dot bad"></i>Fehler</span>` : !d.enabled ? html`<span class="badge"><i class="dot off"></i>deaktiviert</span>` : live?.online ? html`<span class="badge"><i class="dot good"></i>online</span>` : html`<span class="badge"><i class="dot bad"></i>offline</span>`}</div>
        <div class="muted small">${KIND[d.kind] || d.kind} · ${cat.find(c => c.id === d.driver)?.name || d.driver}${d.demo ? " · Demo" : ""}</div>
        <div class="muted small">${d.config.host}${d.config.port ? `:${d.config.port}` : ""}${d.config.unit_id != null ? ` · Unit ${d.config.unit_id}` : ""}</div>
        ${d.error && html`<div class="alert err small" style="margin-top:8px">${d.error}</div>`}
        ${live && !live.online && live.error && html`<div class="small muted" style="margin-top:6px">${live.error}</div>`}
        ${live && !live.verified_profile && !d.config.values_confirmed && html`<div class="alert warn small" style="margin-top:8px">
          ⚠ Profil noch nicht an einem echten Gerät geprüft – bitte die Werte mit der Anzeige am Gerät vergleichen (Leistung, Vorzeichen, Zählerstände).
          ${admin && html`<div class="row" style="margin-top:6px"><button class="small" disabled=${!live.online} title=${live.online ? "" : "Gerät ist offline"} onClick=${() => confirmValues(d)}>Werte stimmen – bestätigen</button></div>`}</div>`}
        <div class="row small" style="margin-top:8px;justify-content:space-between;gap:6px">
          ${(d.config.function || "flow") === "monitor"
            ? html`<span class="badge"><i class="dot off"></i>Nur Monitoring${live?.controllable ? " · keine Regelung" : ""}</span>`
            : html`<span class="badge"><i class="dot good"></i>Energiefluss${d.config.flow_pv === false ? " ohne Erzeugung" : ""}${d.config.flow_battery === false ? " ohne Speicher" : ""}</span>`}
          <${InfoTip} text="Energiefluss: zählt in Übersicht, Energiestatistik, Wirtschaftlichkeit und Regelung. Nur Monitoring: Messwerte nur auf der Geräteseite und im Verlauf, zählt nirgends mit und wird nicht geregelt – z. B. wenn ein anderes Gerät (smart1, Fremd-EMS) dieselben Werte schon als Summe liefert. Genauer einstellen: Gerät bearbeiten → Funktion im EMS." />
          ${admin && html`<button class="small" style="margin-left:auto" onClick=${() => setFunction(d, (d.config.function || "flow") === "monitor" ? "flow" : "monitor")}>${(d.config.function || "flow") === "monitor" ? "In Energiefluss aufnehmen" : "Nur Monitoring"}</button>`}</div>
        ${d.config.pv_excludes?.length > 0 && html`<div class="muted small" style="margin-top:4px">PV-Summe ohne: ${d.config.pv_excludes.map(id => active.find(x => x.id === id)?.name || id).join(", ")}</div>`}
        ${(d.config.function || "flow") !== "monitor" && live?.controllable && (live.control_active
          ? html`<div class="row small" style="margin-top:8px;justify-content:space-between"><span class="badge"><i class="dot good"></i>Regelung aktiv</span>
              ${admin && html`<button class="small" onClick=${() => setControl(d, false)}>Regelung sperren</button>`}</div>`
          : html`<div class="alert warn small" style="margin-top:8px">Regelung nicht freigegeben – das EMS liest nur die Messwerte und gibt diesem Gerät nichts vor.
              ${live.missing?.length > 0 && html`<div style="margin-top:6px"><strong>Pflichtangaben fehlen:</strong> ${live.missing.map(m => m.label).join(", ")}.</div>`}
              ${admin && html`<div class="row" style="margin-top:6px">${live.missing?.length > 0 && html`<button class="small primary" onClick=${() => setEdit({ mode: "edit", dev: d })}>Angaben eintragen</button>`}
                <button class=${`small ${live.missing?.length ? "" : "primary"}`} disabled=${live.missing?.length > 0} title=${live.missing?.length ? "Zuerst die Pflichtangaben eintragen" : ""} onClick=${() => setControl(d, true)}>Regelung freigeben</button></div>`}</div>`)}
        ${(d.config.function || "flow") !== "monitor" && live?.control_active && live.missing?.length > 0 && html`<div class="alert warn small" style="margin-top:8px">⚠ Pflichtangaben fehlen: ${live.missing.map(m => m.label).join(", ")}.
              ${admin && html`<div class="row" style="margin-top:6px"><button class="small" onClick=${() => setEdit({ mode: "edit", dev: d })}>Angaben eintragen</button></div>`}</div>`}
        ${live?.online && html`<dl class="kv" style="margin:10px 0">${Object.entries(live.values).filter(([k, v]) => v != null && !BATT_DETAIL.includes(k)).slice(0, 8).map(([k, v]) => html`<dt>${d.config.sensors?.[k]?.label || METRIC[k] || k}</dt><dd>${fmtMetric(k, v, undefined, d.kind)}</dd>`)}</dl>`}
        ${live?.online && BATT_DETAIL.some(k => live.values[k] != null) && html`<details class="small"><summary>Speicher (Batterie / BMS)</summary><dl class="kv" style="margin:6px 0 10px">
          ${BATT_DETAIL.filter(k => live.values[k] != null).map(k => html`<dt>${METRIC[k].replace(/^Speicher /, "")}</dt><dd>${fmtMetric(k, live.values[k], undefined, d.kind)}</dd>`)}</dl></details>`}
        ${d.storage_eff && html`<${StorageEff} e=${d.storage_eff} />`}
        ${live?.online && live.messages?.length > 0 && html`<ul class="small" style="list-style:none;padding:0;margin:6px 0">${live.messages.map(m => html`<li style="display:flex;gap:6px;align-items:baseline"><i class=${`dot ${m.level === "error" ? "bad" : m.level === "warn" ? "warn" : "off"}`}></i><span>${m.text}</span></li>`)}</ul>`}
        ${live?.info && Object.keys(live.info).length > 0 && html`<details class="small"><summary>Geräteinfo</summary><dl class="kv" style="margin:6px 0 10px">
          ${Object.entries(live.info).map(([k, v]) => html`<dt>${k}</dt><dd>${v}</dd>`)}</dl></details>`}
        ${admin && html`<div class="row" style="margin-top:8px"><button onClick=${() => setEdit({ mode: "edit", dev: d })}>Bearbeiten</button>
          <button onClick=${() => setEdit({ mode: "replace", dev: d })} title="Neues Gerät übernimmt die Messreihe">Ersetzen</button>
          <button class="danger" onClick=${() => setDel(d)}>Entfernen</button>
          ${d.driver === "smart1_localapi" && d.enabled && html`<button onClick=${() => setImp(d)} title="Elemente, Zähler und Wechselrichter des smart1 auswählen und übernehmen">Aus smart1 übernehmen</button>
            <button onClick=${() => setS1cfg({ dev: d })} title="Konfiguration des smart1 lesen und angeschlossene Geräte, Speicher und PV-Felder ins EMS übernehmen">smart1-Konfiguration</button>`}</div>`}
      </div>`; })}</div>`}</section>`; })}
    ${archived.length > 0 && html`<div class="card" style="margin-top:16px"><h2>Archiv</h2><p class="muted small">Entfernte oder ersetzte Geräte. Ihre Messdaten bleiben in Statistik und Verlauf erhalten.</p>
      <table><thead><tr><th>Gerät</th><th>Typ</th><th>Entfernt am</th></tr></thead><tbody>${archived.map(d => html`<tr><td>${d.name}</td><td>${KIND[d.kind] || d.kind || "–"}</td><td>${fmtTs(d.deleted_at)}</td></tr>`)}</tbody></table></div>`}
    ${edit && html`<${DeviceWizard} ...${edit} catalog=${cat} devices=${active} onClose=${() => setEdit(null)} onSaved=${() => { setEdit(null); reload(); }} />`}
    ${imp && html`<${Smart1Import} dev=${imp} onClose=${() => setImp(null)} onSaved=${() => { setImp(null); reload(); }} />`}
    ${s1cfg && html`<${Smart1ConfigImport} ...${s1cfg} onClose=${() => setS1cfg(null)} onSaved=${() => { setS1cfg(null); reload(); }} />`}
    ${del && html`<${Dialog} title="Gerät entfernen" onClose=${() => setDel(null)} footer=${html`<button onClick=${() => setDel(null)}>Abbrechen</button><button class="danger" onClick=${remove}>Entfernen</button>`}>
      <p><strong>${del.name}</strong> wird aus der Regelung genommen.</p><p>${del.demo ? "Demo-Gerät: seine Demo-Daten werden ebenfalls gelöscht." : "Die bisher aufgezeichneten Messdaten bleiben im Archiv und in der Gesamtstatistik erhalten."}</p>
      <p class="muted small">Soll ein defektes Gerät getauscht werden, besser „Ersetzen“ verwenden – dann läuft die Statistik nahtlos weiter.</p></${Dialog}>`}`;
}

// Wirkungsgrad Laden → Entladen je Speicher (aus den aufgezeichneten Lade-/Entlademengen, um den Ladestand korrigiert)
const pct1 = (v) => v == null ? "–" : `${nf1.format(v)} %`;
const StorageEff = ({ e }) => {
  const ps = (e?.periods || []).filter(p => p.charge_wh > 0);
  if (!ps.length && !e?.counter) return null;
  const head = ps.filter(p => p.eff_pct != null).map(p => `${p.id === "30d" ? "30 Tage" : p.id === "365d" ? "12 Monate" : "gesamt"} ${pct1(p.eff_pct)}`);
  if (!head.length && e.counter) head.push(`Gerätezähler ${pct1(e.counter.eff_pct)}`);
  return html`<details class="small"><summary>Wirkungsgrad Laden → Entladen${head.length ? `: ${head.join(" · ")}` : ""}</summary>
    <div class="scroll"><table class="small" style="margin:6px 0"><thead><tr><th>Zeitraum</th><th class="r">geladen</th><th class="r">entladen</th>
      <th class="r" title="Änderung des Ladestands × Kapazität: noch im Speicher (+) bzw. zusätzlich aus dem Vorrat entladen (−)">Δ Inhalt</th>
      <th class="r">Verluste</th><th class="r">Wirkungsgrad</th></tr></thead><tbody>
      ${ps.map(p => html`<tr><td>${p.name}${p.note ? html`<div class="muted">${p.note}</div>` : ""}</td><td class="r">${kWh(p.charge_wh)}</td><td class="r">${kWh(p.discharge_wh)}</td>
        <td class="r">${p.stored_wh == null ? "–" : kWh(p.stored_wh)}</td><td class="r">${kWh(p.loss_wh)}</td><td class="r"><strong>${pct1(p.eff_pct)}</strong></td></tr>`)}
      ${e.counter && html`<tr><td>Gesamtzähler des Geräts<div class="muted">seit Inbetriebnahme, ohne Ladestand-Korrektur</div></td><td class="r">${kWh(e.counter.charge_wh)}</td>
        <td class="r">${kWh(e.counter.discharge_wh)}</td><td class="r">–</td><td class="r">${kWh(e.counter.charge_wh - e.counter.discharge_wh)}</td><td class="r"><strong>${pct1(e.counter.eff_pct)}</strong></td></tr>`}
    </tbody></table></div>
    <div class="muted">Entladene ÷ geladene Energie, gemessen an der Speicherleistung des Geräts. Was am Ende des Zeitraums noch mehr
      oder weniger im Speicher ist als am Anfang, wird über den Ladestand × Kapazität${e.capacity_wh ? ` (${kWh(e.capacity_wh)})` : " (unter Bearbeiten → Speicherkapazität eintragen)"} herausgerechnet.
      Die Verluste enthalten Lade-/Entladeverluste, Eigenverbrauch des Speichers (BMS, Standby) und Messabweichungen. Bei Hybrid-Wechselrichtern
      wird die Speicherleistung meist auf der DC-Seite gemessen – die Wandlungsverluste des Wechselrichters sind dann nicht enthalten.</div></details>`;
};
const ocppUrl = (id) => `${location.protocol === "https:" && !plainHost() ? "wss" : "ws"}://${plainHost() || location.host}/ocpp/${encodeURIComponent((id || "").trim()) || "<Ladepunkt-ID>"}`;
const protoText = (c) => c.protocol === "ocpp" ? "OCPP 1.6J / 2.0.1" : c.protocol_label ? `${c.protocol_label}${c.port ? `, Port ${c.port}` : ""}` : c.protocol === "http" ? "HTTP" : `Modbus, Port ${c.port}`;
// Andere Verbindungsarten für dasselbe Gerät (aus dem Katalog)
const variants = (entry, catalog) => entry ? [entry, ...(entry.alternatives || []).map(id => catalog.find(c => c.id === id)).filter(Boolean)] : [];

// Ja/Nein-Optionen mit Standard „ein“ vorbelegen, damit die Anzeige dem Verhalten entspricht
const paramDefaults = (e) => Object.fromEntries(Object.entries(e?.params || {}).filter(([, p]) => p.type === "bool" && p.default === true).map(([k]) => [k, true]));
const kindDefaults = (kind) => ({ wallbox: { loadpoint: { mode: "pv" } }, heater: { heater: { mode: "pv" } }, heatpump: { heatpump: { mode: "pv" } }, switch: { switch: { mode: "manual" } }, meter: { meter: { role: "sub" } } }[kind] || {});

function deviceFields(kind, entry, devices, selfId, missing) {
  const meters = devices.filter(d => d.kind === "meter" && d.id !== selfId).map(d => [d.id, d.name]);
  const parent = ["parent_meter", "Hängt hinter Zähler", "sel", { options: meters, nullable: true, help: "für Lastmanagement und Teilbereichs-Auswertung" }];
  const proto = entry?.protocol || "modbus";
  const modbus = proto === "modbus" || proto === "sunspec";
  const host = proto === "ocpp"
    ? ["host", "Ladepunkt-ID (Charge Point ID)", "text", { placeholder: "z. B. wallbox-garage", help: d => `In der Wallbox als OCPP-Server eintragen: ${ocppUrl(d.host)}` }]
    : proto === "mqtt"
      ? ["host", "MQTT-Broker (IP-Adresse / Hostname)", "text", { placeholder: "192.168.1.10", help: "Adresse des Brokers (z. B. Mosquitto), nicht die der Wallbox" }]
      : ["host", "IP-Adresse / Hostname", "text", { placeholder: "192.168.1.50" }];
  const common = [
    ["name", "Name", "text", { placeholder: "z. B. Wallbox Garage" }],
    host,
    ...(proto !== "ocpp" ? [["port", "Port", "num", { placeholder: String(entry?.port || "") }]] : []),
    ...(modbus ? [["unit_id", "Modbus Unit-ID", "num", { placeholder: String(entry?.unit_id ?? 1) }]] : []),
    ...Object.entries(entry?.params || {}).map(([k, p]) => [`options.${k}`, p.label || k, p.type === "bool" ? "bool" : p.type === "password" ? "pw" : p.type === "int" || p.type === "float" || typeof p.default === "number" ? "num" : "text", { placeholder: String(p.default ?? ""), help: p.help, dflt: p.default, required: !!p.required }]),
  ];
  // Pflichtangaben: was die Regelung braucht und das Gerät nicht selbst meldet (gleiche Regeln wie ems/required.py)
  const ctl = entry?.controls || [], own = entry?.supplies || [], lacks = (missing || []).map(m => m.path);
  const batt = ctl.some(c => c === "battery_power" || c === "battery_mode");
  const reqBatt = (key) => (d) => lacks.includes(`battery.${key}`) || (batt && !own.includes(key) && d.control?.battery !== false);
  const reqRated = (d) => (lacks.includes("rated_power_w") || (ctl.includes("pv_limit") && !own.includes("rated_power"))) && d.control?.pv_limit !== false && !(d.max_power_w > 0);
  const rated = ["rated_power_w", ctl.includes("pv_limit") && !own.includes("rated_power") ? "Nennleistung" : "Nennleistung überschreiben", "num", { unit: "W", required: reqRated }];
  const by = {
    inverter: [rated, ["max_power_w", "Feste Obergrenze", "num", { unit: "W" }],
      ["control.pv_limit", "EMS darf die Leistung begrenzen", "bool", { dflt: true }], parent],
    hybrid: [rated, ["max_power_w", "Feste Obergrenze", "num", { unit: "W" }],
      ["control.pv_limit", "EMS darf die PV-Leistung begrenzen", "bool", { dflt: true }], ["control.battery", "EMS darf den Speicher steuern", "bool", { dflt: true }],
      ["battery.min_soc", "Speicher nicht entladen unter", "num", { unit: "%" }], ["battery.max_soc", "Speicher nicht laden über", "num", { unit: "%" }],
      ["battery.backup", "Notstromfähig – versorgt das Haus bei Stromausfall", "bool", { info: "Nur ankreuzen, wenn dieser Wechselrichter bei Stromausfall das Haus versorgt. Das EMS schont dann seinen Speicher: Andere Speicher werden zuerst entladen, dieser liefert nur den kleinen Anteil, der unter Regelung → Speicher eingestellt ist. Sind die anderen leer oder reicht ihre Leistung nicht, springt er ein – aber nie unter die Notstromreserve." }],
      ["battery.backup_auto", "Reserve automatisch der Empfehlung anpassen", "bool", { show: d => d.battery?.backup, info: "Das EMS rechnet die Empfehlung stündlich neu und übernimmt sie innerhalb der beiden Grenzen. Angehoben wird sofort, abgesenkt höchstens einmal am Tag. Eine im Wechselrichter eingestellte Reserve ändert das EMS nicht: Sie muss gleich hoch oder niedriger als „mindestens“ sein, sonst gilt der höhere Wert des Wechselrichters. Speicherkapazität muss eingetragen sein." }],
      ["battery.backup_auto_min", "Reserve mindestens", "num", { unit: "%", dflt: 30, nullable: false, show: d => d.battery?.backup && d.battery?.backup_auto }],
      ["battery.backup_auto_max", "Reserve höchstens", "num", { unit: "%", dflt: 80, nullable: false, show: d => d.battery?.backup && d.battery?.backup_auto, help: "darüber bleibt der Speicher für den Alltag frei" }],
      ["battery.backup_soc", "Notstromreserve (Ladestand)", "num", { unit: "%", nullable: true, show: d => d.battery?.backup && !d.battery?.backup_auto, help: "leer = keine eigene Reserve im EMS", info: "Unter diesen Ladestand entlädt das EMS den Speicher nicht, solange das Netz da ist. Liegt er darunter, wird er bei PV-Überschuss vor den anderen Speichern geladen (nicht aus dem Netz). Bei Stromausfall gibt das EMS den Speicher ganz frei. Ist die Reserve schon im Wechselrichter eingestellt (z. B. Fronius: Reservekapazität), hier denselben Wert eintragen – sonst rechnet das EMS mit Leistung, die der Wechselrichter nicht mehr liefert." }],
      ["battery.capacity_wh", "Speicherkapazität", "num", { unit: "Wh" }], ["battery.max_charge_w", "Max. Ladeleistung", "num", { unit: "W", required: reqBatt("max_charge_w"), help: own.includes("max_charge_w") ? "leer = Wert des Geräts bzw. Profils. Viele Wechselrichter melden nur ihre eigene Grenze: Nimmt der Speicher weniger, seinen Wert eintragen" : "laut Datenblatt von Wechselrichter und Speicher – der kleinere Wert" }],
      ["battery.max_discharge_w", "Max. Entladeleistung", "num", { unit: "W", required: reqBatt("max_discharge_w"), help: own.includes("max_discharge_w") ? "leer = Wert des Geräts bzw. Profils" : "laut Datenblatt von Wechselrichter und Speicher – der kleinere Wert" }]],
    ems: [["grid_meter", "Netzleistung dieses Geräts als Netzanschlusspunkt verwenden", "bool", { help: "nur, wenn kein eigener Netzzähler im EMS eingebunden ist" }],
      ["battery.capacity_wh", "Speicherkapazität gesamt", "num", { unit: "Wh", help: "für die PV-Prognose und die Speicherplanung" }],
      ["battery.min_soc", "Speicher-Mindest-SOC", "num", { unit: "%" }], ["battery.max_soc", "Speicher-Höchst-SOC", "num", { unit: "%" }]],
    meter: [["meter.role", "Einbauort", "sel", { options: Object.entries(ROLE) }], ["invert_grid", "Vorzeichen umdrehen (Zähler falsch herum eingebaut)", "bool"],
      ["meter.limit_w", "Lastgrenze Leistung", "num", { unit: "W", help: "Lastmanagement: Verbraucher dahinter werden gedrosselt bzw. abgeschaltet" }],
      ["meter.limit_a", "Lastgrenze Strom je Phase", "num", { unit: "A", help: "z. B. Absicherung der Unterverteilung" }],
      ["meter.hysteresis_w", "Hysterese", "num", { unit: "W", show: d => d.meter?.limit_w || d.meter?.limit_a }],
      [...parent.slice(0, 3), { ...parent[3], show: d => d.meter?.role !== "grid" }]],
    wallbox: [["loadpoint.mode", "Lademodus", "sel", { options: [["off", "Aus"], ["pv", "PV – nur Überschuss"], ["minpv", "Min+PV – Mindeststrom + Überschuss"], ["now", "Sofort – volle Leistung"]] }],
      ["loadpoint.min_current", "Mindeststrom", "num", { unit: "A" }], ["loadpoint.max_current", "Maximalstrom", "num", { unit: "A" }],
      ["loadpoint.phases", "Angeschlossene Phasen", "sel", { num: true, options: [[3, "3-phasig"], [1, "1-phasig"]] }],
      ...(entry?.phase_switch ? [["loadpoint.phase_switching", "Automatische 1p/3p-Umschaltung", "bool"]] : []),
      ["loadpoint.priority", "Priorität (höher = zuerst)", "num"],
      ["loadpoint.enable_threshold_w", "Zusätzlicher Überschuss zum Starten", "num", { unit: "W" }], ["loadpoint.disable_threshold_w", "Erlaubter Netzbezug vor Stopp", "num", { unit: "W" }],
      ["loadpoint.enable_delay_s", "Startverzögerung", "num", { unit: "s" }], ["loadpoint.disable_delay_s", "Stoppverzögerung", "num", { unit: "s" }], parent],
    heater: [["heater.mode", "Betriebsart", "sel", { options: [["off", "Aus"], ["pv", "PV – nur Überschuss"], ["on", "Ein – volle Leistung"]] }],
      ["heater.max_power_w", "Maximale Leistung", "num", { unit: "W", required: d => !(d.heater?.stages_w || []).length, help: "Leistung des Heizstabs; leer nur bei Relaisstufen (dann deren Summe)" }], ["heater.min_power_w", "Mindestleistung (stufenlos)", "num", { unit: "W" }],
      ["heater.stages_w", "Leistungsstufen (Relais)", "list", { placeholder: "z. B. 1000, 1000, 1000", help: "nur für Relais-Heizstäbe; leer = stufenlos" }],
      ["heater.export_offset_w", "Regel-Offset (Mindesteinspeisung)", "num", { unit: "W", placeholder: "0", help: "z. B. 1000: so viel Überschuss geht weiter ins Netz, der Heizstab nimmt nur den Rest (erst ab „Speicher zuerst laden bis SOC“)" }],
      ["heater.deadband_w", "Totband", "num", { unit: "W", placeholder: "20", help: "Unempfindlichkeit: eine neue Leistungsvorgabe wird erst gesendet, wenn sie um mehr als diesen Wert von der letzten abweicht. Kleiner = feiner, aber unruhiger", show: d => !(d.heater?.stages_w || []).length }],
      ["heater.step_w", "Regelschritt", "num", { unit: "W", placeholder: "1", help: "stufenlos: Vorgabe auf diese Schrittweite runden (z. B. 10 W)", show: d => !(d.heater?.stages_w || []).length }],
      ["heater.gain", "Regelgeschwindigkeit", "num", { placeholder: "1.0", help: "Anteil der Abweichung je Regelzyklus (0,05–1). Kleiner = ruhiger, weniger Überschwingen", show: d => !(d.heater?.stages_w || []).length }],
      ["heater.max_temp_c", "Abschalten ab Temperatur", "num", { unit: "°C" }], ["heater.priority", "Priorität (höher = zuerst)", "num"], parent],
    heatpump: [["heatpump.mode", "Betriebsart", "sel", { options: [["pv", "PV – bei Überschuss Einschaltempfehlung / Anlaufbefehl"], ["normal", "Normalbetrieb (Zustand 2)"], ["on", "Immer Anlaufbefehl (Zustand 4)"], ["lock", "Sperre (Zustand 1, EVU-Sperre)"]] }],
      ["heatpump.recommend_w", "Einschaltempfehlung ab Überschuss", "num", { unit: "W", help: "Zustand 3: die Wärmepumpe darf die Solltemperatur anheben", show: d => (d.heatpump?.mode || "pv") === "pv" }],
      ["heatpump.force_w", "Anlaufbefehl ab Überschuss", "num", { unit: "W", help: "Zustand 4: die Wärmepumpe startet sofort", show: d => (d.heatpump?.mode || "pv") === "pv" }],
      ["heatpump.force_min_soc", "Anlaufbefehl erst ab Speicher-SOC", "num", { unit: "%", show: d => (d.heatpump?.mode || "pv") === "pv" }],
      ["heatpump.power_w", "Typische Leistungsaufnahme", "num", { unit: "W", help: "wird für die Überschussverteilung angenommen, solange die Wärmepumpe keine Leistung meldet" }],
      ["heatpump.min_state_s", "Mindestdauer je Zustand", "num", { unit: "s", help: "schützt den Verdichter vor häufigem Takten" }],
      ["heatpump.priority", "Priorität (höher = zuerst)", "num"], parent],
    switch: [["switch.mode", "Betriebsart", "sel", { options: [["manual", "Manuell – EMS schaltet nur bei Lastabschaltung"], ["pv", "PV – einschalten bei Überschuss"], ["threshold", "Schwellwert – nach Messwert schalten"], ["on", "Immer ein"], ["off", "Aus"]] }],
      ["switch.threshold_source", "Messwert", "sel", { options: [["battery_soc", "Speicher-SOC (%)"], ["surplus", "PV-Überschuss (W)"], ["grid_export", "Einspeisung (W)"], ["grid_import", "Netzbezug (W)"], ["pv_power", "PV-Leistung (W)"]], show: d => d.switch?.mode === "threshold" }],
      ["switch.on_above", "Einschalten ab", "num", { show: d => d.switch?.mode === "threshold" }],
      ["switch.off_below", "Ausschalten unter", "num", { help: "kleiner als „Einschalten ab“ wählen (Hysterese)", show: d => d.switch?.mode === "threshold" }],
      ["switch.power_w", "Leistung im eingeschalteten Zustand", "num", { unit: "W" }], ["switch.sheddable", "Darf bei Überlast abgeschaltet werden", "bool"],
      ["switch.min_on_s", "Mindest-Einschaltzeit", "num", { unit: "s" }], ["switch.min_off_s", "Mindest-Ausschaltzeit", "num", { unit: "s" }],
      ["switch.priority", "Priorität (höher = zuerst)", "num"], parent],
  };
  const flowKinds = ["inverter", "hybrid", "ems", "meter", "wallbox", "heater", "switch", "heatpump"];
  const fn = kind && flowKinds.includes(kind) ? [
    ["function", "Funktion im EMS", "sel", { options: [["flow", "Energiefluss"], ["monitor", "Nur Monitoring"]],
      info: "Energiefluss: Die Werte des Geräts gehen in die Anlagenwerte ein (Erzeugung, Speicher, Netz, Verbrauch) – damit in Übersicht, Energiestatistik, Wirtschaftlichkeit, Regelung und Logik-Bausteine mit Anlagenwerten; steuerbare Geräte können geregelt werden. Nur Monitoring: Das Gerät wird gelesen und aufgezeichnet, seine Werte erscheinen auf der Geräteseite und im Verlauf, zählen aber nirgends mit und es wird nicht geregelt. Beispiel: Ein anderes EMS (z. B. smart1) liefert schon die Gesamterzeugung – dann die einzelnen Wechselrichter auf „Nur Monitoring“ stellen, oder umgekehrt beim anderen EMS die Erzeugung abwählen." }],
    ...(kind === "ems" || kind === "hybrid" ? [
      ["flow_pv", "Erzeugung dieses Geräts im Energiefluss zählen", "bool", { show: d => (d.function || "flow") === "flow",
        info: "Aus, wenn die Erzeugung schon über andere Geräte (z. B. die einzelnen Wechselrichter) im EMS gezählt wird – dann zählen nur Netz und Speicher dieses Geräts." }],
      ["flow_battery", "Speicher dieses Geräts im Energiefluss zählen", "bool", { show: d => (d.function || "flow") === "flow",
        info: "Aus, wenn derselbe Speicher schon über ein anderes Gerät im EMS eingebunden ist." }]] : []),
    ...(kind === "ems" ? [["pv_excludes", "Nicht in der PV-Summe dieses Geräts enthalten", "multi", {
      options: (devices || []).filter(d => ["inverter", "hybrid"].includes(d.kind) && d.id !== selfId).map(d => [d.id, d.name]),
      none: "Kein Wechselrichter als eigenes Gerät eingebunden.",
      show: d => (d.function || "flow") === "flow" && d.flow_pv !== false,
      help: "Angekreuzte Wechselrichter zählen zusätzlich zur PV-Summe, ohne Warnung vor Doppelzählung. Sie müssen selbst im Energiefluss sein.",
      info: "Der andere Energiemanager (z. B. smart1) liefert eine PV-Summe. Fehlt darin ein Wechselrichter, wird der Hausverbrauch zu niedrig angezeigt. Diesen Wechselrichter als eigenes Gerät einbinden, in den Energiefluss aufnehmen und hier ankreuzen. Nicht ankreuzen: Wechselrichter, die in der Summe schon enthalten sind – die bleiben auf „Nur Monitoring“." }]] : []),
  ] : [];
  return { common, specific: [...fn, ...(by[kind] || [])], extra: [["enabled", "Gerät aktiv (Messwerte lesen)", "bool"], ["control.active", "Regelung durch das EMS freigegeben", "bool", { help: "Neue Geräte starten ohne Regelung. Erst wenn das hier an ist und die Funktion „Energiefluss“ gewählt ist, gibt das EMS dem Gerät Leistungen oder Schaltbefehle vor." }], ["timeout_s", "Zeitlimit Kommunikation", "num", { unit: "s" }],
    ...(kind === "meter" ? [] : [["min_write_s", "Mindestabstand Regelbefehle", "num", { unit: "s", help: "leer = Vorgabe des Geräts (Wallboxen 5 s, KEBA P40 5,5 s, OCPP 10 s, sonst jeder Durchlauf). Abschalten und Drosseln zum Schutz gehen sofort" }]])] };
}

// Empfehlung für die Notstromreserve: Nacht von Sonnenuntergang bis Sonnenaufgang, dazu die Fehlmenge am Tag danach laut Prognose
const BK_LOAD = { season: "gemessener Verbrauch in dieser Jahreszeit", daily: "Tagesverbrauch dieser Jahreszeit aus dem Import, Tagesverlauf der letzten Wochen", recent: "gemessener Verbrauch der letzten 30 Tage", base: "eingestellte Grundlast (noch zu wenig Messwerte)" };
const BK_PV = { forecast: "Wetterprognose mit Sicherheitsabschlag", measured: "gemessene Erzeugung in dieser Jahreszeit an einem eher trüben Tag, weil für diesen Tag keine Prognose vorliegt", model: "geschätzte Erzeugung an einem eher trüben Tag, weil für diesen Tag keine Prognose vorliegt" };
const MONTHS_SHORT = ["Jän", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"];
function BackupAdvice({ id, battery, onTake, title, live }) {
  const src = battery || {}, auto = !!src.backup_auto, [r, setR] = useState(null), [err, setErr] = useState(null);
  // automatisch: es gilt die Empfehlung innerhalb der Grenzen
  const lo = src.backup_auto_min ?? 30, hi = src.backup_auto_max ?? 80;
  const b = { ...src, backup_soc: !auto ? src.backup_soc : live ?? (r?.soc != null ? Math.min(Math.max(r.soc, lo), hi) : null) };
  useEffect(() => {
    const q = new URLSearchParams(Object.entries({ capacity_wh: b.capacity_wh, max_soc: b.max_soc, soc: b.backup_soc }).filter(([k, v]) => v != null && v !== "" && (v > 0 || (k === "soc" && v >= 0))));
    let on = true;
    const t = setTimeout(() => api(`/api/devices/${id}/backup?${q}`).then(x => { if (on) { setR(x); setErr(null); } }).catch(e => { if (on) setErr(e.message); }), 300);
    return () => { on = false; clearTimeout(t); };
  }, [id, b.capacity_wh, b.max_soc, b.backup_soc]);
  if (err) return html`<div class="alert warn small">Empfehlung nicht verfügbar: ${err}</div>`;
  if (!r) return html`<p class="muted small">Empfehlung wird berechnet …</p>`;
  const now = new Date().getMonth(), hrs = (h) => h >= r.cover_max_h ? `über ${r.cover_max_h} h` : h < 1 ? "nicht einmal 1 h" : `rund ${h} h`, sun = `${r.pv_source === "forecast" ? "laut Prognose" : "ohne Prognose, eher trüber Tag:"} ${kWh(r.pv_day_wh)} bei ${kWh(r.load_day_wh)} Verbrauch`;
  const low = r.soc != null && b.backup_soc != null && b.backup_soc < r.soc - 5;
  return html`<div class="alert small" style="margin-top:12px">
    ${title && html`<div><strong>${title}</strong></div>`}
    ${r.soc == null ? html`<strong>Empfehlung Notstromreserve:</strong> Bedarf rund ${kWh(r.need_wh)}. Für den Ladestand bitte die Speicherkapazität eintragen.` : html`
      <div class="row" style="align-items:center"><span style="flex:1"><strong>Empfehlung Notstromreserve: ${r.soc} %</strong> – für die Nacht von ${r.sunset} bis ${r.sunrise} Uhr rund ${kWh(r.night_wh)}${r.extra_wh >= 50 ? `, für den Morgen und Tag danach ${kWh(r.extra_wh)}` : ""}</span>
        ${onTake && !auto && b.backup_soc !== r.soc && html`<button class="small" onClick=${() => onTake(r.soc)}>${r.soc} % übernehmen</button>`}</div>
      <div>Am Tag danach ${r.left_wh <= 0.05 * r.need_wh ? `lädt die PV dieses Wechselrichters den Speicher wieder auf (${sun}).`
        : r.pv_day_wh >= r.load_day_wh ? `deckt die PV dieses Wechselrichters den Verbrauch, lädt den Speicher aber nur zum Teil wieder auf (${sun}).`
        : `reicht die PV dieses Wechselrichters nicht für den Verbrauch (${sun}). Die Fehlmenge ist eingerechnet.`}</div>
      ${!r.enough && html`<div>Der Speicher ist dafür zu klein: Voll reicht er ab Sonnenuntergang ${hrs(r.cover_h)}. ${r.night_enough ? `Für die Nacht allein genügen ${r.night_soc} %. ` : ""}Ein niedrigerer Wert lässt mehr für den Alltag übrig.</div>`}
      ${r.cover_set_h != null && b.backup_soc != null && html`<div>${low ? "⚠ " : ""}${auto ? (live != null ? "Automatisch, derzeit gilt:" : "Automatisch, mit diesen Grenzen gilt:") : "Eingetragen:"} ${b.backup_soc} % – reicht ab Sonnenuntergang ${hrs(r.cover_set_h)}.</div>`}
      <div class="row" style="gap:4px 12px;margin:8px 0" role="list" aria-label="Empfehlung je Monat, nur die Nacht"><span class="muted">Nur die Nacht, je Monat:</span>${r.months.map((v, i) => html`<span role="listitem" key=${i} style=${i === now ? "font-weight:700" : ""}>${MONTHS_SHORT[i]} ${v} %</span>`)}</div>`}
    <details><summary class="muted">So wird gerechnet</summary><div class="muted" style="margin-top:6px">
      Die Reserve überbrückt die Nacht von Sonnenuntergang bis Sonnenaufgang. Danach versorgt die PV dieses Wechselrichters das Haus und lädt den Speicher wieder auf. Bis sie den Verbrauch deckt, und wenn sie ihn den ganzen Tag nicht deckt, kommt die Fehlmenge dazu.
      Verbrauch: ${BK_LOAD[r.load_source]}, mit 10 % Zuschlag${r.shed ? ", ohne Wallboxen und Heizstäbe, soweit sie eigens gemessen sind" : ""}. PV am Tag danach: ${BK_PV[r.pv_source]}.${" "}
      ${auto ? "Das EMS übernimmt die Empfehlung innerhalb der Grenzen: Anheben sofort, Absenken höchstens einmal am Tag." : "Der eingetragene Wert ändert sich nicht von selbst – im Herbst und Frühjahr anpassen oder die Automatik einschalten."}</div></details></div>`;
}

function DeviceWizard({ mode, dev, catalog, devices, onClose, onSaved, preset }) {
  const editing = mode === "edit";
  const pe = preset && catalog.find(c => c.id === preset.driver);
  const [step, setStep] = useState(editing || pe ? 2 : 0);
  const [kind, setKind] = useState(editing || mode === "replace" ? dev.kind : pe ? pe.kind : null);
  const [cfg, setCfg] = useState(editing ? structuredClone(dev.config)
    : mode === "replace" ? { ...structuredClone(dev.config), name: dev.name, driver: undefined, enabled: true }
    : pe ? { ...kindDefaults(pe.kind), enabled: true, driver: pe.id, host: preset.host || "", port: preset.port && preset.port !== pe.port ? preset.port : null,
      unit_id: preset.unit_id ?? null, name: preset.name || pe.name, options: paramDefaults(pe) } : { enabled: true });
  const [test, setTest] = useState(null);
  const [compat, setCompat] = useState(null);
  const [busy, setBusy] = useState(false);
  const entry = catalog.find(c => c.id === cfg.driver);
  // Ergebnisse gelten nur für die geprüften Verbindungsdaten
  useEffect(() => setCompat(null), [cfg.driver, cfg.host, cfg.port, cfg.unit_id]);
  const doCompat = async () => { setBusy(true); try { setCompat(await api("/api/devices/compat", { method: "POST", body: { config: cfg, device_id: editing ? dev.id : null } })); } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const choose = (e, extra = {}) => { setKind(e.kind); setCfg({ ...kindDefaults(e.kind), ...cfg, driver: e.id, port: extra.port ?? null, unit_id: extra.unit_id ?? null, host: extra.host ?? cfg.host ?? "", name: cfg.name || extra.name || e.name, options: { ...paramDefaults(e), ...(cfg.driver === e.id ? cfg.options : {}) }, ...extra.cfg }); setTest(null); setStep(2); };
  // Verbindungsart wechseln: Name und Regelung bleiben, Port/Unit-ID/Optionen kommen vom neuen Eintrag
  const switchVariant = (id) => { const e = catalog.find(c => c.id === id); if (!e) return;
    setCfg(c => ({ ...c, driver: e.id, port: null, unit_id: null, options: paramDefaults(e), name: !c.name || c.name === entry?.name ? e.name : c.name, host: (entry?.protocol === "ocpp") !== (e.protocol === "ocpp") || e.protocol === "mqtt" || entry?.protocol === "mqtt" ? "" : c.host }));
    setTest(null); };
  const doTest = async () => { setBusy(true); try { setTest(await api("/api/devices/test", { method: "POST", body: { config: cfg } })); } catch (e) { setTest({ ok: false, error: e.message }); } finally { setBusy(false); } };
  const save = async () => {
    setBusy(true);
    try {
      if (editing) await api(`/api/devices/${dev.id}`, { method: "PUT", body: { config: cfg } });
      else await api("/api/devices", { method: "POST", body: { config: { ...cfg, kind }, replace_id: mode === "replace" ? dev.id : null } });
      toast(editing ? "Gespeichert" : mode === "replace" ? "Gerät ersetzt – vorerst nur Monitoring" : "Gerät hinzugefügt – vorerst nur Monitoring"); onSaved();
    } catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const allFields = kind && deviceFields(kind, entry, devices, dev?.id, editing ? dev?.live?.missing : null);
  // Neue Geräte starten immer als „Nur Monitoring“ ohne Regelung – Funktion und Freigabe erst nach dem Anlegen
  const later = ["function", "flow_pv", "flow_battery", "pv_excludes", "control.active"];
  // Beim Bearbeiten stehen Funktion, Einbauort und Datenpunkte gesammelt unter Geräte → Zuordnung
  const moved = ["function", "flow_pv", "flow_battery", "pv_excludes", "grid_meter", "meter.role", "invert_grid", "parent_meter"];
  const fields = !allFields ? allFields : editing ? { ...allFields, specific: allFields.specific.filter(f => !moved.includes(f[0])) } : { ...allFields, specific: allFields.specific.filter(f => !later.includes(f[0])), extra: allFields.extra.filter(f => !later.includes(f[0])) };
  const title = editing ? `${dev.name} bearbeiten` : mode === "replace" ? `${dev.name} ersetzen` : "Gerät hinzufügen";
  const onField = (p, v) => setCfg(c => set(c, p, v));
  const lack = fields ? missingFields([...fields.common, ...fields.specific], cfg) : [];
  const values = test?.values || dev?.live?.values || {};
  const raw = dev?.live?.raw || {};
  const rawMeta = dev?.live?.raw_meta || {};
  return html`<${Dialog} title=${title} onClose=${onClose} footer=${step === 2 && html`
      <button onClick=${doTest} disabled=${busy || !cfg.host}>Verbindung testen</button><button onClick=${doCompat} disabled=${busy || !cfg.host} title="Liest Modell, Software und Funktionen aus – es wird nichts geschrieben">${busy ? "Prüfe …" : "Kompatibilität prüfen"}</button><span style="flex:1"></span>
      ${!editing && html`<button onClick=${() => setStep(mode === "replace" ? 1 : 0)}>Zurück</button>`}
      <button class="primary" onClick=${save} disabled=${busy || !cfg.host || !cfg.driver}>${editing ? "Speichern" : mode === "replace" ? "Ersetzen" : "Hinzufügen"}</button>`}>
    ${!editing && html`<div class="steps"><span class=${step === 0 ? "on" : ""}>1 · Netze & Suche</span><span class=${step === 1 ? "on" : ""}>2 · Modell wählen</span><span class=${step === 2 ? "on" : ""}>3 · Einstellungen</span></div>`}
    ${mode === "replace" && step < 2 && html`<div class="alert">Das neue Gerät übernimmt die Messreihe von <strong>${dev.name}</strong>. Das alte Gerät wird archiviert.</div>`}
    ${step === 0 && html`<${DiscoveryStep} catalog=${catalog} devices=${devices || []} onSaved=${onSaved} multi=${mode !== "replace"} onPick=${(r) => { const e = catalog.find(c => c.id === r.driver); if (e) choose(e, { host: r.host, port: r.port, unit_id: r.unit_id, name: r.name }); else { setCfg({ ...cfg, host: r.host, port: r.port }); setStep(1); } }} onManual=${() => setStep(1)} />`}
    ${step === 1 && html`<${CatalogStep} catalog=${catalog} kind=${kind} setKind=${setKind} onPick=${(e) => choose(e, { host: cfg.host, port: cfg.port })} />`}
    ${step === 2 && fields && html`
      <div class="row" style="margin-bottom:12px"><span class="badge">${KIND[kind]}</span><strong>${entry?.name || cfg.driver}</strong>
        ${entry && !entry.verified && html`<span class="badge"><i class="dot warn"></i>Profil noch nicht am Gerät bestätigt</span>`}
        ${!editing && html`<button class="ghost small" onClick=${() => setStep(1)}>ändern</button>`}</div>
      ${variants(entry, catalog).length > 1 && html`<div class="fields" style="margin-bottom:12px"><label class="f" for="conn-sel"><span>Verbindung</span>
        <select id="conn-sel" value=${entry.id} onChange=${e => switchVariant(e.target.value)}>
          ${variants(entry, catalog).map(v => html`<option value=${v.id}>${v.protocol_label || v.protocol} – ${v.name.startsWith(v.vendor) ? v.name : `${v.vendor} ${v.name}`}</option>`)}</select>
        <span class="help">Je nach Netzwerk kann eine andere Verbindungsart nötig sein (z. B. MQTT über einen Broker, OCPP wenn sich die Wallbox selbst verbindet).</span></label></div>`}
      ${!editing && html`<div class="alert small">Neue Geräte starten als <strong>„Nur Monitoring“</strong>: Das EMS liest und zeichnet auf, zählt die Werte aber nicht mit und regelt nichts. Nach der Prüfung unter Geräte „In Energiefluss aufnehmen“ und danach „Regelung freigeben“ wählen.${mode === "replace" ? ` Bis dahin fehlen die Werte von „${dev.name}“ in Energiefluss und Regelung.` : ""}</div>`}
      ${entry?.hint && html`<div class="alert small">${entry.hint}</div>`}
      <${Fields} fields=${fields.common} data=${cfg} onChange=${onField} />
      ${editing && html`<div class="alert small">Funktion im Energiefluss, Einbauort und Datenpunkte: <a href="#/assign" onClick=${onClose}>Geräte → Zuordnung</a></div>`}
      ${fields.specific.length > 0 && html`<h3>Regelung</h3><${Fields} fields=${fields.specific} data=${cfg} onChange=${onField} />`}
      ${kind === "hybrid" && cfg.battery?.backup && (editing ? html`<${BackupAdvice} id=${dev.id} battery=${cfg.battery} onTake=${v => onField("battery.backup_soc", v)} />` : html`<p class="muted small">Die Empfehlung für die Notstromreserve erscheint nach dem Anlegen unter „Bearbeiten“.</p>`)}
      ${lack.length > 0 && html`<div class="alert warn small" role="status"><strong>Pflichtangaben fehlen:</strong> ${lack.map(f => f[1]).join(", ")}. ${editing ? "" : "Das Gerät lässt sich anlegen und lesen. "}Die Regelung lässt sich erst freigeben, wenn sie eingetragen sind.</div>`}
      <details><summary class="muted">Erweitert</summary><div style="margin-top:12px"><${Fields} fields=${fields.extra} data=${cfg} onChange=${onField} /></div></details>
      <div>${compat && html`<${CompatResult} res=${compat} catalog=${catalog} onSwitch=${(id) => { const { port, unit_id } = cfg; switchVariant(id); setCfg(c => ({ ...c, port, unit_id })); }} />`}</div>
      ${test && html`<div class=${`alert ${test.ok ? "" : "err"}`} style="margin-top:12px">${test.ok ? html`<strong>✓ Verbindung erfolgreich</strong> – ${test.vendor} ${test.model}` : html`<strong>Keine Verbindung:</strong> ${test.error}`}</div>`}
      ${Object.keys(values).length > 0 && html`<h3>Messwerte</h3><p class="muted small">Aufzeichnung und Übersicht je Datenpunkt: Geräte → Zuordnung.</p>
        <table><thead><tr><th>Wert</th><th class="r">Aktuell</th></tr></thead><tbody>
        ${Object.entries({ ...raw, ...values }).filter(([, v]) => typeof v === "number").map(([k, v]) => { const pm = rawMeta[k] || {};
          return html`<tr><td>${METRIC[k] || pm.label || k}</td><td class="r">${fmtMetric(k, v, pm.unit ?? undefined)}</td></tr>`; })}
        </tbody></table>`}`}
  </${Dialog}>`;
}

// Ergebnis der Kompatibilitätsprüfung; schlägt sie ein anderes Profil vor, lässt es sich direkt übernehmen
const COMPAT_ICON = { ok: ["✓", "Passt"], info: ["ℹ", "Hinweis"], warn: ["⚠", "Einschränkung"], fail: ["✕", "Problem"] };
const CompatResult = ({ res, catalog, onSwitch }) => html`<div class=${`alert ${res.result === "ok" ? "" : res.result === "fail" ? "err" : "warn"}`} style="margin-top:12px" role="status">
  <strong>${res.title}</strong> – ${res.model.startsWith(res.vendor) ? res.model : `${res.vendor} ${res.model}`}
  <table class="small" style="margin-top:8px"><tbody>${res.items.map(i => { const e = i.suggest && catalog.find(c => c.id === i.suggest); return html`<tr key=${i.label}>
    <td><span role="img" aria-label=${COMPAT_ICON[i.state][1]} title=${COMPAT_ICON[i.state][1]}>${COMPAT_ICON[i.state][0]}</span></td><td><strong>${i.label}</strong></td>
    <td>${i.text}${e && html` <button class="small" onClick=${() => onSwitch(e.id)}>Profil „${e.name}“ übernehmen</button>`}</td></tr>`; })}</tbody></table></div>`;

// smart1 Local API: Übernahme-Assistent – Geräteinfo, Zuordnung PV/Netz/Speicher, Auswahl der aufzuzeichnenden Werte
const S1_MAP = [["item_pv", "PV-Leistung", "W"], ["item_import", "Netzbezug", "W"], ["item_export", "Einspeisung", "W"],
  ["item_charge", "Speicher-Ladeleistung", "W"], ["item_discharge", "Speicher-Entladeleistung", "W"], ["item_soc", "Ladestand (SOC)", "%"]];
const S1_POWER = ["w", "kw", "mw"];
const S1_INFO = { FullVersion: "Firmware", Version: "Firmware (kurz)", VersionReleaseDate: "Firmware-Datum", SerialNumber: "Seriennummer", HardwareRevision: "Hardware", ProductionDate: "Produktionsdatum", SystemStatus: "Systemstatus", SystemStatusCode: "Systemstatus-Code", Watchdog: "Watchdog" };
const S1_TYPE = { counter: "Zähler", regulation: "Regelung", sensor: "Sensor", onewire: "Temperaturfühler", input: "Eingang", calculation: "Berechnung", virtual: "virtuell" };
// smart1-Konfiguration (Local API oder Sicherungsdatei) → EMS-Geräte, eigene Profile, PV-Dachflächen, Handwerte
const S1_COUNT = { battery: "Speicher", riometer: "Messgeräte", remoteio: "Remote-IO-Geräte", remotesensor: "Sensoren", remotecounter: "Zähler",
  regulation: "Regelungen", calculationcounter: "Rechenzähler", arithmetic: "Rechenwerte", reduction: "Netzreduktion", ezaregulator: "EZA-Regler", batterypool: "Speicher-Cluster" };
function Smart1ConfigImport({ dev, upload, onClose, onSaved }) {
  const [res, setRes] = useState(null);
  const [err, setErr] = useState(null);
  const [busy, setBusy] = useState(false);
  const [sel, setSel] = useState({ devices: new Set(), planes: new Set(), regulations: new Set() });
  const [done, setDone] = useState(null);
  const [cat] = usePoll(() => api("/api/logic/catalog"), 0);
  const blockName = (t) => cat?.find(c => c.type === t)?.name || t;
  const take = (r) => { setRes(r); setSel({ devices: new Set(r.proposals.filter(p => !p.exists).map(p => p.key)), planes: new Set(r.planes.map(p => p.field)),
    regulations: new Set(r.regulations.filter(x => x.auto).map(x => x.id)) }); };
  const load = async () => { setBusy(true); setErr(null); try { take(await api(`/api/devices/${dev.id}/smart1/config`)); } catch (e) { setErr(e.message); } finally { setBusy(false); } };
  useEffect(() => { if (dev) load(); }, []);
  const onFile = async (f) => {
    if (!f) return; setBusy(true); setErr(null);
    try {
      const r = await fetch("/api/smart1/config/upload", { method: "POST", headers: { "X-Requested-With": "ems", "Content-Type": "application/octet-stream" }, body: f, credentials: "same-origin" });
      const j = await r.json(); if (!r.ok) throw new Error(j.detail || `Fehler ${r.status}`); take(j);
    } catch (e) { setErr(e.message); } finally { setBusy(false); }
  };
  const tog = (k, v) => { const n = new Set(sel[k]); n.has(v) ? n.delete(v) : n.add(v); setSel({ ...sel, [k]: n }); };
  const apply = async () => {
    setBusy(true);
    try { setDone(await api("/api/smart1/config/apply", { method: "POST", body: { devices: [...sel.devices], planes: [...sel.planes], regulations: [...sel.regulations] } })); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const n = sel.devices.size + sel.planes.size + sel.regulations.size;
  const footer = done ? html`<span style="flex:1"></span><button class="primary" onClick=${onSaved}>Schließen</button>`
    : res && html`<span class="small muted" style="flex:1">Neue Geräte starten als „Nur Monitoring“ – erst nach Prüfung der Werte in den Energiefluss aufnehmen und die Regelung freigeben.</span>
      <button onClick=${onClose}>Abbrechen</button><button class="primary" disabled=${busy || !n} onClick=${apply}>${busy ? "Übernehme …" : `${n} Einträge übernehmen`}</button>`;
  const chk = (k, v, dis) => html`<input type="checkbox" aria-label="übernehmen" disabled=${dis} checked=${sel[k].has(v)} onChange=${() => tog(k, v)} />`;
  return html`<${Dialog} title=${dev ? `smart1-Konfiguration – ${dev.name}` : "smart1-Konfiguration übernehmen"} onClose=${onClose} footer=${footer}>
    ${done ? html`<p><strong>Übernommen:</strong> ${done.devices.length} Gerät(e)${done.profiles.length ? `, ${done.profiles.length} eigene(s) Profil(e)` : ""}, ${done.planes} PV-Dachfläche(n), ${done.blocks} Handwert(e) in der Logik.</p>
      ${done.devices.length > 0 && html`<ul class="small">${done.devices.map(d => html`<li>${d.name}</li>`)}</ul>`}
      ${done.errors.length > 0 && html`<div class="alert warn small">${done.errors.map(e => html`<div>${e}</div>`)}</div>`}
      <p class="small muted">Nächste Schritte: unter Geräte die Messwerte prüfen, Unit-IDs bei Bedarf anpassen, dann „In Energiefluss aufnehmen“ und die Regelung freigeben. PV-Dachflächen stehen unter Regelung → Prognose (Ausrichtung prüfen: 0° = Süd).</p>`
    : !res ? html`
      ${upload && html`<p>Im Konfigurationsprogramm des smart1 eine <strong>Sicherung (.s1conf)</strong> speichern und hier auswählen. Die Datei wird nur gelesen; übernommen werden Geräte mit Netzwerkadresse, Speicherdaten, PV-Felder und Handwerte – keine Passwörter oder Lizenzen.</p>
        <input type="file" accept=".s1conf,.s1c,.conf,.tar,.gz" aria-label="Sicherungsdatei" onChange=${e => onFile(e.target.files[0])} />`}
      ${busy && html`<p class="muted">Lese Konfiguration …</p>`}
      ${err && html`<div class="alert warn">${err}</div>${dev && html`<p class="small">Alternativ: Sicherungsdatei (.s1conf) hochladen.</p><input type="file" accept=".s1conf,.s1c,.conf,.tar,.gz" aria-label="Sicherungsdatei" onChange=${e => onFile(e.target.files[0])} />`}`}`
    : html`
      <p class="small muted">Konfiguration ${res.version ? `Version ${res.version}` : ""} · ${Object.entries(res.counts).filter(([k]) => S1_COUNT[k]).map(([k, v]) => `${v} ${S1_COUNT[k]}`).join(" · ")}${res.modbus_server_registers ? ` · Modbus-Server mit ${res.modbus_server_registers} Registern (vergleichbar: API → Modbus-Server)` : ""}</p>
      <h3 class="small">Geräte</h3>
      ${!res.proposals.length ? html`<p class="muted small">Keine Geräte mit Netzwerkadresse gefunden.</p>` : html`<div class="scroll"><table><thead><tr><th></th><th>Gerät</th><th>EMS-Profil</th><th>Adresse</th><th>Hinweise</th></tr></thead><tbody>
        ${res.proposals.map(p => html`<tr class=${sel.devices.has(p.key) ? "hl" : ""}><td>${chk("devices", p.key)}</td>
          <td><strong>${p.name}</strong><br /><span class="small muted">${KIND[p.kind] || p.kind} · ${p.source}</span></td>
          <td class="small">${p.profile ? html`neues eigenes Profil<br /><code>${p.driver}</code>` : html`<code>${p.driver}</code>`}</td><td class="small">${p.host}</td>
          <td class="small">${p.exists && html`<div class="warn-t">schon vorhanden als „${p.exists_name}“</div>`}${p.notes.map(x => html`<div>${x}</div>`)}</td></tr>`)}
      </tbody></table></div>`}
      ${res.unsupported.length > 0 && html`<details class="small"><summary>${res.unsupported.length} nicht automatisch übernehmbar</summary><ul>${res.unsupported.map(u => html`<li><strong>${u.name}</strong> (${u.type}): ${u.reason}</li>`)}</ul></details>`}
      ${res.planes.length > 0 && html`<h3 class="small" style="margin-top:12px">PV-Felder → Dachflächen der PV-Prognose</h3><div class="scroll"><table><thead><tr><th></th><th>Feld</th><th class="r">kWp</th><th class="r">Neigung</th><th class="r">Ausrichtung</th><th>Wechselrichter</th></tr></thead><tbody>
        ${res.planes.map(p => html`<tr><td>${chk("planes", p.field)}</td><td>${p.name}</td><td class="r">${nf2.format(p.kwp)}</td><td class="r">${nf0.format(p.tilt)}°</td><td class="r">${nf0.format(p.azimuth)}°</td><td class="small">${p.inverters.join(", ")}</td></tr>`)}
      </tbody></table></div>`}
      ${res.regulations.length > 0 && html`<h3 class="small" style="margin-top:12px">Regelungen des smart1</h3>
        <p class="small muted">Handwerte werden als Logik-Baustein „Handwert“ angelegt. Andere Regelungen verweisen auf smart1-interne Zähler und werden unter Regelung → Logik & Regeln mit dem genannten Baustein nachgebaut.</p>
        <div class="scroll"><table><thead><tr><th></th><th>Regelung</th><th>Typ</th><th>EMS-Baustein</th></tr></thead><tbody>
        ${res.regulations.map(r => html`<tr><td>${r.auto ? chk("regulations", r.id) : ""}</td><td>${r.name}${r.on ? "" : html` <span class="badge">aus</span>`}</td><td class="small">${r.type}</td>
          <td class="small">${r.auto ? `Handwert (${nf1.format(r.value)})` : r.block ? blockName(r.block) : "–"}</td></tr>`)}
      </tbody></table></div>`}`}
  </${Dialog}>`;
}

function Smart1Import({ dev, onClose, onSaved }) {
  const [inv, setInv] = useState(null), [err, setErr] = useState(null), [busy, setBusy] = useState(false);
  const [opts, setOpts] = useState({}), [sel, setSel] = useState({}), [q, setQ] = useState("");
  const load = async () => {
    setErr(null); setInv(null);
    try {
      const r = await api(`/api/devices/${dev.id}/smart1/inventory`);
      setInv(r); setSel({ ...r.sensors });
      setOpts({ ...r.suggest, use_pv: r.options.use_pv ?? true, use_battery: r.options.use_battery ?? true });
    } catch (e) { setErr(e.message); }
  };
  useEffect(() => { load(); }, []);
  const upd = (k, patch, unit) => setSel(s => ({ ...s, [k]: { record: false, dashboard: false, label: null, unit: unit || null, ...s[k], ...patch } }));
  const setMany = (keys, rec) => setSel(s => { const n = { ...s }; keys.forEach(([k, u]) => { n[k] = { dashboard: false, label: null, unit: u || null, ...n[k], record: rec }; }); return n; });
  const save = async () => {
    setBusy(true);
    try {
      const r = await api(`/api/devices/${dev.id}/smart1/apply`, { method: "POST", body: { options: opts, sensors: sel } });
      toast(`Übernommen – ${r.recorded} Werte werden aufgezeichnet`); onSaved();
    } catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const num = (v, u) => v == null ? "–" : `${Number(v).toLocaleString("de-AT", { maximumFractionDigits: 2 })}${u ? ` ${u}` : ""}`;
  const match = (it) => !q || it.name.toLowerCase().includes(q.toLowerCase()) || (it.type || "").toLowerCase().includes(q.toLowerCase());
  const rows = (list) => list.filter(match).map(it => { const sc = sel[it.key] || {};
    return html`<tr><td>${it.name}${!it.valid && html` <span class="muted small">(ungültig)</span>`}</td><td class="muted small">${S1_TYPE[(it.type || "").toLowerCase()] || it.type || ""}</td>
      <td class="r">${num(it.value, it.unit)}</td>
      <td><input aria-label=${`Bezeichnung ${it.name}`} value=${sc.label || ""} placeholder=${it.name} onInput=${e => upd(it.key, { label: e.target.value || null }, it.unit)} /></td>
      <td><input type="checkbox" aria-label=${`${it.name} aufzeichnen`} checked=${!!sc.record} onChange=${e => upd(it.key, { record: e.target.checked }, it.unit)} /></td>
      <td><input type="checkbox" aria-label=${`${it.name} auf Übersicht`} checked=${!!sc.dashboard} onChange=${e => upd(it.key, { dashboard: e.target.checked }, it.unit)} /></td></tr>`; });
  const head = html`<thead><tr><th>Element</th><th>Art</th><th class="r">Aktuell</th><th>Bezeichnung im EMS</th><th>Aufzeichnen</th><th>Übersicht</th></tr></thead>`;
  const nRec = Object.values(sel).filter(s => s.record).length;
  return html`<${Dialog} title=${`Aus smart1 übernehmen – ${dev.name}`} onClose=${onClose} footer=${inv && html`
      <span class="muted small">${nRec} aufgezeichnet</span><span style="flex:1"></span>
      <button onClick=${onClose}>Abbrechen</button><button class="primary" disabled=${busy} onClick=${save}>Übernehmen</button>`}>
    ${!inv && !err && html`<p class="muted">Lese den smart1 aus (Geräteinfo, Elemente, Zähler, Wechselrichter) …</p>`}
    ${err && html`<div class="alert err">${err}</div><p class="muted small">Prüfe Adresse, Port 20000 und das Local-API-Passwort (Unlock Key) unter „Bearbeiten“.</p><button onClick=${load}>Erneut versuchen</button>`}
    ${inv && html`
      <p class="muted small">Nur lesend: am smart1 wird nichts verändert. Übernommen werden die Zuordnung für die Anlage und die Werte, die das EMS aufzeichnen bzw. auf der Übersicht zeigen soll.</p>
      ${Object.keys(inv.info).length > 0 && html`<details open><summary><strong>Geräteinfo</strong></summary><dl class="kv" style="margin:6px 0 10px">
        ${Object.entries(inv.info).map(([k, v]) => html`<dt>${S1_INFO[k] || k}</dt><dd>${String(v)}</dd>`)}</dl></details>`}
      <h3>Zuordnung für die Anlage</h3>
      <p class="small">${S1_MAP.map(([k, lbl]) => `${lbl}: ${!opts[k] || opts[k] === "-" ? "–" : opts[k]}`).join(" · ")}</p>
      <p class="muted small">Aus den Namen der smart1-Elemente vorgeschlagen und als „Automatisch“ übernommen. Prüfen und ändern unter <a href="#/assign">Geräte → Zuordnung</a>.</p>
      <h3>Werte übernehmen</h3>
      <div class="row" style="margin-bottom:8px;flex-wrap:wrap"><input type="search" aria-label="Elemente filtern" placeholder="Filtern …" value=${q} onInput=${e => setQ(e.target.value)} style="max-width:220px" />
        <button class="small" onClick=${() => setMany(inv.items.filter(i => i.valid).map(i => [i.key, i.unit]), true)}>alle Messwerte aufzeichnen</button>
        ${inv.totals.length > 0 && html`<button class="small" onClick=${() => setMany(inv.totals.filter(t => t.key.endsWith("_heute")).map(t => [t.key, t.unit]), true)}>Tageswerte aufzeichnen</button>`}
        <button class="small ghost" onClick=${() => setMany([...inv.items, ...inv.totals].map(i => [i.key, i.unit]), false)}>keine</button></div>
      <h4 style="margin:10px 0 4px">Sensoren, Zähler und Regelungen (${inv.items.length})</h4>
      <div style="overflow-x:auto"><table>${head}<tbody>${rows(inv.items)}</tbody></table></div>
      ${inv.totals.length > 0 && html`<h4 style="margin:14px 0 4px">Zählerstände (heute, 30 Tage, Jahr)</h4>
        <div style="overflow-x:auto"><table>${head}<tbody>${rows(inv.totals)}</tbody></table></div>`}
      ${inv.inverters.length > 0 && html`<h4 style="margin:14px 0 4px">Wechselrichter aus der PV-Konfiguration</h4>
        <table><thead><tr><th>Wechselrichter</th><th class="r">Strings</th><th class="r">AC-Leistung</th><th>Status</th><th>Leistung und Strings aufzeichnen</th></tr></thead><tbody>
        ${inv.inverters.map(w => { const on = w.keys.every(k => sel[k]?.record);
          return html`<tr><td>${w.name}</td><td class="r">${w.strings}</td><td class="r">${num(w.pac, "W")}</td>
            <td class="small">${[w.configured && `Konfiguration: ${w.configured}`, w.monitoring && `Überwachung: ${w.monitoring}`].filter(Boolean).join(" · ") || "–"}</td>
            <td><input type="checkbox" aria-label=${`${w.name} aufzeichnen`} checked=${on} onChange=${e => setMany(w.keys.map(k => [k, "W"]), e.target.checked)} /></td></tr>`; })}</tbody></table>`}
      ${inv.unsupported.length > 0 && html`<p class="muted small" style="margin-top:10px">Von dieser Firmware nicht unterstützt: ${inv.unsupported.join(", ")}</p>`}`}
  </${Dialog}>`;
}

// Gefundenes Gerät schon eingerichtet? Vergleich über Adresse, Port und Unit-ID (Standardwerte aus dem Katalog)
function existingDevice(r, devices, catalog) {
  return devices.find(d => {
    const c = d.config || {};
    if ((c.host || "").trim().toLowerCase() !== r.host.toLowerCase()) return false;
    const e = catalog.find(x => x.id === c.driver);
    if (r.protocol === "ocpp" || e?.protocol === "ocpp") return r.protocol === "ocpp" && e?.protocol === "ocpp";
    if (r.port === 80 || e?.protocol === "http") return r.port === 80 && e?.protocol === "http";
    const port = c.port ?? e?.port ?? 502, unit = c.unit_id ?? e?.unit_id ?? 1;
    return port === r.port && (r.unit_id == null || unit === r.unit_id);
  });
}

function DiscoveryStep({ catalog, devices, onPick, onManual, onSaved, multi = true }) {
  const [st, setSt] = useState(null);
  const [nets, setNets] = useState(null);
  const [newNet, setNewNet] = useState("");
  const [sel, setSel] = useState({});
  const [busy, setBusy] = useState(false);
  const load = () => api("/api/discovery").then(s => { setSt(s); setNets(s.networks || []); }).catch(() => {});
  useEffect(() => { load(); }, []);
  // Abfrage läuft weiter, auch wenn eine einzelne Anfrage fehlschlägt
  useEffect(() => { if (!st?.running) return; const t = setTimeout(() => api("/api/discovery").then(setSt).catch(() => setSt(s => ({ ...s }))), 1000); return () => clearTimeout(t); }, [st]);
  const saveNets = async (list) => { try { const r = await api("/api/discovery/networks", { method: "PUT", body: { networks: list.map(({ net, enabled }) => ({ net, enabled })) } }); setNets(r.networks); return true; } catch (e) { toast(e.message, true); return false; } };
  const toggleNet = (n) => saveNets(nets.map(x => x.net === n.net ? { ...x, enabled: !x.enabled } : x));
  const removeNet = (n) => saveNets(nets.filter(x => x.net !== n.net));
  const addNet = async () => { const v = newNet.trim(); if (!v) return; if (await saveNets([...nets, { net: v, enabled: true }])) setNewNet(""); };
  const start = async () => { setSel({}); try { setSt(await api("/api/discovery", { method: "POST", body: {} })); } catch (e) { toast(e.message, true); } };
  const cancel = async () => { try { setSt(await api("/api/discovery", { method: "DELETE" })); } catch (e) { toast(e.message, true); } };
  const key = (r) => `${r.host}:${r.port}:${r.unit_id ?? ""}:${r.driver ?? ""}`;
  const rows = (st?.results || []).map(r => ({ r, key: key(r), entry: catalog.find(c => c.id === r.driver), have: existingDevice(r, devices, catalog) }));
  const chosen = rows.filter(x => sel[x.key] && x.entry && !x.have);
  const addSelected = async () => {
    setBusy(true);
    let ok = 0;
    for (const { r, entry } of chosen) {
      const cfg = { ...kindDefaults(entry.kind), enabled: true, kind: entry.kind, driver: entry.id, host: r.host,
        port: r.port === entry.port ? null : r.port, unit_id: r.unit_id === entry.unit_id ? null : r.unit_id, name: r.name || entry.name };
      try { await api("/api/devices", { method: "POST", body: { config: cfg } }); ok++; } catch (e) { toast(`${r.name || r.host}: ${e.message}`, true); }
    }
    setBusy(false);
    if (ok) { toast(`${ok} ${ok === 1 ? "Gerät" : "Geräte"} hinzugefügt – vorerst nur Monitoring`); onSaved(); }
  };
  const anyNet = (nets || []).some(n => n.enabled);
  return html`<p>Netze anhaken, in denen gesucht werden soll. Das EMS findet Wechselrichter, Zähler, Wallboxen und Heizstäbe (Modbus TCP, SunSpec, Shelly, go-e, OpenDTU). Wallboxen mit OCPP erscheinen hier, sobald sie sich mit dem EMS verbunden haben.</p>
    <div class="card" style="padding:10px 14px;margin-bottom:12px"><h3 style="margin-top:0">Netze</h3>
      ${!nets ? html`<p class="muted">Lade …</p>` : html`<table><tbody>${nets.map(n => html`<tr>
        <td style="width:28px"><input type="checkbox" checked=${n.enabled} disabled=${st?.running} onChange=${() => toggleNet(n)} aria-label=${`In ${n.net} suchen`} /></td>
        <td><strong>${n.net}</strong> ${n.own && html`<span class="badge">Netz des Servers</span>`}</td>
        <td class="r">${!n.own && html`<button class="ghost small" disabled=${st?.running} onClick=${() => removeNet(n)} aria-label=${`${n.net} entfernen`}>✕</button>`}</td></tr>`)}</tbody></table>`}
      <div class="row" style="margin-top:8px"><input style="max-width:300px;flex:1" value=${newNet} onInput=${e => setNewNet(e.target.value)} onKeyDown=${e => e.key === "Enter" && addNet()}
          placeholder="z. B. 10.10.10.0/24" aria-label="Weiteres Netz" />
        <button onClick=${addNet} disabled=${!newNet.trim()}>+ Netz hinzufügen</button></div>
      <p class="muted small" style="margin:6px 0 0">Möglich sind Netze (192.168.20.0/24), Bereiche (192.168.20.10-50) und einzelne Adressen. Geräte in anderen VLANs/Subnetzen werden nur gefunden, wenn ihr Netz hier angehakt ist.</p></div>
    <div class="row"><button class="primary" disabled=${st?.running || !anyNet} onClick=${start}>${st?.running ? `Suche … ${Math.round(st.progress * 100)} %` : "Angehakte Netze durchsuchen"}</button>
      ${st?.running && html`<button onClick=${cancel}>Abbrechen</button>`}
      <span style="flex:1"></span><button onClick=${onManual}>Manuell aus Liste wählen</button></div>
    ${st?.running && html`<div class="meter" style="margin-top:10px"><div style=${`width:${st.progress * 100}%`}></div></div>`}
    ${st?.error && html`<div class="alert err" style="margin-top:10px">${st.error}</div>`}
    ${st && !st.running && st.started > 0 && html`<h3>${rows.length} Geräte gefunden${rows.some(x => x.have) ? ` · ${rows.filter(x => x.have).length} bereits eingerichtet` : ""}</h3>
      ${rows.length === 0 && html`<p class="muted">Nichts gefunden. Prüfen, ob Modbus TCP am Gerät aktiviert ist und ob das richtige Netz angehakt ist – oder das Gerät manuell aus der Liste wählen und die IP-Adresse eintragen.</p>`}
      ${rows.length > 0 && html`<table><tbody>${rows.map(({ r, key: k, entry, have }) => html`<tr class=${have ? "muted" : ""}>
        ${multi && html`<td style="width:28px"><input type="checkbox" aria-label=${`${r.name} hinzufügen`} checked=${!!have || !!sel[k]} disabled=${!!have || !entry}
          onChange=${e => setSel(x => ({ ...x, [k]: e.target.checked }))} /></td>`}
        <td><strong>${r.name}</strong>${have && html` <span class="badge"><i class="dot good"></i>bereits eingerichtet: ${have.name}</span>`}
          <div class="muted small">${r.protocol === "ocpp" ? `Ladepunkt-ID ${r.host}` : `${r.host}:${r.port}`}${r.unit_id != null ? ` · Unit ${r.unit_id}` : ""} · ${r.detail || ""}</div></td>
        <td>${KIND[r.kind] || "?"}</td>
        <td class="r">${!have && html`<button class="small" onClick=${() => onPick(r)}>${!multi ? "Übernehmen" : entry ? "Einzeln einrichten …" : "Typ wählen …"}</button>`}</td></tr>`)}</tbody></table>
      ${multi && html`<div class="row" style="margin-top:12px"><span class="muted small">Ausgewählte Geräte werden mit Standardwerten angelegt und lassen sich danach über „Bearbeiten“ anpassen.</span><span style="flex:1"></span>
        <button class="primary" disabled=${busy || chosen.length === 0} onClick=${addSelected}>${busy ? "Wird hinzugefügt …" : `Ausgewählte hinzufügen (${chosen.length})`}</button></div>`}`}`}`;
}

function CatalogStep({ catalog, kind, setKind, onPick }) {
  const [q, setQ] = useState("");
  const [vendor, setVendor] = useState("");
  const [proto, setProto] = useState("");
  const search = useRef();
  // Beim Öffnen oben beginnen (der Suchschritt davor war meist nach unten gescrollt) und die Suche fokussieren
  useEffect(() => { const el = search.current; el?.closest(".dlg-b")?.scrollTo(0, 0); el?.focus({ preventScroll: true }); }, []);
  const list = catalog.filter(c => (!kind || c.kind === kind) && (!vendor || c.vendor === vendor) && (!proto || c.protocol === proto) && (!q || `${c.vendor} ${c.name} ${c.hint} ${c.protocol_label || ""}`.toLowerCase().includes(q.toLowerCase())));
  const protos = [...new Map(catalog.filter(c => (!kind || c.kind === kind) && (!vendor || c.vendor === vendor)).map(c => [c.protocol, c.protocol_label || c.protocol])).entries()].sort((a, b) => a[1].localeCompare(b[1]));
  const label = (id) => catalog.find(c => c.id === id)?.protocol_label;
  const vendors = [...new Set(catalog.filter(c => !kind || c.kind === kind).map(c => c.vendor))].sort();
  return html`<p class="muted">Gerätetyp wählen:</p>
    <div class="pick" style="margin-bottom:14px">${Object.entries(KIND).map(([k, n]) => html`<button class=${k === kind ? "on" : ""} onClick=${() => { setKind(k); setVendor(""); setProto(""); }}><strong>${n}</strong><span class="muted small">${catalog.filter(c => c.kind === k).length} Modelle</span></button>`)}</div>
    <div class="row" style="margin-bottom:10px"><select style="max-width:220px" value=${vendor} onChange=${e => setVendor(e.target.value)} aria-label="Hersteller"><option value="">Alle Hersteller</option>${vendors.map(v => html`<option value=${v}>${v}</option>`)}</select>
      <select style="max-width:220px" value=${proto} onChange=${e => setProto(e.target.value)} aria-label="Verbindung"><option value="">Alle Verbindungen</option>${protos.map(([p, l]) => html`<option value=${p}>${l}</option>`)}</select>
      <input ref=${search} style="max-width:260px" placeholder="Suchen …" value=${q} onInput=${e => setQ(e.target.value)} aria-label="Suchen" /></div>
    <table><tbody>${list.map(c => html`<tr><td><strong>${c.vendor} – ${c.name}</strong>${!c.verified && html` <span class="badge"><i class="dot warn"></i>unbestätigt</span>`}<div class="muted small">${c.hint}</div>
      ${c.alternatives?.length > 0 && html`<div class="small" style="margin-top:2px">Auch möglich über: ${[...new Set(c.alternatives.map(label).filter(l => l && l !== c.protocol_label))].join(", ") || "weitere Varianten"}</div>`}</td>
      <td><span class="badge">${protoText(c)}</span></td><td class="r"><button onClick=${() => onPick(c)}>Wählen</button></td></tr>`)}</tbody></table>`;
}

// ---------------------------------------------------------------------- Zuordnung: Datenpunkte → Funktionen
const ASSIGN_FN = [
  { id: "grid", name: "Netzanschluss", metric: d => d.kind === "meter" ? "power" : "grid_power", cap: "Netzleistung bzw. Bezug", minus: "abzüglich Einspeisung",
    text: "Leistung am Übergabepunkt. Positiv = Bezug, negativ = Einspeisung. Normalerweise zählt genau ein Gerät." },
  { id: "pv", name: "PV-Erzeugung", metric: () => "pv_power", cap: "PV-Leistung",
    text: "Alle angehakten Geräte werden addiert. Eine Summe und die darin enthaltenen Wechselrichter nicht gleichzeitig anhaken." },
  { id: "battery", name: "Speicher", metric: () => "battery_power", cap: "Speicherleistung bzw. Laden", minus: "abzüglich Entladen",
    text: "Positiv = laden, negativ = entladen. Mehrere Speicher werden addiert, der Ladestand gemittelt." },
  { id: "load", name: "Verbraucher und Unterzähler", metric: () => "power", cap: "Leistung",
    text: "Wallboxen, Heizung und Schalter zählen als eigene Gruppe. Zähler zeigen Teilbereiche des Hausverbrauchs, sie erhöhen ihn nicht." },
];
const GEN_KINDS = ["inverter", "hybrid", "ems"], LOAD_KINDS = ["wallbox", "heater", "heatpump", "switch"];
const POWER_METRICS = ["grid_power", "pv_power", "ac_power", "battery_power", "power"];
const unitOf = (x) => (x.unit || UNIT[x.key] || (METRIC[x.key] && x.key.includes("power") && x.key !== "power_factor" ? "W" : "")).trim();
const fitsMetric = (x, m) => m === "battery_soc" ? unitOf(x) === "%" : m === "temperature" ? unitOf(x) === "°C" : ["w", "kw", "mw"].includes(unitOf(x).toLowerCase());
const pointName = (x) => x.label || METRIC[x.key] || x.key;
const pointValue = (d, key, metric) => { const x = d.sources.find(s => s.key === key); if (!x || x.value == null) return null;
  return x.value * (POWER_METRICS.includes(metric) ? { kw: 1000, mw: 1e6 }[unitOf(x).toLowerCase()] || 1 : 1); };
// Vorschau des Werts mit der (auch noch nicht gespeicherten) Zuordnung – rechnet wie das EMS in assign.py
function assignedValue(d, metric) {
  const p = d.points[metric] || {};
  if (p.source === "-") return null;
  let v = p.source ? pointValue(d, p.source, metric) : d.auto[metric];
  if (v == null && !p.source && metric === "pv_power" && d.kind === "inverter") v = d.auto.ac_power;
  if (v != null && p.source && p.minus) { const m = pointValue(d, p.minus, metric); v = m == null ? null : v - m; }
  if (v != null && p.invert) v = -v;
  return v != null && d.invert_grid && (metric === "grid_power" || metric === "power" && d.kind === "meter") ? -v : v;
}

function PointSelect({ d, metric, value, onChange, label, optional }) {
  const show = (x) => `${pointName(x)}${x.value == null ? "" : ` (${nf1.format(x.value)}${unitOf(x) ? ` ${unitOf(x)}` : ""})`}`;
  const list = [...d.sources].sort((a, b) => pointName(a).localeCompare(pointName(b), "de"));
  const fit = list.filter(x => fitsMetric(x, metric)), other = list.filter(x => !fitsMetric(x, metric));
  const auto = d.auto[metric], known = !value || value === "-" || list.some(x => x.key === value);
  return html`<select aria-label=${`${d.name}: ${label}`} value=${value || ""} onChange=${e => onChange(e.target.value || null)}>
    <option value="">${optional ? "– nichts –" : `Automatisch${auto == null ? " (kein Wert)" : ` (${fmtMetric(metric, auto)})`}`}</option>
    ${!optional && html`<option value="-">nicht verwenden</option>`}
    ${!known && html`<option value=${value}>${value} (liefert derzeit nichts)</option>`}
    ${fit.length > 0 && html`<optgroup label="Passende Datenpunkte">${fit.map(x => html`<option key=${x.key} value=${x.key}>${show(x)}</option>`)}</optgroup>`}
    ${other.length > 0 && html`<optgroup label="Weitere Datenpunkte">${other.map(x => html`<option key=${x.key} value=${x.key}>${show(x)}</option>`)}</optgroup>`}</select>`;
}

function AssignRow({ d, fn, devices, change }) {
  const metric = fn.metric(d), on = !!d.counts[fn.id], isMeter = d.kind === "meter";
  const setPoint = (m, patch) => { const p = { ...(d.points[m] || {}), ...patch }; if (!p.source || p.source === "-") p.minus = null; if (p.source === "-") p.invert = false; change(d.id, { points: { [m]: p } }); };
  const count = (v) => change(d.id, { counts: { [fn.id]: v, ...(isMeter && v ? { [fn.id === "grid" ? "load" : "grid"]: false } : {}) },
    ...(isMeter && v && fn.id === "load" && !["sub", "consumer"].includes(d.role) ? { role: "sub" } : {}) });
  const field = (m, cap, minus) => { const p = d.points[m] || {};
    return html`<label class="as-f"><span>${cap}</span><${PointSelect} d=${d} metric=${m} label=${cap} value=${p.source} onChange=${v => setPoint(m, { source: v })} /></label>
      ${minus && p.source && p.source !== "-" && html`<label class="as-f"><span>${minus}</span><${PointSelect} d=${d} metric=${m} label=${minus} optional=${true} value=${p.minus} onChange=${v => setPoint(m, { minus: v })} /></label>`}`; };
  const v = assignedValue(d, metric), others = devices.filter(x => ["inverter", "hybrid"].includes(x.kind) && x.id !== d.id);
  const check = (label, checked, onChange) => html`<label class="small as-c"><input type="checkbox" checked=${!!checked} onChange=${e => onChange(e.target.checked)} /> ${label}</label>`;
  return html`<div class=${`as-row${on ? "" : " off"}`}>
    <label class="as-on"><input type="checkbox" aria-label=${`${d.name} zählt für ${fn.name}`} checked=${on} onChange=${e => count(e.target.checked)} />
      <span><strong>${d.name}</strong><span class="muted small">${KIND[d.kind] || d.kind}${!d.enabled ? " · deaktiviert" : !d.online ? " · offline" : ""}</span></span></label>
    <div class="as-fields">
      ${field(metric, fn.cap, fn.minus)}
      ${fn.id === "pv" && field("ac_power", "AC-Leistung (für den Hausverbrauch)")}
      ${fn.id === "battery" && field("battery_soc", "Ladestand")}
      ${fn.id === "load" && d.kind === "heater" && field("temperature", "Temperatur")}
      ${fn.id === "load" && isMeter && html`<label class="as-f"><span>Einbauort</span><select aria-label=${`${d.name}: Einbauort`} value=${d.role === "consumer" ? "consumer" : "sub"} onChange=${e => change(d.id, { role: e.target.value })}>
        <option value="sub">${ROLE.sub}</option><option value="consumer">${ROLE.consumer}</option></select></label>`}
      ${fn.id === "load" && html`<label class="as-f"><span>Hängt hinter Zähler</span><select aria-label=${`${d.name}: hängt hinter Zähler`} value=${d.parent_meter || ""} onChange=${e => change(d.id, { parent_meter: e.target.value || null })}>
        <option value="">– keiner –</option>${devices.filter(x => x.kind === "meter" && x.id !== d.id).map(x => html`<option key=${x.id} value=${x.id}>${x.name}</option>`)}</select></label>`}
      ${(fn.id === "grid" || fn.id === "load" && isMeter) && check("Vorzeichen umdrehen", d.invert_grid, x => change(d.id, { invert_grid: x }))}
      ${fn.id === "battery" && check("Vorzeichen umdrehen", d.points.battery_power?.invert, x => setPoint("battery_power", { invert: x }))}
      ${fn.id === "pv" && d.kind === "ems" && on && others.length > 0 && html`<div class="as-ex"><span class="small">Nicht in dieser Summe enthalten <${InfoTip} text="Angehakte Wechselrichter fehlen in der PV-Summe dieses Geräts und zählen zusätzlich, ohne Warnung vor Doppelzählung. Sie müssen hier auch selbst angehakt sein. Wechselrichter, die in der Summe schon enthalten sind, nicht anhaken." /></span>
        ${others.map(x => check(x.name, d.pv_excludes.includes(x.id), c => change(d.id, { pv_excludes: c ? [...d.pv_excludes, x.id] : d.pv_excludes.filter(y => y !== x.id) })))}</div>`}
    </div>
    <div class="as-val"><b>${fmtMetric(metric, v)}</b>${fn.id === "battery" && html`<span class="small muted">${pct(assignedValue(d, "battery_soc"))}</span>`}<span class="small muted">${on ? "zählt" : "zählt nicht"}</span></div></div>`;
}

// Welche Geräte kommen für eine Funktion in Frage?
const assignable = (d, fn) => {
  const has = (m) => d.auto[m] != null || d.points[m];
  if (fn.id === "load") return LOAD_KINDS.includes(d.kind) || d.kind === "meter" && !d.counts.grid && d.role !== "pv";
  if (fn.id === "grid" && d.kind === "meter") return true;
  if (!GEN_KINDS.includes(d.kind)) return false;
  return fn.id === "pv" || d.kind === "ems" || (fn.id === "battery" ? d.kind === "hybrid" || has("battery_power") : d.counts.grid || has("grid_power"));
};

function AssignSensors({ devices, change }) {
  const [id, setId] = useState(""), [q, setQ] = useState("");
  const list = devices.filter(d => d.sources.length), d = list.find(x => x.id === id) || list[0];
  if (!d) return html`<p class="muted small">Noch keine Datenpunkte – sie erscheinen, sobald ein Gerät Werte liefert.</p>`;
  const cur = (x) => ({ label: null, unit: x.unit || null, dashboard: false, ...d.sensors[x.key], record: d.sensors[x.key]?.record ?? ["temperature", "battery_soc"].includes(x.key) });
  const upd = (x, patch) => change(d.id, { sensors: { [x.key]: { ...cur(x), ...patch } } });
  const rows = d.sources.filter(x => !q || `${pointName(x)} ${x.key}`.toLowerCase().includes(q.toLowerCase())).sort((a, b) => pointName(a).localeCompare(pointName(b), "de"));
  return html`<div class="row free" style="margin-bottom:8px"><select aria-label="Gerät" style="max-width:260px" value=${d.id} onChange=${e => setId(e.target.value)}>${list.map(x => html`<option key=${x.id} value=${x.id}>${x.name}</option>`)}</select>
      <input type="search" aria-label="Datenpunkte filtern" placeholder="Filtern …" style="max-width:220px" value=${q} onInput=${e => setQ(e.target.value)} /><span class="muted small">${rows.length} Datenpunkte</span></div>
    <div class="scroll" style="max-height:420px;overflow-y:auto"><table><thead><tr><th>Datenpunkt</th><th class="r">Aktuell</th><th>Bezeichnung im EMS</th><th>Aufzeichnen</th><th>Übersicht</th></tr></thead><tbody>
      ${rows.map(x => { const c = cur(x), n = pointName(x); return html`<tr key=${`${d.id}:${x.key}`}><td>${n}</td><td class="r">${fmtMetric(x.key, x.value, x.unit ?? undefined)}</td>
        <td><input aria-label=${`Bezeichnung ${n}`} value=${c.label || ""} placeholder=${n} onInput=${e => upd(x, { label: e.target.value || null })} /></td>
        <td><input type="checkbox" aria-label=${`${n} aufzeichnen`} checked=${!!c.record} onChange=${e => upd(x, { record: e.target.checked })} /></td>
        <td><input type="checkbox" aria-label=${`${n} auf Übersicht`} checked=${!!c.dashboard} onChange=${e => upd(x, { dashboard: e.target.checked })} /></td></tr>`; })}</tbody></table></div>`;
}

// smart1-Portal: Zähler → Verwendung in der Energiestatistik (Verbindung und Import: Seite API)
function Smart1Mapping({ st, reload }) {
  const saved = st.mapping || {};
  const [map, setMap] = useState(saved), [busy, setBusy] = useState(false);
  const [locked, setLocked] = useLock(Object.keys(saved).length > 0);
  useEffect(() => setMap(st.mapping || {}), [st.plant, JSON.stringify(st.mapping)]);
  const energy = (st.counters || []).filter(c => !c.type || c.type.toLowerCase() === "energy"), used = Object.values(map);
  const dirty = JSON.stringify(map) !== JSON.stringify(saved);
  const save = async () => { setBusy(true); try { await api("/api/integrations/smart1", { method: "PUT", body: { mapping: map } }); toast("Gespeichert"); setLocked(true); reload(); } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  return html`<div class="card"><${BlockHead} title="smart1-Portal: Zähler für die Energiestatistik" locked=${locked} setLocked=${setLocked} dirty=${dirty} busy=${busy} onSave=${save} onDiscard=${() => { setMap(saved); setLocked(true); }} />
    <p class="muted small">Betrifft nur die aus dem Portal importierten vergangenen Tage, nicht die Live-Werte oben. Verbindung, Anlage und Import: <a href="#/api">API</a>.</p>
    <${LockBox} locked=${locked}><table><thead><tr><th>Zähler im Portal</th><th>Verwendung im EMS</th></tr></thead><tbody>
      ${energy.map(c => html`<tr key=${c.id}><td>${c.name}<div class="muted small">${c.id}${c.hardware ? ` · ${c.hardware}` : ""}</div></td>
        <td><select aria-label=${`Rolle ${c.name}`} value=${map[c.id] || ""} onChange=${e => { const m = { ...map }; if (e.target.value) m[c.id] = e.target.value; else delete m[c.id]; setMap(m); }}>
          <option value="">nicht verwenden</option>${Object.entries(st.roles || {}).map(([r, n]) => html`<option value=${r}>${n}</option>`)}</select>
          ${map[c.id] === "home" && /eigenverbrauch/i.test(c.name) && html`<div class="small" style="color:var(--critical-text)">⚠ „Eigenverbrauch“ ist der selbst genutzte PV-Strom, nicht der Hausverbrauch</div>`}
          ${map[c.id] && used.filter(x => x === map[c.id]).length > 1 && html`<div class="small muted">wird mit den anderen „${st.roles?.[map[c.id]]}“-Zählern addiert</div>`}</td></tr>`)}
      ${energy.length === 0 && html`<tr><td colspan="2" class="muted">Keine Energiezähler in dieser Anlage gefunden.</td></tr>`}</tbody></table></${LockBox}>
    <p class="muted small">Mehrere Zähler mit derselben Verwendung werden addiert – z. B. zwei PV-Anlagen (nur, wenn ein Gesamtzähler die zweite nicht schon enthält). Ohne eigenen Hausverbrauchs-Zähler wird der Verbrauch aus PV + Bezug − Einspeisung (± Speicher) berechnet. Nach einer geänderten Zuordnung werden beim nächsten Import alle übernommenen Tage neu geholt.</p></div>`;
}

// Blocküberschrift mit den Knöpfen rechts: ✎ Ändern bzw. Speichern/Verwerfen – nur für diesen Block
const BlockHead = ({ title, locked, setLocked, dirty, busy, onSave, onDiscard, canSave = true }) => html`<div class="as-head"><h2>${title}</h2>
  ${!pageWrite ? "" : locked ? html`<button class="small" aria-label=${`${title} ändern`} title="Diesen Bereich zum Bearbeiten freigeben" onClick=${() => setLocked(false)}>✎ Ändern</button>`
    : dirty ? html`<button class="small ghost" disabled=${busy} onClick=${onDiscard}>Verwerfen</button><button class="small primary" disabled=${busy || !canSave} onClick=${onSave}>Speichern</button>`
      : html`<button class="small ghost" title="Eingaben wieder sperren" onClick=${() => setLocked(true)}>🔒 Sperren</button>`}</div>`;

// Lange Karten: Speichern und Verwerfen zusätzlich unten, sobald etwas geändert ist
const BlockFoot = ({ show, busy, onSave, onDiscard }) => show ? html`<div class="row" style="margin-top:8px"><button class="primary" disabled=${busy} onClick=${onSave}>Speichern</button><button class="ghost" onClick=${onDiscard}>Verwerfen</button></div>` : null;

// Ein Block der Seite mit eigener Sperre und eigenen, noch nicht gespeicherten Änderungen
function AssignBlock({ title, saved, reload, children }) {
  const [draft, setDraft] = useState({}), [locked, setLocked] = useLock(), [busy, setBusy] = useState(false);
  // Änderungen je Gerät sammeln: points, counts und sensors zusammenführen, alles andere ersetzen
  const change = (id, patch) => setDraft(all => { const n = { ...(all[id] || {}) };
    Object.entries(patch).forEach(([k, v]) => { n[k] = ["points", "counts", "sensors"].includes(k) ? { ...(n[k] || {}), ...v } : v; }); return { ...all, [id]: n }; });
  const devices = saved.map(d => { const c = draft[d.id]; return c ? { ...d, ...c, points: { ...d.points, ...c.points }, counts: { ...d.counts, ...c.counts }, sensors: { ...d.sensors, ...c.sensors } } : d; });
  const save = async () => { setBusy(true);
    try { await api("/api/assignments", { method: "PUT", body: { changes: Object.entries(draft).map(([id, c]) => ({ id, ...c })) } }); toast(`${title} gespeichert`); await reload(); setDraft({}); setLocked(true); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  return html`<div class="card"><${BlockHead} title=${title} locked=${locked} setLocked=${setLocked} dirty=${Object.keys(draft).length > 0} busy=${busy} onSave=${save} onDiscard=${() => { setDraft({}); setLocked(true); }} />
    <${LockBox} locked=${locked}>${children(devices, change)}</${LockBox}></div>`;
}

function Assignments() {
  const [data, reload] = usePoll(() => api("/api/assignments"), 5000);
  if (!data) return html`<h1>Zuordnung</h1><p class="muted">Lade …</p>`;
  const st = data.site || {};
  return html`<h1>Zuordnung</h1>
    <p class="muted">Welcher Datenpunkt gehört zu welcher Funktion? Das Häkchen bestimmt, ob das Gerät dafür in Energiefluss, Statistik und Regelung zählt. „Automatisch“ nimmt den Wert, den das Geräteprofil vorsieht.</p>
    <div>${(data.warnings || []).map(w => html`<div class="alert warn" key=${w}>⚠ ${w}</div>`)}
      ${data.devices.length === 0 && html`<div class="alert">Noch keine Geräte eingerichtet. <a href="#/devices">Gerät hinzufügen</a></div>`}</div>
    ${ASSIGN_FN.map(fn => html`<${AssignBlock} key=${fn.id} title=${fn.name} saved=${data.devices} reload=${reload}>${(devices, change) => {
      const was = (d) => !!data.devices.find(x => x.id === d.id)?.counts[fn.id];     // Reihenfolge erst nach dem Speichern ändern
      const list = devices.filter(d => assignable(d, fn)).sort((a, b) => was(b) - was(a));
      return html`<p class="muted small">${fn.text}</p>
        ${list.map(d => html`<${AssignRow} key=${d.id} d=${d} fn=${fn} devices=${devices} change=${change} />`)}
        ${list.length === 0 && html`<p class="muted small">Kein passendes Gerät eingerichtet.</p>`}
        ${fn.id === "grid" && list.filter(d => d.counts.grid).length > 1 && html`<div class="alert warn small">Mehrere Geräte am Netzanschluss – ihre Leistungen werden addiert.</div>`}`; }}</${AssignBlock}>`)}
    <div class="card" key="home"><h2>Hausverbrauch</h2><p class="muted small" style="margin-bottom:0">Wird berechnet: Netzleistung ${W(st.grid_power)} + AC-Leistung der Erzeuger ${W(st.inverter_ac_power)} = <strong>${W(st.load_power)}</strong>. Speicher sind in der AC-Leistung enthalten.</p></div>
    <${AssignBlock} key="sensors" title="Aufzeichnung und Übersicht" saved=${data.devices} reload=${reload}>${(devices, change) => html`<p class="muted small">Weitere Datenpunkte für Verlauf, Alarme und als Kachel auf der Übersicht.</p><${AssignSensors} devices=${devices} change=${change} />`}</${AssignBlock}>
    ${data.smart1?.connected && html`<${Smart1Mapping} key="smart1" st=${data.smart1} reload=${reload} />`}`;
}

// ---------------------------------------------------------------------- Schnittstellen (API)
function Smart1Card({ st, reload }) {
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState("");
  const [from, setFrom] = useState(st.import_from || "");
  useEffect(() => setFrom(st.import_from || ""), [st.plant, st.import_from]);
  const run = async (what, fn, ok) => { setBusy(what); try { const r = await fn(); if (r && r.ok === false) toast(r.error, true); else if (ok) toast(typeof ok === "function" ? ok(r) : ok); setKey(""); reload(); } catch (err) { toast(err.message, true); } finally { setBusy(""); } };
  const put = (body, ok = "Gespeichert") => run("speichern", () => api("/api/integrations/smart1", { method: "PUT", body }), ok);
  const nMap = Object.keys(st.mapping || {}).length;
  const dirty = from !== (st.import_from || "");
  const [locked, setLocked] = useLock(!!st.connected && Object.keys(st.mapping || {}).length > 0);
  const discard = () => { setFrom(st.import_from || ""); setLocked(true); };
  return html`<div class="card">${st.connected ? html`<${BlockHead} title="smart1-Portal" locked=${locked} setLocked=${setLocked} dirty=${dirty} busy=${!!busy} onSave=${() => { put({ import_from: from }); setLocked(true); }} onDiscard=${discard} />` : html`<h2>smart1-Portal</h2>`}
    <p class="muted small">Liest über die CSV-Export-API des smart1-Portals die 5-Minuten-Werte deiner Zähler (PV-Erzeugung, Bezug, Einspeisung …) und übernimmt sie als Stundenenergie in Energie- und Wirtschaftlichkeitsauswertung – für alle Tage, an denen das EMS selbst noch nicht gemessen hat (z. B. die Jahre vor dem EMS). Eigene Messungen des EMS und Viertelstundenwerte des Netzbetreibers werden nie überschrieben; Tageswerte aus einem Datei-Import (z. B. Solar.web) ersetzt smart1 durch die genaueren 5-Minuten-Werte. Nur lesend.</p>
    ${st.connected ? html`
      <p class="small ${st.ok === false ? "" : "muted"}" style=${st.ok === false ? "color:var(--critical-text)" : ""}>${st.ok === false ? `⚠ ${st.error}` : `✓ verbunden${st.last_import ? ` · zuletzt importiert ${fmtTs(st.last_import)}` : ""} · ${st.imported_days || 0} Tage übernommen${st.imported_range ? ` (${st.imported_range[0]} bis ${st.imported_range[1]})` : ""}${st.kept ? ` · an ${st.kept} Tagen fehlen dem smart1 Speicher oder Wechselrichter, dort bleiben die Tageswerte aus dem Datei-Import` : ""}`}</p>
      <${LockBox} locked=${locked}><div class="grid g2" style="gap:10px;margin:8px 0">
        <label class="small" style="display:flex;flex-direction:column;gap:2px">Anlage
          <select aria-label="smart1 Anlage" value=${st.plant || ""} disabled=${!!busy} onChange=${e => put({ plant: e.target.value }, "Anlage gewechselt")}>${(st.plants || []).map(p => html`<option value=${p.id}>${p.name} (${p.uid || p.id})</option>`)}</select></label>
        <label class="small" style="display:flex;flex-direction:column;gap:2px">Importieren ab
          <input type="date" aria-label="smart1 Import ab" value=${from} onInput=${e => setFrom(e.target.value)} /><span class="muted">leer = die letzten 365 Tage</span></label></div></${LockBox}>
      <p class="small">${nMap ? `${nMap} Zähler zugeordnet.` : "⚠ Noch keine Zähler zugeordnet – ohne Zuordnung wird nichts importiert."} <a href="#/assign">Zuordnung ansehen und ändern</a></p>
      <div class="row" style="gap:8px;flex-wrap:wrap;margin-top:8px">
        <button disabled=${dirty || !!busy || !Object.keys(st.mapping || {}).length} onClick=${() => run("import", () => api("/api/integrations/smart1/sync", { method: "POST" }), r => `smart1 importiert – ${r.imported_days} Tage in der Statistik`)}>${busy === "import" ? "Importiere … (kann bei mehreren Jahren einige Minuten dauern)" : "Jetzt importieren"}</button>
        <label class="small row" style="gap:6px"><input type="checkbox" checked=${st.auto} onChange=${e => put({ auto: e.target.checked })} /> automatisch alle 6 h nachladen</label>
        <span style="flex:1"></span>
        ${st.imported_days > 0 && html`<button class="ghost" disabled=${!!busy} onClick=${() => confirm("Alle aus smart1 übernommenen Tage wieder aus der Energiestatistik löschen? Eigene Messungen des EMS bleiben.") && run("löschen", () => api("/api/integrations/smart1/imported", { method: "DELETE" }), r => `${r.removed_days} Tage entfernt`)}>Import entfernen</button>`}
        <button class="ghost" disabled=${!!busy} onClick=${() => confirm("API-Schlüssel für smart1 im EMS löschen? Übernommene Werte bleiben.") && run("trennen", () => api("/api/integrations/smart1", { method: "DELETE" }), "Schlüssel gelöscht")}>Schlüssel löschen</button></div>`
    : html`<p class="small">Noch nicht verbunden.</p>`}
    <details open=${!st.connected} style="margin-top:10px"><summary class="small">${st.connected ? "API-Schlüssel ändern" : "Verbinden"}</summary>
      <ol class="small" style="margin:6px 0 6px 18px;padding:0"><li>Im smart1-Portal anmelden → <em>Konfiguration → Mein Profil</em>.</li><li>Ganz unten <em>„Neuen API Schlüssel generieren“</em>, dann <em>„Änderungen speichern“</em> (ein alter Schlüssel wird damit ungültig).</li><li>Schlüssel hier einfügen.</li></ol>
      <div class="row" style="gap:8px;flex-wrap:wrap;align-items:flex-end">
        <label class="small" style="display:flex;flex-direction:column;gap:2px">API-Schlüssel<input type="password" autocomplete="off" aria-label="smart1 API-Schlüssel" style="min-width:300px" value=${key} onInput=${e => setKey(e.target.value)} /></label>
        <button class="primary" disabled=${!key.trim() || !!busy} onClick=${() => run("verbinden", () => api("/api/integrations/smart1/connect", { method: "POST", body: { api_key: key } }), r => `Verbunden – ${r.plants.length} Anlage(n)`)}>${busy === "verbinden" ? "Verbinde …" : "Verbinden"}</button></div>
      <p class="muted small">Der Schlüssel wird nur in der Datenbank dieses EMS gespeichert, nie angezeigt und nie geloggt.</p></details></div>`;
}

// ====================================================================== Modbus-Server (Relay)
const MB_TYPES = ["int16", "uint16", "int32", "uint32", "float32"];
const MB_LEN = { int16: 1, uint16: 1, int32: 2, uint32: 2, float32: 2 };
const MB_EXPORTS = [["csv", "Liste (CSV)"], ["json", "JSON"], ["homeassistant", "Home Assistant (YAML)"], ["iobroker", "ioBroker (Modbus-Adapter)"], ["loxone", "Loxone (Vorlage XML)"]];
function ModbusServer() {
  const [d, reload] = usePoll(() => api("/api/modbus-server"), 3000);
  const [cfg, setCfg] = useState(null);          // Server-Einstellungen (Entwurf)
  const [rows, setRows] = useState(null);        // Registerliste (Entwurf, null = keine Änderungen)
  const [busy, setBusy] = useState(false), [q, setQ] = useState(""), [pick, setPick] = useState(null);
  const [host, setHost] = useState(location.hostname);
  const [lockCfg, setLockCfg] = useLock(), [lockRegs, setLockRegs] = useLock();
  useEffect(() => { if (d && !cfg) setCfg(d.config); }, [d]);
  if (!d || !cfg) return html`<h1>Modbus-Server</h1><p class="muted">Lade …</p>`;
  const st = d.status, live = Object.fromEntries(d.registers.map(r => [r.source, r]));
  const list = rows ?? d.registers;
  const regsLocked = lockRegs && d.registers.length > 0;      // leere Liste: gleich bearbeitbar
  const dirtyCfg = JSON.stringify(cfg) !== JSON.stringify(d.config);
  const save = async (over = {}) => {
    setBusy(true);
    try { const r = await api("/api/modbus-server", { method: "PUT", body: { ...cfg, ...over, registers: (rows ?? d.registers).map(({ value, raw, orphan, auto, ...x }) => x) } });
      setRows(null); setCfg(r.config); setLockCfg(true); setLockRegs(true); toast(r.status.error ? r.status.error : "Gespeichert", !!r.status.error); reload(); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const auto = async (mode, sources) => {
    if (rows && !confirm("Ungespeicherte Änderungen an der Liste gehen verloren. Fortfahren?")) return;
    if (mode === "rebuild" && !confirm("Alle Register neu vergeben? Adressen können sich ändern – angebundene Systeme müssen danach neu eingerichtet werden.")) return;
    setBusy(true);
    try { const r = await api("/api/modbus-server/auto", { method: "POST", body: { mode, sources, config: cfg } });
      setRows(null); setCfg(r.config); toast(r.added ? `${r.added} Werte hinzugefügt` : "Keine neuen Werte"); reload(); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const discardCfg = () => { setCfg(d.config); setLockCfg(true); };
  const upd = (i, k, v) => setRows(rs => (rs ?? d.registers).map((r, j) => j === i ? { ...r, [k]: v, ...(k === "label" ? { own: v.trim() !== "" } : {}) } : r));
  const del = (i) => setRows(rs => (rs ?? d.registers).filter((_, j) => j !== i));
  const download = async (fmt) => {
    try {
      const r = await fetch(`/api/modbus-server/export?format=${fmt}&host=${encodeURIComponent(host)}`, { headers: { "X-Requested-With": "ems" }, credentials: "same-origin" });
      if (!r.ok) throw new Error((await r.json()).detail || `Fehler ${r.status}`);
      const name = (r.headers.get("content-disposition") || "").match(/filename="([^"]+)"/)?.[1] || `ems-modbus.${fmt}`;
      const a = document.createElement("a"); a.href = URL.createObjectURL(await r.blob()); a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (e) { toast(e.message, true); }
  };
  // Überschneidungen im Entwurf markieren
  const owner = {}; const clash = new Set();
  list.forEach((r, i) => { for (let a = Number(r.addr); a < Number(r.addr) + MB_LEN[r.type]; a++) { if (owner[a] != null) { clash.add(i); clash.add(owner[a]); } else owner[a] = i; } });
  const shown = list.map((r, i) => [r, i]).filter(([r]) => !q || `${r.label} ${r.source} ${r.addr}`.toLowerCase().includes(q.toLowerCase()));
  const fmtVal = (v) => v == null ? "–" : typeof v === "number" ? v.toLocaleString("de-DE", { maximumFractionDigits: 3 }) : String(v);
  return html`<h1>Modbus-Server</h1>
    <p class="muted">Das EMS als zentrales Modbus-Relay: alle eingelesenen Werte (Anlage, Energiezähler, Geräte) stehen anderen Systemen per Modbus TCP zur Verfügung – z. B. Loxone, ioBroker, Home Assistant, SPS oder Visualisierungen. Lesen mit Funktion 3 und 4 (liefern dieselben Register). Auf Wunsch nimmt der Server auch externe Vorgaben an (Speicherleistung, PV-Grenze, Einspeisegrenze, Ziel-Netzleistung) – alle anderen Register bleiben schreibgeschützt.</p>
    <div class="card"><${BlockHead} title="Server" locked=${lockCfg} setLocked=${setLockCfg} dirty=${dirtyCfg} busy=${busy} onSave=${() => save()} onDiscard=${discardCfg} />
      <div class="row" style="margin-bottom:10px">${st.running ? html`<span class="badge"><i class="dot good"></i>aktiv auf Port ${st.port}</span>` : st.error ? html`<span class="badge"><i class="dot bad"></i>Fehler</span>` : html`<span class="badge"><i class="dot off"></i>aus</span>`}
        ${st.running && html`<span class="muted small">${st.requests.toLocaleString("de-DE")} Anfragen · ${st.clients.length ? `abgefragt von ${st.clients.map(c => c.addr).join(", ")}` : "noch keine Abfrage in den letzten 5 Minuten"}</span>`}</div>
      ${st.error && html`<div class="alert err small">${st.error}</div>`}
      <${LockBox} locked=${lockCfg}><${Fields} data=${cfg} onChange=${(p, v) => setCfg(c => ({ ...c, [p]: v }))} fields=${[
        ["enabled", "Modbus-Server einschalten", "bool"],
        ["port", "Port", "num", { digits: 0, nullable: false, help: "Standard 502. Falls belegt oder nicht erlaubt: z. B. 1502" }],
        ["unit_id", "Unit-ID (Slave-ID)", "num", { digits: 0, nullable: false }],
        ["any_unit", "auf jede Unit-ID antworten", "bool", { help: "aus: nur auf die eingestellte Unit-ID" }],
        ["word_order", "Wortfolge bei 32 Bit", "sel", { help: "Standard: höherwertiges Wort zuerst", options: [["big", "höherwertiges zuerst"], ["little", "niederwertiges zuerst"]] }],
        ["unavailable", "Wert nicht verfügbar (Gerät offline)", "sel", { options: [["zero", "0 senden"], ["nan", "Kennwert senden (0x8000… bzw. NaN)"]] }],
        ["write", "Externe Vorgaben per Modbus annehmen", "bool", { help: "Funktion 6 und 16 auf die Register der Gruppe „Externe Vorgaben (schreibbar)“. Wirkt nur in der Betriebsart „Externe Vorgabe“ (Regelung → Speicher bzw. PV). Modbus hat keine Anmeldung – möglichst auf bestimmte Adressen beschränken" }],
        ["write_hosts", "Schreiben nur von diesen Adressen", "text", { placeholder: "z. B. 192.0.2.20, 192.0.2.21 – leer = alle", help: "IP-Adressen der Steuerungen (Loxone, SPS …), durch Komma getrennt", show: c => c.write }],
      ]} /></${LockBox}>
      ${cfg.write && html`<p class="small muted">Die Vorgabe verfällt nach der Zeit unter Regelung → Externe Vorgaben (dann gilt die dort eingestellte Rückfallebene) und muss deshalb regelmäßig neu geschrieben werden. Den Kennwert „nicht verfügbar“ (0x8000 bzw. 0x80000000, NaN) schreiben = Vorgabe löschen. 32-Bit-Werte immer in einem Befehl (Funktion 16) schreiben.
        ${!d.registers.some(r => r.source.startsWith("ext:")) && html`<br/><strong>Noch keine Vorgabe-Register</strong> – unter „Werte auswählen …“ die Gruppe „Externe Vorgaben (schreibbar)“ hinzufügen.`}</p>`}
      ${st.last_write && html`<p class="small">Letzte Vorgabe per Modbus: ${st.last_write.label || st.last_write.source} = ${st.last_write.value == null ? "gelöscht" : st.last_write.value.toLocaleString("de-DE")} von ${st.last_write.peer}, ${fmtTs(st.last_write.ts)} (${st.writes.toLocaleString("de-DE")} ${st.writes === 1 ? "Schreibbefehl" : "Schreibbefehle"})</p>`}
      <${BlockFoot} show=${!lockCfg && dirtyCfg} busy=${busy} onSave=${() => save()} onDiscard=${discardCfg} /></div>

    <div class="card">${rows || d.registers.length ? html`<${BlockHead} title="Register" locked=${regsLocked} setLocked=${setLockRegs} dirty=${!!rows} busy=${busy} canSave=${!clash.size} onSave=${() => save()} onDiscard=${() => { setRows(null); setLockRegs(true); }} />` : html`<h2>Register</h2>`}
      <p class="muted small">Adressen 0-basiert (wie im Modbus-Telegramm; manche Programme zählen ab 1 – dann Adresse + 1). Rohwert = Wert × Faktor, der Empfänger teilt durch den Faktor. Automatische Vergabe in festen Blöcken: 0 System · 100 Anlage · 200 Energie der Anlage · 300 Logik · 400 externe Vorgaben (schreibbar) · ab 1000 je Gerät 100 Register. „Ergänzen“ behält alle bestehenden Adressen. Bezeichnungen folgen den Namen in den Geräteeinstellungen; ein selbst eingetragener Name bleibt, bis das Feld geleert wird.</p>
      <${LockBox} locked=${regsLocked}>
      <div class="row" style="flex-wrap:wrap;margin-bottom:10px">
        <button class="primary" disabled=${busy} onClick=${() => auto("append")}>${d.registers.length ? "Automatisch ergänzen" : "Automatisch vergeben"}</button>
        <button disabled=${busy} onClick=${() => setPick({})}>Werte auswählen …</button>
        ${d.registers.length > 0 && html`<button class="ghost" disabled=${busy} onClick=${() => auto("rebuild")}>Alles neu vergeben</button>`}
        <span style="flex:1"></span><input type="search" class="free" aria-label="Register filtern" placeholder="Filtern …" value=${q} onInput=${e => setQ(e.target.value)} style="max-width:200px" /></div>
      ${rows && html`<div class="alert warn small">Ungespeicherte Änderungen an der Registerliste${clash.size ? " – doppelt belegte Register sind rot markiert, Speichern geht erst ohne Überschneidung" : ""}</div>`}
      ${list.length === 0 ? html`<p>Noch keine Register. Mit <strong>Automatisch vergeben</strong> werden alle Werte übernommen, mit <strong>Werte auswählen</strong> nur die gewünschten.</p>` : html`
      <div style="overflow-x:auto"><table class="small"><thead><tr><th>Adresse</th><th>Bezeichnung</th><th>Datentyp</th><th>Faktor</th><th>Einheit</th><th class="r">Aktuell</th><th>Rohwert</th><th></th></tr></thead><tbody>
      ${shown.map(([r, i]) => { const l = live[r.source]; return html`<tr key=${r.source} style=${clash.has(i) ? "background:color-mix(in srgb, var(--bad, #c62828) 14%, transparent)" : ""}>
        <td><${DecimalInput} aria-label=${`Adresse ${r.label}`} style="width:70px" digits=${0} nullable=${false} value=${r.addr} onValue=${v => upd(i, "addr", v)} />
          ${MB_LEN[r.type] === 2 && html`<div class="muted" style="font-size:.8em">bis ${Number(r.addr) + 1}</div>`}</td>
        <td><input aria-label="Bezeichnung" value=${r.label} placeholder=${r.auto || ""} title=${r.own ? "Eigener Name. Feld leeren = Name wieder automatisch vom Gerät" : "Folgt dem Namen in den Geräteeinstellungen"} onInput=${e => upd(i, "label", e.target.value)} style="min-width:200px" />
          <div class="muted" style="font-size:.8em">${r.source}${r.own ? " · eigener Name" : ""}${l?.orphan ? " · Quelle nicht mehr vorhanden" : ""}${r.source.startsWith("ext:") ? (cfg.write ? " · ✎ schreibbar" : " · schreibbar, wenn „Externe Vorgaben per Modbus annehmen“ an ist") : ""}</div></td>
        <td><select aria-label="Datentyp" value=${r.type} onChange=${e => upd(i, "type", e.target.value)}>${MB_TYPES.map(t => html`<option value=${t}>${t}</option>`)}</select></td>
        <td><${DecimalInput} aria-label="Faktor" style="width:70px" nullable=${false} value=${r.scale} onValue=${v => upd(i, "scale", v)} /></td>
        <td><input aria-label="Einheit" style="width:56px" value=${r.unit} onInput=${e => upd(i, "unit", e.target.value)} /></td>
        <td class="r">${l ? fmtVal(l.value) : "–"}</td>
        <td class="muted">${l?.raw ? l.raw.join(" ") : ""}</td>
        <td><button class="ghost small" aria-label=${`${r.label} entfernen`} onClick=${() => del(i)}>✕</button></td></tr>`; })}
      </tbody></table></div>`}</${LockBox}></div>

    <div class="card"><h2>Export & Vorlagen</h2>
      <p class="muted small">Registerliste für die Dokumentation oder als fertige Vorlage zum Import. Die Vorlagen enthalten Adresse, Datentyp und Faktor – nach Änderungen an der Liste neu exportieren.</p>
      <div class="fields"><label class="f" for="mb-host"><span>Adresse des EMS in den Vorlagen</span><input id="mb-host" value=${host} onInput=${e => setHost(e.target.value)} /><span class="help">so, wie das andere System das EMS erreicht (IP oder Name)</span></label></div>
      <div class="row" style="flex-wrap:wrap;margin-top:8px">${MB_EXPORTS.map(([f, l]) => html`<button disabled=${!d.registers.length} onClick=${() => download(f)}>${l}</button>`)}</div>
      <details style="margin-top:10px"><summary class="muted small">So geht der Import</summary><ul class="small">
        <li><strong>Loxone Config:</strong> Peripherie → Modbus Server hinzufügen (IP des EMS, Port ${cfg.port}) → „Vorlage importieren“ bzw. Gerätevorlage auswählen. Werte und Einheiten sind bereits umgerechnet, Leistungen kommen in kW.</li>
        <li><strong>Home Assistant:</strong> den Inhalt der YAML-Datei in <code>configuration.yaml</code> einfügen (gibt es dort schon einen Abschnitt <code>modbus:</code>, nur den Eintrag ab <code>- name: ems</code> ergänzen) und Home Assistant neu starten.</li>
        <li><strong>ioBroker:</strong> Modbus-Adapter als Master (TCP) auf IP des EMS und Port ${cfg.port}, Geräte-ID ${cfg.unit_id}; unter „Holding-Register“ die TSV-Datei importieren (bzw. Inhalt einfügen).</li>
        ${cfg.write && html`<li><strong>Vorgaben schreiben:</strong> in Loxone je Vorgabe einen Modbus-Aktor (analog) anlegen – bei int32 „32-Bit signed, Funktion 16“, bei int16 „Funktion 6“, Adresse und Faktor wie in der Liste; in Home Assistant über die Aktion <code>modbus.write_register</code> (Beispiele am Ende der YAML-Datei), in ioBroker durch Schreiben des Holding-Registers. Die Vorgabe regelmäßig wiederholen (z. B. alle 30 s).</li>`}
        <li><strong>Andere (SPS, Node-RED, Grafana …):</strong> Liste als CSV/JSON mit Adresse, Datentyp, Wortfolge und Faktor.</li></ul></details></div>
    ${pick && html`<${MbSourcePicker} onClose=${() => setPick(null)} onAdd=${(src) => { setPick(null); auto("append", src); }} />`}`;
}

// ====================================================================== Loxone
// Ein Bereich mit eigener Sperre; gespeichert werden nur seine Felder
function LoxBlock({ title, keys, d, setD, children }) {
  const pick = (c) => Object.fromEntries(keys.map(k => [k, c[k]]));
  const [draft, setDraft] = useState(null), [locked, setLocked] = useLock(), [busy, setBusy] = useState(false);
  const cfg = draft ? { ...d.config, ...draft } : d.config;
  const change = (k, v) => setDraft(x => ({ ...pick(d.config), ...x, [k]: v }));
  const save = async () => { setBusy(true);
    try { setD(await api("/api/loxone", { method: "PUT", body: draft })); setDraft(null); setLocked(true); toast(`${title} gespeichert`); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  return html`<div class="card"><${BlockHead} title=${title} locked=${locked} setLocked=${setLocked} dirty=${!!draft} busy=${busy} onSave=${save} onDiscard=${() => { setDraft(null); setLocked(true); }} />
    <${LockBox} locked=${locked}>${children(cfg, change)}</${LockBox}></div>`;
}

function Loxone() {
  const [polled, load] = usePoll(() => api("/api/loxone"), 5000);
  const [saved, setSaved] = useState(null);
  useEffect(() => setSaved(null), [polled]);
  const d = saved || polled;
  const [base, setBase] = useState(deviceBase()), [key, setKey] = useState(""), [busy, setBusy] = useState(false);
  const [ms, setMs] = useState(null), [q, setQ] = useState(""), [vq, setVq] = useState("");
  if (!d) return html`<h1>Loxone</h1><p class="muted">Lade …</p>`;
  const st = d.status, c = d.config, setD = (x) => { setSaved(x); load(); };
  const run = async (fn) => { setBusy(true); try { await fn(); } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const newKey = () => run(async () => { const r = await api("/api/system/api_keys", { method: "POST", body: { name: `Loxone ${new Date().toLocaleString("de-DE", { dateStyle: "short", timeStyle: "medium" })}` } }); setKey(r.key); toast("Zugang erzeugt – jetzt die Vorlagen herunterladen"); });
  const tpl = (kind) => run(async () => {
    const r = await fetch("/api/loxone/template", { method: "POST", headers: { "X-Requested-With": "ems", "Content-Type": "application/json" }, credentials: "same-origin", body: JSON.stringify({ kind, base, key }) });
    if (!r.ok) throw new Error((await r.json()).detail || `Fehler ${r.status}`);
    const a = document.createElement("a"); a.href = URL.createObjectURL(await r.blob()); a.download = (r.headers.get("content-disposition") || "").match(/filename="([^"]+)"/)?.[1] || "EMS.xml"; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000); });
  const val = (v, u) => v == null ? "–" : `${Number(v).toLocaleString("de-DE", { maximumFractionDigits: 2 })} ${u || ""}`;
  const copy = async (t) => { try { await navigator.clipboard.writeText(t); toast("In die Zwischenablage kopiert"); } catch { prompt("Zum Kopieren markieren:", t); } };
  const hit = (q, ...t) => !q || t.join(" ").toLowerCase().includes(q.toLowerCase());
  const groups = (list) => { const g = {}; list.forEach(x => (g[x.group] = g[x.group] || []).push(x)); return Object.entries(g); };
  return html`<h1>Loxone</h1>
    <p class="muted">Verbindet das EMS mit einem Loxone Miniserver: Werte anzeigen, das EMS aus Loxone steuern und Zähler oder Verbraucher aus Loxone im EMS verwenden.</p>
    <${LoxBlock} key="access" title="Werte und Befehle" keys=${["enabled", "write", "expire"]} d=${d} setD=${setD}>${(cfg, change) => html`
      <${Fields} data=${cfg} onChange=${change} fields=${[
        ["enabled", "Werte für Loxone bereitstellen", "bool", { help: "Der Miniserver holt sie mit einem „Virtuellen HTTP Eingang“ ab" }],
        ["write", "Befehle von Loxone annehmen", "bool", { help: "Vorgaben, Betriebsarten und Handwerte der Logik über einen „Virtuellen Ausgang“" }],
        ["expire", "Externe Vorgaben verfallen lassen", "bool", { help: `an: Loxone muss sie regelmäßig neu senden (Ablauf nach ${d.timeout_s} s, sicherer). Aus: Sie gelten, bis Loxone sie ändert oder löscht – auch wenn der Miniserver ausfällt`, show: x => x.write }]]} />`}</${LoxBlock}>
    <div class="card" key="state"><h2>Status</h2><table class="small"><tbody>
      <tr><td>Letzte Abfrage der Werte</td><td>${st.last_poll ? `${fmtTs(st.last_poll.ts)} von ${st.last_poll.peer}` : "noch keine"}</td></tr>
      <tr><td>Letzter Befehl</td><td>${st.last_cmd ? `${st.last_cmd.label} = ${val(st.last_cmd.value, st.last_cmd.unit)}, ${fmtTs(st.last_cmd.ts)} von ${st.last_cmd.peer}` : "noch keiner"}</td></tr>
      <tr><td>UDP</td><td>${st.udp.error ? html`⚠ ${st.udp.error}` : st.udp.last ? `${st.udp.packets.toLocaleString("de-DE")} Pakete, zuletzt ${fmtTs(st.udp.last)}` : c.udp_enabled ? "noch nichts gesendet" : "aus"}</td></tr>
      <tr><td>Virtuelle Eingänge direkt</td><td>${st.http.error ? html`⚠ ${st.http.error}` : st.http.last ? `${st.http.writes.toLocaleString("de-DE")} Werte, zuletzt ${fmtTs(st.http.last)}` : c.links_enabled ? "noch nichts gesendet" : "aus"}</td></tr></tbody></table></div>
    <div class="card" key="tpl"><h2>Vorlagen für Loxone Config</h2>
      <p class="muted small">Die Vorlagen legen alle Ein- und Ausgänge mit Bezeichnung und Einheit an. Der Zugangsschlüssel steht in der Vorlage und wird hier nur einmal angezeigt.</p>
      <div class="fields"><label class="f" for="lox-base"><span>Adresse des EMS</span><input id="lox-base" value=${base} onInput=${e => setBase(e.target.value)} /><span class="help">so, wie der Miniserver das EMS erreicht, am besten mit fester IP-Adresse</span></label>
        <label class="f" for="lox-key"><span>Zugangsschlüssel (API-Key)</span><input id="lox-key" value=${key} autocomplete="off" placeholder="erzeugen oder vorhandenen einfügen" onInput=${e => setKey(e.target.value.trim())} /><span class="help">verwalten und löschen unter <a href="#/api">API → API-Keys</a></span></label></div>
      <div class="row" style="flex-wrap:wrap;margin-top:8px"><button class="adm rw" disabled=${busy} onClick=${newKey}>Neuen Schlüssel erzeugen</button>
        <button class="primary" disabled=${busy || !key} onClick=${() => tpl("vi")}>Werte (HTTP)</button><button class="primary" disabled=${busy || !key} onClick=${() => tpl("vo")}>Befehle</button><button class="rw" disabled=${busy} onClick=${() => tpl("viu")}>Werte (UDP)</button></div>
      <details style="margin-top:10px"><summary class="muted small">So geht der Import</summary><ol class="small">
        <li>In Loxone Config „Virtuelle Eingänge“ bzw. „Virtuelle Ausgänge“ markieren und bei den Vorlagen den Import wählen (Dateien VI_…, VIU_…, VO_…).</li>
        <li>Nicht benötigte Zeilen löschen, die übrigen auf die Seite ziehen und ins Programm übertragen.</li>
        <li>Kommen neue Geräte dazu, die Vorlage neu herunterladen und die fehlenden Zeilen ergänzen.</li>
        <li>Betriebsarten sind Zahlen; die Bedeutung steht in der Bezeichnung.</li></ol></details>
      <p class="muted small" style="margin-bottom:0">Alternativ gibt es unter <a href="#/modbusserver">Modbus-Server</a> eine Loxone-Vorlage für Modbus TCP.</p></div>
    <${LoxBlock} key="ms" title="Miniserver" keys=${["host", "port", "https", "verify_tls", "user", "password"]} d=${d} setD=${x => { setMs(null); setD(x); }}>${(cfg, change) => html`
      <p class="muted small">Nötig für UDP, das direkte Schreiben und die Bausteinliste. Bitte einen eigenen Loxone-Benutzer mit wenigen Rechten verwenden, keinen Administrator.</p>
      <${Fields} data=${cfg} onChange=${change} fields=${[
        ["host", "Adresse", "text", { placeholder: "z. B. 192.0.2.20" }], ["port", "Port", "num", { digits: 0, nullable: false, help: "Standard 80; bei HTTPS gilt 443, wenn hier 80 steht" }],
        ["user", "Benutzer", "text"], ["password", "Passwort", "pw", { placeholder: c.password_set ? "gespeichert – leer lassen" : "" }],
        ["https", "HTTPS verwenden", "bool", { help: "ohne HTTPS geht das Passwort unverschlüsselt durchs Heimnetz" }], ["verify_tls", "Zertifikat prüfen", "bool", { help: "beim Zugriff über die IP-Adresse passt das Zertifikat meist nicht zum Namen", show: x => x.https }]]} />`}</${LoxBlock}>
    <div class="card" key="list"><h2>Bausteine im Miniserver</h2>
      <p class="muted small">Prüft die Verbindung und listet alles, was der Benutzer in der Visualisierung sehen darf. Die UUID lässt sich in ein Gerät übernehmen: <a href="#/devices">Geräte → Gerät hinzufügen</a>, Hersteller „Loxone“ (Zähler, Schalter, Heizstab, Wallbox, SG-Ready).</p>
      <div class="row"><button disabled=${busy || !c.host} onClick=${() => run(async () => { setMs(null); setMs(await api("/api/loxone/miniserver", { method: "POST" })); })}>${busy ? "Bitte warten …" : "Verbindung prüfen und auflisten"}</button>
        ${ms && html`<span class="badge"><i class="dot good"></i>verbunden${ms.version ? `, Version ${ms.version}` : ""}</span>`}</div>
      <div>${ms && html`<input type="search" aria-label="Bausteine filtern" placeholder="Filtern …" value=${q} onInput=${e => setQ(e.target.value)} style="max-width:240px;margin:10px 0" />
        <div class="scroll" style="max-height:360px"><table class="small"><thead><tr><th>Raum</th><th>Name</th><th>Typ</th><th>Kategorie</th><th></th></tr></thead><tbody>
        ${ms.controls.filter(x => hit(q, x.room, x.name, x.type, x.category)).map(x => html`<tr key=${x.uuid}><td>${x.room}</td><td>${x.name}</td><td class="muted">${x.type}</td><td class="muted">${x.category}</td><td><button class="small ghost" aria-label=${`UUID von ${x.name} kopieren`} onClick=${() => copy(x.uuid)}>UUID kopieren</button></td></tr>`)}</tbody></table></div>`}</div></div>
    <${LoxBlock} key="udp" title="Werte per UDP senden" keys=${["udp_enabled", "udp_port", "udp_interval_s"]} d=${d} setD=${setD}>${(cfg, change) => html`
      <p class="muted small">Schneller als die Abfrage: Änderungen gehen sofort im gewählten Takt hinaus, einmal je Minute alles. Dazu die Vorlage „Werte (UDP)“ importieren. UDP ist unverschlüsselt.</p>
      <${Fields} data=${cfg} onChange=${change} fields=${[["udp_enabled", "UDP senden", "bool"], ["udp_port", "UDP-Port am Miniserver", "num", { digits: 0, nullable: false }], ["udp_interval_s", "Takt", "num", { unit: "s", digits: 0, nullable: false }]]} />`}</${LoxBlock}>
    <${LoxBlock} key="links" title="Virtuelle Eingänge direkt schreiben" keys=${["links_enabled", "links_interval_s", "links"]} d=${d} setD=${setD}>${(cfg, change) => html`
      <p class="muted small">Für einzelne Werte ohne Vorlage. Ziel ist Name oder UUID eines virtuellen Eingangs – oder über den API-Connector direkt der Eingang eines Bausteins: <code>Texteingang!Baustein;Eingang</code>.</p>
      <${Fields} data=${cfg} onChange=${change} fields=${[["links_enabled", "Direkt schreiben", "bool"], ["links_interval_s", "Takt", "num", { unit: "s", digits: 0, nullable: false, help: "gesendet wird nur bei Änderung, sonst alle 5 Minuten" }]]} />
      <div style="overflow-x:auto"><table class="small"><tbody>${cfg.links.map((l, i) => { const upd = (k, v) => change("links", cfg.links.map((x, j) => j === i ? { ...x, [k]: v } : x)); return html`<tr key=${i}>
        <td><select aria-label=${`Wert ${i + 1}`} value=${l.source} onChange=${e => upd("source", e.target.value)} style="max-width:340px"><option value="">– Wert wählen –</option>${groups(d.sources).map(([g, items]) => html`<optgroup label=${g}>${items.map(s => html`<option value=${s.source}>${s.label}</option>`)}</optgroup>`)}</select></td>
        <td style="width:20px">→</td><td><input aria-label=${`Virtueller Eingang ${i + 1}`} value=${l.item} placeholder="Name oder UUID" onInput=${e => upd("item", e.target.value)} /></td>
        <td><button class="ghost small" aria-label=${`Zeile ${i + 1} entfernen`} onClick=${() => change("links", cfg.links.filter((_, j) => j !== i))}>✕</button></td></tr>`; })}</tbody></table></div>
      <button class="small" onClick=${() => change("links", [...cfg.links, { source: "", item: "" }])}>+ Wert</button>`}</${LoxBlock}>
    <${LoxBlock} key="values" title="Werte auswählen" keys=${["values"]} d=${d} setD=${setD}>${(cfg, change) => { const all = d.sources.map(s => s.source), on = (s) => cfg.values == null || cfg.values.includes(s);
      const set = (list, v) => change("values", v ? [...new Set([...(cfg.values ?? all), ...list])] : (cfg.values ?? all).filter(x => !list.includes(x)));
      return html`<p class="muted small">Gilt für HTTP, UDP und die Vorlagen. ${cfg.values == null ? "Derzeit alle Werte, auch die künftiger Geräte." : `${d.sources.filter(s => on(s.source)).length} von ${all.length} gewählt.`}</p>
      <div class="row"><button class="small" onClick=${() => change("values", null)}>Alle</button><button class="small" onClick=${() => change("values", [])}>Keine</button>
        <input type="search" class="free" aria-label="Werte filtern" placeholder="Filtern …" value=${vq} onInput=${e => setVq(e.target.value)} style="max-width:240px" /></div>
      <div class="scroll" style="max-height:420px;margin-top:8px">${groups(d.sources.filter(s => hit(vq, s.label, s.group))).map(([g, items]) => html`<div key=${g}><h4 style="margin:12px 0 4px">${g} <button class="ghost small" aria-label=${`${g} an- oder abwählen`} onClick=${() => set(items.map(s => s.source), !items.every(s => on(s.source)))}>an/ab</button></h4>
        <table class="small"><tbody>${items.map(s => html`<tr key=${s.source}><td style="width:28px"><input type="checkbox" aria-label=${s.label} checked=${on(s.source)} onChange=${e => set([s.source], e.target.checked)} /></td><td>${s.label}</td><td class="r">${val(s.value, s.unit)}</td></tr>`)}</tbody></table></div>`)}</div>`; }}</${LoxBlock}>
    <div class="card" key="cmds"><h2>Mögliche Befehle</h2>
      <p class="muted small">Aufruf: <code>${"/api/loxone/cmd/<Befehl>/<Wert>"}</code>. Externe Vorgaben wirken nur in der Betriebsart „Externe Vorgabe“, Verbraucher nur mit freigegebener Regelung. Vorgaben des Netzbetreibers haben immer Vorrang.</p>
      <div class="scroll" style="max-height:420px">${groups(d.commands).map(([g, items]) => html`<div key=${g}><h4 style="margin:12px 0 4px">${g}</h4><table class="small"><tbody>${items.map(x => html`<tr key=${x.id}><td>${x.label}</td><td class="muted">${x.kind === "digital" ? "Ein/Aus" : x.unit || "Zahl"}</td><td><code>${x.id}</code></td></tr>`)}</tbody></table></div>`)}</div></div>`;
}

function MbSourcePicker({ onClose, onAdd }) {
  const [src, setSrc] = useState(null), [sel, setSel] = useState({}), [q, setQ] = useState("");
  useEffect(() => { api("/api/modbus-server/sources").then(setSrc).catch(e => toast(e.message, true)); }, []);
  const groups = useMemo(() => { const g = {}; (src || []).filter(s => !q || `${s.label} ${s.group}`.toLowerCase().includes(q.toLowerCase())).forEach(s => (g[s.group] = g[s.group] || []).push(s)); return g; }, [src, q]);
  const n = Object.values(sel).filter(Boolean).length;
  return html`<${Dialog} title="Werte für den Modbus-Server auswählen" onClose=${onClose} footer=${html`<span class="muted small">${n} ausgewählt</span><span style="flex:1"></span>
      <button onClick=${onClose}>Abbrechen</button><button class="primary" disabled=${!n} onClick=${() => onAdd(Object.keys(sel).filter(k => sel[k]))}>Hinzufügen</button>`}>
    <p class="muted small">Die Adressen werden automatisch im Block der Anlage bzw. des Geräts vergeben und lassen sich danach in der Liste ändern. Bereits vergebene Werte sind mit ihrer Adresse markiert.</p>
    <input type="search" aria-label="Werte filtern" placeholder="Filtern …" value=${q} onInput=${e => setQ(e.target.value)} style="max-width:240px;margin-bottom:8px" />
    ${!src ? html`<p class="muted">Lade …</p>` : Object.entries(groups).map(([g, items]) => html`<h4 style="margin:12px 0 4px">${g}
        <button class="ghost small" onClick=${() => setSel(s => ({ ...s, ...Object.fromEntries(items.filter(i => i.addr == null).map(i => [i.source, true])) }))}>alle</button></h4>
      <table class="small"><tbody>${items.map(s => html`<tr><td style="width:28px"><input type="checkbox" aria-label=${s.label} disabled=${s.addr != null} checked=${s.addr != null || !!sel[s.source]} onChange=${e => setSel(x => ({ ...x, [s.source]: e.target.checked }))} /></td>
        <td>${s.label}</td><td class="r">${s.value == null ? "–" : `${Number(s.value).toLocaleString("de-DE", { maximumFractionDigits: 2 })} ${s.unit}`}</td>
        <td class="muted">${s.addr != null ? `Register ${s.addr}` : `${s.type}${s.scale !== 1 ? ` × ${String(s.scale).replace(".", ",")}` : ""}`}</td></tr>`)}</tbody></table>`)}
  </${Dialog}>`;
}

// API-Keys externer Systeme: je System ein eigener, benannter Schlüssel, einzeln löschbar
function ApiKeysCard({ onChange }) {
  const [d, load] = usePoll(() => api("/api/system/api_keys"), 30000);
  const [name, setName] = useState("");
  const [fresh, setFresh] = useState(null);
  const [edit, setEdit] = useState(null);
  const [busy, setBusy] = useState(false);
  const keyRef = useRef();
  const act = async (fn, msg) => { setBusy(true); try { const r = await fn(); if (msg) toast(msg); await load(); onChange(); return r || true; } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const create = async (e) => { e.preventDefault(); const r = await act(() => api("/api/system/api_keys", { method: "POST", body: { name } })); if (r) { setFresh(r); setName(""); } };
  const rename = async (e) => { e.preventDefault(); if (await act(() => api(`/api/system/api_keys/${edit.id}`, { method: "PUT", body: { name: edit.name } }), "Name geändert")) setEdit(null); };
  const del = async (k) => {
    if (!confirm(`API-Key „${k.name}“ löschen? Dieses System hat danach keinen Zugriff mehr. Alle anderen API-Keys bleiben gültig.`)) return;
    if (await act(() => api(`/api/system/api_keys/${k.id}`, { method: "DELETE" }), `API-Key „${k.name}“ gelöscht`) && fresh?.id === k.id) setFresh(null);
  };
  const copy = async () => {
    try { await navigator.clipboard.writeText(fresh.key); toast("In die Zwischenablage kopiert"); }
    catch { keyRef.current?.select(); toast(document.execCommand("copy") ? "In die Zwischenablage kopiert" : "Bitte markieren und von Hand kopieren"); }   // ohne https
  };
  const when = (t) => new Date(t * 1000).toLocaleString("de-DE", { dateStyle: "short", timeStyle: "short" });
  return html`<div class="card"><h2>API-Keys</h2>
    <p class="muted small">Für jedes externe System einen eigenen Schlüssel erzeugen. So ist klar, wer zugreift, und ein einzelner Schlüssel lässt sich löschen, ohne die anderen Systeme zu stören.
      Ein API-Key darf Werte lesen sowie Vorgaben und Betriebsarten setzen, aber keine Einstellungen ändern.</p>
    ${fresh && html`<div class="alert" style="display:block"><strong>Neuer API-Key für „${fresh.name}“</strong> – jetzt kopieren und im externen System eintragen, er wird nur dieses eine Mal angezeigt.
      <div class="row" style="margin-top:8px"><input ref=${keyRef} readonly value=${fresh.key} style="flex:1;min-width:200px;max-width:420px;font-family:monospace" aria-label="Neuer API-Key" onFocus=${e => e.target.select()} />
        <button onClick=${copy}>Kopieren</button><button class="ghost" onClick=${() => setFresh(null)}>Fertig</button></div></div>`}
    ${d && (d.keys.length > 0 || d.config_key) && html`<div style="overflow-x:auto"><table><thead><tr><th>Externes System</th><th class="hide-s">Schlüssel</th><th class="hide-s">Erzeugt</th><th>Zuletzt verwendet</th><th></th></tr></thead><tbody>
      ${d.keys.map(k => html`<tr key=${k.id}><td>${edit?.id === k.id ? html`<form class="row" onSubmit=${rename}><input value=${edit.name} maxlength="60" aria-label="Name des API-Keys" onInput=${e => setEdit({ ...edit, name: e.target.value })} />
            <button class="primary small" disabled=${busy || !edit.name.trim()}>Speichern</button><button type="button" class="ghost small" onClick=${() => setEdit(null)}>Abbrechen</button></form>` : html`<strong>${k.name}</strong>`}</td>
        <td class="hide-s"><code>${k.hint ? `…${k.hint}` : "•••"}</code></td><td class="hide-s">${when(k.created_at)}</td><td>${k.last_used ? when(k.last_used) : html`<span class="muted">noch nie</span>`}</td>
        <td class="adm" style="text-align:right"><button class="ghost small" disabled=${busy} aria-label=${`${k.name} umbenennen`} onClick=${() => setEdit({ id: k.id, name: k.name })}>Umbenennen</button>
          <button class="danger small" disabled=${busy} aria-label=${`${k.name} löschen`} onClick=${() => del(k)}>Löschen</button></td></tr>`)}
      ${d.config_key && html`<tr><td>Fester Schlüssel</td><td colspan="4" class="muted small">steht als <code>api.api_key</code> in der Datei config.yaml und lässt sich nur dort ändern</td></tr>`}
    </tbody></table></div>`}
    ${!fullAdmin() && html`<p class="muted small">API-Keys erzeugt und löscht nur ein Administrator.</p>`}
    <form class="row adm" style="margin-top:12px" onSubmit=${create}><input value=${name} maxlength="60" placeholder="Name, z. B. Home Assistant" aria-label="Name für neuen API-Key" style="flex:1;min-width:200px;max-width:320px" onInput=${e => setName(e.target.value)} />
      <button class="primary" disabled=${busy || !name.trim()}>API-Key erzeugen</button></form></div>`;
}

function Integrations() {
  const [d, reload] = usePoll(() => api("/api/integrations"), 0);
  if (!d) return html`<h1>API & Schnittstellen</h1><p class="muted">Lade …</p>`;
  const base = deviceBase();
  const st = (x) => x?.connected ? (x.ok === false ? html`<span class="badge"><i class="dot warn"></i>Fehler</span>` : html`<span class="badge"><i class="dot good"></i>verbunden</span>`) : html`<span class="badge">nicht verbunden</span>`;
  return html`<h1>API & Schnittstellen</h1>
    <div class="card"><h2>Übersicht</h2><table><tbody>
      <tr><td><strong>smart1-Portal</strong><div class="muted small">Messwerte importieren (diese Seite)</div></td><td>${st(d.smart1)}</td></tr>
      <tr><td><strong>EG-Austria</strong><div class="muted small">Energiegemeinschaften – unter <a href="#/economy-communities">Wirtschaftlichkeit → Energiegemeinschaften</a></div></td><td>${st(d.eg_austria)}</td></tr>
      <tr><td><strong>eg.info</strong><div class="muted small">Energiegemeinschaften – unter <a href="#/economy-communities">Wirtschaftlichkeit → Energiegemeinschaften</a></div></td><td>${st(d.eg_info)}</td></tr>
      <tr><td><strong>EMS-API (REST)</strong><div class="muted small">für Direktvermarkter, Node-RED, eigene Skripte</div></td><td>${d.api_keys ? html`<span class="badge"><i class="dot good"></i>${d.api_keys === 1 ? "1 API-Key" : `${d.api_keys} API-Keys`}</span>` : html`<span class="badge">kein API-Key</span>`}</td></tr>
      <tr><td><strong>Modbus-Server (Relay)</strong><div class="muted small">Werte für Loxone, ioBroker, Home Assistant, SPS – unter <a href="#/modbusserver">Modbus-Server</a></div></td><td>${d.modbus_server?.running ? html`<span class="badge"><i class="dot good"></i>aktiv, Port ${d.modbus_server.port}</span>` : d.modbus_server?.error ? html`<span class="badge"><i class="dot bad"></i>Fehler</span>` : html`<span class="badge">aus</span>`}</td></tr>
      <tr><td><strong>Loxone</strong><div class="muted small">Werte, Befehle und Vorlagen für den Miniserver – unter <a href="#/loxone">Loxone</a></div></td><td>${d.loxone?.active ? html`<span class="badge"><i class="dot good"></i>aktiv</span>` : html`<span class="badge">aus</span>`}</td></tr>
      <tr><td><strong>MQTT / Home Assistant</strong><div class="muted small">unter <a href="#/system">System</a></div></td><td>${d.mqtt ? html`<span class="badge"><i class="dot good"></i>aktiv</span>` : html`<span class="badge">aus</span>`}</td></tr>
    </tbody></table></div>
    <${ApiKeysCard} onChange=${reload} />
    <${Smart1Card} st=${d.smart1} reload=${reload} />
    <div class="card"><h2>EMS-API (REST)</h2>
      <p class="muted small">Andere Systeme lesen den Zustand und setzen Vorgaben mit dem Header <code>X-API-Key</code>. Den Schlüssel oben unter „API-Keys“ erzeugen, je System einen eigenen. Vollständige Dokumentation: <a href="/api/docs" target="_blank">/api/docs</a>. Vorgaben verfallen nach <code>timeout_s</code> und müssen regelmäßig gesendet werden.</p>
      <table><thead><tr><th>Aufruf</th><th>Zweck</th></tr></thead><tbody>
        <tr><td><code>GET /api/status</code></td><td>Anlagen- und Gerätewerte, aktive Vorgaben</td></tr>
        <tr><td><code>POST /api/setpoints</code></td><td>Vorgaben, z. B. <code>{"pv_limit_pct": 60, "battery_power_w": -3000}</code></td></tr>
        <tr><td><code>PUT /api/modes</code></td><td>Betriebsarten, z. B. <code>{"pv_mode": "export_limit", "max_export_w": 0}</code></td></tr>
      </tbody></table>
      <pre class="small" style="white-space:pre-wrap;margin-top:8px">curl ${base}/api/status -H 'X-API-Key: ${"<key>"}'</pre>
      ${d.mqtt && html`<p class="muted small">MQTT ist aktiv: Werte unter <code>${d.mqtt_prefix}/…</code>, Vorgaben über <code>${d.mqtt_prefix}/set/…</code>.</p>`}</div>`;
}

// ---------------------------------------------------------------------- Regelung / Einstellungen
// ====================================================================== PV-Prognose
const AZ = [[-90, "Ost"], [-45, "Südost"], [0, "Süd"], [45, "Südwest"], [90, "West"], [180, "Nord"]];
const FC_MODELS = [["best_match", "Open-Meteo Standardauswahl", "wählt je Standort das passende Modell"],
  ["icon_d2", "DWD ICON-D2", "2,2 km, 2 Tage, Mitteleuropa – sehr genau für AT/DE"], ["icon_eu", "DWD ICON-EU", "7 km, 5 Tage, Europa"],
  ["ecmwf_ifs025", "ECMWF IFS", "Europäisches Zentrum, 25 km, global"], ["gfs_seamless", "NOAA GFS", "USA, global – unabhängiges Modell"],
  ["meteofrance_seamless", "Météo-France", "ARPEGE/AROME"], ["ukmo_seamless", "UK Met Office", "global"]];
function ForecastSources({ d, setD }) {
  const models = d.models || ["best_match"];
  const toggle = (m, on) => setD({ ...d, models: on ? [...models, m] : models.filter(x => x !== m) });
  const n = models.length + (d.forecast_solar ? 1 : 0) + (d.geosphere ? 1 : 0);
  const inAT = d.latitude == null || (d.latitude >= 43 && d.latitude <= 51.5 && d.longitude >= 5.03 && d.longitude <= 22.57);
  return html`<h3 class="small" style="margin-top:12px">Prognosequellen</h3>
    <p class="muted small" style="margin-top:0">Alle kostenlos und ohne Schlüssel. Jede gewählte Quelle wird für sich gerechnet und an der gemessenen PV-Erzeugung kalibriert; kombiniert wird gewichtet nach dem Fehler der letzten 14 Tage – genauere Quellen zählen stärker, fällt eine aus, rechnen die übrigen weiter. Zwei bis vier unabhängige Quellen sind ein guter Wert.</p>
    <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:4px 12px">
      ${FC_MODELS.map(([k, name, hint]) => html`<label class="check small"><input type="checkbox" aria-label=${name} checked=${models.includes(k)}
        disabled=${models.includes(k) && n === 1} onChange=${e => toggle(k, e.target.checked)} /><span>${name} <span class="muted">– ${hint}</span></span></label>`)}
      <label class="check small"><input type="checkbox" aria-label="GeoSphere Austria" checked=${!!d.geosphere} disabled=${(d.geosphere && n === 1) || (!d.geosphere && !inAT)}
        onChange=${e => setD({ ...d, geosphere: e.target.checked })} /><span>GeoSphere Austria <span class="muted">– C-LAEF, 1 km, alle 3 h neu, 60 h voraus, mit Unsicherheitsband; nur Alpenraum${!inAT ? " (Standort außerhalb)" : ""}</span></span></label>
      <label class="check small"><input type="checkbox" aria-label="Forecast.Solar" checked=${!!d.forecast_solar} disabled=${d.forecast_solar && n === 1}
        onChange=${e => setD({ ...d, forecast_solar: e.target.checked })} /><span>Forecast.Solar <span class="muted">– eigenes PV-Modell, kostenloser öffentlicher Zugang (Abruflimit je Stunde, heute + morgen)</span></span></label>
    </div>
    ${d.geosphere && html`<label class="check small" style="margin-top:6px"><input type="checkbox" aria-label="Unsicherheit einplanen" checked=${!!d.plan_low}
      onChange=${e => setD({ ...d, plan_low: e.target.checked })} /><span>Bei unsicherem Wetter vorsichtig planen <span class="muted">– Speicherstrategie rechnet je Stunde mit dem kleineren Wert aus „Anteil der Prognose“ und der unteren Grenze des Unsicherheitsbands (10 % der Modellläufe liegen darunter)</span></span></label>`}`;
}

// Modulangaben je Dachfläche (Datenblatt). Rechnung wie plane_power in ems/forecast.py – bei Änderungen beide anpassen.
const MODULE_KEYS = ["module_type", "module_count", "module_wp", "module_eff_pct", "temp_coeff_pct", "noct_c", "module_since", "aging_pct"];
function planeSun(p, air, eff) {
  let rise = (p.noct_c ?? 45) - 20;
  if (p.module_eff_pct) rise *= (1 - p.module_eff_pct / 90) / (1 - 0.2 / 0.9);
  const cell = air + 1000 / 800 * rise;
  const years = p.module_since && p.aging_pct ? Math.max(0, (Date.now() - new Date(p.module_since)) / 31557600000) : 0;
  const kw = p.kwp * Math.max(0.5, 1 - (p.aging_pct || 0) / 100 * years) * Math.max(0.5, 1 + (p.temp_coeff_pct == null ? -0.4 : -Math.abs(p.temp_coeff_pct)) / 100 * (cell - 25)) * (eff ?? 86) / 100;
  return { cell, kw };
}
// Suche in der mitgelieferten Modulliste; Auswahl füllt die Datenblattfelder
function ModuleSearch({ patch }) {
  const [q, setQ] = useState("");
  const [r, setR] = useState(null);
  useEffect(() => {
    if (q.trim().length < 2) { setR(null); return; }
    let off = false;
    const t = setTimeout(() => api(`/api/pv-modules?q=${encodeURIComponent(q.trim())}`).then(x => { if (!off) setR(x); }).catch(e => { if (!off) toast(e.message, true); }), 250);
    return () => { off = true; clearTimeout(t); };
  }, [q]);
  const take = (m) => { patch({ module_type: `${m.manufacturer} ${m.model}`.slice(0, 80), module_wp: m.wp, module_eff_pct: m.eff_pct, temp_coeff_pct: m.temp_coeff_pct, noct_c: m.noct_c });
    setQ(""); setR(null); toast("Moduldaten übernommen – Anzahl eintragen und mit dem Datenblatt vergleichen"); };
  return html`<div style="margin-top:8px"><label class="f"><span>Modul suchen</span><input type="search" aria-label="Modul suchen" autocomplete="off" placeholder="Hersteller, Typ oder Leistung" value=${q} onInput=${e => setQ(e.target.value)} />
      <span class="help">füllt Leistung, Wirkungsgrad, Temperaturkoeffizient und NOCT aus. Fehlt ein Typ, die Werte vom Datenblatt eintragen.</span></label>
    ${r && (r.total ? html`<div class="scroll" style="max-height:260px;overflow:auto"><table><thead><tr><th>Modul</th><th class="r">Wp</th><th class="r">Wirkungsgrad</th><th class="r">%/°C</th><th class="r">NOCT</th></tr></thead><tbody>
      ${r.results.map(m => html`<tr><td><button class="ghost small" style="text-align:left" onClick=${() => take(m)}>${m.manufacturer} <strong>${m.model}</strong></button></td><td class="r">${nf0.format(m.wp)}</td><td class="r">${nf1.format(m.eff_pct)} %</td><td class="r">${nf2.format(m.temp_coeff_pct)}</td><td class="r">${nf1.format(m.noct_c)} °C</td></tr>`)}
      </tbody></table></div><p class="muted small">${r.total > r.results.length ? `${r.results.length} von ${nf0.format(r.total)} Treffern – Suche verfeinern. ` : ""}Quelle: Modulliste der kalifornischen Energiebehörde CEC, Stand ${r.version}.</p>`
      : html`<p class="muted small">Kein Modul gefunden. Die Liste stammt aus den USA, manche europäische Typen fehlen.</p>`)}</div>`;
}
function PlaneModules({ p, eff, upd, patch }) {
  const n = (k, label, unit, help, extra = {}) => html`<label class="f"><span>${label}</span><${DecimalInput} aria-label=${label} value=${p[k]} onValue=${v => upd(k, v)} ...${extra} /><span class="help">${unit ? `${unit} – ` : ""}${help}</span></label>`;
  const known = MODULE_KEYS.some(k => p[k]);
  const head = [p.module_type, p.module_count && p.module_wp ? `${p.module_count} × ${nf0.format(p.module_wp)} Wp` : null, p.module_eff_pct ? `Wirkungsgrad ${nf1.format(p.module_eff_pct)} %` : null,
    p.temp_coeff_pct != null ? `${nf2.format(-Math.abs(p.temp_coeff_pct))} %/°C` : null].filter(Boolean).join(" · ");
  const a = planeSun(p, 25, eff), b = planeSun({ kwp: p.kwp }, 25, eff);
  return html`<details style="margin-top:8px"><summary class="small"><strong>Module ${p.name}</strong> <span class="muted">${head || (known ? "teilweise eingetragen" : "– Datenblattwerte eintragen (optional)")}</span></summary>
    <${ModuleSearch} patch=${patch} />
    <div class="fields" style="margin-top:8px">
      <label class="f"><span>Hersteller / Typ</span><input aria-label="Modultyp" maxlength="80" value=${p.module_type || ""} onInput=${e => upd("module_type", e.target.value)} /><span class="help">nur zur Anzeige</span></label>
      ${n("module_count", "Anzahl Module", "", "mit der Modulleistung werden die kWp berechnet", { digits: 0 })}
      ${n("module_wp", "Leistung je Modul", "Wp", "Pmax bei STC")}
      ${n("module_eff_pct", "Modulwirkungsgrad", "%", "üblich 19–23")}
      ${n("temp_coeff_pct", "Temperaturkoeffizient Pmax", "% je °C", "üblich −0,24 bis −0,40; leer = −0,40")}
      ${n("noct_c", "Zelltemperatur NOCT / NMOT", "°C", "üblich 41–47; leer = 45")}
      <label class="f"><span>Inbetriebnahme</span><input type="date" aria-label="Inbetriebnahme der Module" value=${p.module_since || ""} onInput=${e => upd("module_since", e.target.value || null)} /><span class="help">nur für die Alterung</span></label>
      ${n("aging_pct", "Leistungsverlust je Jahr", "%", "üblich 0,3–0,5; leer = ohne Alterung")}
    </div>
    ${p.kwp > 0 && html`<p class="small muted">Bei voller Sonne (1000 W/m²) und 25 °C Luft: <strong>${nf2.format(a.kw)} kW</strong>, Zelltemperatur ${nf0.format(a.cell)} °C${Math.abs(a.kw - b.kw) >= 0.005 ? ` (mit typischen Werten ${nf2.format(b.kw)} kW)` : ""}. Der Modulwirkungsgrad ist in den kWp schon enthalten: Bei gleichen kWp bringt ein höherer Wert nur wenig, weil die Module etwas kühler bleiben. Stärker wirkt der Temperaturkoeffizient.</p>`}
  </details>`;
}

function ForecastSetup({ d, setD }) {
  const [q, setQ] = useState(d.address || "");
  const [hits, setHits] = useState(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => setQ(d.address || ""), [d.address]);
  const search = async () => {
    setBusy(true);
    try { const r = await api("/api/forecast/geocode", { method: "POST", body: { address: q } }); setHits(r.results); if (r.results.length === 1) pick(r.results[0]); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const pick = (h) => { setD({ ...d, address: q, latitude: h.lat, longitude: h.lon }); setHits(null); };
  const planes = d.planes || [];
  const upd = (i, k, v) => patch(i, { [k]: v });
  const patch = (i, vals) => setD({ ...d, planes: planes.map((p, j) => { if (j !== i) return p; const n = { ...p, ...vals };
    return n.module_count > 0 && n.module_wp > 0 ? { ...n, kwp: Math.round(n.module_count * n.module_wp) / 1000 } : n; }) });
  const swap = (i) => {
    const p = planes[i];
    const day = prompt(`Modultausch bei „${p.name}“: ab welchem Tag gilt die neue Belegung? (JJJJ-MM-TT)`, isoToday());
    if (!day) return;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || (p.valid_from && day <= p.valid_from)) { toast("Datum ungültig (JJJJ-MM-TT, nach „gültig ab“)", true); return; }
    const old = { ...p, valid_to: isoAddDays(day, -1) };
    const neu = { ...p, name: `${p.name} (neu)`, valid_from: day, valid_to: p.valid_to && p.valid_to >= day ? p.valid_to : null,
      ...Object.fromEntries(MODULE_KEYS.map(k => [k, k === "module_type" ? "" : null])) };
    setD({ ...d, planes: [...planes.slice(0, i), old, neu, ...planes.slice(i + 1)] });
    toast("Neue Zeile angelegt – kWp, Neigung und Ausrichtung der neuen Module eintragen und speichern");
  };
  if (!d.enabled) return null;
  return html`<h3 class="small" style="margin-top:12px">Standort</h3>
    <div class="row"><input aria-label="Adresse" style="flex:1;min-width:220px" value=${q} placeholder="Straße Hausnummer, PLZ Ort"
        onInput=${e => setQ(e.target.value)} onKeyDown=${e => e.key === "Enter" && search()} />
      <button disabled=${busy || q.trim().length < 3} onClick=${search}>${busy ? "Suche …" : "Adresse suchen"}</button></div>
    ${hits && hits.length > 1 && html`<div class="card" style="margin:8px 0;padding:8px">${hits.map(h => html`<div><button class="ghost small" onClick=${() => pick(h)}>${h.name}</button></div>`)}</div>`}
    <div class="fields"><label class="f"><span>Breitengrad</span><${DecimalInput} aria-label="Breitengrad" value=${d.latitude} onValue=${v => setD({ ...d, latitude: v })} /></label>
      <label class="f"><span>Längengrad</span><${DecimalInput} aria-label="Längengrad" value=${d.longitude} onValue=${v => setD({ ...d, longitude: v })} /></label></div>
    <p class="muted small">Die Adresse wird nur zur Suche an OpenStreetMap (Nominatim) gesendet; gespeichert werden die Koordinaten. ${d.latitude != null && html`<a href=${`https://www.openstreetmap.org/?mlat=${d.latitude}&mlon=${d.longitude}#map=17/${d.latitude}/${d.longitude}`} target="_blank" rel="noopener">Auf der Karte prüfen</a>`}</p>
    <${ForecastSources} d=${d} setD=${setD} />
    <h3 class="small" style="margin-top:12px">Dachflächen</h3>
    <div class="scroll"><table><thead><tr><th>Bezeichnung</th><th class="r">kWp</th><th class="r">Neigung °</th><th>Ausrichtung</th><th>gültig ab</th><th>gültig bis</th><th></th></tr></thead><tbody>
      ${planes.map((p, i) => html`<tr>
        <td><input aria-label="Bezeichnung" value=${p.name} onInput=${e => upd(i, "name", e.target.value)} /></td>
        <td class="r"><${DecimalInput} aria-label="kWp" style="width:6em;text-align:right" digits=${2} nullable=${false} value=${p.kwp} disabled=${p.module_count > 0 && p.module_wp > 0}
          title=${p.module_count > 0 && p.module_wp > 0 ? "aus Anzahl × Modulleistung" : ""} onValue=${v => upd(i, "kwp", Math.max(0, v))} /></td>
        <td class="r"><${DecimalInput} aria-label="Neigung" style="width:5em;text-align:right" nullable=${false} value=${p.tilt} onValue=${v => upd(i, "tilt", Math.max(0, Math.min(90, v)))} /></td>
        <td><select aria-label="Ausrichtung" value=${AZ.some(a => a[0] === p.azimuth) ? p.azimuth : "x"} onChange=${e => e.target.value !== "x" && upd(i, "azimuth", Number(e.target.value))}>
            ${AZ.map(([v, l]) => html`<option value=${v}>${l} (${v}°)</option>`)}${!AZ.some(a => a[0] === p.azimuth) && html`<option value="x">${p.azimuth}°</option>`}</select>
          <${DecimalInput} aria-label="Azimut" style="width:5em;margin-left:4px" value=${p.azimuth} nullable=${false} title="0 = Süd, -90 = Ost, 90 = West" onValue=${v => upd(i, "azimuth", Math.max(-180, Math.min(180, v)))} /></td>
        <td><input type="date" aria-label="gültig ab" value=${p.valid_from || ""} max=${p.valid_to || undefined} onInput=${e => upd(i, "valid_from", e.target.value || null)} /></td>
        <td><input type="date" aria-label="gültig bis" value=${p.valid_to || ""} min=${p.valid_from || undefined} onInput=${e => upd(i, "valid_to", e.target.value || null)} /></td>
        <td class="r" style="white-space:nowrap"><button class="ghost small" title="Module getauscht: alte Fläche bis zum Vortag, neue Zeile ab dem Tauschdatum" onClick=${() => swap(i)}>Tausch</button>
          <button class="ghost small" title="Fläche löschen" onClick=${() => confirm(`Fläche „${p.name}“ löschen? Für frühere Tage besser „gültig bis“ setzen.`) && setD({ ...d, planes: planes.filter((_, j) => j !== i) })}>✕</button></td></tr>`)}
    </tbody></table></div>
    ${planes.map((p, i) => html`<${PlaneModules} key=${i} p=${p} eff=${d.efficiency_pct} upd=${(k, v) => upd(i, k, v)} patch=${(v) => patch(i, v)} />`)}
    <div class="row" style="margin:8px 0"><button onClick=${() => setD({ ...d, planes: [...planes, { name: planes.length ? `Fläche ${planes.length + 1}` : "Dach", kwp: 0, tilt: 30, azimuth: 0 }] })}>+ Dachfläche</button>
      <span class="muted small">Ausrichtung: 0° = Süd, −90° = Ost, 90° = West. Ost/West-Dächer als zwei Flächen anlegen. „gültig ab/bis“ leer = unbegrenzt; bei Modultausch „Tausch“ verwenden, damit ältere Tage unverändert bleiben.</span></div>`;
}

const FC_KIND = { dayahead: "Vortagsprognose", latest: "Kurzfristprognose", model: "Modell mit eingetretenem Wetter" };
const FC_LINES = [["dayahead", "Vortagsprognose", "--s7", [6, 4]], ["latest", "Kurzfristprognose", "--s3", [1, 3]], ["model", "Modell (echtes Wetter)", "--s4", [2, 4]]];
const isoDay = (d) => isoLocal(d).slice(0, 10);
const fcDev = (f, a) => f == null || a == null || a < 0.5 ? null : (f - a) / a * 100;
const devTxt = (v) => v == null ? "–" : `${v > 0 ? "+" : ""}${nf0.format(v)} %`;
// Prognose und Messung: letzte 30 Tage, Woche, Monat, Jahr je Tag oder ein Tag je Stunde
function ForecastAccuracy() {
  const [sel, setSel] = useState({ unit: "last", start: startOf(new Date(), "day") });
  const [a, setA] = useState(null);
  const { unit, start } = sel, iso = isoDay(start);
  const today = startOf(new Date(), unit === "last" ? "day" : unit);
  useEffect(() => {
    let off = false; setA(null);
    const url = unit === "last" ? "/api/forecast/accuracy?days=30" : unit === "day" ? `/api/forecast/day?date=${iso}`
      : `/api/forecast/accuracy?from=${iso}&to=${isoDay(addUnit(addUnit(start, unit, 1), "day", -1))}`;
    const load = () => api(url).then(r => { if (!off) setA({ ...r, unit }); }).catch(e => { if (!off) setA(x => x || { unit, error: e.message }); });
    load(); const t = setInterval(load, unit === "day" ? 300000 : 3600000);
    return () => { off = true; clearInterval(t); };
  }, [unit, iso]);
  const go = (u, s) => setSel({ unit: u, start: s });
  const openDay = (date) => go("day", startOf(new Date(date + "T00:00"), "day"));
  const body = !a || a.unit !== unit ? html`<p class="muted">Lade …</p>` : a.error ? html`<div class="alert warn">${a.error}</div>`
    : unit === "day" ? html`<${ForecastDay} a=${a} />` : html`<${ForecastDays} a=${a} unit=${unit} openDay=${openDay} openMonth=${(m) => go("month", new Date(m + "-01T00:00"))} />`;
  return html`<div class="card" style="margin-top:16px"><h2>Prognose und Messung</h2>
    <div class="row" style="margin-bottom:12px">
      <div class="seg" role="group" aria-label="Zeitraum">${[["last", "30 Tage"], ...Object.entries(RANGE_LABEL)].map(([u, l]) => html`<button class=${u === unit ? "on" : ""}
        onClick=${() => go(u, unit === "last" ? startOf(new Date(), u === "last" ? "day" : u) : startOf(start, u === "last" ? "day" : u))}>${l}</button>`)}</div>
      ${unit !== "last" && html`<button class="ghost" aria-label="zurück" onClick=${() => go(unit, addUnit(start, unit, -1))}>‹</button>
        <strong style="min-width:150px;text-align:center">${rangeTitle(unit, start)}</strong>
        <button class="ghost" aria-label="vor" disabled=${start >= today} onClick=${() => go(unit, addUnit(start, unit, 1))}>›</button>
        <input type="date" style="width:auto" aria-label="Datum wählen" max=${isoDay(new Date())} value=${iso} onChange=${e => e.target.value && go(unit, startOf(new Date(e.target.value + "T00:00"), unit))} />`}
    </div>${body}</div>`;
}

function ForecastDay({ a }) {
  const rows = a.hours, k = a.kwh, t = rows.map(h => h.t + 1800);
  if (rows.every(h => h.actual_wh == null && h.dayahead_wh == null && h.latest_wh == null && h.model_wh == null))
    return html`<p class="muted small">Für diesen Tag gibt es weder Prognose noch Messung.</p>`;
  const now = Date.now() / 1000, isToday = a.date === isoDay(new Date());
  const series = [{ key: "pv", label: "Gemessen", t, v: rows.map(h => h.actual_wh == null || h.t + 3600 > now ? null : h.actual_wh) },
    ...FC_LINES.map(([id, label, c, dash]) => ({ key: id, label, color: cssVar(c), dash, t, v: rows.map(h => h[`${id}_wh`]) }))].filter(s => s.v.some(x => x != null));
  const kw = (v) => v == null ? "–" : nf2.format(v / 1000);
  const shown = rows.filter(h => ["actual", "dayahead", "latest", "model"].some(x => h[`${x}_wh`] > 0));
  return html`<div class="tiles">
      <div class="tile"><div class="label">Gemessen${isToday ? " bisher" : ""}</div><div class="value">${k.actual == null ? "–" : `${nf1.format(k.actual)} kWh`}</div></div>
      ${FC_LINES.map(([id, label]) => html`<div class="tile"><div class="label">${label}</div><div class="value">${k[id] == null ? "–" : `${nf1.format(k[id])} kWh`}</div>
        <div class="sub">${isToday ? "ganzer Tag" : k[id] == null ? "nicht festgehalten" : `${devTxt(fcDev(k[id], k.actual))} zur Messung`}</div></div>`)}</div>
    <${LineChart} series=${series} height=${260} range=${[rows[0].t * 1000, (rows[rows.length - 1].t + 3600) * 1000]} />
    <p class="muted small">Mittlere Leistung je Stunde.${isToday ? " Die laufende Stunde erscheint, sobald sie vorbei ist." : ""}</p>
    ${shown.length > 0 && html`<details><summary class="muted small">Werte je Stunde (kWh)</summary><div class="scroll"><table style="white-space:nowrap"><thead><tr><th>Stunde</th><th class="r">Gemessen</th><th class="r">Vortag</th><th class="r">Kurzfristig</th><th class="r">Modell</th><th class="r" title="Gemessen minus Vortagsprognose">Unterschied zum Vortag</th></tr></thead><tbody>
      ${shown.map(h => html`<tr><td>${new Date(h.t * 1000).toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" })}</td><td class="r">${kw(h.actual_wh)}</td><td class="r">${kw(h.dayahead_wh)}</td><td class="r">${kw(h.latest_wh)}</td><td class="r">${kw(h.model_wh)}</td>
        <td class="r">${h.actual_wh == null || h.dayahead_wh == null || h.t + 3600 > now ? "–" : `${h.actual_wh > h.dayahead_wh ? "+" : ""}${nf2.format((h.actual_wh - h.dayahead_wh) / 1000)}`}</td></tr>`)}
    </tbody></table></div></details>`}`;
}

function ForecastDays({ a, unit, openDay, openMonth }) {
  const sign = (v) => v == null ? "–" : `${v > 0 ? "+" : ""}${nf1.format(v)} %`;
  const pick = useCallback((ts) => openDay(isoDay(new Date(ts * 1000))), []);
  const series = useMemo(() => { const t = a.days.map(d => +new Date(d.date + "T12:00") / 1000);
    return a.days.length ? [{ key: "pv", label: "Gemessen", t, v: a.days.map(d => d.actual_kwh) },
      ...FC_LINES.filter(([id]) => id !== "latest").map(([id, label, c, dash]) => ({ key: id, label, color: cssVar(c), dash, span: true, t, v: a.days.map(d => d[`${id}_kwh`]) }))] : []; }, [a]);
  if (!a.days.length) return html`<p class="muted small">Für diesen Zeitraum ist keine Prognose festgehalten. Das EMS speichert sie jede Stunde, sobald die PV-Prognose eingeschaltet ist, und vergleicht sie mit der gemessenen Erzeugung (nur abgeschlossene Tage).</p>`;
  const kinds = Object.entries(a.summary || {}).filter(([, v]) => v);
  // Jahr: Monatssummen; je Prognoseart zählen nur Tage, für die auch eine Prognose festgehalten ist
  const months = unit === "year" ? Object.values(a.days.reduce((m, d) => { const x = m[d.date.slice(0, 7)] ||= { m: d.date.slice(0, 7), n: 0, act: 0, f: {}, fa: {} }; x.n++; x.act += d.actual_kwh;
    FC_LINES.forEach(([id]) => { if (d[`${id}_kwh`] != null) { x.f[id] = (x.f[id] || 0) + d[`${id}_kwh`]; x.fa[id] = (x.fa[id] || 0) + d.actual_kwh; } }); return m; }, {})) : null;
  const table = (name, rows) => html`<div class="scroll"><table><thead><tr><th>${name}</th><th class="r">Tage</th><th class="r">Tendenz</th><th class="r">Ø Abweichung je Tag</th><th class="r">Tage innerhalb ±20 %</th></tr></thead><tbody>
      ${rows.map(([l, v]) => html`<tr><td>${l}</td><td class="r">${v.days}</td><td class="r" title="Summe Prognose gegenüber Summe gemessen">${sign(v.bias_pct)}</td><td class="r">${nf1.format(v.mean_abs_pct)} %</td><td class="r">${v.within20_pct} %</td></tr>`)}</tbody></table></div>`;
  const head = html`<th class="r">Gemessen</th><th class="r">Vortag</th><th class="r">Abw.</th><th class="r">Kurzfristig</th><th class="r">Abw.</th><th class="r">Modell</th><th class="r">Abw.</th>`;
  return html`${a.hint && html`<div class="alert small">${a.hint}</div>`}
    <${LineChart} series=${series} unit="kWh" height=${260} onPick=${pick} />
    <p class="muted small">Prognose und Messung je Stunde: unten in „Werte je Tag“ den Tag wählen, am Computer auch per Klick ins Diagramm.</p>
    ${kinds.length > 0 && table("Prognose", kinds.map(([k, v]) => [FC_KIND[k], v]))}
    ${Object.keys(a.sources || {}).length > 1 && table("Quelle (kalibriert)", Object.values(a.sources).sort((x, y) => x.mean_abs_pct - y.mean_abs_pct).map(v => [v.name, v]))}
    ${months && html`<div class="scroll" style="margin-top:8px"><table style="white-space:nowrap"><thead><tr><th>Monat</th><th class="r">Tage</th>${head}</tr></thead><tbody>
      ${months.map(x => html`<tr><td><button class="ghost small" onClick=${() => openMonth(x.m)}>${new Date(x.m + "-01T00:00").toLocaleDateString("de-DE", { month: "long" })}</button></td><td class="r">${x.n}</td><td class="r">${nf0.format(x.act)}</td>
        ${FC_LINES.map(([id]) => html`<td class="r">${x.f[id] == null ? "–" : nf0.format(x.f[id])}</td><td class="r muted">${devTxt(fcDev(x.f[id], x.fa[id]))}</td>`)}</tr>`)}</tbody></table></div>`}
    <details open=${unit === "week"}><summary class="muted small">Werte je Tag (kWh)</summary><div class="scroll"><table style="white-space:nowrap"><thead><tr><th>Tag</th>${head}</tr></thead><tbody>
      ${[...a.days].reverse().map(d => html`<tr><td><button class="ghost small" title="Stundenverlauf anzeigen" onClick=${() => openDay(d.date)}>${fmtDate(d.date)}</button></td><td class="r">${nf1.format(d.actual_kwh)}</td>
        ${FC_LINES.map(([k]) => html`<td class="r">${d[k + "_kwh"] == null ? "–" : nf1.format(d[k + "_kwh"])}</td><td class="r muted">${devTxt(d[k + "_dev_pct"])}</td>`)}</tr>`)}
    </tbody></table></div></details>
    <p class="muted small">Gemessen wird die PV-Erzeugung aller im EMS eingebundenen Erzeuger. Fehlen Wechselrichter oder wurde wegen der Einspeisegrenze abgeregelt, liegt die Messung unter der Prognose. Das „Modell mit eingetretenem Wetter“ macht solche Fehler sichtbar, unabhängig von der Wettervorhersage.</p>`;
}

function ForecastCard({ admin }) {
  const [f, reload] = usePoll(() => api("/api/forecast"), 60000);
  const [busy, setBusy] = useState(false);
  if (!f || !f.enabled) return null;
  const refresh = async () => { setBusy(true); try { await api("/api/forecast/refresh", { method: "POST" }); toast("Prognose aktualisiert"); reload(); } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const t = f.series.map(x => x.t + 1800);
  const SRC_COL = ["--s3", "--s4", "--s5", "--s6", "--s7", "--s8", "--s2", "--s1"];
  const series = f.series.length ? [{ key: "pv", label: f.multi ? "PV-Prognose (kombiniert)" : "PV-Prognose", t, v: f.series.map(x => x.pv_w), span: true },
    { key: "home", label: "Ø Verbrauch", t, v: f.series.map(x => x.load_w), dash: [6, 4], span: true },
    ...(f.series.some(x => x.lo_w != null) ? [
      { key: "lo", label: "unsicher: unten (10 %)", color: cssVar("--s1"), dash: [1, 3], width: 1, t, v: f.series.map(x => x.lo_w ?? null) },
      { key: "hi", label: "unsicher: oben (90 %)", color: cssVar("--s1"), dash: [1, 3], width: 1, t, v: f.series.map(x => x.hi_w ?? null) }] : []),
    ...(f.multi ? (f.sources || []).map((src, i) => ({ key: `src${i}`, label: src.name, color: cssVar(SRC_COL[i % SRC_COL.length]), dash: [2, 3], width: 1,
      t, v: f.series.map(x => x.src?.[src.id] ?? null) })) : [])] : [];
  const c = f.control, p = f.plan;
  return html`<div class="card"><h2>PV-Prognose</h2>
    ${f.error && html`<div class="alert warn">${f.error}</div>`}
    ${f.today_kwh != null ? html`<div class="tiles">
      <div class="tile"><div class="label">Heute</div><div class="value">${nf1.format(f.today_kwh)} kWh</div><div class="sub">noch ${nf1.format(f.remaining_kwh)} kWh</div></div>
      <div class="tile"><div class="label">Morgen</div><div class="value">${nf1.format(f.tomorrow_kwh)} kWh</div><div class="sub">${f.multi ? `${f.sources.length} Quellen kombiniert` : f.calib_hours ? `Korrektur ×${nf2.format(f.factor)} (${f.calib_hours} h gemessen)` : "noch nicht kalibriert"}</div></div>
      ${p && html`<div class="tile"><div class="label">Überschuss über Verbrauch</div><div class="value">${kWh(p.remaining_surplus)}</div><div class="sub">heute noch · nächster Tag ${kWh(p.next_surplus)}</div></div>`}
    </div>` : html`<p class="muted">Noch keine Prognose – Standort und Dachflächen eintragen und speichern.</p>`}
    <${LineChart} series=${series} height=${220} range=${[+startOf(new Date(), "day"), +addUnit(startOf(new Date(), "day"), "day", 2)]} />
    ${f.multi && html`<div class="scroll"><table><thead><tr><th>Quelle</th><th class="r">Heute</th><th class="r">Morgen</th><th class="r" title="Angleichung an die gemessene Erzeugung">Korrektur</th>
        <th class="r" title="mittlere Abweichung der festgehaltenen Prognose von der Messung, letzte 14 Tage">Abweichung</th><th class="r">Gewicht</th><th>Status</th></tr></thead><tbody>
      ${f.sources.map(src => html`<tr><td>${src.name}</td><td class="r">${src.today_kwh == null ? "–" : `${nf1.format(src.today_kwh)} kWh`}</td><td class="r">${src.tomorrow_kwh == null ? "–" : `${nf1.format(src.tomorrow_kwh)} kWh`}</td>
        <td class="r">${src.factor == null ? "–" : `×${nf2.format(src.factor)}`}</td>
        <td class="r">${src.err_pct == null ? html`<span class="muted" title=${`${src.err_hours} von 24 nötigen Stunden`}>sammelt …</span>` : `±${nf0.format(src.err_pct)} %`}</td>
        <td class="r">${src.weight == null ? "–" : `${nf0.format(src.weight * 100)} %`}</td>
        <td class="small">${src.error ? html`<span style="color:var(--critical-text)">${src.error}</span>` : src.fetched ? new Date(src.fetched * 1000).toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" }) : "–"}</td></tr>`)}
    </tbody></table></div>
    <p class="muted small">Gewicht = 1 / Abweichung²: eine Quelle mit halb so großer Abweichung zählt viermal so stark. Solange eine Quelle noch keine 24 aussagekräftigen Stunden festgehalten hat, bekommt sie das mittlere Gewicht der übrigen.</p>`}
    ${c && html`<p class="small" style="margin-top:8px"><strong>Auswirkung auf die Regelung:</strong>
      ${c.capacity_missing ? html` <span class="muted">Speicherkapazität fehlt – bitte beim Speicher (Geräte → Bearbeiten) die Kapazität eintragen.</span>` : html`
      Netzladen bis ${pct(c.grid_charge_target_soc)} · Bedarf bis zum nächsten Überschuss ${kWh(p?.bridge_need)}${c.delay ? " · Laden wird verzögert" : ""}`}</p>`}
    <div class="row" style="margin-top:8px">${admin && html`<button disabled=${busy} onClick=${refresh}>${busy ? "Lade …" : "Jetzt aktualisieren"}</button>`}
      <span class="muted small">${f.fetched ? `Stand ${new Date(f.fetched * 1000).toLocaleString("de-DE")} · ` : ""}${f.attribution}</span></div></div>`;
}

const isoToday = () => { const d = new Date(); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };
const isoAddDays = (iso, n) => { const d = new Date(iso + "T12:00:00Z"); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); };

// Nach Änderung der Dachflächen: bisherige Prognosewerte behalten oder für einen Zeitraum neu berechnen
function ForecastRecalcDialog({ changed, onClose }) {
  const [range] = usePoll(() => api("/api/forecast/log-range"), 0);
  const [mode, setMode] = useState(changed ? "keep" : "recalc");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState(isoToday());
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState(null);
  useEffect(() => { if (range?.from && !from) setFrom(range.from); }, [range]);
  const run = async () => {
    if (mode === "keep") { toast("Bisherige Prognosewerte bleiben unverändert – die Änderung gilt ab jetzt"); onClose(); return; }
    setBusy(true);
    try { setRes(await api("/api/forecast/recalculate", { method: "POST", body: { from, to } })); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const footer = res ? html`<span style="flex:1"></span><button class="primary" onClick=${onClose}>Schließen</button>`
    : html`<span style="flex:1"></span><button onClick=${onClose} disabled=${busy}>Abbrechen</button>
      <button class="primary" onClick=${run} disabled=${busy || (mode === "recalc" && (!from || !to || to < from))}>${busy ? "Berechne …" : mode === "keep" ? "Übernehmen" : "Neu berechnen"}</button>`;
  return html`<${Dialog} title=${changed ? "Anlagenbeschreibung geändert" : "Prognose rückwirkend neu berechnen"} onClose=${onClose} footer=${footer}>
    ${!range ? html`<p class="muted">Lade …</p>` : !range.rows ? html`<p>Es gibt noch keine protokollierten Prognosewerte – die Änderung gilt ab jetzt.</p>` : res ? html`
      <p><strong>${nf0.format(res.rows)} Stunden</strong> von ${fmtDate(res.from)} bis ${fmtDate(res.to)} mit der aktuellen Anlagenbeschreibung neu berechnet.</p>
      ${res.fetched > 0 && html`<p class="small muted">Für neue Ausrichtungen wurden archivierte Wetterdaten nachgeladen (${res.fetched} Abfrage${res.fetched > 1 ? "n" : ""}).</p>`}
      ${res.skipped > 0 && html`<div class="alert">${nf0.format(res.skipped)} Stunden ohne Wetterdaten wurden nicht verändert.${res.failed > 0 ? " Das Wetterarchiv (Open-Meteo) war nicht erreichbar – später erneut versuchen." : ""}</div>`}` : html`
      ${changed && html`<p>Sollen die bisher protokollierten Prognosewerte (Plausibilität, Vergleich mit der Messung) an die neue Beschreibung angepasst werden?</p>`}
      <label class="check" style="align-items:flex-start"><input type="radio" name="rc" style="width:auto;flex:none;margin-top:3px" checked=${mode === "keep"} onChange=${() => setMode("keep")} />
        <span><strong>Nein, bisherige Werte behalten</strong><br /><span class="small muted">z. B. bei Modultausch oder Erweiterung – die Änderung gilt ab jetzt. Tipp: Bei Tausch die alte Fläche mit „gültig bis“ und die neue mit „gültig ab“ eintragen.</span></span></label>
      <label class="check" style="align-items:flex-start"><input type="radio" name="rc" style="width:auto;flex:none;margin-top:3px" checked=${mode === "recalc"} onChange=${() => setMode("recalc")} />
        <span><strong>Ja, für einen Zeitraum neu berechnen</strong><br /><span class="small muted">z. B. bei einem Tippfehler in kWp, Neigung oder Ausrichtung. Flächen mit Gültigkeitszeitraum zählen nur an ihren Tagen.</span></span></label>
      ${mode === "recalc" && html`<div class="fields">
        <label class="f"><span>von</span><input type="date" min=${range.from} max=${to || range.to} value=${from} onInput=${e => setFrom(e.target.value)} /></label>
        <label class="f"><span>bis</span><input type="date" min=${from || range.from} value=${to} onInput=${e => setTo(e.target.value)} /></label></div>
        <p class="small muted">Protokoll vorhanden vom ${fmtDate(range.from)} bis ${fmtDate(range.to)}. Neu berechnet werden Vortags-, Kurzfrist- und Modellwerte mit dem damals gespeicherten Wetter; fehlt es, werden archivierte Wetterdaten von Open-Meteo geladen. Der Kalibrierfaktor wird vorher mit der neuen Beschreibung ermittelt.</p>`}`}
  </${Dialog}>`;
}

// ---------------------------------------------------------------- Regelung: Unterseiten
const CONTROL_TABS = [["control", "Übersicht"], ["control-pv", "PV-Begrenzung"], ["control-battery", "Speicher"], ["control-peak", "Netzspitze"], ["control-wallbox", "Wallboxen"], ["control-loads", "Verbraucher"],
  ["control-logic", "Logik & Regeln"], ["control-forecast", "Prognose"], ["control-gridop", "Netzbetreiber"], ["control-nak", "Netzanschluss (NAK)"]];
function SubTabs({ tabs, active, label }) {
  return html`<nav class="ctabs" aria-label=${label}>${sortMenu(tabs).filter(t => mayRead(t[0])).map(([id, name]) => html`<a href=${`#/${id}`} class=${id === active ? "on" : ""} aria-current=${id === active ? "page" : null}>${name}</a>`)}</nav>`;
}
const ControlTabs = ({ active }) => html`<${SubTabs} tabs=${CONTROL_TABS} active=${active} label="Regelung" />`;
function useSettings() { return usePoll(() => api("/api/settings"), 0); }

const FLEX_KIND = ["wallbox", "heater", "switch", "heatpump"];
// Text unter „PV-Überschuss“: wohin er geht. surplus_w ist, was für Verbraucher frei ist (negativ: der Speicher könnte noch mehr aufnehmen)
const surplusNote = (f) => f.pv_surplus_w == null ? "" : f.pv_surplus_w < 50 ? "der Verbrauch ist höher als die PV" : f.battery_first
  ? (f.surplus_w > 50 ? `Speicher zuerst, ${W(f.surplus_w)} frei für Verbraucher` : "geht zuerst in den Speicher") : "für Verbraucher verfügbar";
const FLEX_MODE = { off: "aus", pv: "PV-Überschuss", minpv: "Min + PV", now: "Sofort", on: "Ein", threshold: "Schwellwert", auto: "Automatik", logic: "Logik" };

function Control() {
  const [s, reload] = useSettings();
  const [st] = usePoll(() => api("/api/status"), 3000);
  const [nk] = usePoll(() => api("/api/nak"), 30000);
  if (!s) return html`<p class="muted">Lade …</p>`;
  const f = st?.flex || {}, t = st?.targets || {}, m = st?.modes || {};
  const nkc = nk?.check, nkBad = nkc ? nkc.items.filter(i => i.state === "err" || i.state === "warn").length : 0;
  const flexDevs = (st?.devices || []).filter(d => FLEX_KIND.includes(d.kind));
  const lg = st?.logic;
  const tile = (href, label, value, sub) => html`<a class="tile link" href=${href}><div class="label">${label}</div><div class="value">${value}</div><div class="sub">${sub}</div></a>`;
  return html`<h1>Regelung</h1><${ControlTabs} active="control" />
    <div class="tiles">
      ${tile("#/control-loads", "PV-Überschuss", W(f.pv_surplus_w), surplusNote(f))}
      ${tile("#/control-pv", "PV-Begrenzung", t.pv_limit_total_w == null ? "keine" : st.pv_braked ? W(t.pv_limit_total_w) : "bremst nicht", (SETTINGS.pv_control.fields[0][3].options.find(o => o[0] === m.pv_mode)?.[1] || m.pv_mode || "").split(" (")[0]
        + (t.pv_limit_total_w != null && !st.pv_braked ? ` · derzeit bis ${PW(t.pv_limit_total_w)} möglich` : ""))}
      ${tile("#/control-battery", "Speicher-Vorgabe", t.battery_total_w == null ? "frei" : W(t.battery_total_w), st?.battery_note || "")}
      ${st?.peak && tile("#/control-peak", "Netzspitze", `max. ${nf1.format(st.peak.limit_w / 1000)} kW`, st.peak.shaving_w > 20 ? `Speicher deckt ${W(st.peak.shaving_w)}` : PEAK_STATE[st.peak.state] || "wartet")}
      ${tile("#/control-wallbox", "Wallboxen", W(flexDevs.filter(d => d.kind === "wallbox").reduce((a, d) => a + (d.values?.power || 0), 0)), `${flexDevs.filter(d => d.kind === "wallbox" && d.values?.status === 2).length} von ${flexDevs.filter(d => d.kind === "wallbox").length} laden`)}
      ${tile("#/control-loads", "Verbraucher", `${flexDevs.filter(d => d.flex?.mode && d.flex.mode !== "off").length} / ${flexDevs.length}`, "aktiv geregelt")}
      ${tile("#/control-logic", "Logik & Regeln", lg ? `${lg.blocks} Bausteine` : "–", lg ? (lg.enabled ? `${Object.keys(lg.controlled).length} Gerät(e) gesteuert` : "ausgeschaltet") : "")}
      ${nkc?.enabled && tile("#/control-nak", "Netzanschluss (NAK)", nkBad ? `${nkBad} Punkt${nkBad > 1 ? "e" : ""} prüfen` : nkc.state === "todo" ? "Checkliste offen" : "erfüllt", "Prüfung gegen das Netzanschlusskonzept")}
      ${st?.envelope && tile("#/control-nak", "Hüllkurve", `${nf0.format(st.envelope.pct)} %`, st.envelope.limit_w != null ? `${st.envelope.label} · Einspeisung bis ${W(st.envelope.limit_w)}` : st.envelope.label)}
      ${st?.grid_operator && tile("#/control-gridop", "Netzbetreiber", st.grid_operator.active && !st.grid_operator.active.free ? st.grid_operator.active.label : "frei", st.grid_operator.active?.limit_w != null ? `Grenze ${W(st.grid_operator.active.limit_w)}` : st.grid_operator.note || "keine Einschränkung")}
    </div>
    <div class="grid g2">${["site", "external"].map(k => html`<${SettingsCard} section=${k} data=${s[k]} onSaved=${reload} />`)}</div>`;
}
function ControlPv() {
  const [s, reload] = useSettings();
  return html`<h1>PV-Begrenzung</h1><${ControlTabs} active="control-pv" />
    ${!s ? html`<p class="muted">Lade …</p>` : html`<div class="grid g2"><${SettingsCard} section="pv_control" data=${s.pv_control} onSaved=${reload} /></div>`}`;
}
// Netzregelpunkt = Ziel-Netzleistung − Regelpunkt (Anlage); negativ = Einspeisung. Gespeichert wird weiter grid_target_w.
const flowW = (v, plus, minus) => v == null ? "–" : `${W(Math.abs(v))} ${v >= 0 ? plus : minus}`;
function NetPointField({ d, setD, cp }) {
  const [st] = usePoll(() => api("/api/status"), 3000);
  const point = (d.grid_target_w || 0) - cp;
  const site = st?.site || {}, grid = site.grid_power, batt = site.battery_power;
  let ex = null;
  if (grid != null && batt != null) {
    const dev = grid - point, nb = batt - dev;
    ex = html`<div><strong>Jetzt:</strong> Netz ${flowW(grid, "Bezug", "Einspeisung")}, Speicher ${batt >= 0 ? "lädt" : "entlädt"} ${W(Math.abs(batt))}.</div>
      <div>Abweichung zum Regelpunkt: ${W(Math.abs(dev))} ${dev > 0 ? "zu viel Bezug" : "zu viel Einspeisung"}</div>
      <div>→ der Speicher ${nb >= 0 ? "lädt" : "entlädt"} künftig ca. <strong>${W(Math.abs(nb))}</strong> (innerhalb seiner Leistungs- und SOC-Grenzen).</div>`;
  }
  return html`<label class="f"><span>Netzregelpunkt <${InfoTip} label="Erklärung mit aktuellen Werten" text=${html`
      <span style="display:block">Auf diese Netzleistung regelt der Speicher. <strong>Negativ = Einspeisung</strong>, positiv = Bezug.</span>
      <span class="muted" style="display:block">Enthält den Regelpunkt aus Übersicht → Anlage (${nf0.format(cp)} W Einspeisung).</span>
      <span style="display:block;margin-top:6px">${ex || html`<span class="muted">Aktuelle Werte noch nicht verfügbar.</span>`}</span>`} /></span>
    <input type="number" step="any" value=${point} onInput=${e => e.target.value !== "" && setD({ ...d, grid_target_w: Number(e.target.value) + cp })} />
    <span class="help">${point < 0 ? `${nf0.format(-point)} W Einspeisung halten` : point > 0 ? `${nf0.format(point)} W Bezug zulassen` : "genau 0 W am Netz"} · Standard −${nf0.format(cp)} W</span></label>`;
}
function ControlBattery() {
  const [s, reload] = useSettings();
  const [devs] = usePoll(() => api("/api/devices"), 0);
  const [st] = usePoll(() => api("/api/status"), 3000);
  const backup = (devs || []).filter(d => d.kind === "hybrid" && d.config.battery?.backup);
  const cp = Math.max(0, s?.site?.control_point_w ?? 20);
  return html`<h1>Speicher</h1><${ControlTabs} active="control-battery" />
    <${BatteryIdle} names=${st?.battery_idle} here />
    ${!s ? html`<p class="muted">Lade …</p>` : html`<div class="grid g2"><${SettingsCard} section="battery_control" data=${s.battery_control} onSaved=${reload}
      extra=${(d, setD) => d.mode === "self_consumption" && html`<div class="fields"><${NetPointField} d=${d} setD=${setD} cp=${cp} /></div>`} />
      <div class="card"><h2>Notstrom</h2>${!devs ? html`<p class="muted">Lade …</p>` : !backup.length ? html`<p class="muted small">Kein Wechselrichter ist als notstromfähig markiert. Unter <a href="#/devices">Geräte</a> → Bearbeiten den Haken „Notstromfähig“ setzen, dann schont das EMS diesen Speicher.</p>`
        : backup.map(d => html`<${BackupAdvice} key=${d.id} id=${d.id} live=${d.live?.backup_reserve} title=${`${d.name}: ${(d.live?.backup_reserve ?? d.config.battery.backup_soc) != null ? `Reserve ${d.live?.backup_reserve ?? d.config.battery.backup_soc} %` : "keine Reserve eingetragen"}${d.live?.values?.battery_soc != null ? `, Ladestand ${nf0.format(d.live.values.battery_soc)} %` : ""}`} battery=${d.config.battery} />`)}</div></div>`}`;
}
// Vorlage „Netzspitze 2027“: Grenze im Viertelstundenmittel, Speicherreserve und langsames Nachladen aus dem Netz
const PEAK_STATE = { normal: "Eigenverbrauch", hold: "Reserve wird gehalten", recharge: "lädt nach" };
// Übersicht der gemessenen Netzspitzen: Jahre, Monate eines Jahres oder Tage eines Monats
const qDay = (ts, year) => new Date(ts * 1000).toLocaleDateString("de-DE", { weekday: "short", day: "2-digit", month: "2-digit", ...(year ? { year: "numeric" } : {}) });
const qTime = (ts) => { const t = (x) => new Date(x * 1000).toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" }); return `${t(ts)}–${t(ts + 900)}`; };
function PeakHistory({ limitW }) {
  const [view, setView] = useStored("ems-peak-view", "month");
  const [year, setYear] = useState(null);
  const [month, setMonth] = useState(null);
  const [h, , err] = usePoll(() => api("/api/peak/history"), 300000);
  const all = h?.months || [], years = [...new Set(all.map(m => m.month.slice(0, 4)))];
  const yr = year || years[years.length - 1], mo = month || all[all.length - 1]?.month;
  const [d, , dErr] = usePoll(() => view === "day" && mo ? api(`/api/peak/history?month=${mo}`) : Promise.resolve(null), 300000, [view, mo]);
  const best = (l) => l.reduce((a, m) => m.kw != null && (!a || m.kw > a.kw) ? m : a, null);
  const mean = (l) => l.length ? l.reduce((a, m) => a + m.kw, 0) / l.length : null;
  const of = (y) => all.filter(m => m.month.startsWith(y)), cost = (l) => l.reduce((a, m) => a + (m.cost_eur || 0), 0);
  const openYear = (y) => { setYear(y); setView("month"); }, openMonth = (m) => { setMonth(m); setYear(m.slice(0, 4)); setView("day"); };
  const mark = limitW ? { value: limitW / 1000, label: `Grenze ${nf1.format(limitW / 1000)} kW` } : null;
  const at = (p) => p ? `${qDay(p.ts, true)}, ${qTime(p.ts)}` : "";
  const when = (ts) => html`<span class="nowrap">${qDay(ts)}</span> <span class="nowrap">${qTime(ts)}</span>`;
  const part = (m) => m.share < 0.95 && html` <span class="muted" title=${`Nur ${nf0.format(m.share * 100)} % der Viertelstunden vorhanden – die echte Spitze kann höher sein`}>*</span>`;
  const gaps = (l) => l.some(m => m.share < 0.95) && html`<p class="muted small">* Nicht alle Viertelstunden des Monats sind vorhanden, die echte Spitze kann höher sein.</p>`;
  const tile = (label, p, sub) => html`<div class="tile"><div class="label">${label}</div><div class="value">${gfKw(p)}</div><div class="sub">${sub}</div></div>`;
  const tar = h?.tariff, costHead = tar && html`<th class="r" title=${`So viel würde der Leistungspreis für diese Spitze nach den neuen Netzentgelten kosten (${tar.area_name}, brutto, mindestens ${nf0.format(tar.min_kw)} kW)`}>Leistungspreis neu</th>`;
  const red = color("grid_import"), grey = `color-mix(in srgb, ${cssVar("--text-2")} 60%, ${cssVar("--surface")})`;

  const byYear = () => { const l = years.map(y => ({ y, ms: of(y), top: best(of(y)) })); return html`<div style="margin-top:12px"><${CmpChart} cats=${l.map(x => x.y)} unit="kw" mark=${mark} label="Höchste Netzspitze je Jahr" onPick=${i => openYear(l[i].y)}
      series=${[{ label: "höchste Spitze", color: red, values: l.map(x => x.top?.kw), sub: l.map(x => at(x.top)) }]} /></div>
    <div class="scroll"><table><thead><tr><th>Jahr</th><th class="r">Höchste Spitze</th><th>Wann</th><th class="r" title="Mittel der höchsten Viertelstunde je Monat">Ø je Monat</th><th class="r">Monate</th>${costHead}</tr></thead><tbody>
      ${[...l].reverse().map(x => html`<tr><td><a href="#" class="tap" title="Monate anzeigen" onClick=${e => { e.preventDefault(); openYear(x.y); }}>${x.y}</a></td><td class="r nowrap">${gfKw(x.top?.kw)}</td><td>${x.top && when(x.top.ts)}</td><td class="r nowrap">${gfKw(mean(x.ms))}</td><td class="r">${x.ms.length}</td>${tar && html`<td class="r nowrap">${money(cost(x.ms))}</td>`}</tr>`)}
    </tbody></table></div>`; };

  const byMonth = () => { const prev = String(yr - 1), cur = of(yr), old = of(prev), top = best(cur);
    const get = (l, i) => l.find(m => +m.month.slice(5) === i + 1), rows = MONTHS_SHORT.map((n, i) => ({ i, m: get(cur, i), o: get(old, i) })).filter(r => r.m || r.o);
    return html`<div class="tiles" style="margin:10px 0">${tile(`Höchste Spitze ${yr}`, top?.kw, at(top))}${tile("Ø je Monat", mean(cur), old.length ? `${prev}: ${gfKw(mean(old))}` : "Mittel der Monatsspitzen")}
        ${tar && html`<div class="tile"><div class="label">Leistungspreis neu</div><div class="value">${money(cost(cur))}</div><div class="sub">${cur.length} ${cur.length === 1 ? "Monat" : "Monate"}, brutto</div></div>`}</div>
      <${CmpChart} cats=${MONTHS_SHORT} unit="kw" mark=${mark} label=${`Netzspitzen je Monat ${yr}`} onPick=${i => { const m = get(cur, i) || get(old, i); if (m) openMonth(m.month); }}
        series=${[...(old.length ? [{ label: prev, color: grey, values: MONTHS_SHORT.map((_, i) => get(old, i)?.kw), sub: MONTHS_SHORT.map((_, i) => get(old, i) && at(get(old, i))) }] : []),
                  { label: yr, color: red, values: MONTHS_SHORT.map((_, i) => get(cur, i)?.kw), sub: MONTHS_SHORT.map((_, i) => get(cur, i) && at(get(cur, i))) }]} />
      <div class="scroll"><table><thead><tr><th>Monat</th><th class="r">Spitze</th><th>Wann</th>${old.length > 0 && html`<th class="r">${prev}</th>`}${costHead}</tr></thead><tbody>
        ${rows.map(({ i, m, o }) => html`<tr><td class="nowrap"><a href="#" class="tap" title="Tage anzeigen" onClick=${e => { e.preventDefault(); openMonth((m || o).month); }}>${MONTHS_SHORT[i]}</a>${m?.month === h.now ? html` <span class="muted small">läuft</span>` : ""}</td>
          <td class="r nowrap">${gfKw(m?.kw)}${m && part(m)}</td><td>${m && when(m.ts)}</td>${old.length > 0 && html`<td class="r nowrap">${gfKw(o?.kw)}${o && part(o)}</td>`}${tar && html`<td class="r">${m ? money(m.cost_eur) : "–"}</td>`}</tr>`)}
      </tbody></table></div>${gaps([...cur, ...old])}`; };

  const byDay = () => { if (dErr) return html`<p class="muted">${dErr}</p>`; if (d?.month !== mo) return html`<p class="muted">Lade …</p>`;
    const top = best(d.days), next = top && best(d.days.filter(x => x !== top)), info = all.find(m => m.month === mo);
    const hasHome = d.top.some(x => x.home_kw != null), hasBat = d.top.some(x => x.battery_kw != null);
    const bat = (v) => v == null ? "–" : Math.abs(v) < 0.05 ? "aus" : html`${v > 0 ? "lädt" : "entlädt"} <span class="nowrap">${gfKw(Math.abs(v))}</span>`;
    return html`<div class="tiles" style="margin:10px 0">${tile("Höchste Spitze", top?.kw, at(top))}${next && tile("Nächsthöchster Tag", next.kw, at(next))}</div>
      <${CmpChart} cats=${d.days.map(x => String(+x.day.slice(8)))} unit="kw" mark=${mark} label=${`Netzspitzen je Tag ${monthName(`${mo}-01`)}`}
        series=${[{ label: "höchste Viertelstunde", color: red, values: d.days.map(x => x.kw), sub: d.days.map(x => x.ts ? at(x) : "") }]} />
      ${d.top.length > 0 && html`<h3 style="margin:14px 0 6px">Die höchsten Viertelstunden</h3>
      <div class="scroll"><table><thead><tr><th>Wann</th><th class="r">Netzbezug</th>${hasHome && html`<th class="r">Verbrauch</th>`}${hasBat && html`<th class="r">Speicher</th>`}</tr></thead><tbody>
        ${d.top.map(x => html`<tr><td>${when(x.ts)}</td><td class="r nowrap"><strong>${gfKw(x.kw)}</strong></td>${hasHome && html`<td class="r nowrap">${gfKw(x.home_kw)}</td>`}${hasBat && html`<td class="r">${bat(x.battery_kw)}</td>`}</tr>`)}
      </tbody></table></div>${hasBat && html`<p class="muted small">„Lädt“ der Speicher während einer Spitze, kam sie vom Laden aus dem Netz und nicht vom Verbrauch im Haus.</p>`}`}${info && gaps([info])}`; };

  const idx = years.indexOf(yr), mIdx = all.findIndex(m => m.month === mo);
  return html`<div class="card"><div class="row" style="justify-content:space-between;gap:8px 16px;flex-wrap:wrap"><h2 style="margin:0">Netzspitzen im Überblick</h2>
      <div class="seg" role="group" aria-label="Ansicht">${[["year", "Jahre"], ["month", "Monate"], ["day", "Tage"]].map(([k, n]) => html`<button class=${view === k ? "on" : ""} aria-pressed=${view === k} onClick=${() => setView(k)}>${n}</button>`)}</div></div>
    ${!h ? html`<p class="muted">${err || "Lade …"}</p>` : !all.length ? html`<p class="muted">Noch keine Viertelstundenwerte aufgezeichnet. Ältere Werte lassen sich unter <a href="#/energy-import">Energie → Datenimport</a> aus dem Smart-Meter-Export des Netzbetreibers übernehmen.</p>` : html`
      ${view === "month" && html`<div style="margin-top:10px"><${Stepper} what="Jahr" label=${yr} prevOff=${idx <= 0} nextOff=${idx >= years.length - 1} onPrev=${() => setYear(years[idx - 1])} onNext=${() => setYear(years[idx + 1])} /></div>`}
      ${view === "day" && html`<div style="margin-top:10px"><${Stepper} what="Monat" label=${monthName(`${mo}-01`)} prevOff=${mIdx <= 0} nextOff=${mIdx >= all.length - 1} onPrev=${() => setMonth(all[mIdx - 1].month)} onNext=${() => setMonth(all[mIdx + 1].month)} /></div>`}
      ${view === "year" ? byYear() : view === "day" ? byDay() : byMonth()}
      <p class="muted small">Höchster Netzbezug als Mittelwert einer Viertelstunde, so wie er mit den neuen Netzentgelten verrechnet wird. Zeiträume ohne Viertelstundenwerte fehlen, denn aus Stunden- oder Tageswerten lässt sich keine Spitze ablesen.${tar ? ` „Leistungspreis neu“: was diese Spitze im Netzbereich ${tar.area_name} nach den neuen Tarifwerten kosten würde, brutto und auch für Monate, in denen noch eine Pauschale galt.` : ""}</p>`}</div>`;
}
function ControlPeak() {
  const [s, reload] = useSettings();
  const [st] = usePoll(() => api("/api/status"), 3000);
  const [r, reloadR] = usePoll(() => api("/api/peak"), 60000);
  const [busy, setBusy] = useState(false);
  const saved = () => { reload(); reloadR(); };
  const p = s?.peak, t = r?.defaults, q = st?.quarter, pk = st?.peak;
  const same = p && t && Object.keys(t).every(k => p[k] === t[k]);
  const use = async () => {
    if (!confirm(`Vorlage einschalten?\n\n• Netzbezug höchstens ${nf1.format(t.limit_w / 1000)} kW im Viertelstundenmittel\n• ab ${t.reserve_soc} % Reserve für Spitzen\n• Nachladen aus dem Netz ab ${t.recharge_soc} %\n• Entladegrenze ${t.floor_soc} %`)) return;
    setBusy(true); try { await api("/api/settings/peak", { method: "PUT", body: t }); toast("Vorlage eingeschaltet"); saved(); } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const icon = { err: "bad", warn: "warn", info: "off" };
  return html`<h1>Netzspitze</h1><${ControlTabs} active="control-peak" />
    ${!s || !r ? html`<p class="muted">Lade …</p>` : html`
    <div class="card"><div class="as-head"><h2>Vorlage „Netzspitze 2027“</h2>${!same && html`<button class="small primary" disabled=${busy} onClick=${use}>${p.enabled ? "Vorlage-Werte übernehmen" : "Vorlage einschalten"}</button>`}</div>
      <p class="muted small">Mit den neuen Netzentgelten zählt die höchste Viertelstunde des Monats. Die Vorlage hält den Netzbezug bei höchstens ${nf1.format(t.limit_w / 1000)} kW. Über ${t.reserve_soc} % arbeitet der Speicher wie gewohnt für den Eigenverbrauch. Darunter läuft das Haus bis zur Grenze aus dem Netz, und der Speicher deckt nur, was darüber liegt. Ab ${t.recharge_soc} % lädt er langsam nach: Verbraucht das Haus 900 W, sind das höchstens ${nf0.format(t.limit_w - 900)} W.</p>
      <div class="tiles">
        <div class="tile"><div class="label">Zustand</div><div class="value" style="font-size:1.1rem">${!p.enabled ? "aus" : !pk?.state ? "wartet" : pk.shaving_w > 20 ? "deckt Spitze" : PEAK_STATE[pk.state]}</div><div class="sub">${p.enabled ? st?.battery_note || (s.battery_control.mode !== "self_consumption" ? "Speicher nicht auf Eigenverbrauch" : "") : ""}</div></div>
        <div class="tile"><div class="label">Laufende Viertelstunde</div><div class="value">${gfKw(q?.current_kw)}</div><div class="sub">Mittelwert bisher</div></div>
        <div class="tile"><div class="label">Monatsspitze</div><div class="value">${gfKw(q?.month_peak_kw || null)}</div><div class="sub">höchste Viertelstunde</div></div>
        <div class="tile"><div class="label">Reserve für Spitzen</div><div class="value">${r.reserve_kwh == null ? "–" : `${nf1.format(r.reserve_kwh)} kWh`}</div><div class="sub">${r.reserve_kwh == null ? "Speicherkapazität beim Gerät eintragen" : `${p.reserve_soc} bis ${p.floor_soc} %`}</div></div>
      </div>
      ${r.checks.length > 0 && html`<ul class="small" style="list-style:none;padding:0;margin:12px 0 0">${r.checks.map(c => html`<li style="padding:4px 0"><i class=${`dot ${icon[c.state]}`}></i> ${c.state === "err" ? html`<strong>${c.text}</strong>` : c.text}${c.href ? html` <a href=${`#/${c.href}`}>öffnen</a>` : ""}</li>`)}</ul>`}</div>
    <${PeakHistory} limitW=${p.enabled ? p.limit_w : s.site.max_import_w} />
    <${SettingsCard} section="peak" data=${s.peak} onSaved=${saved} />
    <div class="card"><h2>Welche Grenze passt?</h2>
      ${!r.compare.length ? html`<p class="muted">Noch keine Viertelstundenwerte aufgezeichnet.</p>` : html`
      <p class="muted small">Gerechnet mit deinen Viertelstunden der letzten ${r.months.length} Monate (${r.months[r.months.length - 1].month} bis ${r.months[0].month}) und dem ungünstigen Fall, dass der Speicher bei jeder Spitze nur die Reserve hat. ${r.capacity_kwh ? "" : "Ohne steuerbaren Speicher mit eingetragener Kapazität ist die Reserve 0. "}${r.tariff ? `Leistungspreis ${r.tariff.area_name}: ${nf2.format(r.tariff.lp_low / 100)} €/kW bis ${r.tariff.threshold_kw} kW, darüber ${nf2.format(r.tariff.lp_high / 100)} € (netto).` : ""}</p>
      <div class="scroll"><table><thead><tr><th>Grenze</th><th class="r">¼ h darüber</th><th class="r">Reserve leer</th><th class="r">kW danach</th><th class="r">spart €/Mt.</th></tr></thead><tbody>
        ${r.compare.map(c => html`<tr><td>${c.limit_kw * 1000 === p.limit_w ? html`<strong>${nf1.format(c.limit_kw)} kW</strong>` : `${nf1.format(c.limit_kw)} kW`}</td><td class="r">${nf0.format(c.over)}</td><td class="r">${nf0.format(c.short)}</td><td class="r">${nf2.format(c.with_kw)}</td><td class="r">${c.saving_eur_month == null ? "–" : nf2.format(c.saving_eur_month)}</td></tr>`)}
      </tbody></table></div><p class="muted small">„¼ h darüber“: Viertelstunden über der Grenze. „Reserve leer“: davon jene, die der Speicher nicht ganz decken kann. „kW danach“: höchste verbleibende Spitze. Ersparnis brutto beim Leistungspreis der neuen Netzentgelte, ohne die Energie und Verluste fürs Nachladen. Drosselbare Verbraucher (z. B. die Wallbox) sind nicht eingerechnet – sie senken die Spitze zusätzlich.</p>`}</div>`}`;
}
function ControlForecast() {
  const [s, reload] = useSettings();
  const [recalc, setRecalc] = useState(null);
  return html`<h1>Prognose</h1><${ControlTabs} active="control-forecast" />
    ${!s ? html`<p class="muted">Lade …</p>` : html`<div class="grid g2"><${SettingsCard} section="forecast" data=${s.forecast} onSaved=${reload} extra=${(d, setD) => html`<${ForecastSetup} d=${d} setD=${setD} />`}
      afterSave=${(a, b) => { const sig = (x) => JSON.stringify([(x.planes || []).map(p => ({ ...p, module_type: "" })), x.efficiency_pct, x.ac_limit_kw]); if (sig(a) !== sig(b)) setRecalc({ changed: true }); }}>
      <button class="ghost rw" onClick=${() => setRecalc({ changed: false })} title="Protokollierte Prognosen mit der aktuellen Anlagenbeschreibung neu berechnen">Rückwirkend neu berechnen …</button></${SettingsCard}><${ForecastCard} admin=${true} /></div>${s.forecast.enabled && html`<${ForecastAccuracy} />`}`}
    ${recalc && html`<${ForecastRecalcDialog} changed=${recalc.changed} onClose=${() => setRecalc(null)} />`}`;
}
// aktuelle Strompreise (Wirtschaftlichkeit → Strompreise & Tarife)
function CurrentPrices({ s, onSaved }) {
  return html`<div>${!s ? html`<p class="muted">Lade …</p>` : html`<div class="grid g2"><${SettingsCard} section="prices" data=${s.prices} onSaved=${onSaved}
      extra=${(d, setD) => Object.keys(PRICE_NAME).filter(k => d[k]?.source === "url").map(k => html`<${PricePicker} key=${k} name=${PRICE_NAME[k]} src=${d[k]}
        onPick=${c => setD({ ...d, [k]: { ...d[k], pick_heading: c?.heading ?? null, pick_context: c?.context ?? null, pick_index: c?.index ?? null, ...(c ? { pattern: null, anchor: null } : {}) } })} />`)} /><${PriceCard} /></div>`}</div>`;
}

function ControlLoads() {
  const [st] = usePoll(() => api("/api/status"), 3000);
  const devs = (st?.devices || []).filter(d => FLEX_KIND.includes(d.kind));
  const lg = st?.logic?.controlled || {};
  return html`<h1>Verbraucher</h1><${ControlTabs} active="control-loads" />
    <div class="card"><h2>Geregelte Verbraucher</h2>
      <p class="muted small">Wallboxen, Heizstäbe, Wärmepumpen und Schalter (z. B. Shelly) bekommen den PV-Überschuss automatisch nach Priorität – eingestellt im jeweiligen Gerät (Geräte → Bearbeiten → Regelung).
        Wird ein Gerät von einem Logik-Baustein gesteuert, übernimmt die Logik und die automatische Verteilung lässt es aus.</p>
      ${!st ? html`<p class="muted">Lade …</p>` : !devs.length ? html`<p class="muted">Noch keine Verbraucher eingerichtet. Unter Geräte → Gerät hinzufügen z. B. einen Shelly als „Schalter / Relais“ anlegen.</p>` : html`
      <div class="scroll"><table><thead><tr><th>Gerät</th><th>Art</th><th>Regelung</th><th>Betrieb</th><th class="r">Leistung</th><th class="r">geplant</th><th>Hinweis</th></tr></thead><tbody>
        ${devs.map(d => { const fx = d.flex || {}, viaLogic = lg[d.id];
          return html`<tr><td><i class=${`dot ${d.online ? "good" : "bad"}`}></i> ${d.name}</td><td>${KIND[d.kind]}</td>
            <td>${d.control_active ? html`<span class="badge"><i class="dot good"></i>freigegeben</span>` : html`<span class="badge"><i class="dot off"></i>nur lesen</span>`}</td>
            <td>${viaLogic ? html`<a href="#/control-logic">Logik: ${viaLogic}</a>` : FLEX_MODE[fx.mode] || fx.mode || "–"}</td>
            <td class="r">${W(d.values?.power)}</td><td class="r">${fx.planned_w == null ? "–" : W(fx.planned_w)}</td><td class="small muted">${fx.note || ""}</td></tr>`; })}
      </tbody></table></div>`}
      <div class="row" style="margin-top:8px"><a class="btn" href="#/devices">Geräte bearbeiten</a><a class="btn" href="#/control-logic">Eigene Regeln (Logik)</a></div></div>`;
}

// ---------------------------------------------------------------- Regelung: Wallboxen
const WB_FIELDS = (phaseSwitch) => [
  ["loadpoint.min_current", "Mindeststrom", "num", { unit: "A", nullable: false, help: "unter 6 A laden die meisten Fahrzeuge nicht" }],
  ["loadpoint.max_current", "Höchststrom", "num", { unit: "A", nullable: false, help: "Absicherung der Zuleitung bzw. der Wallbox" }],
  ["loadpoint.phases", "Angeschlossene Phasen", "sel", { num: true, options: [[3, "3-phasig"], [1, "1-phasig"]] }],
  ...(phaseSwitch ? [["loadpoint.phase_switching", "Automatische 1p/3p-Umschaltung", "bool", { help: "bei wenig Überschuss einphasig laden (ab ca. 1,4 kW statt 4,1 kW)" }]] : []),
  ["loadpoint.priority", "Priorität", "num", { digits: 0, nullable: false, help: "höher = bekommt Überschuss zuerst und wird zuletzt gedrosselt; gleiche Priorität = gleichmäßig teilen" }],
  ["loadpoint.enable_threshold_w", "Zusätzlicher Überschuss zum Starten", "num", { unit: "W", nullable: false, help: "PV-Modus: Start erst, wenn Mindestleistung + dieser Wert übrig ist" }],
  ["loadpoint.disable_threshold_w", "Erlaubter Netzbezug vor Stopp", "num", { unit: "W", nullable: false, help: "PV-Modus: so viel Bezug wird toleriert, bevor die Ladung stoppt" }],
  ["loadpoint.enable_delay_s", "Startverzögerung", "num", { unit: "s", nullable: false }],
  ["loadpoint.disable_delay_s", "Stoppverzögerung", "num", { unit: "s", nullable: false, help: "überbrückt kurze Wolken" }],
  ["loadpoint.voltage", "Netzspannung", "num", { unit: "V", nullable: false, help: "für die Umrechnung Strom ↔ Leistung" }],
];

function WallboxControlCard({ dev, live, admin, onSaved }) {
  const [d, setD] = useState(dev.config);
  const [busy, setBusy] = useState(false);
  const [locked, setLocked] = useLock();
  useEffect(() => setD(dev.config), [JSON.stringify(dev.config)]);
  const dirty = JSON.stringify(d) !== JSON.stringify(dev.config);
  const lp = d.loadpoint || {};
  const save = async (cfg = d, msg = "Gespeichert") => { setBusy(true);
    try { await api(`/api/devices/${dev.id}`, { method: "PUT", body: { config: cfg } }); toast(msg); if (cfg === d) setLocked(true); onSaved(); } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const discard = () => { setD(dev.config); setLocked(true); };
  const v = live?.values || {}, fx = live?.flex || {};
  const V = lp.voltage || 230, ph = lp.phases || 3;
  return html`<div class="card">
    <div class="row" style="justify-content:space-between;flex-wrap:wrap;gap:8px"><h2 style="margin:0">${dev.name || dev.id}</h2>
      ${live?.online ? html`<span class="badge"><i class="dot good"></i>${WB_STATUS[v.status] ?? "online"}</span>` : html`<span class="badge"><i class="dot bad"></i>offline</span>`}</div>
    <div class="tiles" style="margin:10px 0">
      <div class="tile"><div class="label">Leistung</div><div class="value">${W(v.power ?? 0)}</div><div class="sub">${v.max_current ? `Vorgabe ${nf1.format(v.max_current)} A` : ""}${v.phases ? ` · ${v.phases}-phasig` : ""}</div></div>
      <div class="tile"><div class="label">geplant</div><div class="value">${fx.planned_w == null ? "–" : W(fx.planned_w)}</div><div class="sub">Priorität ${fx.priority ?? lp.priority ?? "–"}${fx.vehicle && fx.priority != null && fx.priority !== lp.priority ? " (Fahrzeugprofil)" : ""}</div></div>
      <div class="tile"><div class="label">Fahrzeug</div><div class="value" style="font-size:1.1rem">${fx.vehicle ? html`<a href="#/vehicles">${fx.vehicle}</a>` : "–"}</div><div class="sub">${v.vehicle_soc != null ? `SOC ${pct(v.vehicle_soc)}` : ""}${v.session_energy_wh != null ? ` · Ladung ${kWh(v.session_energy_wh)}` : ""}</div></div>
    </div>
    ${d.function === "monitor" ? html`<div class="alert warn">Nur Monitoring – das Gerät zählt nicht im Energiefluss und wird nicht geregelt. Nach Prüfung der Werte unter <a href="#/devices">Geräte</a> „In Energiefluss aufnehmen“.</div>`
      : !d.control?.active ? html`<div class="alert warn">Regelung nicht freigegeben – das EMS liest nur.${admin && html` <button class="small" disabled=${busy} onClick=${() => save({ ...d, control: { ...(d.control || {}), active: true } }, "Regelung freigegeben")}>Regelung freigeben</button>`}</div>`
      : fx.note && html`<p class="muted small">${fx.note}${fx.mode === "logic" ? html` – <a href="#/control-logic">gesteuert durch Logik</a>` : ""}</p>`}
    <div class="seg" role="group" aria-label="Lademodus" style="margin:6px 0 12px">${MODES.wallbox.map(([m, l]) => html`<button class=${lp.mode === m ? "on" : ""} disabled=${!admin || busy}
      onClick=${() => save({ ...dev.config, loadpoint: { ...(dev.config.loadpoint || {}), mode: m } }, `Lademodus: ${l}`)}>${l}</button>`)}</div>
    ${fx.vehicle && fx.mode && fx.mode !== lp.mode && fx.mode !== "logic" && html`<p class="small">Das Fahrzeugprofil lädt gerade mit <strong>${Object.fromEntries(MODES.wallbox)[fx.mode] || fx.mode}</strong>; die Einstellung der Wallbox gilt wieder, wenn kein Fahrzeug erkannt ist.</p>`}
    <p class="muted small">Ladeleistung ${W(lp.min_current * V * ph)} bis ${W(lp.max_current * V * ph)}${lp.phase_switching ? ` (einphasig ab ${W(lp.min_current * V)})` : ""}.</p>
    ${admin ? html`<details><summary>Einstellungen</summary>
      <div style="margin-top:10px"><${BlockHead} title="Ladepunkt" locked=${locked} setLocked=${setLocked} dirty=${dirty} busy=${busy} onSave=${() => save()} onDiscard=${discard} /></div>
      <${LockBox} locked=${locked}><${Fields} fields=${WB_FIELDS(dev.live?.phase_switch ?? live?.phase_switch)} data=${d} onChange=${(p, val) => setD(set(d, p, val))} />
      <label class="check"><input type="checkbox" checked=${!!d.control?.active} onChange=${e => setD(set(d, "control.active", e.target.checked))} /><span>EMS darf die Wallbox steuern</span></label></${LockBox}>
      <${BlockFoot} show=${!locked && dirty} busy=${busy} onSave=${() => save()} onDiscard=${discard} /></details>` : ""}
  </div>`;
}

function ControlWallbox({ user }) {
  const admin = user?.role === "admin";
  const [devs, reload] = usePoll(() => api("/api/devices"), 0);
  const [st] = usePoll(() => api("/api/status"), 3000);
  const wbs = (devs || []).filter(d => d.kind === "wallbox" || d.config?.kind === "wallbox");
  const live = (id) => (st?.devices || []).find(x => x.id === id);
  const limits = Object.entries(st?.flex?.limits || {});
  const total = wbs.reduce((a, d) => a + (live(d.id)?.values?.power || 0), 0);
  return html`<h1>Wallboxen</h1><${ControlTabs} active="control-wallbox" />
    ${!devs ? html`<p class="muted">Lade …</p>` : !wbs.length ? html`<div class="card"><p class="muted">Noch keine Wallbox eingerichtet. Unter Geräte → Gerät hinzufügen eine Wallbox anlegen (Modbus, HTTP, MQTT oder OCPP).</p></div>` : html`
      <div class="tiles">
        <div class="tile"><div class="label">Wallboxen gesamt</div><div class="value">${W(total)}</div><div class="sub">${wbs.filter(d => live(d.id)?.values?.status === 2).length} von ${wbs.length} laden</div></div>
        <div class="tile"><div class="label">PV-Überschuss</div><div class="value">${W(st?.flex?.pv_surplus_w)}</div><div class="sub">${surplusNote(st?.flex || {})}</div></div>
        <a class="tile link" href="#/vehicles"><div class="label">Fahrzeuge & Ladekarten</div><div class="value">🚗</div><div class="sub">Profile, Karten, Ladevorgänge</div></a>
      </div>
      <div class="grid g2">${wbs.map(d => html`<${WallboxControlCard} key=${d.id} dev=${d} live=${live(d.id)} admin=${admin} onSaved=${reload} />`)}</div>
      ${limits.length > 0 && html`<div class="card"><h2>Lastmanagement</h2>${limits.map(([id, l]) => html`<${LimitRow} key=${id} l=${l} dev=${(st?.devices || []).find(x => x.id === id)} />`)}</div>`}`}
    <div class="card"><h2>So wird geregelt</h2>
      <ul class="small" style="margin:0;padding-left:18px;line-height:1.6">
        <li><strong>Aus</strong> – keine Ladung. <strong>PV</strong> – nur Überschuss, Start nach Startverzögerung, Stopp nach Stoppverzögerung. <strong>Min+PV</strong> – immer Mindeststrom, Überschuss obendrauf. <strong>Sofort</strong> – Höchststrom.</li>
        <li>Pflichtanteile (Sofort, Min+PV) kommen zuerst, danach bekommt die höchste Priorität den Überschuss bis zu ihrem Höchststrom, dann die nächste.</li>
        <li>Gleiche Priorität: jedes Fahrzeug bekommt seinen Mindestanteil, der Rest wird gleichmäßig geteilt.</li>
        <li>Lastmanagement (Grenzen am Zähler, Geräte → Zähler): zuerst wird die niedrigste Priorität bis zum Mindeststrom gedrosselt, dann abgeschaltet.</li>
        <li>Wird ein Fahrzeug erkannt (Ladekarte, Plug & Charge oder von Hand), gelten Priorität, Modus, Strom und Ziel-SOC aus seinem <a href="#/vehicles">Fahrzeugprofil</a>.</li>
        <li>Speicher-Vorrang und „Speicher darf Auto stützen“ unter <a href="#/control">Regelung → Übersicht → Anlage</a>.</li>
      </ul></div>`;
}

// ---------------------------------------------------------------- Netzentgelte (SNE-G-V ab 2027) + 15-Minuten-Leistung
const gfCt = (v, u = "ct") => v == null ? "–" : `${nf2.format(v)} ${u}`;
const gfKw = (v) => v == null ? "–" : `${nf2.format(v)} kW`;
const GF_FIELDS = (areas) => [
  ["area", "Netzbereich", "sel", { nullable: true, options: areas.map(a => [a.id, a.name]) }],
  ["new_system", "Neue Netzentgelte (Leistungspreis auf die höchste Viertelstunde) gelten bereits", "bool", { help: "Die SNE-G-V gilt ab 01.01.2027, viele Netzbetreiber stellen aber erst nach einer Übergangszeit um. Erst wenn die Netzrechnung den zweistufigen Leistungspreis zeigt, anhaken." }],
  ["new_system_from", "gilt ab", "text", { placeholder: "JJJJ-MM-TT", nullable: true, show: d => d.new_system, help: "leer = Ende der Übergangszeit des Netzbereichs" }],
  ["measured", "Übergangszeit: Zähler mit Leistungsmessung (Lastprofil)", "bool", { show: d => !d.new_system, help: "sonst Pauschale je Zählpunkt statt Leistungspreis" }],
  ["snap", "Nieder-Arbeitspreis ab 2027 (Sommer 10–16 Uhr, Winter 23–5 Uhr)", "bool"],
  ["snap_old", "2026: Sommer-Nieder-Arbeitspreis beim Netzbetreiber beantragt", "bool", { help: "April–September 10–16 Uhr, nur mit Smart Meter (Viertelstundenwerte)" }],
  ["included_in_import", "Mein Bezugspreis enthält die Netzentgelte je kWh schon (fester Aufschlag)", "bool", { help: "dann zählt in der Wirtschaftlichkeit nur die zusätzliche Ersparnis beim Leistungspreis. Mit „Netzentgelte & Abgaben automatisch“ beim Bezugstarif gilt das von selbst" }],
  ["vat_pct", "Umsatzsteuer", "num", { unit: "%" }],
  ["meter_fee_eur_month", "Messentgelt je Monat (netto)", "num", { unit: "€", help: "von der Netzrechnung, optional – gleich mit und ohne Anlage, ändert die Ersparnis nicht" }],
  ["levies_ct", "Abgaben je kWh (netto)", "num", { unit: "ct/kWh", digits: 3, nullable: true, placeholder: "laut Tabelle", help: "leer = Tabelle je Jahr. Elektrizitätsabgabe + Erneuerbaren-Förderbeitrag Arbeit und Verlust laut Rechnung (2026: 0,10 + 0,583 + 0,037 = 0,72 ct)" }],
  ["auto_update", "Tarifwerte automatisch aktualisieren", "bool", { help: "neue Werte (z. B. die endgültige Verordnung) kommen täglich aus dem Projekt" }],
];
const GF_OWN = [
  ["lp_low_ct", "Leistungspreis bis 10 kW", "num", { unit: "ct/kW·Monat", nullable: true }],
  ["lp_high_ct", "Leistungspreis über 10 kW", "num", { unit: "ct/kW·Monat", nullable: true }],
  ["ap_ct", "Arbeitspreis", "num", { unit: "ct/kWh", nullable: true }],
  ["ap_low_ct", "Nieder-Arbeitspreis", "num", { unit: "ct/kWh", nullable: true }],
  ["loss_ct", "Netzverlustentgelt", "num", { unit: "ct/kWh", nullable: true }],
  ["flat_eur_year", "Übergangszeit: Pauschale", "num", { unit: "€/Jahr", nullable: true }],
  ["transition_lp_ct", "Übergangszeit: Leistungspreis", "num", { unit: "ct/kW·Monat", nullable: true }],
  ["transition_ap_ct", "Übergangszeit: Arbeitspreis", "num", { unit: "ct/kWh", nullable: true }],
  ["transition_ap_low_ct", "Übergangszeit: Nieder-Arbeitspreis", "num", { unit: "ct/kWh", nullable: true }],
  ["old_ap_ct", "bis 2026: Arbeitspreis Netznutzung", "num", { unit: "ct/kWh", nullable: true }],
  ["old_flat_eur_year", "bis 2026: Leistungspauschale", "num", { unit: "€/Jahr", nullable: true }],
];

function QuarterTiles({ q, t, limit }) {
  const left = q?.start ? Math.max(0, q.start + 900 - Date.now() / 1000) : null;
  return html`<div class="tiles">
    <div class="tile"><div class="label">Laufende Viertelstunde</div><div class="value">${gfKw(q?.current_kw)}</div><div class="sub">Mittelwert bisher${left != null ? ` · noch ${Math.floor(left / 60)}:${String(Math.floor(left % 60)).padStart(2, "0")} min` : ""}</div></div>
    <div class="tile"><div class="label">Hochrechnung</div><div class="value">${gfKw(q?.projected_kw)}</div><div class="sub">wenn der Bezug so bleibt</div></div>
    <div class="tile"><div class="label">Monatsspitze</div><div class="value">${gfKw(q?.month_peak_kw || null)}</div><div class="sub">${q?.month_peak_ts ? new Date(q.month_peak_ts * 1000).toLocaleString("de-DE", { dateStyle: "short", timeStyle: "short" }) : "höchste Viertelstunde im Monat"}</div></div>
    <div class="tile"><div class="label">Bezugsgrenze</div><div class="value">${limit == null ? "keine" : W(t?.import_limit_w)}</div><div class="sub">${limit == null ? "unter Anlage einstellen" : `Grenze ${W(t?.import_limit_base_w)} als 15-min-Mittel`}</div></div>
  </div>`;
}

// Netzentgelte: Netzbereich, Tarifwerte und laufende Viertelstunde (Teil von Wirtschaftlichkeit → Netzentgelte).
// simple: Monatstabelle hier zeigen, solange die Wirtschaftlichkeit (Investitionen) noch nicht eingerichtet ist
function GridFeeSetup({ admin, simple, onChange, children }) {
  const [g, reload] = usePoll(() => api("/api/gridfees"), 0);
  const [mo, reloadM] = usePoll(() => api("/api/gridfees/months"), 300000);
  const [st] = usePoll(() => api("/api/status"), 3000);
  const [s] = usePoll(() => admin ? api("/api/settings") : Promise.resolve(null), 0);
  const [d, setD] = useState(null);
  const [addr, setAddr] = useState("");
  const [busy, setBusy] = useState("");
  const [hint, setHint] = useState("");
  const [locked, setLocked] = useLock();
  useEffect(() => { if (g) { setD(g.config); setAddr(a => a || g.address || ""); } }, [g]);
  if (!g || !d) return html`<div><p class="muted">Lade …</p></div>`;
  const dirty = JSON.stringify(d) !== JSON.stringify(g.config);
  const area = g.areas.find(a => a.id === d.area);
  const save = async () => { setBusy("save"); try { await api("/api/settings/grid_fees", { method: "PUT", body: d }); toast("Gespeichert"); setLocked(true); reload(); reloadM(); onChange && onChange(); } catch (e) { toast(e.message, true); } finally { setBusy(""); } };
  const detect = async () => { setBusy("detect"); try { const r = await api("/api/gridfees/detect", { method: "POST", body: { address: addr } }); setD({ ...d, postcode: r.postcode, area: r.area, enabled: true }); setHint(`${r.postcode}: ${r.area_name} – ${r.hint}`); } catch (e) { toast(e.message, true); } finally { setBusy(""); } };
  const refresh = async () => { setBusy("refresh"); try { const r = await api("/api/gridfees/refresh", { method: "POST" }); toast(r.ok ? (r.changed ? `Neue Tarifwerte (${r.version})` : "Tarifwerte sind aktuell") : r.error, !r.ok); reload(); reloadM(); onChange && onChange(); } catch (e) { toast(e.message, true); } finally { setBusy(""); } };
  const discard = () => { setD(g.config); setLocked(true); };
  const tf = g.tariff, cur = "€";
  const months = mo?.months || [];
  return html`<div>
    <${QuarterTiles} q=${st?.quarter || g.quarter} t=${st?.targets} limit=${s?.site?.max_import_w} />
    ${g.table.status && g.table.status !== "endgültig" && html`<div class="alert warn">Tarifwerte: ${g.table.status} (${g.table.version}). Sobald die endgültige Tarifverordnung veröffentlicht ist, kommen die Werte automatisch – eigene Werte von der Netzrechnung haben immer Vorrang.</div>`}
    <div class="grid g2">
      <div class="card">${admin ? html`<${BlockHead} title="Anschluss" locked=${locked} setLocked=${setLocked} dirty=${dirty} busy=${busy === "save"} onSave=${save} onDiscard=${discard} />` : html`<h2>Anschluss</h2>`}<${LockBox} locked=${locked && admin}>
        <label class="check"><input type="checkbox" checked=${d.enabled} disabled=${!admin} onChange=${e => setD({ ...d, enabled: e.target.checked })} /><span>Netzentgelte berechnen (Österreich, Netzebene 7)</span></label>
        <div class="fields"><label class="f" for="gf-addr"><span>Adresse oder Postleitzahl</span>
          <div class="row" style="gap:8px"><input id="gf-addr" style="flex:1" value=${addr} placeholder="z. B. Hauptplatz 1, 8010 Graz" onInput=${e => setAddr(e.target.value)} />
            <button disabled=${!admin || busy === "detect"} onClick=${detect}>${busy === "detect" ? "Suche …" : "Netzbereich ermitteln"}</button></div>
          <span class="help">${hint || (d.postcode ? `Postleitzahl ${d.postcode}${g.detected && g.detected !== d.area ? " – passt laut Postleitzahl eher zu " + (g.areas.find(a => a.id === g.detected)?.name || g.detected) : ""}` : "Standard: Adresse der PV-Prognose. Der Netzbereich wird nach Postleitzahl zugeordnet – bitte mit der Netzrechnung vergleichen.")}</span></label></div>
        <${Fields} fields=${GF_FIELDS(g.areas)} data=${d} onChange=${(p, v) => admin && setD(set(d, p, v))} />
        ${area && html`<p class="muted small">Übergangszeit ${area.name}: bis ${fmtDate(area.transition_end)}${d.new_system ? ` · neue Netzentgelte ab ${fmtDate(d.new_system_from || g.planned_new_from)}` : ""}</p>`}
        <details><summary>Eigene Werte von der Netzrechnung (netto)</summary><p class="muted small">Leer = Wert aus der Tariftabelle.</p>
          <${Fields} fields=${GF_OWN} data=${d} onChange=${(p, v) => admin && setD(set(d, p, v))} /></details></${LockBox}>
        <${BlockFoot} show=${admin && !locked && dirty} busy=${busy === "save"} onSave=${save} onDiscard=${discard} /></div>
      <div class="card"><h2>Gültige Werte</h2>
        ${!tf ? html`<p class="muted">${!g.config.enabled ? "Netzentgelt-Berechnung ist aus." : !g.config.area ? "Netzbereich wählen." : "Keine Werte für diesen Tag."}</p>` : html`
        <p class="small">${tf.area_name} · ${tf.system === "new" ? "neue Netzentgelte (Leistungspreis für alle)" : tf.system === "old" ? "bisherige Netzentgelte (SNE-V 2018)" : "Übergangszeit"} · Stand ${fmtDate(g.tariff_day)}</p>
        <table><tbody>
          ${tf.system === "new" ? html`<tr><td>Leistungspreis bis ${nf1.format(tf.threshold_kw)} kW</td><td class="r">${gfCt(tf.lp_low, "ct/kW·Monat")}</td></tr>
            <tr><td>Leistungspreis darüber</td><td class="r">${gfCt(tf.lp_high, "ct/kW·Monat")}</td></tr>
            <tr><td>Mindestleistung</td><td class="r">${gfKw(tf.min_kw)}</td></tr>` : tf.flat_month != null ? html`<tr><td>Leistungspauschale je Zählpunkt</td><td class="r">${money(tf.flat_month * 12 / 100)} / Jahr</td></tr>`
            : html`<tr><td>Leistungspreis (gemessen)</td><td class="r">${gfCt(tf.lp, "ct/kW·Monat")}</td></tr>`}
          <tr><td>Arbeitspreis</td><td class="r">${gfCt(tf.ap, "ct/kWh")}</td></tr>
          <tr><td>Nieder-Arbeitspreis${tf.snap ? "" : " (aus)"}</td><td class="r">${gfCt(tf.ap_low, "ct/kWh")}</td></tr>
          <tr><td>Netzverlustentgelt</td><td class="r">${gfCt(tf.loss, "ct/kWh")}</td></tr>
          <tr><td>Abgaben je kWh</td><td class="r">${gfCt(tf.levies, "ct/kWh")}</td></tr>
          ${g.kwh_now != null && html`<tr><td><strong>Jetzt je kWh brutto</strong><div class="muted small">Netz + Abgaben + USt., ${g.kwh_now_low ? "Nieder-Arbeitspreis" : "Arbeitspreis"}${g.auto_included ? " – fließt in den Bezugspreis" : ""}</div></td><td class="r"><strong>${gfCt(g.kwh_now, "ct/kWh")}</strong></td></tr>`}
        </tbody></table>
        <p class="muted small">Netto, zuzüglich ${nf1.format(tf.vat_pct)} % USt. Quelle: ${tf.source || g.table.source || "Tariftabelle"} (${g.table.version}).</p>`}
        ${admin && html`<div class="row"><button class="ghost" disabled=${busy === "refresh"} onClick=${refresh}>${busy === "refresh" ? "Prüfe …" : "Tarifwerte jetzt prüfen"}</button>${g.error && html`<span class="muted small">${g.error}</span>`}</div>`}</div>
    </div>
    ${children}
    ${simple && html`<div class="card"><h2>Netzentgelte je Monat</h2>
      ${!months.length ? html`<p class="muted">Noch keine Monate mit gültigen Netzentgelten (ab ${fmtDate(g.table.valid_from)}, Netzbereich und Häkchen „berechnen“ nötig).</p>` : html`<div class="scroll"><table><thead><tr><th>Monat</th><th class="r">Bezug</th><th class="r">höchste ¼ h</th><th class="r">verrechnet</th><th class="r">Netzentgelt</th><th class="r">ohne PV/Speicher</th><th class="r">Ersparnis</th></tr></thead><tbody>
        ${months.map(m => html`<tr><td>${m.month}<div class="muted small">${m.system === "new" ? "Leistungspreis" : m.system === "old" ? "bis 2026" : "Übergang"}</div></td><td class="r">${kWh(m.with.kwh * 1000)}</td><td class="r">${gfKw(m.with.peak_kw)}<div class="muted small">ohne: ${gfKw(m.without.peak_kw)}</div></td>
          <td class="r">${m.with.billed_kw == null ? "Pauschale" : gfKw(m.with.billed_kw)}</td><td class="r">${money(m.with.total_eur, cur)}<div class="muted small">Leistung ${money(m.with.power_eur, cur)}${m.with.community_eur ? ` · EG −${money(m.with.community_eur, cur)}` : ""}</div>${m.community_pending?.length ? html`<div class="muted small" title="Werte der Energiegemeinschaft fehlen noch – wird automatisch nachgerechnet">vorläufig</div>` : ""}</td><td class="r">${money(m.without.total_eur, cur)}</td>
          <td class="r" style=${m.saving_eur > 0 ? "color:var(--good-text)" : ""}>${money(m.saving_eur, cur)}</td></tr>`)}
      </tbody></table></div><p class="muted small">„Ohne PV/Speicher“ = derselbe Verbrauch komplett aus dem Netz, mit dessen höchster Viertelstunde. Die Ersparnis fließt in die <a href="#/economy">Wirtschaftlichkeit</a> ein${g.config.included_in_import ? " – nur der Leistungsanteil, weil der Bezugspreis die Arbeitspreise schon enthält" : ""}.</p>`}</div>`}
    <div class="card"><h2>So hält das EMS die Netzentgelte niedrig</h2>
      <ul class="small" style="margin:0;padding-left:18px;line-height:1.6">
        <li>Ab 2027 zählt je Monat die <strong>höchste Viertelstunde</strong> des Netzbezugs (Mittelwert über 15 Minuten, ab 00, 15, 30, 45). Ein einziger Ausreißer kostet den ganzen Monat.</li>
        <li>Das EMS misst den Bezug je Viertelstunde mit und speichert ihn in der Statistik (Verlauf: „Netzbezug 15-min-Mittel“).</li>
        <li>Mit einer <strong>Bezugsgrenze</strong> (Regelung → Übersicht → Anlage) entlädt der Speicher, lädt nicht aus dem Netz und Wallboxen, Heizstäbe und Schalter werden nach Priorität gedrosselt, sobald der Viertelstunden-Mittelwert die Grenze überschreiten würde.</li>
        <li>Kurze Spitzen (Herd, Wasserkocher) sind erlaubt, solange der Mittelwert passt. Ist die Monatsspitze schon höher, wird die Grenze darauf angehoben – weiter drosseln spart dann nichts.</li>
        <li>Bis 10 kW gilt der niedrigere Leistungspreis, darüber der höhere; abgerechnet werden mindestens 2 kW.</li>
      </ul></div></div>`;
}

// ---------------------------------------------------------------- Logik-Editor
const LG_ICON = { "Vergleich & Logik": "≷", "Zeit": "◷", "Rechnen": "∑", "Energie": "⚡", "Ausgänge": "➜" };
const fmtLv = (v, kind) => v == null ? "–" : typeof v === "boolean" ? (v ? "EIN" : "AUS") : typeof v === "number" ? (Math.abs(v) >= 100 ? nf0.format(v) : nf2.format(v)) : String(v);
const newId = (blocks, prefix) => { let n = 1; const ids = new Set(blocks.map(b => b.id)); const p = (prefix || "b").replace(/[^A-Za-z0-9_]/g, "").slice(0, 12) || "b"; while (ids.has(`${p}${n}`)) n++; return `${p}${n}`; };
const blockOf = (cat, type, extra = {}) => {
  const spec = cat.find(c => c.type === type);
  const params = Object.fromEntries(spec.params.map(p => [p.name, structuredClone(p.default)]));
  const inputs = Object.fromEntries(spec.inputs.filter(i => i.default != null).map(i => [i.name, i.default]));
  return { type, name: spec.name, enabled: true, group: "", ...extra, inputs: { ...inputs, ...(extra.inputs || {}) }, params: { ...params, ...(extra.params || {}) } };
};

// Vorlagen: fertige Regeln aus mehreren Bausteinen (ask: welche Angaben der Dialog abfragt)
const LG_TEMPLATES = [
  { id: "shelly", name: "Shelly / Relais bei PV-Überschuss", desc: "Schaltet ein Relais, eine Steckdose oder einen Shelly ein, sobald genug Überschuss für den Verbraucher da ist – mit Verzögerung, Mindestlaufzeit und Mindestpause.",
    ask: { device: ["switch", "heater", "wallbox", "heatpump"], power: 1000, feedIn: true },
    make: (a) => [["ue", "surplus", a.feedIn != null ? { name: "Einspeisung ausreichend?", inputs: { surplus: "site:feed_in_w" }, params: { power_w: a.power, on_w: a.feedIn } } : { name: "Überschuss ausreichend?", params: { power_w: a.power } }], ["sw", "out_switch", { name: "Schalten", inputs: { in: "@ue" }, params: { device: a.device } }]] },
  { id: "heater_pi", name: "Heizstab stufenlos: Überschuss statt Einspeisung", desc: "Ein Regler hält die Netzleistung bei 0 W und gibt dem Heizstab genau den Überschuss. Optional mit Temperaturgrenze.",
    ask: { device: ["heater"], temp: true },
    make: (a) => [["pi", "pid", { name: "Netz auf 0 W regeln", inputs: { actual: "site:grid_power", setpoint: 0, ...(a.temp ? { enable: "@tt" } : {}) }, params: { max: 3000 } }],
      ...(a.temp ? [["tt", "threshold", { name: "Temperatur unter Maximum", inputs: { x: a.temp }, params: { on: 60, off: 65 } }]] : []),
      ["hz", "out_power", { name: "Heizstab-Leistung", inputs: { in: "@pi" }, params: { device: a.device } }]] },
  { id: "stages", name: "Heizstab mit Relais-Stufen", desc: "Wählt je nach Überschuss die passende Stufe und schaltet bis zu drei Relais (z. B. 3 Shellys am Heizstab).",
    ask: { devices: 3 },
    make: (a) => [["st", "stages", { name: "Stufe wählen", params: { steps: [1000, 1000, 1000] } }],
      ...a.devices.filter(Boolean).map((d, i) => [`r${i + 1}`, "out_switch", { name: `Relais ${i + 1}`, inputs: { in: `@st.s${i + 1}` }, params: { device: d } }])] },
  { id: "sgready", name: "Wärmepumpe SG-Ready bei Überschuss", desc: "Gibt der Wärmepumpe die Einschaltempfehlung (Zustand 3), solange genug Überschuss da ist, sonst Normalbetrieb (2).",
    ask: { device: ["heatpump"], power: 2000 },
    make: (a) => [["ue", "surplus", { name: "Überschuss für Wärmepumpe", params: { power_w: a.power, min_on_s: 1200 } }],
      ["zs", "calc", { name: "Zustand 3 oder 2", inputs: { a: "@ue" }, params: { expr: "3 if a else 2" } }],
      ["wp", "out_sgready", { name: "SG-Ready", inputs: { in: "@zs" }, params: { device: a.device } }]] },
  { id: "plan", name: "Gerät nach Zeitplan", desc: "Schaltet ein Gerät zu festen Zeiten ein (z. B. Zirkulationspumpe, Beleuchtung).",
    ask: { device: ["switch", "heater", "wallbox", "heatpump"] },
    make: (a) => [["zp", "timeplan", { name: "Zeitplan" }], ["sw", "out_switch", { name: "Schalten", inputs: { in: "@zp" }, params: { device: a.device } }]] },
  { id: "appliance", name: "Gerät einmal täglich laufen lassen (Pool-Pumpe)", desc: "Startet bei Überschuss, läuft die eingestellte Zeit und startet spätestens zur gewählten Uhrzeit auch ohne Sonne.",
    ask: { device: ["switch"], power: 800 },
    make: (a) => [["pg", "appliance", { name: "Tagesprogramm", params: { power_w: a.power } }], ["sw", "out_switch", { name: "Schalten", inputs: { in: "@pg" }, params: { device: a.device } }]] },
  { id: "legio", name: "Legionellenschutz Warmwasser", desc: "Heizt mit dem Heizstab auf, wenn das Wasser zu lange nicht heiß genug war – PV-Erwärmung zählt mit.",
    ask: { device: ["heater", "switch"], temp: true },
    make: (a) => [["lg", "legionella", { name: "Legionellenschutz", inputs: { temp: a.temp || null } }], ["sw", "out_switch", { name: "Aufheizen", inputs: { in: "@lg" }, params: { device: a.device } }]] },
  { id: "cheap", name: "Gerät bei günstigem Strompreis", desc: "Schaltet ein Gerät ein, wenn der Bezugspreis unter einer Grenze liegt (dynamischer Tarif).",
    ask: { device: ["switch", "heater", "wallbox", "heatpump"] },
    make: (a) => [["gr", "manual", { name: "Preisgrenze (ct/kWh)", params: { value: 15 } }],
      ["pv", "compare", { name: "Preis unter Grenze", inputs: { a: "price:import_ct", b: "@gr" }, params: { op: "<" } }],
      ["sw", "out_switch", { name: "Schalten", inputs: { in: "@pv" }, params: { device: a.device } }]] },
  { id: "notify", name: "Meldung bei hohem Netzbezug", desc: "Meldet, wenn länger als 5 Minuten mehr als 5 kW aus dem Netz bezogen werden.",
    ask: {},
    make: () => [["th", "threshold", { name: "Bezug über 5 kW", inputs: { x: "site:grid_power" }, params: { on: 5000, off: 4000 } }],
      ["dl", "delay_on", { name: "länger als 5 min", inputs: { in: "@th" }, params: { s: 300 } }],
      ["mg", "out_notify", { name: "Meldung", inputs: { in: "@dl" }, params: { text: "Hoher Netzbezug", level: "alarm" } }]] },
];

function applyTemplate(cat, blocks, tpl, a, group) {
  const parts = tpl.make(a), map = {};
  const out = [...blocks];
  parts.forEach(([key]) => { map[key] = newId(out.concat(Object.values(map).map(id => ({ id }))), key); });
  const res = parts.map(([key, type, extra]) => {
    const b = blockOf(cat, type, { ...extra, group });
    b.id = map[key];
    b.inputs = Object.fromEntries(Object.entries(b.inputs).filter(([, v]) => v != null).map(([k, v]) => [k, typeof v === "string" && v.startsWith("@") ? `blk:${map[v.slice(1).split(".")[0]]}${v.includes(".") ? "." + v.split(".")[1] : ""}` : v]));
    return b;
  });
  return [...out, ...res];
}

function SourcePicker({ value, sources, onChange, kind, self, label }) {
  const fixedB = kind === "b" && (value === 1 || value === 0);
  const isNum = typeof value === "number" && !fixedB;
  const groups = useMemo(() => { const g = {}; sources.forEach(s => { if (self && s.source.startsWith(`blk:${self}`)) return; (g[s.group] = g[s.group] || []).push(s); }); return g; }, [sources, self]);
  const cur = sources.find(s => s.source === value);
  return html`<div class="srcpick">
    <select aria-label=${label} value=${fixedB ? (value ? "#on" : "#off") : isNum ? "#num" : value || ""} onChange=${e => { const v = e.target.value; onChange(v === "" ? null : v === "#num" ? 0 : v === "#on" ? 1 : v === "#off" ? 0 : v); }}>
      <option value="">– nicht belegt –</option>
      ${kind === "b" ? html`<option value="#on">immer EIN</option><option value="#off">immer AUS</option>` : html`<option value="#num">Feste Zahl …</option>`}
      ${value && !isNum && !cur && html`<option value=${value}>${value} (nicht verfügbar)</option>`}
      ${Object.entries(groups).map(([g, list]) => html`<optgroup label=${g}>${list.map(s => html`<option value=${s.source}>${s.label}${s.unit ? ` (${s.unit})` : ""}</option>`)}</optgroup>`)}
    </select>
    ${isNum && html`<input type="number" step="any" aria-label=${`${label} Zahl`} value=${value} onInput=${e => onChange(e.target.value === "" ? 0 : Number(e.target.value))} />`}
  </div>`;
}

function ParamField({ p, value, onChange, devices }) {
  const lbl = html`<span>${p.label}</span>`;
  if (p.kind === "bool") return html`<label class="check"><input type="checkbox" checked=${!!value} onChange=${e => onChange(e.target.checked)} />${p.label}</label>`;
  if (p.kind === "sel") return html`<label class="f">${lbl}<select value=${value} onChange=${e => onChange(e.target.value)}>${p.options.map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select></label>`;
  if (p.kind === "time") return html`<label class="f">${lbl}<input type="time" value=${value || ""} onInput=${e => onChange(e.target.value)} /></label>`;
  if (p.kind === "text") return html`<label class="f wide">${lbl}<input value=${value ?? ""} onInput=${e => onChange(e.target.value)} /></label>`;
  if (p.kind === "list") return html`<label class="f">${lbl}<input value=${Array.isArray(value) ? value.join(", ") : value ?? ""} onChange=${e => onChange(e.target.value.split(/[,;]/).map(x => Number(x.trim().replace(",", "."))).filter(x => Number.isFinite(x) && x > 0))} /></label>`;
  if (p.kind === "days") return html`<div class="f"><span>${p.label}</span><${DayPick} value=${value || []} onChange=${onChange} /></div>`;
  if (p.kind === "device") {
    const list = devices.filter(d => !p.kinds || p.kinds.includes(d.kind));
    const d = devices.find(x => x.id === value);
    return html`<label class="f wide">${lbl}<select value=${value || ""} onChange=${e => onChange(e.target.value || null)}>
      <option value="">– Gerät wählen –</option>${list.map(x => html`<option value=${x.id}>${x.name} (${KIND[x.kind] || x.kind})</option>`)}</select>
      ${d && !d.active && html`<small class="warn-t">Regelung dieses Geräts ist nicht freigegeben – unter Geräte → Bearbeiten „Regelung freigeben“ aktivieren, sonst schreibt die Logik nichts.</small>`}</label>`;
  }
  if (p.kind === "plan") return html`<div class="f wide"><span>${p.label}</span><${PlanRows} value=${value || []} onChange=${onChange} /></div>`;
  return html`<label class="f">${lbl}<input type="number" step="any" placeholder=${p.hint || ""} value=${value ?? ""} onInput=${e => onChange(e.target.value === "" ? null : Number(e.target.value))} /></label>`;
}

const DAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"];
function DayPick({ value, onChange }) {
  return html`<div class="seg days">${DAYS.map((n, i) => html`<button type="button" class=${value.includes(i) ? "on" : ""} aria-pressed=${value.includes(i)}
    onClick=${() => onChange(value.includes(i) ? value.filter(x => x !== i) : [...value, i].sort())}>${n}</button>`)}</div>`;
}
function PlanRows({ value, onChange }) {
  const upd = (i, patch) => onChange(value.map((r, j) => j === i ? { ...r, ...patch } : r));
  return html`<div class="planrows">${value.map((r, i) => html`<div class="planrow">
      <${DayPick} value=${r.days || []} onChange=${v => upd(i, { days: v })} />
      <input type="time" aria-label="von" value=${r.from} onInput=${e => upd(i, { from: e.target.value })} /><span>–</span>
      <input type="time" aria-label="bis" value=${r.to} onInput=${e => upd(i, { to: e.target.value })} />
      <label class="small">Wert <input type="number" step="any" style="width:6em" value=${r.value} onInput=${e => upd(i, { value: Number(e.target.value) })} /></label>
      <button class="ghost small" aria-label="Zeile löschen" onClick=${() => onChange(value.filter((_, j) => j !== i))}>✕</button></div>`)}
    <button class="small" onClick=${() => onChange([...value, { days: [0, 1, 2, 3, 4, 5, 6], from: "08:00", to: "18:00", value: 1 }])}>+ Zeit</button></div>`;
}

function LogicBlock({ b, spec, sources, devices, live, onChange, onDelete, onDup, onMove, open, setOpen, admin, onQuick }) {
  const outs = live?.values || {};
  const upd = (patch) => onChange({ ...b, ...patch });
  const srcLabel = (ref, kind) => typeof ref === "number" ? (kind === "b" && (ref === 0 || ref === 1) ? (ref ? "immer EIN" : "immer AUS") : nf2.format(ref).replace(/,00$/, ""))
    : (sources.find(s => s.source === ref)?.label || ref || "–");
  const quick = ["manual", "manualswitch", "automan"].includes(b.type);
  const sIn = { surplus: "surplus", appliance: "surplus", stages: "in" }[b.type];
  const wrongGrid = sIn && b.inputs[sIn] === "site:grid_power" ? sIn : null;      // Eingang mit falschem Vorzeichen
  return html`<div class=${`lblock ${b.enabled ? "" : "off"} ${spec.output ? "out" : ""}`}>
    <div class="lb-h" onClick=${() => setOpen(!open)}>
      <span class="lb-ic" aria-hidden="true">${LG_ICON[spec.group]}</span>
      <div class="lb-t"><strong>${b.name}</strong><span class="muted small">${spec.name} · ${b.id}</span>${wrongGrid && !open && html`<span class="small warn-t">Eingang prüfen: schaltet bei Netzbezug</span>`}</div>
      <div class="lb-v">${spec.outputs.map(o => html`<span class=${`lv ${outs[o.name] === true ? "on" : ""}`} title=${o.label}>${spec.outputs.length > 1 ? `${o.label}: ` : ""}${fmtLv(outs[o.name], o.kind)}</span>`)}
        ${live?.note && html`<span class="small muted lb-note">${live.note}</span>`}</div>
      <button class="ghost small" aria-label=${open ? "Zuklappen" : "Bearbeiten"} aria-expanded=${open}>${open ? "▴" : "▾"}</button>
    </div>
    ${!open && spec.inputs.length > 0 && html`<div class="lb-sum small muted">${spec.inputs.filter(i => b.inputs[i.name] != null).map(i => html`<span>${i.label}: <em>${srcLabel(b.inputs[i.name], i.kind)}</em></span>`)}</div>`}
    ${!open && quick && admin && html`<div class="lb-quick">${b.type === "manualswitch" ? html`<div class="seg"><button class=${b.params.on ? "on" : ""} onClick=${() => onQuick("on", true)}>Ein</button><button class=${!b.params.on ? "on" : ""} onClick=${() => onQuick("on", false)}>Aus</button></div>`
      : b.type === "automan" ? html`<div class="seg">${[["auto", "Auto"], ["on", "Ein"], ["off", "Aus"]].map(([k, n]) => html`<button class=${b.params.mode === k ? "on" : ""} onClick=${() => onQuick("mode", k)}>${n}</button>`)}</div>`
      : html`<label class="small">Wert <input type="number" step="any" style="width:8em" value=${b.params.value} onChange=${e => onQuick("value", Number(e.target.value))} /></label>`}</div>`}
    ${open && html`<div class="lb-b">
      <p class="small muted">${spec.help}</p>
      <div class="fields">
        <label class="f"><span>Bezeichnung</span><input value=${b.name} onInput=${e => upd({ name: e.target.value })} /></label>
        <label class="f"><span>Regel (Gruppe)</span><input value=${b.group || ""} placeholder="z. B. Pool-Pumpe" onInput=${e => upd({ group: e.target.value })} /></label>
        <label class="check"><input type="checkbox" checked=${b.enabled} onChange=${e => upd({ enabled: e.target.checked })} />aktiv</label></div>
      ${spec.inputs.length > 0 && html`<h4>Eingänge</h4><div class="fields">${spec.inputs.map(i => html`<div class="f"><span>${i.label}</span>
        <${SourcePicker} label=${i.label} kind=${i.kind} self=${b.id} value=${b.inputs[i.name]} sources=${sources} onChange=${v => upd({ inputs: { ...b.inputs, [i.name]: v } })} /></div>`)}</div>`}
      ${wrongGrid && html`<div class="alert warn small">„Netzleistung“ ist bei Netzbezug positiv: Der Baustein schaltet so bei Bezug statt bei Einspeisung ein. ${admin && html`<button class="small" onClick=${() => upd({ inputs: { ...b.inputs, [wrongGrid]: "site:feed_in_w" } })}>Einspeisung verwenden</button>`}</div>`}
      ${spec.params.length > 0 && html`<h4>Einstellungen</h4><div class="fields">${spec.params.map(p => html`<${ParamField} p=${p} value=${b.params[p.name]} devices=${devices}
        onChange=${v => upd({ params: { ...b.params, [p.name]: v } })} />`)}</div>`}
      ${b.type === "surplus" && b.params.on_w != null && b.params.on_w < (b.params.power_w || 0) && html`<p class="small warn-t">„Einschalten ab“ liegt unter der Leistung des Verbrauchers – nach dem Einschalten entsteht Netzbezug.</p>`}
      <div class="row"><button class="ghost small" onClick=${() => onMove(-1)}>↑ nach oben</button><button class="ghost small" onClick=${() => onMove(1)}>↓ nach unten</button>
        <button class="ghost small" onClick=${onDup}>Duplizieren</button><span style="flex:1"></span><button class="ghost small danger" onClick=${onDelete}>Löschen</button></div>
    </div>`}
  </div>`;
}

function BlockPicker({ cat, onPick, onClose }) {
  const [q, setQ] = useState("");
  const groups = [...new Set(cat.map(c => c.group))];
  const hit = (c) => !q || (c.name + " " + c.help).toLowerCase().includes(q.toLowerCase());
  return html`<${Dialog} title="Baustein hinzufügen" onClose=${onClose}>
    <input type="search" placeholder="Suchen, z. B. Verzögerung, Zeitplan, Überschuss" value=${q} onInput=${e => setQ(e.target.value)} aria-label="Bausteine suchen" />
    ${groups.map(g => { const list = cat.filter(c => c.group === g && hit(c)); return list.length > 0 && html`<h3 class="small" style="margin-top:12px">${LG_ICON[g]} ${g}</h3>
      <div class="bpick">${list.map(c => html`<button class="bp" onClick=${() => onPick(c.type)}><strong>${c.name}</strong><span class="small muted">${c.help}</span></button>`)}</div>`; })}
  </${Dialog}>`;
}

function TemplateDialog({ devices, sources, onApply, onClose }) {
  const [tpl, setTpl] = useState(null);
  const [a, setA] = useState({});
  const [group, setGroup] = useState("");
  const pick = (t) => { setTpl(t); setGroup(t.name); setA({ power: t.ask.power, devices: [null, null, null] }); };
  const ok = tpl && (!tpl.ask.device || a.device) && (!tpl.ask.devices || a.devices.some(Boolean));
  const temps = sources.filter(s => s.unit === "°C");
  const footer = tpl && html`<button class="ghost" onClick=${() => setTpl(null)}>← andere Vorlage</button><span style="flex:1"></span>
    <button class="primary" disabled=${!ok} onClick=${() => onApply(tpl, a, group)}>Regel anlegen</button>`;
  const devSel = (kinds, v, set, label = "Gerät") => html`<label class="f wide"><span>${label}</span><select value=${v || ""} onChange=${e => set(e.target.value || null)}>
    <option value="">– wählen –</option>${devices.filter(d => kinds.includes(d.kind)).map(d => html`<option value=${d.id}>${d.name} (${KIND[d.kind]})${d.active ? "" : " – Regelung nicht freigegeben"}</option>`)}</select></label>`;
  return html`<${Dialog} title=${tpl ? tpl.name : "Vorlage wählen"} onClose=${onClose} footer=${footer}>
    ${!tpl ? html`<div class="bpick">${LG_TEMPLATES.map(t => html`<button class="bp" onClick=${() => pick(t)}><strong>${t.name}</strong><span class="small muted">${t.desc}</span></button>`)}</div>` : html`
      <p class="muted">${tpl.desc}</p>
      <div class="fields">
        <label class="f wide"><span>Name der Regel</span><input value=${group} onInput=${e => setGroup(e.target.value)} /></label>
        ${tpl.ask.device && devSel(tpl.ask.device, a.device, v => setA({ ...a, device: v }))}
        ${tpl.ask.devices && [0, 1, 2].map(i => devSel(["switch"], a.devices[i], v => setA({ ...a, devices: a.devices.map((x, j) => j === i ? v : x) }), `Relais ${i + 1}${i ? " (optional)" : ""}`))}
        ${tpl.ask.power != null && html`<label class="f"><span>Leistung des Verbrauchers (W)</span><input type="number" step="any" value=${a.power} onInput=${e => setA({ ...a, power: Number(e.target.value) })} /></label>`}
        ${tpl.ask.feedIn && html`<label class="f"><span>Einschalten ab Einspeisung (W)</span><input type="number" step="any" min="0" placeholder="leer = nach PV-Überschuss" value=${a.feedIn ?? ""} onInput=${e => setA({ ...a, feedIn: e.target.value === "" ? null : Number(e.target.value) })} /><small>so viel muss ins Netz gehen, bevor eingeschaltet wird. Am besten nicht kleiner als die Leistung des Verbrauchers</small></label>`}
        ${tpl.ask.temp && html`<label class="f wide"><span>Temperaturfühler (optional)</span><select value=${a.temp || ""} onChange=${e => setA({ ...a, temp: e.target.value || null })}>
          <option value="">– ohne –</option>${temps.map(s => html`<option value=${s.source}>${s.group} – ${s.label}</option>`)}</select></label>`}
      </div>
      ${tpl.ask.device && !devices.some(d => tpl.ask.device.includes(d.kind)) && html`<div class="alert warn small">Kein passendes Gerät vorhanden – zuerst unter Geräte anlegen (z. B. Shelly als „Schalter / Relais“).</div>`}
      <p class="small muted">Alle Werte lassen sich danach in den einzelnen Bausteinen anpassen. Erst „Speichern“ übernimmt die Regel.</p>`}
  </${Dialog}>`;
}

// ---------------------------------------------------------------- Regelung: Netzbetreibervorgaben (digitale Eingänge)
const GO_WHEN = [["any", "egal"], ["on", "ein"], ["off", "aus"]];
const GO_TEMPLATE = (n) => ({
  inputs: Array.from({ length: n }, (_, i) => ({ source: "", label: `K${i + 1}`, invert: false })),
  stages: n === 4 ? [
    { label: "0 %", when: ["any", "any", "any", "on"], power_pct: 0, power_w: null, import_w: null, block_loads: false },
    { label: "30 %", when: ["any", "any", "on", "any"], power_pct: 30, power_w: null, import_w: null, block_loads: false },
    { label: "60 %", when: ["any", "on", "any", "any"], power_pct: 60, power_w: null, import_w: null, block_loads: false },
    { label: "100 %", when: ["on", "any", "any", "any"], power_pct: null, power_w: null, import_w: null, block_loads: false }]
    : n === 0 ? [{ label: "0 % (Netzbetreiber)", when: ["on"], power_pct: 0, power_w: null, import_w: null, block_loads: false }]
    : [{ label: "Begrenzung", when: ["on"], power_pct: 60, power_w: null, import_w: null, block_loads: false }],
});
// Smart-Meter-Relais: ein Schließer, geschlossen = Einspeisung 0 % (Wirkleistungsvorgabe 100/0)
const GO_METER_RELAY = () => ({ ...GO_TEMPLATE(0), inputs: [{ source: "", label: "Zählerrelais", invert: false }], target: "feed_in", fallback: "hold" });
function GridOpEditor({ d, setD, sources, devices }) {
  const inputs = d.inputs || [], stages = d.stages || [];
  const n = inputs.length;
  const upIn = (i, patch) => setD({ ...d, inputs: inputs.map((x, j) => j === i ? { ...x, ...patch } : x) });
  const upSt = (i, patch) => setD({ ...d, stages: stages.map((x, j) => j === i ? { ...x, ...patch } : x) });
  const addIn = () => setD({ ...d, inputs: [...inputs, { source: "", label: `K${n + 1}`, invert: false }], stages: stages.map(s => ({ ...s, when: [...(s.when || []), "any"] })) });
  const delIn = (i) => setD({ ...d, inputs: inputs.filter((_, j) => j !== i), stages: stages.map(s => ({ ...s, when: (s.when || []).filter((_, j) => j !== i) })) });
  const move = (i, dir) => { const a = [...stages]; const k = i + dir; if (k < 0 || k >= a.length) return; [a[i], a[k]] = [a[k], a[i]]; setD({ ...d, stages: a }); };
  const loads = devices.filter(x => FLEX_KIND.includes(x.kind));
  const bd = d.block_devices || [];
  return html`
    <h3>Digitale Eingänge</h3>
    ${!n && html`<div class="row small" style="margin-bottom:8px"><span class="muted">Vorlage:</span>
      <button class="small" onClick=${() => setD({ ...d, ...GO_TEMPLATE(4) })}>Rundsteuerempfänger 4 Relais (0/30/60/100 %)</button>
      <button class="small" onClick=${() => setD({ ...d, ...GO_METER_RELAY() })}>Smart-Meter-Relais (geschlossen = 0 %)</button>
      <button class="small" onClick=${() => setD({ ...d, ...GO_TEMPLATE(1) })}>ein Kontakt</button></div>`}
    <table class="small"><thead><tr><th>Name</th><th>Quelle (EMS-Wert)</th><th>Öffner</th><th></th></tr></thead><tbody>
      ${inputs.map((x, i) => html`<tr>
        <td><input aria-label="Name Eingang ${i + 1}" style="width:6em" value=${x.label} onInput=${e => upIn(i, { label: e.target.value })} /></td>
        <td style="min-width:22em"><${SourcePicker} label=${`Quelle Eingang ${i + 1}`} value=${x.source || null} sources=${sources} onChange=${v => upIn(i, { source: typeof v === "string" ? v : "" })} /></td>
        <td><input type="checkbox" aria-label="Öffner (offen = aktiv)" checked=${!!x.invert} onChange=${e => upIn(i, { invert: e.target.checked })} /></td>
        <td><button class="small ghost" aria-label="Eingang entfernen" onClick=${() => delIn(i)}>✕</button></td></tr>`)}
    </tbody></table>
    <div class="row" style="margin:6px 0 14px"><button class="small" disabled=${n >= 8} onClick=${addIn}>+ Eingang</button>
      <span class="small muted">Quelle: Digitaleingang eines Geräts (z. B. Modbus-Discrete-Input, Shelly-Eingang, smart1-Eingang) oder ein Logik-Baustein. Wert ≠ 0 = Kontakt geschlossen.</span></div>
    <h3>Stufen <span class="small muted">(die erste passende gilt, passt keine: keine Einschränkung)</span></h3>
    <div style="overflow-x:auto"><table class="small"><thead><tr><th>Name</th>${inputs.map(x => html`<th>${x.label || "?"}</th>`)}<th>Wirkleistung % <${InfoTip} text="Grenze in Prozent der Anlagenleistung (Feld „Anlagenleistung (Bezug für %)“ oben). 0 % = Abschaltung bzw. netzneutraler Betrieb, je nach „Wirkleistungsgrenze gilt für“." /></th>
      <th>oder W <${InfoTip} text="Grenze direkt in Watt. Sind % und W eingetragen, gilt der kleinere Wert." /></th>
      <th>Bezug max. W <${InfoTip} text="Begrenzt den Netzbezug in dieser Stufe (z. B. bei einer Bezugsreduktion durch den Netzbetreiber). Der Speicher entlädt, steuerbare Verbraucher werden gedrosselt." /></th>
      <th>Laden max. W <${InfoTip} text="Alle Wallboxen zusammen laden in dieser Stufe höchstens so viel (reduzierte Ladeleistung S_red laut NAK der Ladeeinrichtung). Reicht die Leistung nicht für dreiphasig, wird auf eine Phase umgeschaltet oder pausiert." /></th>
      <th>Verbraucher sperren <${InfoTip} text="Sperrt steuerbare Verbraucher (Wallboxen, Heizstäbe, Schalter, Wärmepumpe über SG-Ready) – z. B. bei einer EVU-Sperre. Welche Geräte, wählen Sie darunter unter „Gesperrte Verbraucher“; nichts gewählt = alle." /></th><th></th></tr></thead><tbody>
      ${stages.map((st, i) => html`<tr>
        <td><input aria-label="Name Stufe ${i + 1}" style="width:7em" value=${st.label} onInput=${e => upSt(i, { label: e.target.value })} /></td>
        ${inputs.map((_, j) => html`<td><select style="min-width:5.5em" aria-label=${`Stufe ${i + 1} Eingang ${j + 1}`} value=${(st.when || [])[j] || "any"} onChange=${e => { const w = [...(st.when || [])]; while (w.length < n) w.push("any"); w[j] = e.target.value; upSt(i, { when: w }); }}>${GO_WHEN.map(([k, l]) => html`<option value=${k}>${l}</option>`)}</select></td>`)}
        <td><${DecimalInput} style="width:5em" aria-label="Wirkleistung in Prozent" value=${st.power_pct} onValue=${v => upSt(i, { power_pct: v == null ? null : Math.max(0, v) })} /></td>
        <td><${DecimalInput} style="width:6em" aria-label="Wirkleistung in Watt" value=${st.power_w} onValue=${v => upSt(i, { power_w: v == null ? null : Math.max(0, v) })} /></td>
        <td><${DecimalInput} style="width:6em" aria-label="Bezugsgrenze in Watt" value=${st.import_w} onValue=${v => upSt(i, { import_w: v == null ? null : Math.max(0, v) })} /></td>
        <td><${DecimalInput} style="width:6em" aria-label="Wallboxen gesamt höchstens Watt" value=${st.ev_max_w} onValue=${v => upSt(i, { ev_max_w: v == null ? null : Math.max(0, v) })} /></td>
        <td><input type="checkbox" aria-label="steuerbare Verbraucher sperren" checked=${!!st.block_loads} onChange=${e => upSt(i, { block_loads: e.target.checked })} /></td>
        <td style="white-space:nowrap"><button class="small ghost" aria-label="nach oben" onClick=${() => move(i, -1)}>↑</button><button class="small ghost" aria-label="nach unten" onClick=${() => move(i, 1)}>↓</button><button class="small ghost" aria-label="Stufe entfernen" onClick=${() => setD({ ...d, stages: stages.filter((_, j) => j !== i) })}>✕</button></td></tr>`)}
    </tbody></table></div>
    ${d.fallback === "stage" && html`<label class="f"><span>Ersatzstufe, wenn ein Eingang nicht lesbar ist</span><select value=${d.fallback_stage || 0} onChange=${e => setD({ ...d, fallback_stage: Number(e.target.value) })}>${stages.map((x, i) => html`<option value=${i}>${x.label || `Stufe ${i + 1}`}</option>`)}</select></label>`}
    <div class="row" style="margin:6px 0 14px"><button class="small" disabled=${stages.length >= 16} onClick=${() => setD({ ...d, stages: [...stages, { label: `Stufe ${stages.length + 1}`, when: inputs.map(() => "any"), power_pct: null, power_w: null, import_w: null, block_loads: false }] })}>+ Stufe</button>
      <span class="small muted">Leere Felder = keine Grenze. Eine Stufe ohne Grenze gibt frei (z. B. „100 %“). „Laden max. W“: alle Wallboxen zusammen höchstens so viel (reduzierte Ladeleistung S<sub>red</sub>).</span></div>
    ${stages.some(x => x.block_loads) && html`<h3>Gesperrte Verbraucher</h3>
      <p class="small muted" style="margin-top:0">Wallboxen aus, Heizstäbe 0 W, Schalter aus, Wärmepumpe SG-Ready 1 (EVU-Sperre). Nichts gewählt = alle steuerbaren Verbraucher.</p>
      <div class="row" style="flex-wrap:wrap">${loads.map(x => html`<label class="check small"><input type="checkbox" checked=${bd.includes(x.id)} onChange=${e => setD({ ...d, block_devices: e.target.checked ? [...bd, x.id] : bd.filter(y => y !== x.id) })} /><span>${x.name}</span></label>`)}
        ${!loads.length && html`<span class="small muted">keine steuerbaren Verbraucher vorhanden</span>`}</div>`}`;
}
function GridOpStatus({ cfg }) {
  const [st, reload] = usePoll(() => api("/api/grid_operator"), 2000);
  const [busy, setBusy] = useState(false);
  if (!st) return html`<div class="card"><h2>Status</h2><p class="muted">Lade …</p></div>`;
  const a = st.active;
  const test = async (stage, minutes) => {
    setBusy(true);
    try { await api("/api/grid_operator/test", { method: "POST", body: { stage, minutes } }); reload(); toast(minutes ? "Test läuft" : "Test beendet"); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  return html`<div class="card"><h2>Status</h2>
    ${!st.enabled ? html`<p class="muted">Ausgeschaltet – es gilt keine Netzbetreibervorgabe.</p>` : html`
      <div class="tiles">
        <div class="tile"><div class="label">Aktive Stufe</div><div class="value">${a ? a.label : "frei"}</div><div class="sub">${st.text || (a?.free ? "keine Einschränkung" : st.note || "keine Einschränkung")}</div></div>
        <div class="tile"><div class="label">${cfg.target === "feed_in" ? "Einspeisung erlaubt" : "Erzeugung erlaubt"}</div><div class="value">${a?.limit_w != null ? W(a.limit_w) : a?.no_rated ? "unbekannt" : "unbegrenzt"}</div><div class="sub">Anlagenleistung ${st.rated_w ? W(st.rated_w) : "unbekannt"}</div></div>
        <div class="tile"><div class="label">PV-Vorgabe</div><div class="value">${st.pv_limit_w != null ? W(st.pv_limit_w) : "–"}</div><div class="sub">${st.controllable.length ? st.controllable.join(", ") : "kein steuerbarer Wechselrichter"}</div></div>
      </div>
      ${st.note && html`<p class="small">${st.note}</p>`}
      ${st.since && html`<p class="small muted">Seit ${new Date(st.since * 1000).toLocaleString("de-AT")}</p>`}
      ${(st.warnings || []).map(w => html`<div class="alert warn small">${w}</div>`)}
      ${st.violation && html`<div class="alert err small">Die Grenze wird seit über ${nf0.format(cfg.check_s)} s überschritten.</div>`}
      <h3>Eingänge</h3>
      <table class="small"><tbody>${st.inputs.map(x => html`<tr><td>${x.label}</td><td>${x.on == null ? html`<span class="badge"><i class="dot bad"></i>nicht lesbar</span>` : html`<span class="badge"><i class=${`dot ${x.on ? "warn" : "good"}`}></i>${x.on ? "aktiv" : "inaktiv"}</span>`}</td>
        <td class="muted">${x.raw == null ? "" : `Wert ${x.raw}`}${x.invert ? " · Öffner" : ""}</td></tr>`)}</tbody></table>
      <h3>Inbetriebnahme</h3>
      <p class="small muted" style="margin-top:0">Stufe für 5 Minuten erzwingen, um die Abregelung zu prüfen (wird als Ereignis protokolliert).</p>
      <div class="row" style="flex-wrap:wrap">${(cfg.stages || []).map((x, i) => html`<button class="small" disabled=${busy} onClick=${() => test(i, 5)}>${x.label}</button>`)}
        <button class="small" disabled=${busy} onClick=${() => test(null, 5)}>freigeben</button>
        ${st.test_s != null && html`<button class="small primary" disabled=${busy} onClick=${() => test(null, 0)}>Test beenden (${nf0.format(st.test_s)} s)</button>`}</div>`}
  </div>`;
}
function ControlGridOperator() {
  const [s, reload] = useSettings();
  const [srcs] = usePoll(() => api("/api/logic/sources"), 15000);
  const [devs] = usePoll(() => api("/api/devices"), 0);
  const sources = (Array.isArray(srcs) ? srcs : []).filter(x => /^(dev|blk|logic|site):/.test(x.source));
  return html`<h1>Netzbetreibervorgaben</h1><${ControlTabs} active="control-gridop" />
    <p class="muted small">Leistungsvorgaben des Netzbetreibers über digitale Eingänge, z. B. die Relais eines Rundsteuerempfängers. Ist die Funktion aktiv, hat sie immer die höchste Priorität.</p>
    ${!s ? html`<p class="muted">Lade …</p>` : html`<div class="grid">
      <${GridOpStatus} cfg=${s.grid_operator} />
      <${SettingsCard} section="grid_operator" data=${s.grid_operator} onSaved=${reload}
        extra=${(d, setD) => html`<${GridOpEditor} d=${d} setD=${setD} sources=${sources} devices=${Array.isArray(devs) ? devs : (devs?.devices || [])} />`} /></div>`}`;
}

const NAK_ICON = { ok: ["good", "erfüllt"], warn: ["warn", "prüfen"], err: ["bad", "fehlt"], todo: ["warn", "offen"], info: ["", "Hinweis"] };
const NAK_CURVES = [
  ["Q(U): u_a", "qu_ua", "%"], ["Q(U): u_b", "qu_ub", "%"], ["Q(U): u_c", "qu_uc", "%"], ["Q(U): u_d", "qu_ud", "%"], ["Q(U): ±Q/S", "qu_q", ""],
  ["P(U): u_a", "pu_ua", "%"], ["P(U): u_b", "pu_ub", "%"], ["LFSM-O: Beginn", "lfsm_f", "Hz"], ["LFSM-O: Statik", "lfsm_droop", "%"], ["LFSM-O: Verzögerung", "lfsm_t", "s"],
  ["U>> Wert", "trip_ov2_u", "% Un"], ["U>> Zeit", "trip_ov2_t", "s"], ["U> Wert", "trip_ov1_u", "% Un"], ["U> Zeit", "trip_ov1_t", "s"],
  ["U< Wert", "trip_uv1_u", "% Un"], ["U< Zeit", "trip_uv1_t", "s"], ["U<< Wert", "trip_uv2_u", "% Un"], ["U<< Zeit", "trip_uv2_t", "s"],
  ["f> Wert", "trip_of_f", "Hz"], ["f> Zeit", "trip_of_t", "s"], ["f< Wert", "trip_uf_f", "Hz"], ["f< Zeit", "trip_uf_t", "s"]];
function NakExtra({ d, setD, info }) {
  const docs = d.docs || {}, curves = d.curves || {};
  return html`
    <h3>Kennlinien und Schutz laut NAK <span class="small muted">(Sollwerte für das Prüfprotokoll – eingestellt werden sie im Wechselrichter)</span></h3>
    <div class="row small" style="margin-bottom:6px"><button class="small" onClick=${() => setD({ ...d, curves: { ...info.tor_defaults, ...curves } })}>Leere Felder mit Standardwerten TOR Erzeuger Typ A füllen</button>
      <span class="muted">danach mit dem NAK vergleichen – der Netzbetreiber kann abweichen (z. B. P(U) 108 statt 106 %)</span></div>
    <div class="fields">${NAK_CURVES.map(([l, k, u]) => html`<label class="f"><span>${l}${u ? ` (${u})` : ""}</span>
      <${DecimalInput} aria-label=${l} value=${curves[k] ?? null} onValue=${v => { const c = { ...curves }; if (v == null) delete c[k]; else c[k] = v; setD({ ...d, curves: c }); }} /></label>`)}</div>
    <h3>Im Wechselrichter eingestellt und belegt</h3>
    ${Object.entries(info.settings).map(([k, l]) => html`<label class="check"><input type="checkbox" checked=${!!d[k]} onChange=${e => setD({ ...d, [k]: e.target.checked })} /><span>${l}</span></label>`)}
    <h3>Unterlagen für die Betriebserlaubnis</h3>
    ${Object.entries(info.docs).map(([k, l]) => { const a = (info.documents || []).find(x => x.doc_type === k);
      return html`<label class="check"><input type="checkbox" checked=${!!docs[k] || !!a} disabled=${!!a} onChange=${e => setD({ ...d, docs: { ...docs, [k]: e.target.checked } })} /><span>${l}
        ${a ? html` – <a href=${`/api/documents/${a.id}/file`} target="_blank" rel="noopener">im Archiv</a>` : (info.archived || []).includes(k) ? " – im Archiv" : ""}</span></label>`; })}
    <label class="f" style="margin-top:10px"><span>Notizen</span><textarea rows="3" value=${d.notes || ""} onInput=${e => setD({ ...d, notes: e.target.value })}></textarea></label>`;
}
const NAK_FIELD_LABELS = { valid_until: "gültig bis", max_capacity_kva: "Maximalkapazität", contract_kva: "netzwirksame Leistung", contract_unit: "Einheit",
  ev_max_kw: "Ladeleistung", qu_ua: "Q(U) u_a", qu_ub: "Q(U) u_b", qu_uc: "Q(U) u_c", qu_ud: "Q(U) u_d", qu_q: "Q(U) Q/S", pu_ua: "P(U) u_a", pu_ub: "P(U) u_b",
  lfsm_f: "LFSM-O Beginn", lfsm_droop: "LFSM-O Statik" };
async function uploadDoc(file, params) {
  const qs = new URLSearchParams(Object.entries(params).filter(([, v]) => v != null && v !== "")).toString();
  const r = await fetch(`/api/documents?${qs}`, { method: "POST", body: file, credentials: "same-origin",
    headers: { "Content-Type": file.type || "application/octet-stream", "X-Requested-With": "ems", "X-Filename": encodeURIComponent(file.name) } });
  const j = await r.json(); if (!r.ok) throw new Error(j.detail || r.statusText);
  return j;
}
function NakDocuments({ info, onDone }) {
  const [busy, setBusy] = useState(null);
  const [res, setRes] = useState(null);
  const [type, setType] = useState("test_report");
  const [title, setTitle] = useState("");
  const [issued, setIssued] = useState("");
  const dd = (x) => x ? x.split("-").reverse().join(".") : "–";
  const readNak = async (ev) => {
    const f = ev.target.files?.[0]; ev.target.value = ""; if (!f) return;
    setBusy("Lese NAK …");
    try { const r = await uploadDoc(f, { kind: "nak" }); setRes(r); onDone();
      toast(r.duplicate ? "Dieses NAK liegt schon im Archiv" : r.applied?.changed?.length ? `${r.applied.changed.length} ${r.applied.changed.length === 1 ? "Wert" : "Werte"} übernommen` : "NAK abgelegt"); }
    catch (e) { toast(e.message, true); } finally { setBusy(null); }
  };
  const addDocs = async (ev) => {
    const files = [...(ev.target.files || [])]; ev.target.value = ""; if (!files.length) return;
    let ok = 0;
    for (const [i, f] of files.entries()) {
      setBusy(`Lege ab ${i + 1} von ${files.length} …`);
      try { const r = await uploadDoc(f, { kind: "plant", doc_type: type, title: files.length === 1 ? title : "", issued }); if (!r.duplicate) ok++; else toast(`${f.name}: schon im Archiv`); }
      catch (e) { toast(`${f.name}: ${e.message}`, true); }
    }
    setBusy(null); setTitle(""); onDone(); if (ok) toast(`${ok} Unterlage${ok > 1 ? "n" : ""} abgelegt`);
  };
  const retype = async (d, doc_type) => { try { await api(`/api/documents/${d.id}`, { method: "PATCH", body: { doc_type } }); onDone(); } catch (e) { toast(e.message, true); } };
  const del = async (d) => { if (!confirm(`„${d.title}“ aus dem Archiv löschen?`)) return; try { await api(`/api/documents/${d.id}?undo=false`, { method: "DELETE" }); onDone(); } catch (e) { toast(e.message, true); } };
  const nfx = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 3 });
  const fmtV = (k, v) => typeof v === "string" ? (k === "valid_until" ? dd(v) : v) : k === "qu_q" ? nfx.format(v)
    : k === "contract_kva" ? `${nfx.format(v)} ${res?.values?.contract_unit || "kVA"}` : k === "max_capacity_kva" ? `${nfx.format(v)} kVA/kW` : `${nfx.format(v)}${k.startsWith("qu_u") || k.startsWith("pu_") || k === "lfsm_droop" ? " %" : k === "lfsm_f" ? " Hz" : k === "ev_max_kw" ? " kW" : ""}`;
  const docs = info.documents || [];
  return html`<div class="card"><h2>Netzanschlusskonzept und Unterlagen</h2>
    <h3 style="margin-top:0">NAK einlesen</h3>
    <p class="small muted">Das NAK als PDF auswählen: Gültigkeit, Maximalkapazität, netzwirksame Leistung und die Regelkennlinien Q(U), P(U) werden aus dem Text gelesen und unten eingetragen,
      das PDF wandert ins Belegarchiv (Gruppe „Anlage & Netzanschluss“). Werte, die im PDF nur als Bild stehen (oft LFSM-O und Schutz), bitte von Hand ergänzen. Eingescannte NAKs werden per Texterkennung gelesen (dauert einige Sekunden) – diese Werte bitte mit dem Papier vergleichen.
      Ein NAK, das älter ist als das eingetragene, wird nur abgelegt.</p>
    <label class="btn primary" style="cursor:pointer"><input type="file" accept="application/pdf,.pdf" style="display:none" disabled=${!!busy} onChange=${readNak} />${busy || "NAK (PDF) einlesen …"}</label>
    ${res && !res.duplicate && html`<div class="small" style="margin-top:8px">
      ${res.found?.length ? html`<div>Gelesen: ${Object.keys(NAK_FIELD_LABELS).filter(k => res.found.includes(k) && k !== "contract_unit").map(k => `${NAK_FIELD_LABELS[k]} ${fmtV(k, res.values?.[k] ?? res.curves?.[k])}`).join(" · ")}</div>`
        : html`<div style="color:var(--critical-text)">${res.ocr === "unavailable" ? "Das PDF ist eingescannt, aber die Texterkennung ist auf diesem Server nicht installiert. Bitte ein Update ausführen (System → Update) und das PDF danach erneut einlesen." : "Keine Werte im Text gefunden – das PDF ist abgelegt, Werte bitte von Hand eintragen."}</div>`}
      ${res.ocr === "used" && res.found?.length > 0 && html`<div>⚠ Eingescanntes PDF, per Texterkennung gelesen – bitte die Werte mit dem Dokument vergleichen.</div>`}
      ${res.applied?.skipped ? html`<div class="muted">${res.applied.skipped}</div>` : res.applied ? html`<div>${res.applied.changed.length ? `Übernommen: ${res.applied.changed.map(k => NAK_FIELD_LABELS[k] || k).join(", ")}` : "Alle Werte waren schon so eingetragen."}</div>` : ""}
      ${res.missing?.length > 0 && html`<div class="muted">Nicht im Text: ${res.missing.map(k => NAK_FIELD_LABELS[k] || k).join(", ")}</div>`}</div>`}
    <h3>Unterlage oder Prüfprotokoll ablegen</h3>
    <p class="small muted">Prüfprotokolle des Errichters, Prüfbericht Netzentkupplungsschutz, Anlagenschema, Fertigstellungsmeldung, Datenblätter, Fotos der Wechselrichter-Einstellungen … als PDF, JPG oder PNG.
      Abgelegte Unterlagen gelten in der Checkliste als erledigt.</p>
    <div class="row" style="gap:8px;flex-wrap:wrap;align-items:flex-end">
      <label class="f" style="min-width:16em"><span>Art</span><select value=${type} onChange=${e => setType(e.target.value)}>${Object.entries(info.doc_types || {}).map(([k, l]) => html`<option value=${k}>${l}</option>`)}</select></label>
      <label class="f" style="min-width:14em"><span>Bezeichnung (optional)</span><input value=${title} placeholder="z. B. Erstprüfung PV-Erweiterung" onInput=${e => setTitle(e.target.value)} /></label>
      <label class="f"><span>Datum (optional)</span><input type="date" value=${issued} onInput=${e => setIssued(e.target.value)} /></label>
      <label class="btn" style="cursor:pointer"><input type="file" accept="application/pdf,.pdf,image/jpeg,image/png" multiple style="display:none" disabled=${!!busy} onChange=${addDocs} />${busy || "Dateien auswählen …"}</label></div>
    ${docs.length > 0 && html`<div class="scroll" style="margin-top:10px"><table class="small"><thead><tr><th>Datum</th><th>Unterlage</th><th>Art</th><th></th></tr></thead><tbody>
      ${docs.map(d => html`<tr><td style="white-space:nowrap">${dd(d.issued)}</td>
        <td><strong>${d.title}</strong>${d.valid_until ? html` <span class="muted">· gültig bis ${dd(d.valid_until)}</span>` : ""}<div class="muted">${d.filename}</div></td>
        <td><select aria-label="Art der Unterlage" style="width:auto" value=${d.doc_type} onChange=${e => retype(d, e.target.value)}>${Object.entries(info.doc_types || {}).map(([k, l]) => html`<option value=${k}>${l}</option>`)}</select></td>
        <td class="r" style="white-space:nowrap"><a class="btn ghost small" href=${`/api/documents/${d.id}/file`} target="_blank" rel="noopener">Öffnen</a>
          <button class="ghost small" aria-label=${`${d.title} löschen`} onClick=${() => del(d)}>Löschen</button></td></tr>`)}</tbody></table></div>`}
    <p class="small muted">Alle Unterlagen stehen auch unter <a href="#/economy-documents">Wirtschaftlichkeit → Belege</a> und sind in der Datensicherung enthalten.</p></div>`;
}
const FORM_SRC = { auto: ["ok", "aus dem EMS"], missing: ["warn", "fehlt"], choose: ["", "bitte wählen"],
  sign: ["", "Unterschrift"], operator: ["", "füllt der Netzbetreiber aus"] };
function FormDialog({ doc, onClose, onDone }) {
  const [a, setA] = useState(null);
  const [vals, setVals] = useState({});
  const [err, setErr] = useState(null);
  const [busy, setBusy] = useState(false);
  const [onlyMissing, setOnlyMissing] = useState(false);
  useEffect(() => { api(`/api/forms/${doc.id}`).then(r => { setA(r); setVals(Object.fromEntries(r.fields.map(f => [f.name, f.value || ""]))); }).catch(e => setErr(e.message)); }, [doc.id]);
  const editable = (f) => f.source !== "sign" && f.source !== "operator";
  const open = a ? a.fields.filter(f => editable(f) && !vals[f.name] && f.type !== "check") : [];
  const shown = a ? a.fields.filter(f => editable(f) && (!onlyMissing || !vals[f.name])) : [];
  const run = async (archive) => {
    setBusy(true);
    try {
      const values = Object.fromEntries(Object.entries(vals).filter(([, v]) => v !== ""));
      if (archive) { await api(`/api/forms/${doc.id}/fill`, { method: "POST", body: { values, archive: true } }); toast("Ausgefülltes Formular abgelegt"); onDone(); onClose(); return; }
      const r = await fetch(`/api/forms/${doc.id}/fill`, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", "X-Requested-With": "ems" }, body: JSON.stringify({ values }) });
      if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
      const name = decodeURIComponent((r.headers.get("Content-Disposition") || "").split("''")[1] || "formular");
      const url = URL.createObjectURL(await r.blob()); const el = document.createElement("a"); el.href = url; el.download = name; el.click(); setTimeout(() => URL.revokeObjectURL(url), 5000);
    } catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const input = (f) => f.type === "check" ? html`<input type="checkbox" checked=${vals[f.name] === "On"} onChange=${e => setVals({ ...vals, [f.name]: e.target.checked ? "On" : "Off" })} />`
    : f.type === "choice" ? html`<select value=${vals[f.name]} onChange=${e => setVals({ ...vals, [f.name]: e.target.value })}><option value="">–</option>${f.options.map(o => html`<option value=${o}>${o}</option>`)}</select>`
    : html`<input value=${vals[f.name]} onInput=${e => setVals({ ...vals, [f.name]: e.target.value })} />`;
  return html`<${Dialog} title=${`Formular ausfüllen: ${doc.title}`} onClose=${onClose}
    footer=${html`<button class="primary" disabled=${!a || busy} onClick=${() => run(false)}>Herunterladen</button>
      <button disabled=${!a || busy} onClick=${() => run(true)}>Im Archiv ablegen</button><button class="ghost" onClick=${onClose}>Abbrechen</button>`}>
    ${err ? html`<p style="color:var(--critical-text)">${err}</p>` : !a ? html`<p class="muted">Lese Formular …</p>` : html`
      <p class="small muted">Vorbefüllt aus Stammdaten, NAK, Geräten und dem letzten Prüfprotokoll. ${open.length ? html`<strong>${open.length} Felder sind noch leer</strong> – bitte ergänzen oder leer lassen. ` : "Alle Felder sind befüllt. "}
        Unterschriften und Vermerke des Netzbetreibers bleiben frei. Änderungen hier gelten nur für dieses Formular – dauerhaft unter „Stammdaten für Formulare“.</p>
      <label class="row small" style="gap:6px"><input type="checkbox" checked=${onlyMissing} onChange=${e => setOnlyMissing(e.target.checked)} /> nur leere Felder zeigen</label>
      <table class="small"><tbody>${shown.map(f => html`<tr style=${!vals[f.name] && f.type !== "check" ? "background:var(--warning-bg, rgba(240,180,0,.12))" : ""}>
        <td style="width:45%">${f.label}<div class="muted">${FORM_SRC[f.source]?.[1] || ""}</div></td><td>${input(f)}</td></tr>`)}</tbody></table>`}</${Dialog}>`;
}
function NakOperator({ onDone }) {
  const [st, reload] = usePoll(() => api("/api/operator"), 0);
  const [busy, setBusy] = useState(null);
  const [form, setForm] = useState(null);
  const dd = (x) => x ? x.split("-").reverse().join(".") : "–";
  const nf = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 3 });
  const both = () => { reload(); onDone(); };
  const read = async (ev) => {
    const files = [...(ev.target.files || [])]; ev.target.value = ""; if (!files.length) return;
    for (const [i, f] of files.entries()) {
      setBusy(`Lese ${i + 1} von ${files.length} …`);
      try { const r = await uploadDoc(f, { kind: "operator" });
        if (r.kind === "nak") { toast(`${f.name}: Netzanschlusskonzept${r.duplicate ? " – schon im Archiv" : r.found?.length ? ` gelesen${r.ocr === "used" ? " (Texterkennung – bitte Werte prüfen)" : ""}${r.applied?.changed?.length ? ` · ${r.applied.changed.map(k => NAK_FIELD_LABELS[k] || k).join(", ")} übernommen` : ""}` : " abgelegt, keine Werte gefunden"}`); continue; }
        toast(`${f.name}: ${r.duplicate ? "schon im Archiv, neu ausgewertet" : "erkannt als " + (r.title || r.doc_type)}${r.changed?.length ? " · übernommen: " + r.changed.join(", ") : ""}`); }
      catch (e) { toast(`${f.name}: ${e.message}`, true); }
    }
    setBusy(null); both();
  };
  const setArea = async (area_id) => {
    setBusy("Übernehme …");
    try { const r = await api("/api/operator/envelope", { method: "POST", body: { area_id: area_id === "" ? null : Number(area_id) } });
      toast(r.changed.length ? "Übernommen: " + r.changed.join(", ") : "Nahbereich gespeichert"); both(); }
    catch (e) { toast(e.message, true); } finally { setBusy(null); }
  };
  if (!st) return html`<div class="card"><h2>Netzbetreiber</h2><p class="muted">Lade …</p></div>`;
  const c = st.config, r = st.rules, env = st.envelope;
  const templates = st.forms.filter(f => f.doc_type === "form"), filled = st.forms.filter(f => f.doc_type === "form_filled");
  return html`<div class="card"><h2>Netzbetreiber</h2>
    <p class="small muted">Zuerst die Unterlagen des zuständigen Netzbetreibers einlesen: Anschlussregeln (technische Vorgaben), Hüllkurvenkonzept, ausfüllbare Formulare (PDF) und das Installationsdokument (Excel).
      Das EMS erkennt die Art selbst, übernimmt Grenzwerte und Kennlinien in die NAK-Prüfung und legt alles im Archiv ab.</p>
    <div class="row" style="gap:8px;align-items:center;flex-wrap:wrap">
      <span>Zuständig: <strong>${c.name || "noch nicht erkannt"}</strong> · Netzebene ${c.grid_level}</span>
      <label class="btn primary" style="cursor:pointer"><input type="file" multiple accept="application/pdf,.pdf,.xlsx" style="display:none" disabled=${!!busy} onChange=${read} />${busy || "Unterlagen des Netzbetreibers einlesen …"}</label></div>
    ${r ? html`<h3>Anschlussregeln <span class="muted small">Stand ${dd(r.date)}</span></h3>
      <table class="small"><tbody>${st.limits.map(l => html`<tr><td>${l.label}</td><td class="r" style="white-space:nowrap">${nf.format(l.value)} ${l.unit}</td>
        <td class="muted">${l.from_doc ? "aus dem Dokument" : "Standardwert"}</td></tr>`)}</tbody></table>
      ${Object.keys(r.differs || {}).length > 0 && html`<p class="small" style="color:var(--warning-text, inherit)">Abweichend von der TOR Erzeuger: ${Object.entries(r.differs).map(([k, v]) => `${k} ${nf.format(v)}`).join(", ")}</p>`}
      ${r.wlv_stages?.length > 0 && html`<p class="small">Wirkleistungsvorgabe über den Smart Meter: Stufen ${r.wlv_stages.join(" / ")} %</p>`}
      <p class="small muted">Die strenge Grenze gilt: bis ${nf.format(st.limits.find(l => l.key === "na_protection_kva")?.value ?? 30)} kVA ohne, darüber mit zentralem NA-Schutz – gerechnet mit der Nennscheinleistung der Wechselrichter auf 0,1 kVA, eine statische Begrenzung ändert daran nichts.</p>`
      : html`<p class="small muted">Noch keine Anschlussregeln eingelesen – die NAK-Prüfung nutzt die Standardwerte der TOR Erzeuger.</p>`}
    ${env ? html`<h3>Hüllkurvenkonzept <span class="muted small">Stand ${dd(env.date)}</span></h3>
      <div class="row" style="gap:8px;align-items:flex-end;flex-wrap:wrap">
        <label class="f" style="min-width:18em"><span>Nahbereich (steht im NAK) <${InfoTip} text="Die Nahbereichs-ID steht im Netzanschlusskonzept bzw. im Installationsdokument. Mit der Auswahl werden die Zeiten A–D und die erlaubte Einspeisung am Tag für alle Jahreszeiten in die Hüllkurve übernommen." /></span>
          <select value=${c.area_id ?? ""} disabled=${!!busy} onChange=${e => setArea(e.target.value)}><option value="">– bitte wählen –</option>
            ${env.areas.map(a => html`<option value=${a.id}>${a.id} – ${a.name}</option>`)}</select></label>
        ${c.area_id != null && html`<button class="small" disabled=${!!busy} onClick=${() => setArea(c.area_id)}>Hüllkurve erneut übernehmen</button>`}</div>`
      : html`<p class="small muted">Kein Hüllkurvenkonzept eingelesen.</p>`}
    <h3>Formulare</h3>
    ${templates.length ? html`<table class="small"><tbody>${templates.map(f => html`<tr><td><strong>${f.title}</strong><div class="muted">${f.filename}</div></td>
      <td class="r" style="white-space:nowrap"><button class="small" onClick=${() => setForm(f)}>Ausfüllen …</button>
        <a class="btn ghost small" href=${`/api/documents/${f.id}/file`} target="_blank" rel="noopener">Vorlage</a></td></tr>`)}</tbody></table>`
      : html`<p class="small muted">Noch keine Formulare – ausfüllbare PDF-Formulare oder das Installationsdokument (Excel) oben einlesen.</p>`}
    ${filled.length > 0 && html`<p class="small">Ausgefüllt im Archiv: ${filled.map((f, i) => html`${i ? " · " : ""}<a href=${`/api/documents/${f.id}/file`} target="_blank" rel="noopener">${f.title}</a>`)}</p>`}
    ${form && html`<${FormDialog} doc=${form} onClose=${() => setForm(null)} onDone=${both} />`}</div>`;
}
function OperatorCard() {
  const [st, reload] = usePoll(() => api("/api/settings").then(s => s.operator), 0);
  return st ? html`<${SettingsCard} section="operator" data=${st} onSaved=${reload} empty=${!st.owner?.last_name && !st.owner?.company} />` : null;
}
function NakProtocol({ admin, last, onDone }) {
  const [list, reload] = usePoll(() => api("/api/nak/protocols"), 0);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try { const p = await api("/api/nak/protocol", { method: "POST" }); toast("Prüfprotokoll erstellt"); reload(); onDone(); window.open(`/api/nak/protocol/${p.id}?format=html`, "_blank"); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const del = async (id) => { if (!confirm("Protokoll löschen?")) return; await api(`/api/nak/protocol/${id}`, { method: "DELETE" }); reload(); onDone(); };
  const sum = (d) => d.error ? html`<span class="badge"><i class="dot bad"></i>${d.error}</span>`
    : html`<span class="badge"><i class=${`dot ${d.bad ? "bad" : d.unread ? "warn" : "good"}`}></i>${d.ok} passen · ${d.bad} weichen ab · ${d.unread} nicht lesbar</span>`;
  return html`<div class="card"><h2>Prüfprotokoll Wechselrichter</h2>
    <p class="small muted" style="margin-top:0">Liest Q(U), P(U), LFSM-O und die Abschaltwerte über Modbus/SunSpec <strong>nur lesend</strong> aus allen Wechselrichtern und vergleicht sie mit den Sollwerten oben.
      Werte, die ein Gerät nicht über SunSpec bereitstellt, erscheinen als „nicht lesbar“ – dafür bleibt der Parameterauszug aus der Wechselrichter-Oberfläche.</p>
    ${admin && html`<button class="primary" disabled=${busy} onClick=${run}>${busy ? "Lese …" : "Wechselrichter jetzt auslesen"}</button>`}
    ${(list || []).length > 0 && html`<table class="small" style="margin-top:10px"><thead><tr><th>Nr.</th><th>Erstellt</th><th>Ergebnis</th><th></th></tr></thead><tbody>
      ${list.map(p => html`<tr><td>${p.id}</td><td style="white-space:nowrap">${new Date(p.ts * 1000).toLocaleString("de-AT")}</td>
        <td>${p.devices.length ? p.devices.map(d => html`<div><strong>${d.name}</strong> ${sum(d)}</div>`) : html`<span class="muted">kein Wechselrichter eingebunden</span>`}</td>
        <td style="white-space:nowrap"><a class="btn small" href=${`/api/nak/protocol/${p.id}?format=html`} target="_blank" rel="noopener">Ansehen / drucken</a>
          ${admin && html`<button class="small ghost" aria-label="Protokoll löschen" onClick=${() => del(p.id)}>✕</button>`}</td></tr>`)}</tbody></table>`}
  </div>`;
}
const ENV_SEASONS = [["summer", "Sommer"], ["trans1", "Übergang 1"], ["trans2", "Übergang 2"], ["winter", "Winter"]];
const envMin = (t) => { if (!t) return null; const [h, m] = t.split(":"); return +h * 60 + +m; };
function envPct(s, m) {
  const [a, b, c, d] = [s.a, s.b, s.c, s.d].map(envMin), day = +s.day_pct;
  if (day >= 100 || [a, b, c, d].some(x => x == null) || m < a || m >= d) return 100;
  if (m < b) return 100 + (day - 100) * (m - a) / Math.max(1, b - a);
  if (m < c) return day;
  return day + (100 - day) * (m - c) / Math.max(1, d - c);
}
function EnvelopeChart({ seasons, active }) {
  const W = 560, H = 170, L = 38, R = 8, T = 8, B = 24, x = (h) => L + (W - L - R) * h / 24, y = (p) => T + (H - T - B) * (1 - p / 100);
  const [hov, setHov] = useState(null);
  const now = new Date(), nm = now.getHours() * 60 + now.getMinutes();
  const pts = (s) => Array.from({ length: 97 }, (_, i) => [i / 4, envPct(s, i * 15)]);
  const move = (e) => { const r = e.currentTarget.getBoundingClientRect(); const h = Math.round(((e.clientX - r.left) * W / r.width - L) / (W - L - R) * 96) / 4; setHov(h >= 0 && h <= 24 ? h : null); };
  return html`<div style="position:relative"><svg viewBox=${`0 0 ${W} ${H}`} style="width:100%;max-width:${W}px" role="img" aria-label="Erlaubte Einspeisung je Tageszeit und Jahreszeit"
      onMouseMove=${move} onMouseLeave=${() => setHov(null)}>
    ${[0, 50, 100].map(p => html`<line x1=${L} x2=${W - R} y1=${y(p)} y2=${y(p)} stroke="var(--grid)" /><text x=${L - 6} y=${y(p) + 4} text-anchor="end" font-size="11" fill="var(--text-2)">${p} %</text>`)}
    ${[0, 6, 12, 18, 24].map(h => html`<text x=${x(h)} y=${H - 6} text-anchor=${h === 24 ? "end" : h === 0 ? "start" : "middle"} font-size="11" fill="var(--text-2)">${h}:00</text>`)}
    ${ENV_SEASONS.map(([k], i) => html`<polyline fill="none" stroke=${`var(--s${i + 1})`} stroke-width=${k === active ? 2.5 : 1.5} stroke-opacity=${k === active ? 1 : 0.55}
      stroke-linejoin="round" points=${pts(seasons[k]).map(([h, p]) => `${x(h)},${y(p) - i * 1.2}`).join(" ")} />`)}
    <line x1=${x(nm / 60)} x2=${x(nm / 60)} y1=${T} y2=${H - B} stroke="var(--text-2)" stroke-dasharray="3 3" />
    ${hov != null && html`<line x1=${x(hov)} x2=${x(hov)} y1=${T} y2=${H - B} stroke="var(--axis)" />`}
  </svg>
  ${hov != null && html`<div class="small" style="position:absolute;top:4px;right:8px;background:var(--surface);border:1px solid var(--border);border-radius:6px;padding:4px 8px">
    <strong>${String(Math.floor(hov)).padStart(2, "0")}:${String(Math.round((hov % 1) * 60)).padStart(2, "0")}</strong>
    ${ENV_SEASONS.map(([k, l], i) => html`<div><i class="dot" style=${`background:var(--s${i + 1})`}></i> ${l}: ${Math.round(envPct(seasons[k], hov * 60))} %</div>`)}</div>`}
  <div class="row small" style="gap:14px">${ENV_SEASONS.map(([k, l], i) => html`<span><i class="dot" style=${`background:var(--s${i + 1})`}></i> ${l}${k === active ? " (jetzt)" : ""}</span>`)}
    <span class="muted">gestrichelt: jetzt</span></div></div>`;
}
function EnvelopeExtra({ d, setD, now }) {
  const up = (k, patch) => setD({ ...d, seasons: { ...d.seasons, [k]: { ...d.seasons[k], ...patch } } });
  const t = (k, f) => html`<input type="time" step="900" aria-label=${`${k} ${f}`} value=${d.seasons[k][f] || ""} onInput=${e => up(k, { [f]: e.target.value || null })} />`;
  const active = d.season !== "auto" ? d.season : ENV_SEASONS.find(([k]) => d.seasons[k].months.includes(new Date().getMonth() + 1))?.[0] || "summer";
  return html`<p class="small muted">Vor <b>a</b> und ab <b>d</b> volle Einspeisung, von a bis b fällt sie gleichmäßig auf <b>Pmax,Tag</b>, von b bis c gilt Pmax,Tag, von c bis d steigt sie wieder auf 100 %.
    Die Werte stehen im Hüllkurvenkonzept des Netzbetreibers für Ihr Umspannwerk. Leere Zeiten oder 100 % = keine Begrenzung in dieser Jahreszeit.</p>
    <table class="small"><thead><tr><th></th><th>Monate</th><th>a</th><th>b</th><th>c</th><th>d</th><th>Pmax,Tag</th></tr></thead><tbody>
    ${ENV_SEASONS.map(([k, l]) => html`<tr><td><strong>${l}</strong></td>
      <td><input style="width:10em" aria-label=${`${l} Monate`} value=${d.seasons[k].months.join(", ")}
        onChange=${e => up(k, { months: e.target.value.split(/[ ,;]+/).map(Number).filter(m => m >= 1 && m <= 12) })} /></td>
      <td>${t(k, "a")}</td><td>${t(k, "b")}</td><td>${t(k, "c")}</td><td>${t(k, "d")}</td>
      <td><${DecimalInput} style="width:4.5em" aria-label=${`${l} Pmax Tag in Prozent`} value=${d.seasons[k].day_pct} onValue=${v => up(k, { day_pct: Math.max(0, Math.min(100, v ?? 100)) })} /> %</td></tr>`)}
    </tbody></table>
    <${EnvelopeChart} seasons=${d.seasons} active=${active} />
    ${now && html`<p class="small">Jetzt erlaubt: <strong>${now.pct} %</strong>${now.limit_w != null ? html` = <strong>${nf1.format(now.limit_w / 1000)} kW</strong>` : ""} (${now.label})
      ${now.no_reference ? html` – <span style="color:var(--critical-text)">keine Bezugsgröße für 100 %: netzwirksame Leistung im NAK oder „100 % entsprechen“ eintragen</span>` : ""}</p>`}`;
}
function ControlNak({ user }) {
  const [info, reload] = usePoll(() => api("/api/nak"), 5000);
  const [busy, setBusy] = useState(false);
  const admin = user?.role === "admin";
  const apply = async (what) => {
    setBusy(true);
    try { const r = await api("/api/nak/apply", { method: "POST", body: { what } }); toast("Übernommen: " + r.changed.join(", ")); reload(); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const fixBtn = (it) => !admin || !it.fix ? null
    : it.fix === "gridop" ? html`<a class="btn small" href="#/control-gridop">Netzbetreibervorgaben einrichten</a>`
    : it.fix === "envelope" ? html`<a class="btn small" href="#/control-nak" onClick=${() => setTimeout(() => document.getElementById("envelope-card")?.scrollIntoView({ behavior: "smooth" }), 50)}>Hüllkurve einstellen</a>`
    : it.fix === "export" ? html`<button class="small" disabled=${busy} onClick=${() => apply("export")}>Einspeisegrenze laut NAK übernehmen</button>`
    : html`<button class="small" disabled=${busy} onClick=${() => apply("failsafe")}>Sichere Grenze beim Beenden + Rückfallzeit 0</button>`;
  const c = info?.check;
  return html`<h1>Netzanschlusskonzept</h1><${ControlTabs} active="control-nak" />
    <p class="muted small">Die Werte aus dem Netzanschlusskonzept (NAK) eintragen. Das EMS prüft, ob Einspeisegrenze, Abschaltung über den Kontakt des Netzbetreibers
      und das Verhalten bei einem Ausfall dazu passen. Kennlinien und Schutzeinstellungen gehören in den Wechselrichter – sie werden hier nur als Checkliste geführt.</p>
    ${!info ? html`<p class="muted">Lade …</p>` : html`<div class="grid">
      <div class="card"><h2>Prüfung</h2>
        ${info.config.contract_kva == null && html`<p class="small muted">Zuerst netzwirksame Leistung und Maximalkapazität eintragen.</p>`}
        <table class="small nak"><tbody>${c.items.map(it => html`<tr>
          <td style="white-space:nowrap;vertical-align:top"><span class="badge"><i class=${`dot ${NAK_ICON[it.state][0]}`}></i>${NAK_ICON[it.state][1]}</span></td>
          <td><strong>${it.title}</strong><div>${it.text}</div>${fixBtn(it) && html`<div style="margin-top:4px">${fixBtn(it)}</div>`}</td></tr>`)}</tbody></table>
        <p class="small muted">Die Prüfung ersetzt nicht die Abnahme durch Errichter und Netzbetreiber.</p></div>
      ${admin && html`<${NakOperator} onDone=${reload} />`}
      ${admin && html`<${NakDocuments} info=${info} onDone=${reload} />`}
      <${NakProtocol} admin=${admin} last=${info.protocol} onDone=${reload} />
      <${SettingsCard} section="nak" data=${info.config} onSaved=${reload}
        extra=${(d, setD) => html`<${NakExtra} d=${d} setD=${setD} info=${info} />`} />
      ${admin && html`<${OperatorCard} />`}
      <div id="envelope-card"><${SettingsCard} section="envelope" data=${info.envelope.config} onSaved=${reload}
        extra=${(d, setD) => html`<${EnvelopeExtra} d=${d} setD=${setD} now=${info.envelope.now} />`} /></div></div>`}`;
}

function ControlLogic({ user }) {
  const admin = user?.role === "admin";
  const [data, reload] = usePoll(() => api("/api/logic"), 0);
  const [cat] = usePoll(() => api("/api/logic/catalog"), 0);
  const [srcs, reloadSrc] = usePoll(() => api("/api/logic/sources"), 15000);
  const [live] = usePoll(() => api("/api/logic/status"), 2000);
  const [draft, setDraft] = useState(null);
  const [open, setOpen] = useState({});
  const [dlg, setDlg] = useState(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => { if (data && !draft) setDraft({ enabled: data.enabled, blocks: data.blocks }); }, [data]);
  if (!data || !cat || !draft) return html`<h1>Logik & Regeln</h1><${ControlTabs} active="control-logic" /><p class="muted">Lade …</p>`;
  const saved = { enabled: data.enabled, blocks: data.blocks };
  const dirty = JSON.stringify(saved) !== JSON.stringify(draft);
  const specOf = (t) => cat.find(c => c.type === t);
  // Quellen inkl. noch nicht gespeicherter Bausteine des Entwurfs
  const sources = [...(srcs || []).filter(s => !s.source.startsWith("blk:")),
    ...draft.blocks.flatMap(b => specOf(b.type).outputs.map(o => ({ source: `blk:${b.id}${o.name === "out" ? "" : "." + o.name}`, group: "Logik-Bausteine", label: `${b.name} – ${o.label}`, unit: "" })))];
  const setBlocks = (blocks) => setDraft({ ...draft, blocks });
  const save = async () => {
    setBusy(true);
    try { const r = await api("/api/logic", { method: "PUT", body: draft }); setDraft({ enabled: r.enabled, blocks: r.blocks }); toast("Logik gespeichert"); reload(); reloadSrc(); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const quick = async (b, name, value) => {
    if (dirty) { setBlocks(draft.blocks.map(x => x.id === b.id ? { ...x, params: { ...x.params, [name]: value } } : x)); return; }
    try { const r = await api(`/api/logic/${b.id}/param`, { method: "POST", body: { name, value } }); setDraft({ enabled: r.enabled, blocks: r.blocks }); reload(); }
    catch (e) { toast(e.message, true); }
  };
  const add = (type) => { const b = { ...blockOf(cat, type), id: newId(draft.blocks, type.replace("out_", "a_")) }; setBlocks([...draft.blocks, b]); setOpen({ ...open, [b.id]: true }); setDlg(null); };
  const groups = [...new Set(draft.blocks.map(b => b.group || ""))].sort((a, b) => (a === "") - (b === ""));
  const idx = (b) => draft.blocks.indexOf(b);
  const move = (b, dir) => { const list = [...draft.blocks], i = idx(b), j = i + dir; if (j < 0 || j >= list.length) return; [list[i], list[j]] = [list[j], list[i]]; setBlocks(list); };
  const controlled = live?.controlled || data.status.controlled || {};
  return html`<h1>Logik & Regeln</h1><${ControlTabs} active="control-logic" />
    <div class="card">
      <div class="row" style="justify-content:space-between;flex-wrap:wrap">
        <label class="check"><input type="checkbox" checked=${draft.enabled} disabled=${!admin} onChange=${e => setDraft({ ...draft, enabled: e.target.checked })} /><strong>Logik ausführen</strong></label>
        ${admin && html`<div class="row"><button onClick=${() => setDlg("tpl")}>Vorlage …</button><button onClick=${() => setDlg("add")}>+ Baustein</button>
          <button class="primary" disabled=${!dirty || busy} onClick=${save}>${busy ? "Speichere …" : "Speichern"}</button>
          ${dirty && html`<button class="ghost" onClick=${() => setDraft(saved)}>Verwerfen</button>`}</div>`}
      </div>
      <p class="muted small">Bausteine frei verknüpfen: Jeder Eingang kann ein Messwert (Anlage, Gerät, Zeit, Strompreis), eine feste Zahl oder der Ausgang eines anderen Bausteins sein.
        Ausgangsbausteine schalten Geräte – z. B. einen Shelly bei PV-Überschuss. Ein so gesteuertes Gerät nimmt die Logik aus der automatischen Überschussverteilung heraus. Die Logik wird in jedem Regelzyklus berechnet.</p>
      ${Object.keys(controlled).length > 0 && html`<p class="small">Von der Logik gesteuert: ${Object.keys(controlled).map(id => html`<span class="badge">${data.devices.find(d => d.id === id)?.name || id}</span> `)}</p>`}
      ${dirty && html`<div class="alert small">Ungespeicherte Änderungen – die Live-Werte zeigen noch den gespeicherten Stand.</div>`}
    </div>
    ${!draft.blocks.length ? html`<div class="card center"><p><strong>Noch keine Regeln.</strong></p><p class="muted">Am schnellsten mit einer Vorlage starten, z. B. „Shelly / Relais bei PV-Überschuss“.</p>
      ${admin && html`<div class="row" style="justify-content:center"><button class="primary" onClick=${() => setDlg("tpl")}>Vorlage wählen</button><button onClick=${() => setDlg("add")}>Leer beginnen</button></div>`}</div>` : groups.map(g => html`
      <section class="lgroup"><h2 class="small">${g || "Ohne Gruppe"}</h2>
        ${draft.blocks.filter(b => (b.group || "") === g).map(b => html`<${LogicBlock} key=${b.id} b=${b} spec=${specOf(b.type)} sources=${sources} devices=${data.devices} admin=${admin}
          live=${live?.blocks?.[b.id]} open=${!!open[b.id]} setOpen=${v => setOpen({ ...open, [b.id]: v })}
          onChange=${nb => setBlocks(draft.blocks.map(x => x.id === b.id ? nb : x))}
          onDelete=${() => { const used = draft.blocks.filter(x => Object.values(x.inputs).some(v => typeof v === "string" && v.split(".")[0] === `blk:${b.id}`));
            if (used.length && !confirm(`„${b.name}“ wird von ${used.map(x => `„${x.name}“`).join(", ")} verwendet. Trotzdem löschen? Die Verknüpfungen werden entfernt.`)) return;
            setBlocks(draft.blocks.filter(x => x.id !== b.id).map(x => ({ ...x, inputs: Object.fromEntries(Object.entries(x.inputs).filter(([, v]) => !(typeof v === "string" && v.split(".")[0] === `blk:${b.id}`))) }))); }}
          onDup=${() => { const nb = { ...structuredClone(b), id: newId(draft.blocks, b.id.replace(/\d+$/, "")), name: `${b.name} (Kopie)` }; if (specOf(b.type).output) nb.params.device = null; const l = [...draft.blocks]; l.splice(idx(b) + 1, 0, nb); setBlocks(l); }}
          onMove=${d => move(b, d)} onQuick=${(n, v) => quick(b, n, v)} />`)}
      </section>`)}
    ${dlg === "add" && html`<${BlockPicker} cat=${cat} onPick=${add} onClose=${() => setDlg(null)} />`}
    ${dlg === "tpl" && html`<${TemplateDialog} devices=${data.devices} sources=${sources} onClose=${() => setDlg(null)}
      onApply=${(t, a, g) => { setBlocks(applyTemplate(cat, draft.blocks, t, a, g)); setDlg(null); toast("Regel angelegt – mit „Speichern“ übernehmen"); }} />`}`;
}

const PRICE_NAME = { grid_import: "Bezug", grid_export: "Einspeisung" };

// ====================================================================== Wirtschaftlichkeit
const INVEST_CAT = { pv: "PV-Anlage", battery: "Speicher", ems: "EMS / Steuerung", wallbox: "Wallbox", heatpump: "Wärmepumpe", heater: "Heizstab", other: "Sonstiges" };
const fmtDate = (d) => d ? new Date(d + "T00:00").toLocaleDateString("de-DE") : "–";
const eur0 = (v, cur = "€") => v == null ? "–" : `${nf0.format(v)} ${cur}`;

function InvestEditor({ list, onChange, saved }) {
  const rl = useRowLock(saved);
  const upd = (i, k, v) => onChange(list.map((x, j) => j === i ? { ...x, [k]: v } : x));
  const add = () => onChange([...list, { date: new Date().toISOString().slice(0, 10), label: "", category: list.length ? "other" : "pv", amount: 0, subsidy: 0 }]);
  const sum = list.reduce((a, x) => a + (Number(x.amount) || 0) - (Number(x.subsidy) || 0), 0);
  return html`<h3 class="small" style="margin-top:12px">Investitionen</h3>
    <p class="muted small">Erstanlage und jede spätere Erweiterung als eigene Zeile mit Datum (Inbetriebnahme bzw. Kauf). Ein Datum in der Zukunft gilt als geplante Investition.</p>
    <div class="scroll"><table><thead><tr><th>Datum</th><th>Bezeichnung</th><th>Art</th><th class="r">Kosten</th><th class="r">Förderung</th><th></th></tr></thead><tbody>
      ${list.map((x, i) => html`<tr ...${lockAttrs(rl.locked(x, i))}>
        <td><input type="date" aria-label="Datum" value=${x.date} onInput=${e => upd(i, "date", e.target.value)} /></td>
        <td><input aria-label="Bezeichnung" value=${x.label} placeholder="z. B. PV 10 kWp" onInput=${e => upd(i, "label", e.target.value)} /></td>
        <td><select aria-label="Art" value=${x.category} onChange=${e => upd(i, "category", e.target.value)}>${Object.entries(INVEST_CAT).map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select></td>
        <td class="r"><${DecimalInput} aria-label="Kosten" style="width:8em;text-align:right" value=${x.amount} nullable=${false} onValue=${v => upd(i, "amount", Math.max(0, v))} /></td>
        <td class="r"><${DecimalInput} aria-label="Förderung" style="width:7em;text-align:right" value=${x.subsidy} nullable=${false} onValue=${v => upd(i, "subsidy", Math.max(0, v))} /></td>
        <td class="r" style="white-space:nowrap"><${RowLockBtn} rl=${rl} row=${x} i=${i} /><button class="ghost small" title="Zeile löschen" onClick=${() => { rl.reset(); onChange(list.filter((_, j) => j !== i)); }}>✕</button></td></tr>`)}
      ${list.length > 0 && html`<tr><td colspan="3"><strong>Summe nach Förderung</strong></td><td class="r" colspan="2"><strong>${money(sum)}</strong></td><td></td></tr>`}
    </tbody></table></div>
    <div class="row" style="margin:8px 0"><button class="rw" onClick=${add}>+ Investition / Erweiterung</button></div>`;
}

// Tarife mit Zeitraum (von – bis): Auswahl der Quelle im Menü (Online-Portale oder manueller Preis), mischbar
const PROVIDERS = {
  export: [
    ["manual", "Manueller Preis (fest)", { kind: "fixed" }],
    ["oemag", "OeMAG – Marktpreis E-Control je Quartal", { kind: "market", share_pct: 60 }],
    ["spot_at", "Börsenpreis Österreich je Stunde (z. B. aWATTar SUNNY)", { kind: "spot", market: "awattar_at" }],
    ["spot_de", "Börsenpreis Deutschland je Stunde", { kind: "spot", market: "awattar_de" }],
    ["url", "Tarifseite eines Anbieters (Link, täglich geprüft)", { kind: "url" }],
  ],
  import: [
    ["prices", "wie unter „Strompreise“", { kind: "prices" }],
    ["manual", "Manueller Preis (fest)", { kind: "fixed" }],
    ["spot_at", "Börsenpreis Österreich je Stunde (z. B. aWATTar HOURLY)", { kind: "spot", market: "awattar_at" }],
    ["spot_de", "Börsenpreis Deutschland je Stunde", { kind: "spot", market: "awattar_de" }],
    ["estmk", "E-Steiermark (Tarifseite)", { kind: "url", url: "https://www.e-steiermark.com/privat/produkte/strom" }],
    ["url", "Tarifseite eines Anbieters (Link, täglich geprüft)", { kind: "url" }],
  ],
};
const num = (v) => parseDec(v) ?? 0;
const monthName = (start) => new Date(start + "T00:00").toLocaleDateString("de-DE", { month: "long", year: "numeric" });
const dayBefore = (iso) => { const d = new Date(iso + "T12:00"); d.setDate(d.getDate() - 1); return d.toISOString().slice(0, 10); };
const providerOf = (dir, p) => p.provider && PROVIDERS[dir].some(x => x[0] === p.provider) ? p.provider
  : (PROVIDERS[dir].find(x => x[2].kind === p.kind && (!x[2].market || x[2].market === p.market) && !x[2].url) || PROVIDERS[dir][0])[0];

const planText = (p, unit = "") => `${p.label || p.provider || "Tarif"} (${fmtDate(p.from_date)} – ${p.to_date ? fmtDate(p.to_date) : "unbefristet"}${p.ct != null && (!p.kind || p.kind === "fixed") ? `, ${nf2.format(p.ct)} ct/kWh` : ""})${unit}`;
// Geänderte und gelöschte Tarife zwischen gespeichertem Stand und Entwurf (für die Sicherheitsabfrage)
function tariffChanges(before, after) {
  const out = [];
  const cmp = (title, a = [], b = []) => {
    const key = (p) => `${p.from_date}|${p.label || ""}|${p.provider || ""}`;
    const bm = new Map(b.map(p => [key(p), p]));
    a.forEach(p => { const n = bm.get(key(p)); if (!n) out.push(`${title}: ${planText(p)} wird gelöscht oder im Zeitraum geändert`); else if (JSON.stringify(n) !== JSON.stringify(p)) out.push(`${title}: ${planText(p)} wird geändert → ${planText(n)}`); });
  };
  cmp("Einspeisetarif", before.export_tariffs, after.export_tariffs);
  cmp("Stromtarif", before.import_tariffs, after.import_tariffs);
  const PRICE = ["export_ct", "export_fee_ct", "export_vat_pct", "import_ct", "import_fee_ct", "vat_pct", "grid_saving_ct", "annual_fee"];
  (before.communities || []).forEach(c => {
    const n = (after.communities || []).find(x => x.name === c.name);
    if (!n) { out.push(`Energiegemeinschaft „${c.name}“ wird gelöscht`); return; }
    const ch = PRICE.filter(k => (c[k] ?? 0) !== (n[k] ?? 0));
    if (ch.length) out.push(`„${c.name}“: Preise geändert (${ch.length} Feld${ch.length > 1 ? "er" : ""})`);
    cmp(`Zero-Tarif „${c.name}“`, c.zero_prices, n.zero_prices);
  });
  return out;
}

// Reihenfolge nach Datum erst nach dem Speichern bzw. Laden (saved = gespeicherte Liste): beim Eintippen eines
// Datums bleibt die Zeile an ihrem Platz, neue Tarife stehen bis zum Speichern unten
function PlanEditor({ dir, list, onChange, saved }) {
  const rl = useRowLock(saved);
  const ord = useRef({ key: null, len: 0, order: [] });
  // neueste zuerst; je Jahr (Beginn des Zeitraums) eine aufklappbare Gruppe, ungespeicherte neue Tarife oben
  const byDate = () => list.map((p, i) => [p, i]).sort((a, b) => (b[0].from_date || "").localeCompare(a[0].from_date || "")).map(x => x[1]);
  const key = JSON.stringify(saved ?? null), o = ord.current;
  if (o.key !== key || list.length < o.len) Object.assign(o, { key, order: byDate(), base: list.length });
  else if (list.length > o.len) o.order = [...o.order, ...list.map((_, i) => i).slice(o.len)];
  o.len = list.length;
  const sorted = o.order.filter(i => i < list.length).map(i => [list[i], i]);
  const today = isoToday(), groups = [];
  const fresh = sorted.filter(([, i]) => i >= o.base);
  if (fresh.length) groups.push(["new", `Neu – noch nicht gespeichert (${fresh.length})`, fresh, true]);
  for (const r of sorted.filter(([, i]) => i < o.base)) {
    const y = (r[0].from_date || "").slice(0, 4) || "ohne Datum";
    let g = groups.find(x => x[0] === y);
    if (!g) groups.push(g = [y, y, [], false]);
    g[2].push(r);
  }
  for (const g of groups) {
    if (g[0] === "new") continue;
    g[1] = `${g[0]} · ${g[2].length} ${g[2].length === 1 ? "Tarif" : "Tarife"}`;
    // aufgeklappt: das neueste Jahr und Jahre mit einem heute gültigen Tarif
    g[3] = g === groups.find(x => x[0] !== "new") || g[2].some(([p]) => p.from_date <= today && (!p.to_date || p.to_date >= today));
  }
  const upd = (i, patch) => onChange(list.map((x, j) => j === i ? { ...x, ...patch } : x));
  const choose = (i, id) => { const pr = PROVIDERS[dir].find(x => x[0] === id);
    upd(i, { provider: id, ...pr[2], label: list[i].label || "" }); };
  const add = () => {
    const today = new Date().toISOString().slice(0, 10);
    const open = list.find(p => !p.to_date && p.from_date < today);
    const rest = open ? list.map(p => p === open ? { ...p, to_date: dayBefore(today) } : p) : list;
    const base = dir === "export" ? PROVIDERS.export[0] : PROVIDERS.import[0];
    onChange([...rest, { from_date: list.length ? today : "2020-01-01", to_date: null, label: "", provider: base[0], ...base[2], ct: 0, factor: 1, add_ct: 0, share_pct: 60 }]);
  };
  const cell = (label, el) => html`<label class="small" style="display:flex;flex-direction:column;gap:2px">${label}${el}</label>`;
  const n = (i, k, { nullable, ...attrs } = {}) => html`<${DecimalInput} style="width:7em" value=${list[i][k]} nullable=${!!nullable} ...${attrs}
    onValue=${v => upd(i, { [k]: v })} />`;
  return html`${!list.length && html`<p class="muted small">${dir === "export" ? "Noch kein Einspeisetarif – ohne Tarif wird die Einspeisung mit 0 ct bewertet." : "Kein eigener Tarif – es gelten die Preise unter „Strompreise“."}</p>`}
    ${list.length > 3 && html`<div class="row" style="margin:8px 0"><button class="rw" onClick=${add}>+ Tarif mit Zeitraum</button></div>`}
    ${groups.map(([gk, title, rows, open]) => html`<details key=${gk} class="plan-year" open=${open}><summary>${title}</summary>${rows.map(([p, i]) => html`<div ...${lockAttrs(rl.locked(p, i), "card")} style="padding:10px;margin:8px 0">
      <div class="row" style="gap:10px;flex-wrap:wrap;align-items:flex-end">
        ${cell("von", html`<input type="date" aria-label="von" value=${p.from_date} onInput=${e => upd(i, { from_date: e.target.value })} />`)}
        ${cell("bis (leer = unbefristet)", html`<input type="date" aria-label="bis" value=${p.to_date || ""} onInput=${e => upd(i, { to_date: e.target.value || null })} />`)}
        ${cell("Tarif / Portal", html`<select aria-label="Tarif" value=${providerOf(dir, p)} onChange=${e => choose(i, e.target.value)}>${PROVIDERS[dir].map(([k, name]) => html`<option value=${k}>${name}</option>`)}</select>`)}
        ${cell("Bezeichnung", html`<input aria-label="Bezeichnung" placeholder="z. B. OeMAG" value=${p.label} onInput=${e => upd(i, { label: e.target.value })} />`)}
        <${RowLockBtn} rl=${rl} row=${p} i=${i} /><button class="ghost small" title="Tarif löschen" onClick=${() => { if (confirm(`Tarif ${planText(p)} wirklich löschen?\n\nDie Wirtschaftlichkeit wird danach für diesen Zeitraum neu berechnet. Wirksam erst nach „Speichern“.`)) { rl.reset(); onChange(list.filter((_, j) => j !== i)); } }}>✕</button>
      </div>
      <div class="row" style="gap:10px;flex-wrap:wrap;align-items:flex-end;margin-top:6px">
        ${p.kind === "fixed" && cell("Preis ct/kWh", n(i, "ct", { "aria-label": "Preis" }))}
        ${p.kind === "market" && cell("Anteil vom Marktpreis %", n(i, "share_pct", { "aria-label": "Anteil" }))}
        ${p.kind === "url" && html`${cell("Link", html`<input aria-label="Link" style="min-width:22em" placeholder="https://…" value=${p.url || ""} onInput=${e => upd(i, { url: e.target.value })} />`)}
          ${cell("Suchtext vor dem Preis", html`<input aria-label="Suchtext" placeholder="z. B. Energiepreis" value=${p.anchor || ""} onInput=${e => upd(i, { anchor: e.target.value || null })} />`)}`}
        ${(p.kind === "spot" || p.kind === "url") && html`${cell("Faktor", n(i, "factor", { "aria-label": "Faktor" }))}${cell("Aufschlag ct/kWh", n(i, "add_ct", { "aria-label": "Aufschlag" }))}`}
        ${dir === "import" && p.kind !== "prices" && html`<label class="check small" title="Netznutzung (mit Nieder-Arbeitspreis in SNAP/WiNAP), Netzverlust, Abgaben und USt. je Stunde aus Wirtschaftlichkeit → Netzentgelte"><input type="checkbox" checked=${!!p.grid_auto} onChange=${e => upd(i, { grid_auto: e.target.checked, ...(e.target.checked ? { grid_included: false } : {}) })} /><span>+ Netzentgelte & Abgaben automatisch</span></label>
          <label class="check small" title="Gesamtpreis je kWh wie auf der Rechnung: Energie, Netznutzung, Netzverlust, Abgaben und USt. Die Netzentgelt-Ersparnis wird dann nicht noch einmal dazugezählt, nur der Leistungsanteil."><input type="checkbox" checked=${!!p.grid_included} onChange=${e => upd(i, { grid_included: e.target.checked, ...(e.target.checked ? { grid_auto: false } : {}) })} /><span>Preis enthält Netzentgelte & Abgaben</span></label>`}
        ${dir === "import" && p.kind !== "prices" && cell("davon Energiepreis ct/kWh", n(i, "energy_ct", { "aria-label": "Energiepreis", nullable: true, placeholder: "optional" }))}
        <span class="muted small">${p.kind === "market" ? "Quartalswert wird automatisch abgerufen; je Monat unter Einspeisevergütung korrigierbar."
          : p.kind === "spot" ? "Stundenpreise werden automatisch geladen: Preis = Börse × Faktor + Aufschlag (z. B. Faktor 1,2 für 20 % USt.)."
          : p.kind === "url" ? "Der Preis wird täglich von der Seite gelesen (erster Preis nach dem Suchtext)."
          : p.kind === "prices" ? "Preise aus Wirtschaftlichkeit → Strompreise & Tarife." : ""}${dir === "import" && p.grid_auto ? " Netzentgelte kommen je Stunde aus Wirtschaftlichkeit → Netzentgelte – der Aufschlag nur noch für Händleraufschlag o. Ä." : ""}</span>
      </div></div>`)}</details>`)}
    <div class="row" style="margin:8px 0"><button class="rw" onClick=${add}>+ Tarif mit Zeitraum</button>
      ${list.length > 0 && html`<span class="muted small">Ein neuer Tarif beendet einen unbefristeten am Vortag. Überschneiden sich Zeiträume, gilt der später begonnene.</span>`}</div>`;
}

// OeMAG-Gutschriften (PDF) einlesen: je Monat tatsächlicher Tarif und kWh
function OemagStatements({ reload }) {
  const [list, load] = usePoll(() => api("/api/economy/oemag"), 0);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(false);
  const pick = async (ev) => {
    const files = [...(ev.target.files || [])]; ev.target.value = "";
    if (!files.length) return;
    setBusy(true);
    let fresh = 0, known = 0; const bad = [];
    for (const f of files) {
      try {
        const r = await fetch("/api/economy/oemag", { method: "POST", body: f, credentials: "same-origin", headers: { "Content-Type": "application/pdf", "X-Requested-With": "ems", "X-Filename": encodeURIComponent(f.name) } });
        const j = await r.json(); if (!r.ok) throw new Error(j.detail || r.statusText);
        j.new ? fresh++ : known++;
      } catch (err) { bad.push(`${f.name}: ${err.message}`); }
    }
    setBusy(false); load(); reload();
    toast([fresh && `${fresh} Gutschrift${fresh > 1 ? "en" : ""} eingelesen`, known && `${known} schon vorhanden (aktualisiert)`, ...bad].filter(Boolean).join(" · ") || "Nichts eingelesen", bad.length > 0 && !fresh && !known);
  };
  const del = async (n) => { if (!confirm(`Gutschrift Nr. ${n} entfernen? Die Monate werden dann wieder mit dem Tarif gerechnet.`)) return;
    try { await api(`/api/economy/oemag/${encodeURIComponent(n)}`, { method: "DELETE" }); load(); reload(); } catch (err) { toast(err.message, true); } };
  const dd = (s) => s ? s.split("-").reverse().join(".") : "";
  return html`<h2>OeMAG-Gutschriften</h2>
    <p class="muted small" style="margin:2px 0 6px">Die Gutschriften der OeMAG (PDF aus der E-Mail „Einspeiseentgelt Nr. …“) einlesen – mehrere auf einmal möglich. Je Monat gilt dann der tatsächlich ausbezahlte Tarif statt des gerechneten. Übernommen werden nur Beleg-Nr., Zeitraum, kWh, Tarif und Betrag; die PDF wird im Belegarchiv unter <a href="#/economy-documents">Belege</a> abgelegt.</p>
    <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center"><label class="btn" style="cursor:pointer"><input type="file" accept="application/pdf,.pdf" multiple style="display:none" disabled=${busy} onChange=${pick} />${busy ? "Lese …" : "OeMAG-Gutschriften (PDF) einlesen …"}</label>
      ${list?.length > 0 && html`<button class="ghost small" onClick=${() => setOpen(!open)}>${open ? "Liste ausblenden" : `${list.length} Gutschrift${list.length > 1 ? "en" : ""} · ${nf0.format(list.reduce((a, x) => a + x.kwh, 0))} kWh · ${nf2.format(list.reduce((a, x) => a + (x.total_eur || 0), 0))} €`}</button>`}</div>
    ${open && list?.length > 0 && html`<div class="scroll"><table><thead><tr><th>Beleg-Nr.</th><th>Zeitraum</th><th class="r">kWh</th><th class="r">Tarif ct/kWh</th><th class="r">Gutschrift €</th><th></th></tr></thead><tbody>
      ${list.map(x => html`<tr><td>${x.number}${x.kind === "annual" ? html` <span class="badge">Jahr</span>` : ""}</td><td class="small">${dd(x.from)} – ${dd(x.to)}</td><td class="r">${nf2.format(x.kwh)}</td>
        <td class="r small">${[...new Set(x.lines.map(l => nf2.format(l.ct)))].join(" / ")}</td><td class="r">${nf2.format(x.total_eur || 0)}</td>
        <td class="r"><button class="ghost small" aria-label=${`Gutschrift ${x.number} entfernen`} onClick=${() => del(x.number)}>Entfernen</button></td></tr>`)}</tbody></table></div>`}`;
}

// Online-Abruf der Einspeisetarife (Marktpreis, Börse, Tarifseiten)
function FeedInOnline({ d, setD, e, reload }) {
  const [busy, setBusy] = useState(false);
  const st = e?.market || {}, on = e?.online || {};
  const check = async () => { setBusy(true); try { const r = await api("/api/economy/market/check", { method: "POST" });
    const bad = [r.market, r.spot, r.url].filter(x => x && x.ok === false);
    toast(bad.length ? bad.map(x => x.error).join(" · ") : "Online-Tarife abgerufen", bad.length > 0); reload(); } catch (err) { toast(err.message, true); } finally { setBusy(false); } };
  return html`<${Fields} fields=${[
      ["market_url", "Link zum Marktpreis (E-Control)", "text", { help: "wird zyklisch abgerufen; neue Quartale werden automatisch übernommen" }],
      ["market_check_hours", "Online-Tarife abrufen alle", "num", { unit: "h", nullable: false, help: "Marktpreis, Börsenpreise und Tarifseiten" }]]} data=${d} onChange=${(pp, v) => setD(set(d, pp, v))} />
    <div class="row" style="gap:8px;flex-wrap:wrap;margin:4px 0 8px"><button class="free rw" disabled=${busy} onClick=${check}>${busy ? "Rufe ab …" : "Online-Tarife jetzt abrufen"}</button>
      <span class="small ${st.ok === false ? "" : "muted"}" style=${st.ok === false ? "color:var(--critical-text)" : ""}>${st.ok === false ? `⚠ Marktpreis: ${st.error}` : st.checked ? `Marktpreis zuletzt geprüft ${fmtTs(st.checked)}${st.latest ? ` · ${st.latest.quarter}: ${nf2.format(st.latest.ct)} ct/kWh` : ""}` : "Marktpreis noch nicht abgerufen"}
      ${on.spot?.ok === false ? html` · <span style="color:var(--critical-text)">⚠ Börse: ${on.spot.error}</span>` : ""}${on.url?.ok === false ? html` · <span style="color:var(--critical-text)">⚠ Tarifseite: ${on.url.error}</span>` : ""}</span></div>`;
}

// Monatsübersicht der Einspeisung: gültiger Tarif, Rechenwert, OeMAG, von Hand (überschreibt), verwendet.
// Jede Zeile hat einen eigenen Änderungsknopf und wird für sich gespeichert.
function ExportMonths({ e, onSaved }) {
  const [all, setAll] = useState(false);
  const [edit, setEdit] = useState(null);          // { start, ct }
  const [busy, setBusy] = useState(false);
  const months = e?.export_months || [];
  const save = async (m, ct) => {
    setBusy(true);
    try {
      const eco = (await api("/api/settings")).economy;     // aktueller Stand: nur dieser Monat ändert sich
      const rest = (eco.export_actual || []).filter(x => x.date !== m.start);
      await api("/api/settings/economy", { method: "PUT", body: { ...eco, export_actual: ct == null ? rest : [...rest, { date: m.start, ct }].sort((a, b) => a.date.localeCompare(b.date)) } });
      toast(ct == null ? `${monthName(m.start)}: Wert von Hand entfernt` : `${monthName(m.start)}: ${nf2.format(ct)} ct/kWh gespeichert`); setEdit(null); onSaved();
    } catch (err) { toast(err.message, true); } finally { setBusy(false); }
  };
  return html`<div class="card"><h2>Einspeisevergütung je Monat</h2>
    ${!months.length ? html`<p class="muted small">Die Monate erscheinen nach dem Speichern bzw. dem ersten Abruf.</p>` : html`<div class="scroll"><table><thead><tr><th>Monat</th><th>Tarif</th><th class="r">Marktpreis Quartal</th><th class="r">gerechnet</th><th class="r">OeMAG</th><th class="r">von Hand</th><th class="r">verwendet</th><th></th><th class="r" title="Einspeisung laut OeMAG-Gutschrift / gemessen abzüglich der Einspeisung an Energiegemeinschaften">kWh OeMAG / gemessen ohne EEG</th></tr></thead><tbody>
      ${months.slice(0, all ? undefined : 12).map(m => html`<tr style=${m.quarter_first ? "border-bottom:2px solid var(--axis)" : ""}>
        <td>${monthName(m.start)}${m.current ? html` <span class="badge">aktuell</span>` : ""}</td>
        <td class="small">${m.plan || html`<span style="color:var(--critical-text)">kein Tarif</span>`}${m.kind === "market" ? html` <span class="muted">${m.quarter} · ${nf0.format(m.share_pct)} %</span>` : ""}</td>
        <td class="r">${m.market_ct != null ? nf2.format(m.market_ct) : "–"}</td>
        <td class="r">${m.auto_ct != null ? nf2.format(m.auto_ct) : "–"}</td>
        <td class="r">${m.oemag?.ct != null ? html`<span title=${`Beleg ${m.oemag.refs.join(", ")}${m.oemag.split ? " · aus einem längeren Zeitraum nach Tagen aufgeteilt" : ""}`}>${nf2.format(m.oemag.ct)}${m.oemag.split ? "*" : ""}</span>` : "–"}</td>
        <td class="r">${edit?.start === m.start ? html`<${DecimalInput} style="width:6em" aria-label=${`tatsächlich ausbezahlt ${m.month}`} placeholder="ct/kWh" value=${edit.ct} onValue=${v => setEdit({ start: m.start, ct: v })} />` : m.actual_ct != null ? nf2.format(m.actual_ct) : "–"}</td>
        <td class="r"><strong>${nf2.format(m.used_ct ?? 0)}</strong></td>
        <td style="white-space:nowrap">${edit?.start === m.start ? html`<button class="primary small" disabled=${busy || (edit.ct ?? null) === (m.actual_ct ?? null)} onClick=${() => save(m, edit.ct ?? null)}>Speichern</button>
            <button class="ghost small" disabled=${busy} onClick=${() => setEdit(null)}>Abbrechen</button>${m.actual_ct != null && html` <button class="ghost small" disabled=${busy} title="Wert von Hand entfernen – es gilt wieder Gutschrift bzw. Rechenwert" onClick=${() => save(m, null)}>Entfernen</button>`}`
          : html`<button class="ghost small" disabled=${busy || !!edit} aria-label=${`${monthName(m.start)} ändern`} onClick=${() => setEdit({ start: m.start, ct: m.actual_ct ?? null })}>✎ Ändern</button>`}</td>
        <td class="r small" title=${m.measured_kwh != null ? `gemessen ${nf0.format(m.measured_kwh)} kWh${m.community_kwh ? `, davon an Energiegemeinschaften ${nf0.format(m.community_kwh)} kWh` : ""}` : ""}>${m.oemag ? nf0.format(m.oemag.kwh) : "–"} / ${m.rest_kwh != null ? nf0.format(m.rest_kwh) : "–"}${m.oemag && m.oemag.full && !m.oemag.split && m.measured_kwh > 0 && Math.abs(m.oemag.kwh - m.rest_kwh) > Math.max(5, 0.05 * m.oemag.kwh) ? html` <span title="Gutschrift und Messung (ohne Energiegemeinschaften) weichen um mehr als 5 % ab" style="color:var(--critical-text)">⚠</span>` : ""}</td></tr>`)}
      </tbody></table></div>
      ${months.length > 12 && html`<button class="ghost small free" onClick=${() => setAll(!all)}>${all ? "Nur die letzten 12 Monate" : `Alle ${months.length} Monate anzeigen`}</button>`}
      <p class="muted small">Alle Werte in ct/kWh. „gerechnet“ kommt aus dem Tarif des Monats (Marktpreis × Anteil, Monatsmittel der Börse, Tarifseite oder fester Preis). Gibt es eine OeMAG-Gutschrift, gilt deren Tarif (* = aus einer Jahresabrechnung nach Tagen aufgeteilt). Ohne Tarif und noch ohne Gutschrift wird ab der ersten Gutschrift immer mit der Mindestvergütung gerechnet: 60 % vom Marktpreis des Quartals, bis eine Gutschrift eingelesen oder ein Wert von Hand eingetragen ist. Ein Wert „von Hand“ hat Vorrang: mit „✎ Ändern“ in der Zeile eintragen – jede Zeile wird für sich gespeichert und rückwirkend neu gerechnet.</p>`}</div>`;
}

// Energiegemeinschaften (EEG/BEG): Preise wie auf der Abrechnung, Monatswerte von Hand oder aus der PDF-Abrechnung
const EG_KIND = { eeg_local: "EEG lokal", eeg_regional: "EEG regional", beg: "Bürgerenergiegemeinschaft (BEG)", other: "Sonstige" };
const egMonths = (c, today) => {
  const out = [], end = (c.to_date && c.to_date < today ? c.to_date : today).slice(0, 7);
  let [y, m] = c.from_date.slice(0, 7).split("-").map(Number);
  while (`${y}-${String(m).padStart(2, "0")}` <= end && out.length < 240) { out.push(`${y}-${String(m).padStart(2, "0")}`); if (++m > 12) { m = 1; y++; } }
  return out.reverse();
};
const normName = (s) => (s || "").toLowerCase().replace(/[^a-z0-9äöüß]+/g, " ").trim();

function CommunityEditor({ list, onChange, saved }) {
  const rl = useRowLock(saved);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState({});
  const [log, setLog] = useState([]);
  const today = new Date().toISOString().slice(0, 10);
  const upd = (i, patch) => onChange(list.map((x, j) => j === i ? { ...x, ...patch } : x));
  const setMonth = (i, month, patch) => {
    const c = list[i], cur = c.months.find(x => x.month === month) || { month, import_kwh: 0, import_eur: null, export_kwh: 0, export_free_kwh: 0, export_eur: null, refs: [] };
    const next = { ...cur, ...patch };
    const empty = !next.import_kwh && !next.export_kwh && next.import_eur == null && next.export_eur == null && !next.export_free_kwh;
    upd(i, { months: [...c.months.filter(x => x.month !== month), ...(empty ? [] : [next])].sort((a, b) => a.month.localeCompare(b.month)) });
  };
  const add = () => onChange([...list, { name: "", kind: "eeg_local", from_date: today.slice(0, 8) + "01", to_date: null, import_ct: 0, export_ct: 0, import_fee_ct: 0, export_fee_ct: 0, vat_pct: 0, export_vat_pct: 0, grid_saving_ct: null, grid_scope: "auto", annual_fee: 0, months: [] }]);
  // PDF-Abrechnungen einlesen: Gemeinschaft nach Namen zuordnen (oder anlegen), Monat und Beträge eintragen
  const upload = async (files) => {
    setBusy(true); let l = list; const msgs = [];
    for (const f of files) {
      try {
        const r = await fetch("/api/economy/invoice", { method: "POST", body: f, headers: { "Content-Type": "application/pdf", "X-Requested-With": "ems", "X-Filename": encodeURIComponent(f.name) }, credentials: "same-origin" });
        const res = await r.json();
        if (!r.ok) throw new Error(res.detail || r.statusText);
        for (const inv of (Array.isArray(res) ? res : [res])) {
        let i = l.findIndex(c => normName(c.name) && normName(c.name) === normName(inv.community));
        if (i < 0) i = l.findIndex(c => normName(c.name) && (normName(inv.community).includes(normName(c.name)) || normName(c.name).includes(normName(inv.community))));
        if (i < 0) {
          l = [...l, { name: inv.community || "Energiegemeinschaft", kind: /beg/i.test(inv.community) ? "beg" : "eeg_regional", from_date: inv.month + "-01", to_date: null,
            import_ct: 0, export_ct: 0, import_fee_ct: 0, export_fee_ct: 0, vat_pct: 0, export_vat_pct: 0, grid_saving_ct: null, grid_scope: "auto", annual_fee: 0, months: [] }];
          i = l.length - 1;
        }
        const c = { ...l[i] };
        const newest = !c.months.some(x => x.month > inv.month);          // Preise nur aus der neuesten Abrechnung übernehmen
        if (newest) {
          if (inv.price_ct != null) c[inv.direction === "export" ? "export_ct" : "import_ct"] = inv.price_ct;
          c[inv.direction === "export" ? "export_fee_ct" : "import_fee_ct"] = inv.fee_ct || 0;
          if (inv.vat_pct) c.vat_pct = inv.vat_pct;
          if (inv.export_vat_pct != null) c.export_vat_pct = inv.export_vat_pct;
        }
        if (inv.month + "-01" < c.from_date) c.from_date = inv.month + "-01";
        const cur = c.months.find(x => x.month === inv.month) || { month: inv.month, import_kwh: 0, import_eur: null, export_kwh: 0, export_free_kwh: 0, export_eur: null, refs: [] };
        const m = inv.direction === "export" ? { ...cur, export_kwh: inv.kwh, export_free_kwh: inv.free_kwh || 0, export_eur: inv.total_eur }
          : { ...cur, import_kwh: inv.kwh, import_eur: inv.total_eur };
        m.refs = [...new Set([...(cur.refs || []), ...(inv.number ? [inv.number] : [])])];
        m.source = "pdf";
        c.months = [...c.months.filter(x => x.month !== inv.month), m].sort((a, b) => a.month.localeCompare(b.month));
        l = l.map((x, j) => j === i ? c : x);
        msgs.push(`✓ ${f.name}: ${c.name}, ${monthName(inv.month + "-01")}, ${inv.direction === "export" ? "Einspeisung" : "Bezug"} ${nf2.format(inv.kwh)} kWh${inv.free_kwh ? ` (davon ${nf2.format(inv.free_kwh)} kWh verschenkt)` : ""}, ${inv.total_eur != null ? money(inv.total_eur) : "Betrag berechnet"}`);
        }
      } catch (err) { msgs.push(`✕ ${f.name}: ${err.message}`); }
    }
    onChange(l); setLog(msgs); setBusy(false);
  };
  return html`<p class="muted small">Die Einspeisung und der Bezug teilen sich auf: was laut Abrechnung an bzw. von der Gemeinschaft ging, wird mit deren Preisen bewertet, der Rest mit dem Einspeise- bzw. Stromtarif unter <a href="#/economy-tariffs">Tarife</a>. Preise netto wie auf der Abrechnung. „USt. auf Vergütung“ ist die Steuer, die die Gemeinschaft zur Einspeisevergütung dazuzahlt (z. B. 13 % pauschaliert für Landwirte nach § 22 UStG, sonst meist 0); „USt. Bezug/Gebühren“ gilt für den Bezug und die Gebühren.</p>
    <div class="row" style="gap:8px;flex-wrap:wrap;margin:6px 0"><label class="btn" style="cursor:pointer"><input type="file" accept="application/pdf,.pdf" multiple style="display:none" disabled=${busy}
        onChange=${e => { upload([...e.target.files]); e.target.value = ""; }} />${busy ? "Lese Abrechnungen …" : "Abrechnungen (PDF) einlesen"}</label>
      <button onClick=${add}>+ Energiegemeinschaft</button>
      <span class="muted small">Erkannt werden Monatsabrechnungen (z. B. EG-Austria) und Sammelabrechnungen mit Zeilen je Monat (z. B. Quartalsabrechnung). Übernommen werden nur Monat, kWh, Preise und Beträge. Danach Speichern. Die PDFs landen im Belegarchiv unter <a href="#/economy-documents">Belege</a>.</span></div>
    ${log.length > 0 && html`<div class="small" style="margin:6px 0">${log.map(x => html`<div style=${x.startsWith("✕") ? "color:var(--critical-text)" : ""}>${x}</div>`)}</div>`}
    ${list.map((c, i) => html`<div ...${lockAttrs(rl.locked(c, i), "card")} style="padding:10px;margin:8px 0">
      <div class="row" style="gap:10px;flex-wrap:wrap;align-items:flex-end">
        <label class="small" style="display:flex;flex-direction:column;gap:2px">Name<input aria-label="Name der Gemeinschaft" value=${c.name} placeholder="z. B. EEG Ort" onInput=${e => upd(i, { name: e.target.value })} /></label>
        <label class="small" style="display:flex;flex-direction:column;gap:2px">Art<select value=${c.kind} onChange=${e => upd(i, { kind: e.target.value })}>${Object.entries(EG_KIND).map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select></label>
        <label class="small" style="display:flex;flex-direction:column;gap:2px">Mitglied seit<input type="date" value=${c.from_date} onInput=${e => upd(i, { from_date: e.target.value })} /></label>
        <label class="small" style="display:flex;flex-direction:column;gap:2px">bis<input type="date" value=${c.to_date || ""} onInput=${e => upd(i, { to_date: e.target.value || null })} /></label>
        <${RowLockBtn} rl=${rl} row=${c} i=${i} /><button class="ghost small" title="Gemeinschaft löschen" onClick=${() => { if (confirm(`„${c.name || "Gemeinschaft"}“ samt Monatswerten löschen?`)) { rl.reset(); onChange(list.filter((_, j) => j !== i)); } }}>✕</button>
      </div>
      <div class="row" style="gap:10px;flex-wrap:wrap;align-items:flex-end;margin-top:6px">
        ${[["export_ct", "Einspeisung ct/kWh"], ["export_fee_ct", "Gebühr Einspeisung ct/kWh"], ["export_vat_pct", "USt. auf Vergütung %"], ["import_ct", "Bezug ct/kWh"], ["import_fee_ct", "Gebühr Bezug ct/kWh"], ["vat_pct", "USt. Bezug/Gebühren %"],
           ["grid_saving_ct", "Netzentgelt-Ersparnis ct/kWh"], ["annual_fee", "Mitgliedsbeitrag €/Jahr"]].map(([k, l]) => html`<label class="small" style="display:flex;flex-direction:column;gap:2px">${l}
          <${DecimalInput} style="width:7em" aria-label=${l} value=${k === "grid_saving_ct" ? (c[k] || null) : c[k]} placeholder=${k === "grid_saving_ct" ? "auto" : ""}
            nullable=${k === "grid_saving_ct"} onValue=${v => upd(i, { [k]: v })} /></label>`)}
        <label class="small" style="display:flex;flex-direction:column;gap:2px">Netz-Bereich (Reduktion)<select value=${c.grid_scope || "auto"} onChange=${e => upd(i, { grid_scope: e.target.value })}>
          ${[["auto", "aus der Art"], ["local", "Lokalbereich"], ["regional", "Regionalbereich"], ["site", "Standortbereich"], ["none", "keine Reduktion"]].map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select></label>
      </div>
      <p class="muted small" style="margin:4px 0 0">Netzentgelt-Ersparnis leer = automatisch je Monat aus Wirtschaftlichkeit → Netzentgelte: reduzierter Netznutzungs-Arbeitspreis (bis 2026 EEG lokal 57 %, regional 28 %; ab 2027 lokal 49 %, regional 22 %, Standort 100 % – dann für alle Formen, auch BEG, je nach Netz-Bereich) und bei EEG die entfallenden Abgaben (Elektrizitätsabgabe, Erneuerbaren-Förderbeiträge). Netzverlust wird nicht reduziert. Kommen die Monatswerte der Gemeinschaft verspätet, wird der Monat automatisch neu gerechnet.</p>
      <${ZeroPriceEditor} c=${c} onChange=${patch => upd(i, patch)} />
      <details open=${!!open[i]} onToggle=${e => setOpen({ ...open, [i]: e.target.open })} style="margin-top:8px"><summary class="small">Monatswerte (${c.months.length} erfasst)</summary>
        <div class="scroll"><table><thead><tr><th>Monat</th><th class="r">Einspeisung kWh</th><th class="r">davon verschenkt</th><th class="r">Gutschrift €</th><th class="r">Bezug kWh</th><th class="r">Kosten €</th><th>Quelle · Beleg</th></tr></thead><tbody>
          ${egMonths(c, today).map(mo => { const m = c.months.find(x => x.month === mo) || {};
            const f = (k, nullable) => html`<${DecimalInput} style="width:6.5em" aria-label=${`${k} ${mo}`} placeholder=${nullable ? "berechnet" : "0"} value=${m[k]}
              nullable=${!!nullable} onValue=${v => setMonth(i, mo, { [k]: v, source: "manual" })} />`;
            return html`<tr><td>${monthName(mo + "-01")}</td><td class="r">${f("export_kwh")}</td><td class="r">${f("export_free_kwh")}</td><td class="r">${f("export_eur", true)}</td>
              <td class="r">${f("import_kwh")}</td><td class="r">${f("import_eur", true)}</td><td class="muted small">${m.source === "portal" ? (c.eginfo_id ? "eg.info" : "Portal") : m.source === "pdf" ? "PDF" : m.source === "meter" ? "Messdaten" : m.month ? "Hand" : ""}${(m.refs || []).length ? ` · ${m.refs.join(", ")}` : ""}</td></tr>`; })}
        </tbody></table></div>
        <p class="muted small">Beträge leer = aus kWh und Preisen berechnet (Einspeisung: (Preis × (1 + USt. auf Vergütung) − Gebühr × (1 + USt.)) je bezahlter kWh; Bezug: (Preis + Gebühr) × (1 + USt.)). Mit Betrag laut Abrechnung zählt genau dieser.</p></details>
    </div>`)}`;
}

// Zero-Tarif je Zeitraum (Preis, den der Empfänger für verschenkte Energie zahlt – ohne USt.) und Empfänger
function ZeroPriceEditor({ c, onChange }) {
  const list = c.zero_prices || [];
  const today = new Date().toISOString().slice(0, 10);
  const upd = (i, patch) => onChange({ zero_prices: list.map((x, j) => j === i ? { ...x, ...patch } : x) });
  const add = () => {
    const open = list.find(p => !p.to_date && p.from_date < today);
    const rest = open ? list.map(p => p === open ? { ...p, to_date: dayBefore(today) } : p) : list;
    onChange({ zero_prices: [...rest, { from_date: list.length ? today : c.from_date, to_date: null, ct: 0, label: "" }] });
  };
  const sorted = list.map((p, i) => [p, i]).sort((a, b) => a[0].from_date.localeCompare(b[0].from_date));
  return html`<details style="margin-top:8px" open=${list.length > 0}><summary class="small">Zero-Tarif / Weiterverrechnung (${list.length ? `${list.length} ${list.length > 1 ? "Zeiträume" : "Zeitraum"}` : "kein Tarif"})</summary>
    <p class="muted small" style="margin:4px 0">Preis je kWh, den der Empfänger für die verschenkte Energie zahlt – ohne Umsatzsteuer. Zählt als Ertrag in der Wirtschaftlichkeit. Überschneiden sich Zeiträume, gilt der später begonnene.</p>
    <label class="small" style="display:flex;flex-direction:column;gap:2px;max-width:420px">Empfänger (Name, Anschrift – für die Aufstellung)<input aria-label="Zero-Empfänger" value=${c.zero_recipient || ""} onInput=${e => onChange({ zero_recipient: e.target.value })} /></label>
    ${sorted.map(([p, i]) => html`<div class="row" style="gap:10px;flex-wrap:wrap;align-items:flex-end;margin-top:6px">
      <label class="small" style="display:flex;flex-direction:column;gap:2px">von<input type="date" aria-label="Zero von" value=${p.from_date} onInput=${e => upd(i, { from_date: e.target.value })} /></label>
      <label class="small" style="display:flex;flex-direction:column;gap:2px">bis (leer = unbefristet)<input type="date" aria-label="Zero bis" value=${p.to_date || ""} onInput=${e => upd(i, { to_date: e.target.value || null })} /></label>
      <label class="small" style="display:flex;flex-direction:column;gap:2px">Preis ct/kWh (ohne USt.)<${DecimalInput} style="width:8em" aria-label="Zero Preis" value=${p.ct} nullable=${false} onValue=${v => upd(i, { ct: v })} /></label>
      <label class="small" style="display:flex;flex-direction:column;gap:2px">Bezeichnung<input aria-label="Zero Bezeichnung" placeholder="z. B. Vereinbarung 2026" value=${p.label || ""} onInput=${e => upd(i, { label: e.target.value })} /></label>
      <button class="ghost small" title="Zero-Tarif löschen" onClick=${() => confirm(`Zero-Tarif ${planText(p)} wirklich löschen?\n\nWirksam erst nach „Speichern“.`) && onChange({ zero_prices: list.filter((_, j) => j !== i) })}>✕</button></div>`)}
    <div class="row" style="margin:6px 0"><button class="small" onClick=${add}>+ Zero-Tarif mit Zeitraum</button></div></details>`;
}

// EG-Austria-Portal: Zugang verbinden, Monatswerte und Abrechnungen automatisch übernehmen
function EgAustriaCard({ e, s, onSynced }) {
  const st = e?.eg_austria || {};
  const [tok, setTok] = useState("");
  const [create, setCreate] = useState(true);
  const [busy, setBusy] = useState("");
  const [help, setHelp] = useState(false);
  const run = async (what, fn) => { setBusy(what); try { const r = await fn();
      if (r && r.ok === false) toast(r.error, true); else toast(what === "trennen" ? "Verbindung gelöscht" : `Portal abgeglichen – ${r?.changed ?? 0} Monate aktualisiert`);
      setTok(""); onSynced(); } catch (err) { toast(err.message, true); } finally { setBusy(""); } };
  const connect = () => run("verbinden", () => api("/api/economy/egaustria/connect", { method: "POST", body: { token: tok, create_token: create } }));
  const days = st.expires ? Math.round((st.expires * 1000 - Date.now()) / 86400000) : null;
  const eco = s?.economy;
  const saveOpt = async (patch) => { try { await api("/api/settings/economy", { method: "PUT", body: { ...eco, ...patch } }); onSynced(); } catch (err) { toast(err.message, true); } };
  return html`<div class="card"><h2>EG-Austria-Portal</h2>
    <p class="muted small">Holt für alle Energiegemeinschaften im Mitgliederportal die Monatswerte (an die Gemeinschaft eingespeist, aus ihr bezogen) und die abgerechneten Beträge der Gutschriften und Rechnungen – automatisch, sobald sie im Portal sind. Die Belege (PDF) werden mitgeladen und ausgewertet: genaue kWh, Zero-kWh, Preise, Gebühren und Belegnummern. Monate, die von Hand oder aus einer PDF-Abrechnung eingetragen wurden, bleiben unverändert.</p>
    ${st.connected ? html`
      <p class="small">✓ Verbunden mit ${st.kind === "personal" ? "Zugangstoken (nur lesen)" : "Sitzungs-Cookie"}${days != null ? html` · gültig noch <strong style=${days < 30 ? "color:var(--critical-text)" : ""}>${days} Tage</strong>` : ""}${st.members > 1 ? ` · ${st.members} Mitglieder, verwendet wird das erste` : ""}</p>
      <p class="small ${st.ok === false ? "" : "muted"}" style=${st.ok === false ? "color:var(--critical-text)" : ""}>${st.ok === false ? `⚠ ${st.error}` : st.checked ? `zuletzt abgeglichen ${fmtTs(st.checked)}${st.communities?.length ? ` · ${st.communities.map(c => `${c.name} (${c.months} Monate)`).join(", ")}` : ""}` : "noch nicht abgeglichen"}</p>
      ${st.zero_plans?.length > 0 && html`<p class="small">Zero-Pläne: ${st.zero_plans.map(z => html`<span style="margin-right:10px">${z.direction === "gibt" ? `…${z.from} → …${z.to}` : `…${z.to} ← …${z.from}`} ab ${fmtDate(z.begin)}${z.end ? ` bis ${fmtDate(z.end)}` : ""} (${z.active ? z.status || "aktiv" : "nicht aktiv"})</span>`)}
        <br/><span class="muted">${eco?.eg_austria_pdfs ? "Die verschenkten kWh kommen aus den Belegen (PDF); fehlt ein Beleg, rechnet das EMS sie aus der Gutschrift zurück." : "Die verschenkten kWh rechnet das EMS aus der Gutschrift zurück (gemeldet − bezahlt), sobald der Monat abgerechnet ist."}</span></p>`}
      <div class="row" style="gap:8px;flex-wrap:wrap"><button disabled=${!!busy} onClick=${() => run("abgleichen", () => api("/api/economy/egaustria/sync", { method: "POST" }))}>${busy === "abgleichen" ? "Gleiche ab …" : "Jetzt abgleichen"}</button>
        <label class="small row" style="gap:6px"><input type="checkbox" checked=${eco?.eg_austria_sync} onChange=${ev => saveOpt({ eg_austria_sync: ev.target.checked })} /> automatisch alle</label>
        <input type="number" aria-label="Abgleich alle Stunden" style="width:5em" min="6" value=${eco?.eg_austria_hours} onChange=${ev => saveOpt({ eg_austria_hours: Number(ev.target.value) || 24 })} /><span class="small">h</span>
        <label class="small row" style="gap:6px" title="Werte aus den Gutschriften und Rechnungen (PDF) übernehmen: genaue kWh, Zero-kWh, Preise, Gebühren und Belegnummern. Die PDFs landen unabhängig davon im Belegarchiv."><input type="checkbox" checked=${eco?.eg_austria_pdfs} onChange=${ev => saveOpt({ eg_austria_pdfs: ev.target.checked })} /> Werte aus den Belegen (PDF) übernehmen${eco?.eg_austria_pdfs && st.invoices ? ` · ${st.invoices} ausgewertet` : ""}${st.archived ? ` · ${st.archived} neu im <a href="#/economy-documents">Belegarchiv</a>` : ""}</label>
        <button class="ghost" disabled=${!!busy} onClick=${() => confirm("Zugang zum EG-Austria-Portal im EMS löschen? Die übernommenen Monatswerte bleiben.") && run("trennen", () => api("/api/economy/egaustria", { method: "DELETE" }))}>Verbindung löschen</button></div>`
    : html`<p class="small">Noch nicht verbunden.</p>`}
    <details open=${!st.connected} style="margin-top:8px"><summary class="small">${st.connected ? "Neu verbinden (z. B. wenn der Zugang abläuft)" : "Verbinden"}</summary>
      <div class="row" style="gap:8px;flex-wrap:wrap;align-items:flex-end;margin-top:6px">
        <label class="small" style="display:flex;flex-direction:column;gap:2px;flex:1;min-width:18em">Sitzungs-Cookie (portal.jwtToken) oder Zugangstoken (ecapi_…)
          <input type="password" autocomplete="off" aria-label="Cookie oder Token" value=${tok} onInput=${ev => setTok(ev.target.value)} placeholder="einfügen" /></label>
        <button class="primary" disabled=${!tok.trim() || !!busy} onClick=${connect}>${busy === "verbinden" ? "Verbinde …" : "Verbinden"}</button></div>
      <label class="small row" style="gap:6px;margin-top:6px"><input type="checkbox" checked=${create} onChange=${ev => setCreate(ev.target.checked)} /> Aus dem Cookie einen Zugangstoken (nur lesen, 1 Jahr gültig) erstellen – empfohlen, sonst muss das Cookie jeden Monat neu eingefügt werden</label>
      <button class="ghost small" onClick=${() => setHelp(!help)}>${help ? "Anleitung ausblenden" : "Wo finde ich das Cookie?"}</button>
      ${help && html`<ol class="small">
        <li>Am Computer im Browser unter portal.eg-austria.at anmelden (Anmeldelink kommt per E-Mail).</li>
        <li>Entwicklertools öffnen (F12) → <em>Application</em> (Firefox: <em>Web-Speicher</em>) → <em>Cookies</em> → portal.eg-austria.at.</li>
        <li>Den Wert von <code>portal.jwtToken</code> kopieren und hier einfügen.</li>
        <li>Mit „Zugangstoken erstellen“ schickt EG-Austria eine E-Mail „Neuer Access-Token erstellt“ – das ist erwartet.</li></ol>
        <p class="muted small">Das Cookie gibt vollen Zugriff auf das Portalkonto: nie weitergeben. Das EMS speichert nur den Zugangstoken bzw. das Cookie lokal in seiner Datenbank, zeigt ihn nie wieder an und liest nur. Die Schnittstelle ist nicht offiziell dokumentiert und kann sich ändern.</p>`}
    </details></div>`;
}

// eg.info (energiegemeinschaft.info): Anmeldung mit E-Mail/Passwort, Tageswerte und Rechnungs-PDFs automatisch
function EgInfoCard({ e, s, onSynced }) {
  const st = e?.eg_info || {};
  const [mail, setMail] = useState("");
  const [pw, setPw] = useState("");
  const [busy, setBusy] = useState("");
  const eco = s?.economy;
  const run = async (what, fn) => { setBusy(what); try { const r = await fn();
      if (r && r.ok === false) toast(r.error, true); else toast(what === "trennen" ? "Zugang gelöscht" : `eg.info abgeglichen – ${r?.changed ?? 0} Monate aktualisiert`);
      setPw(""); onSynced(); } catch (err) { toast(err.message, true); } finally { setBusy(""); } };
  const saveOpt = async (patch) => { try { await api("/api/settings/economy", { method: "PUT", body: { ...eco, ...patch } }); onSynced(); } catch (err) { toast(err.message, true); } };
  return html`<div class="card"><h2>eg.info (energiegemeinschaft.info)</h2>
    <p class="muted small">Für Gemeinschaften, die über die Plattform eg.info abrechnen: Das EMS meldet sich mit deinem Zugang an, holt die Tageswerte (an die Gemeinschaft geliefert, aus ihr bezogen) und lädt neue Rechnungen als PDF, um je Monat kWh, Preise und Beträge zu übernehmen. Monate von Hand oder aus einer selbst hochgeladenen PDF bleiben unverändert.</p>
    ${st.connected ? html`
      <p class="small ${st.ok === false ? "" : "muted"}" style=${st.ok === false ? "color:var(--critical-text)" : ""}>${st.ok === false ? `⚠ ${st.error}` : st.checked ? `✓ verbunden · zuletzt abgeglichen ${fmtTs(st.checked)} · ${st.invoices || 0} Rechnungen${st.archived ? ` (${st.archived} neu im Belegarchiv)` : ""}${st.communities?.length ? ` · ${st.communities.map(c => c.name).join(", ")}` : ""}` : "✓ verbunden"}</p>
      <div class="row" style="gap:8px;flex-wrap:wrap"><button disabled=${!!busy} onClick=${() => run("abgleichen", () => api("/api/economy/eginfo/sync", { method: "POST" }))}>${busy === "abgleichen" ? "Gleiche ab …" : "Jetzt abgleichen"}</button>
        <label class="small row" style="gap:6px"><input type="checkbox" checked=${eco?.eg_info_sync} onChange=${ev => saveOpt({ eg_info_sync: ev.target.checked })} /> automatisch alle</label>
        <input type="number" aria-label="eg.info Abgleich alle Stunden" style="width:5em" min="6" value=${eco?.eg_info_hours} onChange=${ev => saveOpt({ eg_info_hours: Number(ev.target.value) || 24 })} /><span class="small">h</span>
        <button class="ghost" disabled=${!!busy} onClick=${() => confirm("Zugang zu eg.info im EMS löschen? Die übernommenen Monatswerte bleiben.") && run("trennen", () => api("/api/economy/eginfo", { method: "DELETE" }))}>Zugang löschen</button></div>`
    : html`<p class="small">Noch nicht verbunden.</p>`}
    <details open=${!st.connected} style="margin-top:8px"><summary class="small">${st.connected ? "Zugang ändern (z. B. nach Passwortwechsel)" : "Verbinden"}</summary>
      <div class="row" style="gap:8px;flex-wrap:wrap;align-items:flex-end;margin-top:6px">
        <label class="small" style="display:flex;flex-direction:column;gap:2px">E-Mail<input type="email" autocomplete="off" aria-label="eg.info E-Mail" value=${mail} onInput=${ev => setMail(ev.target.value)} /></label>
        <label class="small" style="display:flex;flex-direction:column;gap:2px">Passwort<input type="password" autocomplete="new-password" aria-label="eg.info Passwort" value=${pw} onInput=${ev => setPw(ev.target.value)} /></label>
        <button class="primary" disabled=${!mail.trim() || !pw || !!busy} onClick=${() => run("verbinden", () => api("/api/economy/eginfo/connect", { method: "POST", body: { email: mail, password: pw } }))}>${busy === "verbinden" ? "Verbinde …" : "Verbinden"}</button></div>
      <p class="muted small">E-Mail und Passwort werden nur in der Datenbank dieses EMS gespeichert (für die automatische Anmeldung), nie angezeigt und nie geloggt – Datenbank-Backups daher nicht weitergeben. Das EMS liest nur. Zwei-Faktor-Anmeldung wird nicht unterstützt. Die Schnittstelle ist nicht offiziell dokumentiert und kann sich ändern.</p>
    </details></div>`;
}

// Aufteilung je Monat: gemessen = Gemeinschaften + Rest über den Tarif
function SplitTable({ e }) {
  const [all, setAll] = useState(false);
  const rows = (e.split || []).filter(r => r.communities.length);
  if (!(e.communities || []).length) return null;
  const names = e.communities.map(c => c.name);
  const cur = e.currency || "€";
  return html`<details class="card"><summary>Energiegemeinschaften – Aufteilung je Monat</summary>
    <div class="scroll"><table><thead><tr><th>Gemeinschaft</th><th>Art</th><th class="r">Einspeisung kWh</th><th class="r">Gutschrift</th><th class="r">Zero-Ertrag</th><th class="r">Bezug kWh</th><th class="r">Kosten</th><th class="r">davon Netzentgelt-Ersparnis</th><th class="r">Vorteil ggü. Tarif</th></tr></thead><tbody>
      ${e.communities.map(c => html`<tr><td>${c.name}</td><td class="small muted">${EG_KIND[c.kind] || c.kind}</td><td class="r">${nf1.format(c.export_kwh)}</td><td class="r">${money(c.received, cur)}</td><td class="r">${c.zero_income ? money(c.zero_income, cur) : c.zero_kwh ? html`<span class="muted small">${nf1.format(c.zero_kwh)} kWh, kein Tarif</span>` : "–"}</td><td class="r">${nf1.format(c.import_kwh)}</td><td class="r">${money(c.paid, cur)}</td><td class="r">${money(c.grid_saving, cur)}${c.grid_saving_auto ? html`<div class="muted small">automatisch</div>` : ""}</td><td class="r"><strong>${money(c.effect, cur)}</strong>${c.pending?.length ? html`<div class="muted small" title="noch keine Werte der Gemeinschaft – wird nachgerechnet">offen: ${c.pending.join(", ")}</div>` : ""}</td></tr>`)}
    </tbody></table></div>
    ${!rows.length ? html`<p class="muted small">Noch keine Monatswerte erfasst.</p>` : html`<div class="scroll"><table><thead><tr><th>Monat</th><th class="r">Einspeisung gemessen</th>${names.map(n => html`<th class="r">→ ${n}</th>`)}<th class="r">Rest über Tarif</th><th class="r">Bezug gemessen</th>${names.map(n => html`<th class="r">← ${n}</th>`)}<th class="r">Rest vom Lieferanten</th></tr></thead><tbody>
      ${rows.slice(0, all ? undefined : 12).map(r => { const by = Object.fromEntries(r.communities.map(c => [c.name, c]));
        return html`<tr><td>${monthName(r.month + "-01")}</td><td class="r">${nf1.format(r.export_kwh)}</td>${names.map(n => html`<td class="r">${by[n] ? nf1.format(by[n].export_kwh) : "–"}</td>`)}
          <td class="r" style=${r.export_rest_kwh < 0 ? "color:var(--critical-text)" : ""}>${nf1.format(r.export_rest_kwh)}</td>
          <td class="r">${nf1.format(r.import_kwh)}</td>${names.map(n => html`<td class="r">${by[n] ? nf1.format(by[n].import_kwh) : "–"}</td>`)}
          <td class="r" style=${r.import_rest_kwh < 0 ? "color:var(--critical-text)" : ""}>${nf1.format(r.import_rest_kwh)}</td></tr>`; })}
    </tbody></table></div>
    ${rows.length > 12 && html`<button class="ghost small" onClick=${() => setAll(!all)}>${all ? "Nur die letzten 12 Monate" : `Alle ${rows.length} Monate anzeigen`}</button>`}`}
    <p class="muted small">Alle Mengen in kWh. „Vorteil ggü. Tarif“ = Gutschrift der Gemeinschaft − was dieselben kWh über den Einspeisetarif gebracht hätten, plus beim Bezug der ersparte Lieferantenpreis (und Netzentgelt) − Kosten der Gemeinschaft. Ein negativer Rest heißt: laut Abrechnung mehr als gemessen.</p></details>`;
}

// Verschenkte Energie (Zero): Aufstellung je Gemeinschaft und Monat für die Weiterverrechnung an den Empfänger
function printZero(rep, t, cur) {
  const w = window.open("", "_blank");
  if (!w) { toast("Popup blockiert – bitte für diese Seite erlauben", true); return; }
  const d = w.document, el = (tag, text, attrs = {}) => { const x = d.createElement(tag); if (text != null) x.textContent = text; Object.assign(x.style, attrs); return x; };
  d.title = `Zero ${t.community} ${rep.year || ""}`;
  const b = d.body; Object.assign(b.style, { font: "13px system-ui, sans-serif", margin: "32px", color: "#111" });
  b.append(el("h2", "Aufstellung verschenkte Energie (Zero-Tarif)"));
  b.append(el("p", `Energiegemeinschaft: ${t.community}`), el("p", `Empfänger: ${t.recipient || "—"}`), el("p", `Zeitraum: ${rep.year || "gesamt"}`));
  const tb = el("table", null, { borderCollapse: "collapse", width: "100%", marginTop: "12px" });
  const row = (cells, head = false) => { const tr = d.createElement("tr"); cells.forEach((c, i) => tr.append(el(head ? "th" : "td", c, { border: "1px solid #999", padding: "4px 6px", textAlign: i >= 1 && i <= 3 ? "right" : "left" }))); tb.append(tr); };
  row(["Monat", "kWh", "Preis ct/kWh", "Betrag", "Grundlage", "Bezahlt"], true);
  rep.rows.filter(r => r.community === t.community).forEach(r => row([monthName(r.month + "-01"), nf3.format(r.kwh), r.ct != null ? nf2.format(r.ct) : "—", money(r.amount, cur), r.basis === "Beleg" ? `lt. Abrechnung ${r.refs.join(", ")}` : "geschätzt", r.paid ? fmtDate(r.paid) : "offen"]));
  row(["Summe", nf3.format(t.kwh), "", money(t.amount, cur), "", t.open_amount > 0 ? `offen ${money(t.open_amount, cur)}` : "alles bezahlt"], true);
  b.append(tb);
  b.append(el("p", "Mengen laut Abrechnung der Energiegemeinschaft (Zeile „Zero“). Beträge ohne Umsatzsteuer.", { marginTop: "14px", color: "#444" }));
  if (t.estimated) b.append(el("p", `${t.estimated} Monat(e) noch ohne Abrechnung – Menge geschätzt.`, { color: "#a40" }));
  if (t.unpriced) b.append(el("p", `${t.unpriced} Monat(e) ohne Zero-Tarif – nicht verrechnet.`, { color: "#a40" }));
  setTimeout(() => w.print(), 300);
}

function ZeroCard({ s, cur = "€", admin = false }) {
  const [year, setYear] = useState(String(new Date().getFullYear()));
  const [rep, reload] = usePoll(() => api(`/api/economy/zero${year ? `?year=${year}` : ""}`), 0, [year]);
  useEffect(() => { reload(); }, [s]);
  useEffect(() => { if (rep && year && rep.years.length && !rep.years.includes(Number(year))) setYear(String(rep.years[0])); }, [rep]);
  // Abhaken ohne Datum = heutiges Datum; ein eingetragenes Datum markiert den Monat als bezahlt bzw. ändert das Datum
  const setPaid = async (r, on, date = null) => {
    if (!on && !confirm(`${monthName(r.month + "-01")} (${r.community}) wieder als offen markieren?`)) return;
    try { await api("/api/economy/zero/paid", { method: "PUT", body: { community: r.community, month: r.month, paid: on, ...(date ? { date } : {}) } }); reload(); }
    catch (e) { toast(e.message, true); }
  };
  if (!rep || (!rep.rows.length && !rep.years.length)) return null;
  return html`<div class="card"><h2>Verschenkte Energie (Zero) – Weiterverrechnung</h2>
    <p class="muted small">Zero-kWh je Gemeinschaft und Monat, maßgeblich laut Abrechnung (PDF-Zeile „Zero“); fehlt die Abrechnung noch, ist die Menge aus der Gutschrift geschätzt. Betrag = kWh × Zero-Tarif des Monats, ohne Umsatzsteuer. Zero-Tarife und Empfänger werden bei der jeweiligen Energiegemeinschaft eingetragen (Karte „Gemeinschaften, Preise und Monatswerte“).</p>
    <div class="row" style="gap:8px;margin-bottom:8px;flex-wrap:wrap"><label class="small">Jahr <select aria-label="Zero Jahr" value=${year} onChange=${e => setYear(e.target.value)}>${rep.years.map(y => html`<option value=${y}>${y}</option>`)}<option value="">alle</option></select></label>
      <span style="flex:1"></span><button onClick=${() => { const u = `/api/economy/zero?format=csv${year ? `&year=${year}` : ""}`; if (standalone) window.open(u, "_blank"); else location.href = u; }}>CSV für Excel</button></div>
    ${rep.totals.map(t => html`<div style="margin:10px 0 4px"><strong>${t.community}</strong>
      <span class="muted small"> · Empfänger: ${t.recipient || "nicht eingetragen"} · ${t.prices.length ? t.prices.map(p => `${nf2.format(p.ct)} ct ab ${fmtDate(p.from_date)}${p.to_date ? ` bis ${fmtDate(p.to_date)}` : ""}`).join(", ") : "kein Zero-Tarif"}</span>
      <button class="ghost small" onClick=${() => printZero(rep, t, cur)}>Aufstellung drucken</button></div>
      ${t.unpriced > 0 && html`<div class="alert warn small">${t.unpriced} Monat(e) ohne Zero-Tarif – dort wird nichts verrechnet. Zero-Tarif mit passendem Zeitraum bei „${t.community}“ eintragen.</div>`}
      <div class="scroll"><table><thead><tr><th>Monat</th><th class="r">Zero kWh</th><th class="r">Anteil an Einspeisung</th><th class="r">Zero-Tarif</th><th class="r">Betrag</th><th class="r">entgangene Vergütung</th><th>Grundlage</th><th>Bezahlt</th></tr></thead><tbody>
        ${rep.rows.filter(r => r.community === t.community).map(r => html`<tr><td>${monthName(r.month + "-01")}</td><td class="r">${nf3.format(r.kwh)}</td><td class="r">${r.share_pct != null ? `${nf1.format(r.share_pct)} %` : "–"}</td>
          <td class="r">${r.ct != null ? `${nf2.format(r.ct)} ct` : html`<span class="muted">—</span>`}</td><td class="r">${money(r.amount, cur)}</td><td class="r">${money(r.lost, cur)}</td>
          <td class="small">${r.basis === "Beleg" ? html`<span class="badge"><i class="dot good"></i>lt. Beleg</span> ${r.refs.join(", ")}` : html`<span class="badge"><i class="dot warn"></i>geschätzt</span>`}</td>
          <td class="small"><div class="row" style="gap:6px;flex-wrap:nowrap"><input type="checkbox" aria-label=${`${monthName(r.month + "-01")} bezahlt`} checked=${!!r.paid} disabled=${!admin} onChange=${e => setPaid(r, e.target.checked)} />
            ${admin ? html`<input type="date" style="width:auto" aria-label=${`${monthName(r.month + "-01")} bezahlt am`} title="Zahlungsdatum – leer lassen: Datum des Abhakens" value=${r.paid || ""}
                onChange=${e => e.target.value && e.target.value !== r.paid && setPaid(r, true, e.target.value)} />${!r.paid && html`<span class="muted">offen</span>`}`
              : html`<span>${r.paid ? fmtDate(r.paid) : html`<span class="muted">offen</span>`}</span>`}</div></td></tr>`)}
        <tr><th>Summe</th><th class="r">${nf3.format(t.kwh)}</th><th class="r">${t.share_pct != null ? `${nf1.format(t.share_pct)} %` : "–"}</th><th></th><th class="r">${money(t.amount, cur)}</th><th class="r">${money(t.lost, cur)}</th><th></th>
          <th class="small">${t.open_amount > 0 ? `offen ${money(t.open_amount, cur)}` : t.amount > 0 ? "alles bezahlt" : ""}</th></tr>
      </tbody></table></div>`)}
    ${rep.totals.length === 0 && html`<p class="muted small">Im gewählten Jahr keine verschenkte Energie.</p>`}</div>`;
}

// Wirtschaftlichkeit: Unterpunkte wie bei der Regelung (Übersicht, Investitionen, Tarife, Einspeisevergütung, Gemeinschaften)
const ECO_TABS = [["economy", "Übersicht", false], ["economy-invest", "Investitionen", true], ["economy-tariffs", "Strompreise & Tarife", true],
  ["economy-feedin", "Einspeisevergütung", true], ["economy-communities", "Energiegemeinschaften", false], ["economy-costs", "Kostenstellen", false], ["economy-gridfees", "Netzentgelte", false], ["economy-documents", "Belege", true]];
const EcoTabs = ({ active }) => html`<${SubTabs} tabs=${ECO_TABS} active=${active} label="Wirtschaftlichkeit" />`;
function useEconomy(user, withCalc = true) {
  const admin = user.role === "admin";
  const [e, reload] = usePoll(() => withCalc ? api("/api/economy") : Promise.resolve(null), withCalc ? 300000 : 0);
  const [s, reloadS] = usePoll(() => api("/api/settings"), 0);
  return { admin, e, reload, s, cur: e?.currency || "€", onSaved: () => { reloadS(); reload(); } };
}
// eine Einstellungskarte je Unterpunkt (alle speichern den Abschnitt „economy“, es ist immer nur eine sichtbar)
const EcoSettings = ({ s, onSaved, ...p }) => html`<div>${!s ? html`<p class="muted">Lade …</p>` :
  html`<${SettingsCard} section="economy" data=${s.economy} onSaved=${onSaved} confirmSave=${tariffChanges} ...${p} />`}</div>`;

function Economy({ user }) {
  const { admin, e, s } = useEconomy(user);
  const chart = useMemo(() => {
    if (!e?.configured) return [];
    const past = e.months.filter(m => !m.future), fut = e.months.filter((m, i) => m.future || i === past.length - 1);
    return [
      { key: "inv", label: "Investition (kumuliert)", color: cssVar("--s8"), t: e.months.map(m => m.ts), v: e.months.map(m => m.cum_invest) },
      { key: "ret", label: "Rückfluss gemessen", color: cssVar("--s3"), t: past.map(m => m.ts), v: past.map(m => m.cum_return) },
      { key: "prog", label: "Rückfluss Prognose", color: cssVar("--s3"), dash: [6, 5], t: fut.map(m => m.ts), v: fut.map(m => m.cum_return) },
    ];
  }, [e]);
  const cur = e?.currency || "€";
  return html`<h1>Wirtschaftlichkeit</h1><${EcoTabs} active="economy" />
    ${!e ? html`<p class="muted">Lade …</p>` : !e.configured ? html`<div class="card"><p>Noch keine Investitionen erfasst. ${admin ? html`Unter <a href="#/economy-invest">Investitionen</a> die Kosten der Anlage eintragen – Amortisation und Rendite werden dann aus den gemessenen Ersparnissen berechnet.` : "Ein Administrator kann die Investitionen eintragen."}</p></div>` : html`
    ${e.as_of && html`<p class="muted small">Berechnet: ${fmtTs(e.as_of)}</p>`}
    <div class="tiles">
      <div class="tile"><div class="label">Investition</div><div class="value">${eur0(e.invest_total, cur)}</div><div class="sub">${e.invest_until_now !== e.invest_total ? `bis heute ${money(e.invest_until_now, cur)}, Rest geplant` : "nach Abzug der Förderungen"}</div></div>
      <div class="tile"><div class="label">Rückfluss bis heute</div><div class="value">${eur0(e.returned, cur)}</div><div class="sub">${e.amortized_pct != null ? `${nf1.format(e.amortized_pct)} % amortisiert` : ""}</div>
        ${e.amortized_pct != null && html`<div class="meter" role="meter" aria-valuenow=${e.amortized_pct} aria-valuemin="0" aria-valuemax="100" aria-label="Anteil amortisiert"><div style=${`width:${Math.max(0, Math.min(100, e.amortized_pct))}%`}></div></div>`}</div>
      ${e.feed_in && html`<div class="tile"><div class="label">Einspeiseerträge bis heute</div><div class="value">${eur0(e.feed_in.total, cur)}</div><div class="sub">${nf0.format(e.feed_in.kwh)} kWh eingespeist${e.feed_in.avg_ct != null ? ` · Ø ${nf2.format(e.feed_in.avg_ct)} ct/kWh` : ""}${e.feed_in.communities ? ` · davon Gemeinschaften ${money(e.feed_in.communities, cur)}` : ""}</div></div>`}
      <div class="tile"><div class="label">Amortisation</div><div class="value">${e.payback ? fmtDate(e.payback.date) : "nicht im Zeitraum"}</div><div class="sub">${e.payback ? `${e.payback.reached ? "erreicht – " : ""}nach ${nf1.format(e.payback.years)} Jahren ab ${fmtDate(e.first)}` : `innerhalb von ${s?.economy?.lifetime_years ?? ""} Jahren nicht erreicht`}</div></div>
      <div class="tile"><div class="label">Vorteil je Jahr</div><div class="value">${eur0(e.annual_benefit, cur)}</div><div class="sub">${e.annual_basis || "keine Prognose"}${e.annual_net != null ? ` · nach laufenden Kosten ${money(e.annual_net, cur)}` : ""}</div></div>
      <div class="tile"><div class="label">Rendite p. a.</div><div class="value">${e.roi_pct != null ? `${nf1.format(e.roi_pct)} %` : "–"}</div><div class="sub">Jahresvorteil ÷ Investition${e.irr_pct != null ? ` · interner Zinsfuß ${nf1.format(e.irr_pct)} %` : ""}</div></div>
      <div class="tile"><div class="label">Ergebnis am Ende</div><div class="value">${eur0(e.profit_end, cur)}</div><div class="sub">bis ${fmtDate(e.end)} (Vorteil − Kosten − Investition)</div></div>
      ${e.cost_centers?.length > 0 && html`<div class="tile"><div class="label">Kostenstellen bis heute</div><div class="value">${eur0(e.cost_centers.reduce((a, c) => a + c.total_eur, 0), cur)}</div><div class="sub">${e.cost_centers.map(c => `${c.name} ${nf0.format(c.kwh)} kWh`).join(" · ")} – zählt nicht als Ersparnis zum Strompreis, <a href="#/economy-costs">Details</a></div></div>`}
    </div>
    <p class="muted small">Stromtarif aktuell ${(() => { const t = e.tariffs, ip = t.import_parts;
      if (!ip) return `${nf2.format(t.import_now)} ct/kWh (${t.import_source})`;
      const tip = `Netzentgelte und Abgaben je kWh brutto laut Wirtschaftlichkeit → Netzentgelte: Netznutzung ${nf2.format(ip.use)} ct${ip.low ? " (Niedertarif)" : ""} + Netzverlust ${nf2.format(ip.loss)} ct + Abgaben ${nf2.format(ip.levies)} ct, inkl. ${nf0.format(ip.vat_pct)} % USt.`
        + (ip.mode === "auto" ? " Sie werden zum Tarifpreis addiert." : " Der Tarif gilt als Gesamtpreis, der Energiepreis ist der Rest.");
      return html`<strong>${nf2.format(t.import_now)} ct/kWh</strong> = Energiepreis ${nf2.format(ip.energy)} ct + <span title=${tip} style="text-decoration:underline dotted;cursor:help">Netzentgelte & Abgaben ${nf2.format(ip.grid)} ct</span> (Netznutzung ${nf2.format(ip.use)} · Netzverlust ${nf2.format(ip.loss)} · Abgaben ${nf2.format(ip.levies)}, brutto; ${t.import_source}${ip.mode === "assumed" ? ", Tarif als Gesamtpreis angenommen" : ""})`; })()} · Einspeisetarif ${nf2.format(e.tariffs.export_now)} ct/kWh (${e.tariffs.export_source})${e.communities?.length ? ` · ${e.communities.length} Energiegemeinschaft${e.communities.length > 1 ? "en" : ""}` : ""}</p>
    <${Notices} user=${user} items=${e.hints.map(h => ({ key: `economy:${h.replace(/seit \d+ Tagen/, "seit … Tagen")}`.slice(0, 300), level: "warn", title: "Hinweis zur Wirtschaftlichkeit", text: h }))} />
    <div class="card"><h2>Amortisationsverlauf</h2><${LineChart} series=${chart} unit="€" height=${280} />
      <p class="muted small">Die Anlage ist amortisiert, wo der Rückfluss (Vorteil − laufende Kosten) die Investitionslinie kreuzt. Erweiterungen erhöhen die Investitionslinie zu ihrem Datum.</p></div>
    ${e.grid_fees?.length > 0 && (() => { const last = e.grid_fees.slice(-6), t = (k) => last.reduce((a, m) => a + (k(m) || 0), 0);
      return html`<div class="card"><h2>Netzentgelte – letzte ${last.length} Monate</h2>
      <${GridFeeChart} months=${last} height=${200} />
      <div class="scroll"><table><thead><tr><th>Monat</th><th class="r">höchste ¼ h</th><th class="r">Netzentgelt</th><th class="r">ohne PV/Speicher</th><th class="r">Ersparnis</th><th class="r" title="Teil der Ersparnis, der nicht schon über den Bezugspreis im Vorteil steckt">zusätzlich im Vorteil</th></tr></thead><tbody>
      ${[...last].reverse().map(m => html`<tr><td>${monthLabel(m.month)}</td><td class="r">${m.with.peak_kw == null ? "–" : `${nf2.format(m.with.peak_kw)} kW`}</td><td class="r">${money(m.with.total_eur, cur)}</td><td class="r">${money(m.without.total_eur, cur)}</td><td class="r">${money(m.saving_eur, cur)}</td><td class="r">${money(m.saving_extra_eur, cur)}</td></tr>`)}
      <tr><th>Summe</th><td></td><th class="r">${money(t(m => m.with.total_eur), cur)}</th><th class="r">${money(t(m => m.without.total_eur), cur)}</th><th class="r">${money(t(m => m.saving_eur), cur)}</th><th class="r">${money(t(m => m.saving_extra_eur), cur)}</th></tr>
    </tbody></table></div><p class="muted small">Ersparnis bei den Netzentgelten durch PV, Speicher und Peak Shaving.
      ${last.some(m => m.included) ? html`Die Netzentgelte je kWh stecken im Bezugspreis – was weniger bezogen wird, ist daher schon im „Vorteil durch PV + Speicher“ enthalten und wird nicht doppelt gezählt. Zusätzlich zählt nur der Leistungsanteil${last.every(m => m.with.billed_kw == null) ? " – der ist derzeit eine feste Pauschale (gleich mit und ohne Anlage), deshalb 0 €. Mit der gemessenen Leistung (neues Netzentgeltsystem) zählt hier eine niedrigere Spitzenleistung" : ""}.` : "„Zusätzlich im Vorteil“ ist der Teil, der nicht schon über den Bezugspreis oder die Energiegemeinschaft zählt."}
      <a href="#/economy-gridfees">Alle Monate mit Aufschlüsselung und Fixgebühren →</a></p></div>`; })()}
    <details class="card"><summary>Tabelle je Jahr</summary><div class="scroll"><table><thead><tr><th>Jahr</th><th class="r">Investition</th><th class="r">Vorteil gemessen</th><th class="r">Vorteil Prognose</th><th class="r">Lauf. Kosten</th><th class="r">Saldo kumuliert</th></tr></thead><tbody>
      ${e.years.map(y => html`<tr><td>${y.year}${y.future ? html` <span class="muted small">Prognose</span>` : ""}</td><td class="r">${y.invest ? money(y.invest, cur) : "–"}</td><td class="r">${y.benefit ? money(y.benefit, cur) : "–"}</td><td class="r">${y.projected ? money(y.projected, cur) : "–"}</td><td class="r">${y.costs ? money(y.costs, cur) : "–"}</td>
        <td class="r" style=${y.cum >= 0 ? "color:var(--good-text)" : ""}>${money(y.cum, cur)}</td></tr>`)}
    </tbody></table></div></details>`}
    <div class="card"><h2>So wird gerechnet</h2><p class="small">Vorteil = was der Verbrauch ohne Anlage gekostet hätte − tatsächliche Stromkosten (Bezug − Einspeiseerlös). Bewertet wird mit den Tarifen unter <a href="#/economy-tariffs">Tarife</a> – je Zeitraum der jeweils gültige; ohne eigenen Stromtarif gelten die Preise unter „Strompreise“, der Einspeisetarif kommt immer von hier. Was laut Abrechnung an eine bzw. aus einer Energiegemeinschaft floss, zählt mit deren Preisen, der Rest über den Tarif.
        Bis heute zählen die Messwerte, danach der Vorteil der letzten 365 Tage (oder der eingetragene Erwartungswert), optional mit jährlicher Strompreisänderung.</p>
        <p class="small">Verbrauch von Geräten in <a href="#/economy-costs">Kostenstellen</a> (z. B. Heizstab) zählt nicht als Ersparnis zum Strompreis und bringt die Amortisation nicht voran.</p>
        <p class="small">Wird die Anlage erweitert, einfach eine weitere Investition mit Datum eintragen: Die Investitionslinie steigt ab diesem Datum, der zusätzliche Vorteil kommt über die Messwerte dazu. Bis ein Jahr Messdaten mit der Erweiterung vorliegt, kann der erwartete Jahresvorteil die Prognose verbessern.</p></div>`;
}


function EconomyInvest({ user }) {
  const { admin, s, onSaved } = useEconomy(user, false);
  return html`<h1>Investitionen</h1><${EcoTabs} active="economy-invest" />
    <${EcoSettings} s=${s} onSaved=${onSaved} rows=${true} top=${(d, setD) => html`<${InvestEditor} list=${d.investments} saved=${s?.economy?.investments} onChange=${l => setD({ ...d, investments: l })} />`} fieldsTitle="Laufende Kosten und Annahmen" />`;
}

function EconomyTariffs({ user }) {
  const { admin, s, onSaved } = useEconomy(user, false);
  return html`<h1>Strompreise & Tarife</h1><${EcoTabs} active="economy-tariffs" />
    <p class="muted small"><strong>Strompreise</strong> sind die laufenden Preise für Energie-Seite und Regelung. <strong>Tarife</strong> gelten für einen Zeitraum und nur für die Wirtschaftlichkeit; ohne eigenen Stromtarif zählen dort die Strompreise. Netzentgelte und Abgaben stehen unter <a href="#/economy-gridfees">Netzentgelte</a>.</p>
    <${CurrentPrices} s=${s} onSaved=${onSaved} />
    <${EcoSettings} s=${s} onSaved=${onSaved} rows=${true} title="Tarife je Zeitraum (Wirtschaftlichkeit)" fields=${[]} extra=${(d, setD) => html`
      <h3>Einspeisetarife</h3>
      <p class="muted small">Eigene Angabe nur für die Wirtschaftlichkeit – wird nicht aus „Strompreise“ oben übernommen. Mehrere Tarife mit Zeitraum lassen sich mischen, z. B. 4 Monate OeMAG, 2 Monate Börse, 1 Monat Fixpreis. Die Werte je Monat, OeMAG-Gutschriften und tatsächlich ausbezahlte Beträge stehen unter <a href="#/economy-feedin">Einspeisevergütung</a>.</p>
      <${PlanEditor} dir="export" saved=${s?.economy?.export_tariffs} list=${d.export_tariffs || []} onChange=${l => setD({ ...d, export_tariffs: l })} />
      <h3 style="margin-top:16px">Stromtarife (Bezug)</h3>
      <p class="muted small">Preis je kWh brutto inkl. Netzkosten und Abgaben. Für Zeiten ohne eigenen Tarif gelten die Strompreise oben.</p>
      <${PlanEditor} dir="import" saved=${s?.economy?.import_tariffs} list=${d.import_tariffs || []} onChange=${l => setD({ ...d, import_tariffs: l })} />`} />
    <${LoadProfileCard} />`;
}

// Lastprofil (Viertelstunden, 1 Jahr) für den Tarifkalkulator der E-Control
function LoadProfileCard() {
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const yearAfter = (a) => { const d = new Date(`${a}T00:00`); d.setFullYear(d.getFullYear() + 1); d.setDate(d.getDate() - 1); return iso(d); };
  const y = new Date(); y.setDate(y.getDate() - 1);
  const last12 = (() => { const d = new Date(y); d.setFullYear(d.getFullYear() - 1); d.setDate(d.getDate() + 1); return iso(d); })();
  const [kind, setKind] = useStored("ems-lp-kind", "import");
  const [start, setStart] = useState(last12);
  const end = yearAfter(start);
  const [st, setSt] = useState(null);
  const [err, setErr] = useState(null);
  const q = `start=${start}&end=${end}&kind=${kind}`;
  useEffect(() => { let off = false; setSt(null); setErr(null);
    api(`/api/economy/loadprofile?${q}&info=1`).then(r => !off && setSt(r)).catch(e => !off && setErr(e.message));
    return () => { off = true; }; }, [q]);
  const yNow = new Date().getFullYear();
  const dd = (x) => x.split("-").reverse().join(".");
  const pct = (n) => st && st.quarters ? nf1.format(100 * n / st.quarters) : "0";
  const chip = (on, label, click) => html`<button class=${on ? "small primary" : "small"} aria-pressed=${on} onClick=${click}>${label}</button>`;
  return html`<div class="card"><h2>Lastprofil für den Tarifkalkulator</h2>
    <p class="muted small" style="margin-top:0">Ein Jahr Viertelstundenwerte als CSV im Format der E-Control – im <a href="https://www.e-control.at/tarifkalkulator-und-smart-meter" target="_blank" rel="noopener">Tarifkalkulator</a> beim Vergleich mit Smart-Meter-Produkten hochladen, dann werden auch zeitvariable Tarife (z. B. Börsen- oder Nachttarife) mit dem eigenen Verbrauchsverlauf gerechnet.</p>
    <div class="row" style="gap:8px;flex-wrap:wrap;align-items:end">
      <label>Werte <select style="width:auto" value=${kind} onChange=${e => setKind(e.target.value)}>
        <option value="import">Netzbezug (mit PV und Speicher)</option><option value="home">Verbrauch ohne PV und Speicher</option></select></label>
      <label>von <input type="date" style="width:auto" value=${start} max=${last12} onChange=${e => e.target.value && setStart(e.target.value)} /></label>
      <span class="muted" style="padding-bottom:8px">bis ${dd(end)}</span></div>
    <div class="row" style="gap:6px;flex-wrap:wrap;margin:8px 0">${chip(start === last12, "letzte 12 Monate", () => setStart(last12))}
      ${[yNow - 1, yNow - 2, yNow - 3].map(yy => chip(start === `${yy}-01-01`, String(yy), () => setStart(`${yy}-01-01`)))}</div>
    ${err ? html`<div class="alert warn">${err}</div>` : !st ? html`<p class="muted">Prüfe Daten …</p>` : html`
      <p class="small">${st.name}: <strong>${nf0.format(st.kwh)} kWh</strong> in ${st.days} Tagen · ${pct(st.measured)} % Viertelstunden gemessen${st.from_hours ? ` · ${pct(st.from_hours)} % aus Stundenwerten aufgeteilt` : ""}${st.missing ? ` · ${pct(st.missing)} % ohne Daten (0 kWh)` : ""}</p>
      ${st.missing / st.quarters > 0.01 && html`<div class="alert warn">Für ${pct(st.missing)} % der Viertelstunden gibt es keine Werte – dort steht 0 kWh, der Vergleich fällt entsprechend zu günstig aus. Fehlende Zeiträume lassen sich unter <a href="#/energy-import">Energie → Datenimport</a> nachtragen (z. B. Smart-Meter-Export des Netzbetreibers).</div>`}
      <a class="btn primary" href=${`/api/economy/loadprofile?${q}`} download>Lastprofil herunterladen (CSV)</a>`}
    <p class="muted small">Ende jeder Viertelstunde in Ortszeit mit Zeitumstellung, Werte in kWh mit Dezimalkomma, 355–375 Tage wie von der E-Control verlangt. „Verbrauch ohne PV und Speicher“ zeigt, was ein Tarif ohne Anlage kosten würde; für den Wechsel des Stromlieferanten zählt der Netzbezug.</p></div>`;
}

function EconomyFeedIn({ user }) {
  const { admin, e, reload, s, onSaved } = useEconomy(user);
  return html`<h1>Einspeisevergütung</h1><${EcoTabs} active="economy-feedin" />
    <${EcoSettings} s=${s} onSaved=${onSaved} title="Online-Abruf der Einspeisetarife" fields=${[]}
      extra=${(d, setD) => html`<${FeedInOnline} d=${d} setD=${setD} e=${e} reload=${reload} />`} />
    ${admin && html`<div class="card"><${OemagStatements} reload=${reload} /></div>`}
    <${ExportMonths} e=${e} onSaved=${onSaved} />`;
}

function EconomyCommunities({ user }) {
  const { admin, e, s, cur, onSaved } = useEconomy(user);
  return html`<h1>Energiegemeinschaften</h1><${EcoTabs} active="economy-communities" />
    ${e && html`<${SplitTable} e=${e} />`}
    ${admin && html`<${EcoSettings} s=${s} onSaved=${onSaved} rows=${true} title="Gemeinschaften, Preise und Monatswerte" fields=${[]}
      extra=${(d, setD) => html`<${CommunityEditor} list=${d.communities || []} saved=${s?.economy?.communities} onChange=${l => setD({ ...d, communities: l })} />`} />`}
    ${admin && s && e && html`<div class="grid g2"><${EgAustriaCard} e=${e} s=${s} onSynced=${onSaved} /><${EgInfoCard} e=${e} s=${s} onSynced=${onSaved} /></div>`}
    <${ZeroCard} s=${s} cur=${cur} admin=${admin} />
    ${!admin && e && !(e.communities || []).length && html`<div class="card"><p class="muted">Keine Energiegemeinschaft eingetragen.</p></div>`}`;
}

// Kostenstellen: Verbrauch einzelner Geräte aus dem Vorteil der Anlage herausnehmen und getrennt ausweisen
function CostCenterEditor({ list, devices, saved, onChange }) {
  const rl = useRowLock(saved);
  const upd = (i, p) => onChange(list.map((x, j) => j === i ? { ...x, ...p } : x));
  const owner = (sid, i) => list.find((c, j) => j !== i && c.devices.includes(sid));
  const top = "vertical-align:top;align-self:start";
  const known = new Set(devices.map(d => d.series_id));
  return html`<div class="scroll"><table><thead><tr><th>Name</th><th>Geräte</th><th>Gutschrift</th><th></th></tr></thead><tbody>
      ${list.map((c, i) => html`<tr ...${lockAttrs(rl.locked(c, i))}>
        <td style=${top}><input aria-label="Name der Kostenstelle" value=${c.name} maxlength="60" placeholder="z. B. Heizung" onInput=${e => upd(i, { name: e.target.value })} /></td>
        <td>${[...devices, ...c.devices.filter(x => !known.has(x)).map(x => ({ series_id: x, name: x, deleted: true, kwh: 0 }))].map(d => { const o = owner(d.series_id, i);
          return html`<label class="check small" title=${o ? `gehört schon zu „${o.name}“` : ""}><input type="checkbox" checked=${c.devices.includes(d.series_id)} disabled=${!!o} onChange=${e => upd(i, { devices: e.target.checked ? [...c.devices, d.series_id] : c.devices.filter(x => x !== d.series_id) })} />
            <span>${d.name}${d.deleted ? " (gelöscht)" : ""} <span class="muted">${d.kwh ? `${nf0.format(d.kwh)} kWh seit ${fmtDate(new Date(d.since * 1000).toISOString().slice(0, 10))}` : "noch kein Verbrauch"}${o ? ` · ${o.name}` : ""}</span></span></label>`; })}
          ${!devices.length && html`<span class="muted small">Noch kein Verbraucher unter <a href="#/devices">Geräte</a> angelegt.</span>`}</td>
        <td style=${top}><label class="check small"><input type="checkbox" checked=${!!c.credit} onChange=${e => upd(i, { credit: e.target.checked })} /><span>PV-Anteil der Anlage zum Einspeisetarif gutschreiben</span></label></td>
        <td class="r" style="white-space:nowrap;vertical-align:top"><${RowLockBtn} rl=${rl} row=${c} i=${i} /><button class="ghost small" title="Kostenstelle löschen" onClick=${() => { if (confirm(`Kostenstelle „${c.name}“ löschen? Der Verbrauch ihrer Geräte zählt dann wieder als Ersparnis. Wirksam erst nach „Speichern“.`)) { rl.reset(); onChange(list.filter((_, j) => j !== i)); } }}>✕</button></td></tr>`)}
    </tbody></table></div>
    <div class="row" style="margin:8px 0"><button onClick=${() => onChange([...list, { name: list.length ? "" : "Heizung", devices: [], credit: true }])}>+ Kostenstelle</button></div>
    <p class="muted small">Mit Gutschrift (Standard) zählt der PV-Anteil im Vorteil der Anlage so, als hätte sie ihn zum Einspeisetarif verkauft. Ohne Gutschrift zählt er gar nicht. Die Kosten der Kostenstelle sind in beiden Fällen gleich.</p>`;
}

function CostCenterCard({ c, cur }) {
  const now = String(new Date().getFullYear());
  const [year, setYear] = useState(now);                      // immer mit dem laufenden Jahr beginnen
  const years = [...new Set([now, ...c.months.map(m => m.month.slice(0, 4))])].sort().reverse();
  const ms = c.months.filter(m => !year || m.month.startsWith(year));
  const t = (k) => ms.reduce((a, m) => a + m[k], 0);
  const kwh = (v) => `${nf1.format(v)} kWh`;
  return html`<div class="card"><div class="row" style="justify-content:space-between;gap:8px;flex-wrap:wrap"><h2 style="margin:0">${c.name}</h2>
      ${c.months.length > 0 && html`<label>Zeitraum <select style="width:auto" value=${year} onChange=${e => setYear(e.target.value)}><option value="">alle Monate</option>${years.map(y => html`<option value=${y}>${y}</option>`)}</select></label>`}</div>
    <p class="muted small">${c.devices.length ? c.devices.map(d => `${d.name}: ${kwh(year ? d.years?.[year] || 0 : d.kwh)}`).join(" · ") : "Noch kein Gerät zugeordnet."}</p>
    ${c.months.length > 0 && !ms.length ? html`<p class="muted">Kein Verbrauch im Jahr ${year}.</p>` : !ms.length ? html`<p class="muted">Noch kein Verbrauch seit der ersten Investition. Ältere Werte (z. B. Zählerstände aus Loxone) unter <a href="#/energy-import">Energie → Datenimport</a> dem Gerät zuordnen.</p>` : html`
    <div class="tiles" style="margin:10px 0">
      <div class="tile"><div class="label">Kosten</div><div class="value">${money(t("total_eur"), cur)}</div><div class="sub">${kwh(t("kwh"))}</div></div>
      <div class="tile"><div class="label">aus PV</div><div class="value">${money(t("pv_eur"), cur)}</div><div class="sub">${kwh(t("pv_kwh"))} zum Einspeisetarif</div></div>
      <div class="tile"><div class="label">aus dem Netz</div><div class="value">${money(t("grid_eur"), cur)}</div><div class="sub">${kwh(t("grid_kwh"))} zum Bezugspreis</div></div>
      <div class="tile"><div class="label">Änderung am Vorteil <${InfoTip} label="Erklärung: Änderung am Vorteil" text=${`Keine zusätzlichen Kosten, sondern eine Korrektur in der Amortisation. Ohne Kostenstelle zählt jede selbst verbrauchte kWh als Ersparnis zum vollen Bezugspreis. ${c.credit ? "Mit Kostenstelle zählt der PV-Anteil nur zum Einspeisetarif. Die Änderung ist PV-Anteil × (Einspeisetarif − Bezugspreis)." : "Mit Kostenstelle zählt der PV-Anteil gar nicht. Die Änderung ist PV-Anteil × Bezugspreis, abgezogen."}`} /></div><div class="value">${money(t("effect_eur"), cur)}</div><div class="sub">${c.credit ? "PV-Anteil zählt nur zum Einspeisetarif" : "PV-Anteil zählt nicht als Ersparnis"}</div></div>
    </div>
    <div class="scroll"><table style="white-space:nowrap"><thead><tr><th>Monat</th><th class="r">Verbrauch</th><th class="r">aus PV</th><th class="r">Einspeisetarif</th><th class="r">Kosten PV</th><th class="r">aus dem Netz</th><th class="r">Kosten Netz</th><th class="r">Kosten gesamt</th></tr></thead><tbody>
      ${ms.map(m => html`<tr><td>${monthLabel(m.month)}${m.estimated_kwh > 0 ? html` <span class="muted" title=${`${kwh(m.estimated_kwh)} mit geschätztem Netzanteil`}>*</span>` : ""}</td><td class="r">${kwh(m.kwh)}</td><td class="r">${kwh(m.pv_kwh)}</td><td class="r">${nf2.format(m.feed_ct)} ct</td><td class="r">${money(m.pv_eur, cur)}</td><td class="r">${kwh(m.grid_kwh)}</td><td class="r">${money(m.grid_eur, cur)}</td><th class="r">${money(m.total_eur, cur)}</th></tr>`)}
      <tr><th>Summe</th><th class="r">${kwh(t("kwh"))}</th><th class="r">${kwh(t("pv_kwh"))}</th><td></td><th class="r">${money(t("pv_eur"), cur)}</th><th class="r">${kwh(t("grid_kwh"))}</th><th class="r">${money(t("grid_eur"), cur)}</th><th class="r">${money(t("total_eur"), cur)}</th></tr>
    </tbody></table></div>
    ${ms.some(m => m.estimated_kwh > 0) && html`<p class="muted small">* In einigen Stunden passen die Anlagenwerte nicht zum Geräteverbrauch (z. B. Hausverbrauch nur als Tageswert importiert). Dort ist der Netzanteil geschätzt: höchstens der gemessene Netzbezug der Stunde, bei reinen Tageswerten der Anteil des ganzen Tages.</p>`}`}</div>`;
}

function EconomyCosts({ user }) {
  const { admin, e, s, cur, onSaved } = useEconomy(user);
  const [devices] = usePoll(() => api("/api/economy/devices"), 0);
  return html`<h1>Kostenstellen</h1><${EcoTabs} active="economy-costs" />
    <p class="muted small">Ein Heizstab verbraucht Strom, der sonst eingespeist würde. Damit dieser Verbrauch nicht als Ersparnis zum vollen Strompreis zählt, hier eine Kostenstelle anlegen (z. B. Heizung) und die Geräte zuordnen. Der PV-Anteil kostet den Einspeisetarif des jeweiligen Monats, der Netzanteil den normalen Bezugspreis.</p>
    ${admin && (!devices ? html`<p class="muted">Lade …</p>` : html`<${EcoSettings} s=${s} onSaved=${onSaved} rows=${true} title="Kostenstellen und Geräte" fields=${[]}
      extra=${(d, setD) => html`<${CostCenterEditor} list=${d.cost_centers || []} devices=${devices} saved=${s?.economy?.cost_centers} onChange=${l => setD({ ...d, cost_centers: l })} />`} />`)}
    ${!e ? html`<p class="muted">Lade …</p>` : !e.configured ? html`<div class="card"><p>Die Auswertung beginnt mit der ersten Investition. ${admin ? html`Bitte zuerst unter <a href="#/economy-invest">Investitionen</a> eintragen.` : ""}</p></div>`
      : (e.cost_centers || []).map(c => html`<${CostCenterCard} key=${c.name} c=${c} cur=${cur} />`)}
    ${e?.configured && e.cost_centers?.length > 0 && html`<p class="muted small">Der Netzanteil je Stunde entspricht dem Anteil des Netzbezugs am gesamten Verbrauch dieser Stunde. Einspeisetarif ist der Tarif laut <a href="#/economy-feedin">Einspeisevergütung</a>, ohne Energiegemeinschaften. Ein von Hand eingetragener „erwarteter Jahresvorteil“ wird nicht verändert.</p>`}`;
}

// Netzentgelte je Monat: mit Anlage und ohne PV/Speicher
const monthLabel = (m) => new Date(`${m}-01T00:00`).toLocaleDateString("de-DE", { month: "short", year: "numeric" });
function GridFeeChart({ months, height = 240 }) {
  const short = months.length > 12;                           // viele Monate: „01/26“ statt „Jan. 2026“
  return html`<${CmpChart} cats=${months.map(m => short ? `${m.month.slice(5)}/${m.month.slice(2, 4)}` : monthLabel(m.month))} unit="eur" height=${height} label="Netzentgelte je Monat"
    series=${[{ label: "Netzentgelt mit Anlage", color: color("pv"), values: months.map(m => m.with.total_eur) },
              { label: "ohne PV/Speicher", color: color("grid_import"), values: months.map(m => m.without.total_eur) }]} />`;
}

function EconomyGridFees({ user }) {
  const { admin, e, reload } = useEconomy(user);
  const [fixed] = usePoll(() => admin ? api("/api/documents/fixed") : Promise.resolve([]), 0);
  const [year, setYear] = useStored("ems-gf-year", "12");
  const cur = e?.currency || "€";
  const all = e?.grid_fees || [];
  const years = [...new Set(all.map(m => m.month.slice(0, 4)))].reverse();
  const yr = years.includes(year) ? year : "";
  const ms = year === "12" ? all.slice(-12) : all.filter(m => !yr || m.month.startsWith(yr));
  const hasEg = ms.some(m => m.with.community_eur), hasMeter = ms.some(m => m.with.meter_eur);
  const hasPeak = ms.some(m => m.with.peak_kw != null), hasLow = ms.some(m => m.with.kwh_low);
  const t = (k) => ms.reduce((a, m) => a + (k(m) || 0), 0);
  const kw = (v) => v == null ? "–" : `${nf2.format(v)} kW`;
  const fy = (fixed || []).filter(f => !yr || String(f.year) === yr);
  const fYears = [...new Set(fy.map(f => f.year))];
  const sec = { energy: "Energie", grid: "Netz", levy: "Abgaben" };
  const unit = (f) => f.unit ? `${nf1.format(f.qty)} ${f.unit}` : "";
  return html`<h1>Netzentgelte</h1><${EcoTabs} active="economy-gridfees" />
    <${GridFeeSetup} admin=${admin} simple=${e && !e.configured} onChange=${reload}>
    ${!e ? html`<p class="muted">Lade …</p>` : html`${e.configured && html`
    <div class="card"><div class="row" style="justify-content:space-between;gap:8px;flex-wrap:wrap"><h2 style="margin:0">Netzentgelte je Monat</h2>
      ${years.length > 0 && html`<label>Zeitraum <select style="width:auto" value=${year === "12" ? "12" : yr} onChange=${ev => setYear(ev.target.value)}><option value="12">letzte 12 Monate</option><option value="">alle Monate</option>${years.map(y => html`<option value=${y}>${y}</option>`)}</select></label>`}</div>
      ${!ms.length ? html`<p class="muted">Noch keine Monate mit berechneten Netzentgelten – dafür oben unter „Anschluss“ den Netzbereich wählen und „Netzentgelte berechnen“ anhaken.</p>` : html`
      <div class="tiles" style="margin:10px 0">
        <div class="tile"><div class="label">Netzentgelt mit Anlage</div><div class="value">${money(t(m => m.with.total_eur), cur)}</div><div class="sub">${ms.length} Monate · ${nf0.format(t(m => m.with.kwh))} kWh Bezug</div></div>
        <div class="tile"><div class="label">ohne PV/Speicher</div><div class="value">${money(t(m => m.without.total_eur), cur)}</div><div class="sub">${nf0.format(t(m => m.without.kwh))} kWh Verbrauch</div></div>
        <div class="tile"><div class="label">Ersparnis</div><div class="value">${money(t(m => m.saving_eur), cur)}</div><div class="sub">davon im Vorteil gezählt ${money(t(m => m.saving_extra_eur), cur)}</div></div>
      </div>
      <${GridFeeChart} months=${ms} />
      <div class="scroll"><table style="white-space:nowrap"><thead><tr><th>Monat</th><th class="r">Bezug</th>${hasPeak && html`<th class="r" title="höchste Viertelstunde / verrechnete Leistung">Spitze ¼ h</th>`}
        <th class="r">Arbeit</th><th class="r">Leistung</th><th class="r" title="Netzverlust und arbeitsabhängige Abgaben">Verlust+Abg.</th>${hasMeter && html`<th class="r">Messung</th>`}${hasEg && html`<th class="r" title="ermäßigte Netznutzung und entfallende Abgaben für Bezug aus Energiegemeinschaften">EEG</th>`}
        <th class="r">Netzentgelt</th><th class="r">ohne Anlage</th><th class="r">Ersparnis</th><th class="r">im Vorteil</th></tr></thead><tbody>
        ${[...ms].reverse().map(m => { const w = m.with; return html`<tr><td>${monthLabel(m.month)}${m.community_pending?.length ? html` <span class="muted small" title=${`Monatswerte fehlen noch: ${m.community_pending.join(", ")}`}>*</span>` : ""}</td>
          <td class="r" title=${hasLow ? `davon ${nf0.format(w.kwh_low)} kWh im Niedertarif-Fenster` : ""}>${nf0.format(w.kwh)} kWh</td>
          ${hasPeak && html`<td class="r" title=${w.billed_kw != null ? `verrechnet ${kw(w.billed_kw)}` : ""}>${kw(w.peak_kw)}</td>`}
          <td class="r">${money(w.energy_eur, cur)}</td><td class="r">${money(w.power_eur, cur)}</td><td class="r">${money(w.loss_eur, cur)}</td>${hasMeter && html`<td class="r">${money(w.meter_eur, cur)}</td>`}
          ${hasEg && html`<td class="r">${w.community_eur ? money(-w.community_eur, cur) : "–"}</td>`}<th class="r">${money(w.total_eur, cur)}</th><td class="r">${money(m.without.total_eur, cur)}</td>
          <td class="r">${money(m.saving_eur, cur)}</td><td class="r">${money(m.saving_extra_eur, cur)}</td></tr>`; })}
        <tr><th>Summe</th><th class="r">${nf0.format(t(m => m.with.kwh))} kWh</th>${hasPeak && html`<td></td>`}<th class="r">${money(t(m => m.with.energy_eur), cur)}</th><th class="r">${money(t(m => m.with.power_eur), cur)}</th>
          <th class="r">${money(t(m => m.with.loss_eur), cur)}</th>${hasMeter && html`<th class="r">${money(t(m => m.with.meter_eur), cur)}</th>`}${hasEg && html`<th class="r">${money(-t(m => m.with.community_eur), cur)}</th>`}
          <th class="r">${money(t(m => m.with.total_eur), cur)}</th><th class="r">${money(t(m => m.without.total_eur), cur)}</th><th class="r">${money(t(m => m.saving_eur), cur)}</th><th class="r">${money(t(m => m.saving_extra_eur), cur)}</th></tr>
      </tbody></table></div>
      <p class="muted small">Alle Beträge brutto. Arbeit = Netznutzung je kWh (im Niedertarif-Fenster der günstigere Satz), Leistung = Leistungspreis auf die verrechnete Viertelstunde bzw. Pauschale, Verlust+Abg. = Netzverlust und arbeitsabhängige Abgaben, Messung = Messentgelt je Monat, EEG = ermäßigte Netznutzung und entfallende Abgaben für Bezug aus Energiegemeinschaften. „Ohne PV/Speicher“ rechnet den ganzen Hausverbrauch über das Netz. „Im Vorteil“ zählt nur, was nicht schon über den Bezugspreis erfasst ist – enthält der Bezugstarif die Netzentgelte (Gesamtpreis), ist das nur der Leistungsanteil. * Monatswerte einer Gemeinschaft fehlen noch. Einstellungen unter oben auf dieser Seite.</p>`}</div>`}
    ${admin && html`<div class="card"><h2>Fixgebühren laut Stromrechnungen</h2>
      ${fixed == null ? html`<p class="muted">Lade …</p>` : !fy.length ? html`<p class="muted">Keine Fixgebühren${yr ? ` für ${yr}` : ""} in den archivierten Stromrechnungen. Früher abgelegte Rechnungen unter <a href="#/economy-documents">Belege</a> mit „Alle Rechnungen neu auswerten und übernehmen“ nachholen.</p>` : html`
      <div class="scroll"><table><thead><tr><th>Jahr</th><th>Position</th><th>Bereich</th><th class="r">Menge</th><th class="r">Betrag</th></tr></thead><tbody>
        ${fYears.map(y => { const l = fy.filter(f => f.year === y); return html`
          ${l.map((f, i) => html`<tr><td>${i === 0 ? y : ""}</td><td>${f.name}</td><td>${sec[f.section] || f.section}</td><td class="r" style="white-space:nowrap">${unit(f)}</td><td class="r">${money(f.eur, cur)}</td></tr>`)}
          <tr><td></td><th colspan="3">Summe ${y}</th><th class="r">${money(l.reduce((a, f) => a + f.eur, 0), cur)}</th></tr>`; })}
      </tbody></table></div>`}
      <p class="muted small">Grundgebühr, Leistungs- bzw. Messpauschale und ähnliche Positionen je Monat oder Tag, brutto, bei Rechnungen über den Jahreswechsel nach Tagen aufgeteilt. Sie fallen mit und ohne Anlage gleich an und zählen deshalb weder in den Bezugstarif noch in den Vorteil der Anlage. Ab dem Leistungspreis-Modell hängt der Leistungsanteil von der höchsten Viertelstunde ab – diese Ersparnis steht oben unter „Leistung“.</p></div>`}`}</${GridFeeSetup}>`;
}

const DOC_TYPE_NAMES = { nak: "Netzanschlusskonzept", nak_signed: "Netzanschlusskonzept (unterschrieben)", schema: "Anlagenschema", completion: "Fertigstellungsmeldung",
  install_doc: "Installationsdokument Typ A", inverter_params: "Wechselrichter-Einstellungen", ev_techdata: "Technische Daten Ladeeinrichtung", test_report: "Prüfprotokoll des Errichters",
  test_protection: "Prüfbericht Netzentkupplungsschutz / Freischaltstelle", conformity: "Konformitätserklärung / Zertifikat", datasheet: "Datenblatt", contract: "Netzzugangsvertrag / Betriebserlaubnis", other: "Sonstige Anlagenunterlage" };
// Belege: Stromrechnungen (Energie Steiermark) und OeMAG-Gutschriften einlesen, übernehmen und archivieren
function EconomyDocuments({ user }) {
  const admin = user.role === "admin";
  const [list, load] = usePoll(() => api("/api/documents"), 0);
  const [busy, setBusy] = useState(null);
  const [log, setLog] = useState([]);
  const [open, setOpen] = useState({});
  const [q, setQ] = useStored("ems-docs-q", "");
  const [fYear, setFYear] = useStored("ems-docs-year", "");
  const [fGroup, setFGroup] = useStored("ems-docs-group", "");
  const [fRecent, setFRecent] = useState(false);
  const dd = (x) => x ? x.split("-").reverse().join(".") : "";
  const ct = (v) => `${nf2.format(v)} ct`;
  const pick = async (ev) => {
    const files = [...(ev.target.files || [])]; ev.target.value = "";
    if (!files.length) return;
    const out = [];
    for (const [i, f] of files.entries()) {
      setBusy(`Lese ${i + 1} von ${files.length} …`);
      try {
        const r = await fetch("/api/documents", { method: "POST", body: f, credentials: "same-origin",
          headers: { "Content-Type": "application/pdf", "X-Requested-With": "ems", "X-Filename": encodeURIComponent(f.name) } });
        const j = await r.json(); if (!r.ok) throw new Error(j.detail || r.statusText);
        out.push({ name: f.name, ...j });
      } catch (err) { out.push({ name: f.name, error: err.message }); }
    }
    setBusy(null); setLog(out); load();
    const ok = out.filter(x => !x.error && !x.duplicate).length, dup = out.filter(x => x.duplicate).length, bad = out.filter(x => x.error).length;
    toast([ok && `${ok} Beleg${ok > 1 ? "e" : ""} eingelesen`, dup && `${dup} schon im Archiv`, bad && `${bad} nicht erkannt`].filter(Boolean).join(" · ") || "Nichts eingelesen", bad > 0 && !ok);
  };
  const applyAll = async () => {
    if (!confirm("Alle archivierten Stromrechnungen neu auswerten (auch Fixgebühren) und ihre Preise erneut als Tarife übernehmen? Tarife aus Tarifdateien werden in den Rechnungszeiträumen ersetzt, von Hand eingetragene Tarife bleiben.")) return;
    setBusy("Übernehme …");
    try { const r = await api("/api/documents/apply", { method: "POST" }); toast(`${r.documents} Rechnungen übernommen (${r.import} Bezugs-, ${r.export} Einspeisezeiträume)`); }
    catch (err) { toast(err.message, true); } finally { setBusy(null); }
  };
  const del = async (d) => {
    const what = d.kind === "nak" || d.kind === "plant" ? "Übernommene NAK-Werte bleiben eingetragen." : d.kind === "oemag" ? "Die Gutschrift wird auch aus der Einspeisevergütung entfernt." : d.kind === "eeg" ? "Die Monatswerte dieser Abrechnung werden bei der Gemeinschaft ebenfalls entfernt." : "Die aus der Rechnung übernommenen Tarife werden für ihren Zeitraum ebenfalls entfernt.";
    if (!confirm(`Beleg ${d.number || d.filename} aus dem Archiv löschen? ${what}`)) return;
    try { await api(`/api/documents/${d.id}`, { method: "DELETE" }); load(); } catch (err) { toast(err.message, true); }
  };
  const summary = (d) => {
    if (d.kind === "estmk") {
      const imp = d.info.import || [], exp = d.info.export || [];
      if (!imp.length && !exp.length) return html`<span class="muted">keine Preiszeilen</span>`;
      const r = (l) => { const v = l.map(x => x.ct); const lo = Math.min(...v), hi = Math.max(...v); return lo === hi ? ct(lo) : `${ct(lo)} – ${ct(hi)}`; };
      const fx = (d.info.fixed || []).reduce((a, f) => a + f.eur, 0);
      return [imp.length && `Bezug ${r(imp)}`, exp.length && `Einspeisung ${r(exp)}`, fx > 0 && `Fixgebühren ${money(fx, "€")}`].filter(Boolean).join(" · ");
    }
    if (d.kind === "eeg") {
      const it = d.info.items || [], n = new Set(it.map(x => x.month)).size;
      const part = (dir, label) => { const l = it.filter(x => x.direction === dir); if (!l.length) return null;
        const p = l.map(x => x.price_ct).filter(v => v != null), lo = Math.min(...p), hi = Math.max(...p);
        return `${label} ${nf1.format(l.reduce((a, x) => a + (x.kwh || 0), 0))} kWh${p.length ? ` à ${lo === hi ? ct(lo) : `${ct(lo)} – ${ct(hi)}`}` : ""}`; };
      return [n > 1 && `${n} Monate`, part("export", "Einspeisung"), part("import", "Bezug")].filter(Boolean).join(" · ");
    }
    if (d.kind === "nak") return [d.info.valid_until && `gültig bis ${dd(d.info.valid_until)}`, d.info.values?.contract_kva != null && `netzwirksam ${nf1.format(d.info.values.contract_kva)} ${d.info.values.contract_unit || "kVA"}`,
      d.info.values?.ev_max_kw != null && `Ladeleistung ${nf1.format(d.info.values.ev_max_kw)} kW`].filter(Boolean).join(" · ") || "–";
    if (d.kind === "plant") return DOC_TYPE_NAMES[d.info.doc_type] || "Anlagenunterlage";
    return `${nf0.format(d.info.kwh || 0)} kWh · ${(d.info.ct || []).map(ct).join(" / ")}`;
  };
  const kindName = (d) => d.kind === "oemag" ? "OeMAG-Gutschrift" : d.kind === "eeg" ? "Energiegemeinschaft" : d.kind === "nak" ? "Netzanschlusskonzept" : d.kind === "plant" ? "Anlagenunterlage" : "Stromrechnung";
  // Suche und Schnellauswahl
  const all = list || [];
  const yearsAll = [...new Set(all.map(d => d.year || "ohne Datum"))];
  const groupsAll = [...new Set(all.map(d => d.group))];
  const cutoff = new Date(Date.now() - 365 * 864e5).toISOString().slice(0, 10);
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  const hay = (d) => [d.number, d.title, d.filename, d.group, kindName(d), d.period_from, d.period_to, dd(d.period_from), dd(d.period_to), d.issued, dd(d.issued),
    d.total_eur != null ? nf2.format(d.total_eur) : "", summary(d)].join(" ").toLowerCase();
  const shown = all.filter(d => (!fYear || String(d.year || "ohne Datum") === fYear) && (!fGroup || d.group === fGroup)
    && (!fRecent || (d.period_to || d.issued || "") >= cutoff) && words.every(w => hay(d).includes(w)));
  const filtered = shown.length !== all.length;
  const reset = () => { setQ(""); setFYear(""); setFGroup(""); setFRecent(false); };
  const zipName = ["Belege", fYear, fGroup, fRecent && "letzte-12-Monate", q].filter(Boolean).join("_");
  const zipHref = (ds) => `/api/documents/zip?name=${encodeURIComponent(zipName)}${ds ? `&ids=${ds.map(d => d.id).join(",")}` : ""}`;
  const chip = (on, label, click) => html`<button class=${on ? "small primary" : "small"} aria-pressed=${on} onClick=${click}>${label}</button>`;
  const years = [];
  for (const d of shown) {
    const y = d.year || "ohne Datum"; let g = years.find(x => x.y === y); if (!g) years.push(g = { y, groups: [], docs: [] });
    g.docs.push(d); let sg = g.groups.find(x => x.name === d.group); if (!sg) g.groups.push(sg = { name: d.group, kind: d.kind, docs: [] }); sg.docs.push(d);
  }
  const yearOpen = (y, i) => open[y] ?? (filtered || i === 0);
  const sum = (ds) => ds.reduce((a, d) => a + (d.total_eur || 0), 0);
  return html`<h1>Belege</h1><${EcoTabs} active="economy-documents" />
    <div class="card"><h2>Belege einlesen</h2>
      <p class="muted small">Stromrechnungen der Energie Steiermark, Gutschriften der OeMAG und Abrechnungen von Energiegemeinschaften als PDF – mehrere auf einmal möglich. Erkannt wird die Art des Belegs am Inhalt.</p>
      <ul class="small" style="margin:6px 0 10px 18px">
        <li><strong>Stromrechnung:</strong> je Tag der Gesamtpreis für Netzbezug (Energiepreis + Netznutzung + Netzverlust + Abgaben, inkl. USt.) als Bezugstarif mit „Preis enthält Netzentgelte & Abgaben“; eine Einspeisegutschrift auf der Rechnung als Einspeisetarif. Grundgebühr, Pauschalen, Boni und Stromkostenzuschuss zählen nicht. Im Zeitraum der Rechnung ersetzt sie Tarife aus Tarifdateien und früheren Rechnungen, von Hand eingetragene Tarife bleiben.</li>
        <li><strong>OeMAG-Gutschrift:</strong> ausbezahlter Tarif und kWh je Monat (wie unter <a href="#/economy-feedin">Einspeisevergütung</a>).</li>
        <li><strong>Netzanschlusskonzept:</strong> Leistungen, Gültigkeit und Kennlinien werden unter <a href="#/control-nak">Regelung → Netzanschlusskonzept</a> eingetragen. Prüfprotokolle, Anlagenschema und andere Anlagenunterlagen (auch Fotos) legen Sie dort ab; sie stehen hier unter „Anlage & Netzanschluss“.</li>
        <li><strong>Abrechnung einer Energiegemeinschaft</strong> (z. B. EG-Austria, Sammelabrechnungen): Monatswerte und Preise der Gemeinschaft wie unter <a href="#/economy-communities">Energiegemeinschaften</a> – die Gemeinschaft wird nach Namen zugeordnet oder angelegt.</li></ul>
      <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center">
        <label class="btn primary" style="cursor:pointer"><input type="file" accept="application/pdf,.pdf" multiple style="display:none" disabled=${!!busy} onChange=${pick} />${busy || "Belege (PDF) auswählen …"}</label>
        ${(list || []).some(d => d.kind === "estmk") && html`<button class="ghost" disabled=${!!busy} onClick=${applyAll} title="z. B. nachdem Tarife von Hand geändert oder eine Tarifdatei importiert wurde">Alle Rechnungen neu auswerten und übernehmen</button>`}</div>
      ${log.length > 0 && html`<div class="scroll" style="margin-top:10px"><table><thead><tr><th>Datei</th><th>Ergebnis</th></tr></thead><tbody>
        ${log.map(x => html`<tr><td class="small">${x.name}</td><td class="small">${x.error ? html`<span style="color:var(--critical-text)">✗ ${x.error}</span>`
          : x.duplicate ? html`<span class="muted">schon im Archiv${x.number ? ` (Nr. ${x.number})` : ""}</span>`
          : x.kind === "nak" ? html`✓ Netzanschlusskonzept${x.applied?.changed?.length ? ` · ${x.applied.changed.length} Werte übernommen (Regelung → Netzanschlusskonzept)` : x.applied?.skipped ? ` · ${x.applied.skipped}` : " · abgelegt"}`
          : html`✓ ${x.kind === "oemag" ? "OeMAG-Gutschrift" : x.kind === "eeg" ? `Abrechnung ${x.applied?.community || x.info?.community || "Energiegemeinschaft"}` : "Stromrechnung"} ${x.number || ""} · ${dd(x.period_from)} – ${dd(x.period_to)}${x.replaced ? " · ersetzt den bisherigen Beleg" : ""}${x.applied?.import != null ? ` · übernommen: ${[x.applied.import && `${x.applied.import} Bezugspreis${x.applied.import > 1 ? "e" : ""}`, x.applied.export && `${x.applied.export} Einspeisepreis${x.applied.export > 1 ? "e" : ""}`].filter(Boolean).join(", ") || "keine Preise"}` : ""}`}</td></tr>`)}
      </tbody></table></div>`}</div>
    <div class="card"><h2>Belegarchiv</h2>
      <p class="muted small">Alle eingelesenen Belege als PDF – auch die unter Einspeisevergütung und Energiegemeinschaften eingelesenen –, je Jahr (Beginn des Abrechnungszeitraums) in Stromrechnungen, OeMAG-Gutschriften und je Energiegemeinschaft gruppiert, darin nach Zeitraum. Die Dateien liegen in der Datenbank des EMS und sind in der Datensicherung enthalten, nicht aber im Analyse-Export.</p>
      ${all.length > 0 && html`<div class="row" style="gap:8px;flex-wrap:wrap;align-items:center;margin:8px 0">
          <input type="search" placeholder="Suchen: Nummer, Zeitraum, Betrag, Gemeinschaft …" aria-label="Belege durchsuchen" value=${q} onInput=${e => setQ(e.target.value)} style="flex:1 1 260px;max-width:420px" />
          <select aria-label="Jahr" style="width:auto" value=${fYear} onChange=${e => setFYear(e.target.value)}><option value="">alle Jahre</option>${yearsAll.map(y => html`<option value=${String(y)}>${y}</option>`)}</select>
          <select aria-label="Belegart" style="width:auto" value=${fGroup} onChange=${e => setFGroup(e.target.value)}><option value="">alle Arten</option>${groupsAll.map(g => html`<option value=${g}>${g}</option>`)}</select>
          ${filtered && html`<button class="ghost small" onClick=${reset}>Filter zurücksetzen</button>`}</div>
        <div class="row" style="gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px"><span class="muted small">Schnellauswahl:</span>
          ${chip(fRecent, "letzte 12 Monate", () => setFRecent(!fRecent))}
          ${yearsAll.slice(0, 4).map(y => chip(fYear === String(y), String(y), () => setFYear(fYear === String(y) ? "" : String(y))))}
          ${groupsAll.map(g => chip(fGroup === g, g, () => setFGroup(fGroup === g ? "" : g)))}</div>
        <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center">
          <a class="btn" href=${zipHref(null)} download>Alle Belege herunterladen (${all.length}, ZIP)</a>
          ${filtered && shown.length > 0 && html`<a class="btn primary" href=${zipHref(shown)} download>Auswahl herunterladen (${shown.length}, ZIP)</a>`}
          <span class="muted small">${filtered ? `${shown.length} von ${all.length} Belegen` : ""} · im ZIP geordnet nach Jahr/Art/Zeitraum</span></div>`}
      ${!list ? html`<p class="muted">Lade …</p>` : !all.length ? html`<p class="muted">Noch keine Belege.</p>` : !shown.length ? html`<p class="muted">Kein Beleg passt zur Suche.</p>` : years.map((g, i) => html`
        <details open=${yearOpen(g.y, i)} onToggle=${e => setOpen(o => ({ ...o, [g.y]: e.target.open }))} style="margin-top:10px">
          <summary><strong>${g.y}</strong> <span class="muted small">· ${g.docs.length} Beleg${g.docs.length > 1 ? "e" : ""}</span>
            <a class="small" style="margin-left:8px" href=${zipHref(g.docs)} download=${`Belege_${g.y}.zip`} onClick=${e => e.stopPropagation()}>ZIP</a></summary>
          ${g.groups.map(sg => html`<div style="margin:8px 0 0 12px">
            <h3 class="small" style="margin:6px 0 2px">${sg.name} <span class="muted">· ${sg.docs.length}${sg.kind === "nak" || sg.kind === "plant" ? "" : ` · ${money(sum(sg.docs), "€")}`}</span>
              <a class="small" style="margin-left:8px;font-weight:normal" href=${zipHref(sg.docs)} download>ZIP</a></h3>
            <div class="scroll"><table><thead><tr><th>Abrechnungszeitraum</th><th>Beleg</th><th>Nr.</th><th>Datum</th><th class="r">Betrag</th><th>Übernommen</th><th></th></tr></thead><tbody>
            ${sg.docs.map(d => html`<tr><td class="small" style="white-space:nowrap">${dd(d.period_from)} – ${dd(d.period_to)}</td><td class="small">${d.title || kindName(d)}</td>
              <td class="small">${d.number || "–"}</td><td class="small">${dd(d.issued)}</td><td class="r small" style="white-space:nowrap">${d.total_eur != null ? money(d.total_eur, "€") : "–"}</td>
              <td class="small">${summary(d)}</td>
              <td class="r"><div class="row" style="gap:4px;flex-wrap:nowrap;justify-content:flex-end"><a class="btn ghost small" href=${`/api/documents/${d.id}/file`} target="_blank" rel="noopener" title=${d.filename}>Öffnen</a>
                <a class="btn ghost small" href=${`/api/documents/${d.id}/file?download=true`} download=${d.filename}>Laden</a>
                <button class="ghost small" aria-label=${`Beleg ${d.number || d.filename} löschen`} onClick=${() => del(d)}>Löschen</button></div></td></tr>`)}
            </tbody></table></div></div>`)}</details>`)}</div>`;
}

// Tarifseite mit mehreren Preisen: alle gefundenen Preise anzeigen, der Anwender wählt seinen Tarif
function PricePicker({ name, src, onPick }) {
  const [res, setRes] = useState(null);
  const [busy, setBusy] = useState(false);
  const [q, setQ] = useState("");
  const load = async () => { setBusy(true); try { setRes(await api("/api/prices/candidates", { method: "POST", body: { url: src.url } })); } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const picked = src.pick_heading || src.pick_context || src.pick_index != null;
  const list = (res?.candidates || []).filter(c => !q || `${c.heading} ${c.context}`.toLowerCase().includes(q.toLowerCase()));
  return html`<div class="pick" style="margin:4px 0 12px">
    <div class="row" style="gap:8px;flex-wrap:wrap"><strong class="small">${name}:</strong>
      ${picked ? html`<span class="badge">Tarif: ${src.pick_heading || "–"}${src.pick_context ? ` · „${src.pick_context}“` : ""}</span>
        <button class="ghost small" onClick=${() => onPick(null)}>Auswahl aufheben</button>` : html`<span class="muted small">kein Preis ausgewählt (es gilt der erste Preis bzw. Suchtext)</span>`}
      <button class="small" disabled=${!src.url || busy} onClick=${load}>${busy ? "Lade Seite …" : "Preise auf der Seite anzeigen und auswählen"}</button></div>
    ${res && html`<${Dialog} title=${`Preis für ${name} auswählen`} onClose=${() => setRes(null)}>
      ${!res.ok ? html`<div class="alert err">${res.error}</div>` : res.hint ? html`<div class="alert warn">${res.hint}</div>` : html`
        <p class="muted small">Gefundene Preise auf ${src.url}. Den Preis deines Tarifs anklicken – das EMS merkt sich Tarifname und Beschriftung und findet den Preis auch nach einer Änderung im nächsten Monat wieder. Bei Netto/Brutto-Spalten steht die Spalte in Klammern; für die Kostenrechnung meist den Preis inkl. USt. wählen. Ein „Preisverlauf“ übernimmt zusätzlich die vergangenen Monate.</p>
        <input placeholder="Filter, z. B. Flex" value=${q} onInput=${e => setQ(e.target.value)} style="margin-bottom:8px;width:100%" />
        <table><thead><tr><th>Tarif / Abschnitt</th><th>Beschriftung</th><th class="r">Preis</th><th></th></tr></thead><tbody>
          ${list.map(c => html`<tr><td>${c.heading || html`<span class="muted">–</span>`}</td><td class="small">${c.context} <span class="muted">${c.text}</span>${c.series ? html`<div class="muted">Alle ${c.series.length} Werte werden als Preisverlauf übernommen (jeder gilt ab seinem Datum).</div>` : ""}</td>
            <td class="r">${nf2.format(c.ct)} ct</td><td class="r"><button class="small primary" onClick=${() => { onPick(c); setRes(null); toast("Ausgewählt – bitte Speichern"); }}>Auswählen</button></td></tr>`)}
        </tbody></table>`}
    </${Dialog}>`}</div>`;
}
function PriceCard() {
  const [p, reload] = usePoll(() => api("/api/prices"), 60000);
  const [busy, setBusy] = useState(false);
  const [add, setAdd] = useState({ key: "grid_import", day: new Date().toISOString().slice(0, 10), ct: "" });
  if (!p) return html`<div class="card"><p class="muted">Lade …</p></div>`;
  const check = async () => { setBusy(true); try { const r = await api("/api/prices/check", { method: "POST", body: {} });
    Object.entries(r).forEach(([k, st]) => toast(st.ok ? `${PRICE_NAME[k]}: ${nf2.format(st.ct)} ct/kWh` : `${PRICE_NAME[k]}: ${st.error}`, !st.ok)); reload(); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const save = async () => { try { await api("/api/prices/entries", { method: "PUT", body: { ...add, ct: Number(String(add.ct).replace(",", ".")) } }); toast("Preis eingetragen"); reload(); } catch (e) { toast(e.message, true); } };
  const del = async (k, ts) => { if (!confirm("Preiseintrag löschen?")) return; try { await api(`/api/prices/entries/${k}/${ts}`, { method: "DELETE" }); reload(); } catch (e) { toast(e.message, true); } };
  return html`<div class="card"><h2>Aktuelle Preise und Verlauf</h2>
    <table><tbody>${Object.keys(PRICE_NAME).map(k => { const st = p.status[k] || {}; return html`<tr><td>${PRICE_NAME[k]}</td><td class="r"><strong>${p.now[k] != null ? `${nf2.format(p.now[k])} ct/kWh` : "–"}</strong></td>
      <td class="small">${st.ok === false ? html`<span style="color:var(--critical)">⚠ ${st.error}</span>` : st.snippet ? html`<span class="muted">„${st.snippet}“</span>` : ""}
      ${st.checked ? html`<div class="muted">geprüft ${fmtTs(st.checked)}</div>` : ""}</td></tr>`; })}</tbody></table>
    <div class="row" style="margin:8px 0"><button class="rw" disabled=${busy} onClick=${check}>Jetzt prüfen</button></div>
    <details><summary>Preisverlauf (gilt jeweils ab Datum)</summary>
      ${Object.keys(PRICE_NAME).map(k => html`<h3 class="small">${PRICE_NAME[k]}</h3><table><tbody>
        ${(p.entries[k] || []).filter(e => e.source !== "spot").slice(0, 24).map(e => html`<tr><td>${fmtTs(e.ts)}</td><td class="r">${nf2.format(e.ct)} ct/kWh</td><td class="muted small">${e.source}</td>
          <td class="r"><button class="ghost small rw" title="Löschen" onClick=${() => del(k, e.ts)}>✕</button></td></tr>`)}
        ${(p.entries[k] || []).some(e => e.source === "spot") ? html`<tr><td colspan="4" class="muted small">Börsenpreise je Stunde werden automatisch gespeichert.</td></tr>` : ""}
      </tbody></table>`)}
      <div class="row rw" style="margin-top:8px;flex-wrap:wrap;gap:6px">
        <select value=${add.key} onChange=${e => setAdd({ ...add, key: e.target.value })}>${Object.entries(PRICE_NAME).map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select>
        <input type="date" value=${add.day} onInput=${e => setAdd({ ...add, day: e.target.value })} />
        <input style="width:8em" placeholder="ct/kWh" value=${add.ct} onInput=${e => setAdd({ ...add, ct: e.target.value })} />
        <button onClick=${save} disabled=${!add.ct}>Preis ab Datum eintragen</button></div>
      <p class="muted small">Z. B. für Monate vor der Einrichtung oder wenn der Link einmal nicht erreichbar war.</p>
    </details></div>`;
}

function Alerts() {
  const [a, reload] = usePoll(() => api("/api/alerts"), 5000);
  const [devs] = usePoll(() => api("/api/devices"), 0);
  const [s, reloadS] = usePoll(() => api("/api/settings"), 0);
  const [form, setForm] = useState(null);
  if (!a || !devs || !s) return html`<p class="muted">Lade …</p>`;
  const dev = (id) => devs.find(d => d.id === id);
  const metricsOf = (id) => { if (!id) return Object.entries(a.site_metrics); const d = dev(id); const vals = { ...(d?.live?.raw || {}), ...(d?.live?.values || {}) };
    return Object.keys(vals).filter(k => typeof vals[k] === "number").map(k => [k, d.config.sensors?.[k]?.label || METRIC[k] || k]); };
  const save = async () => { try { await api(form.id ? `/api/alerts/${form.id}` : "/api/alerts", { method: form.id ? "PUT" : "POST", body: form }); setForm(null); reload(); toast("Gespeichert"); } catch (e) { toast(e.message, true); } };
  const delA = async (r) => { if (!confirm(`Alarm „${r.name || r.metric}“ löschen?`)) return; await api(`/api/alerts/${r.id}`, { method: "DELETE" }); reload(); };
  const test = async () => { try { const r = await api("/api/notify/test", { method: "POST" }); toast(Object.entries(r).map(([k, v]) => `${k}: ${v}`).join(", ")); } catch (e) { toast(e.message, true); } };
  return html`<div class="topbar"><h1 style="margin:0">Alarme & Benachrichtigungen</h1><span class="spacer"></span>
      <button class="primary" onClick=${() => setForm({ name: "", device_id: null, metric: "grid_power", op: ">", threshold: 0, hysteresis: 0, delay_s: 60, enabled: true })}>+ Alarm</button></div>
    <div class="card"><h2>Grenzwert-Alarme</h2>
      ${!a.rules.length ? html`<p class="muted">Noch keine Alarme. Beispiel: Wechselrichter-Temperatur über 70 °C länger als 5 Minuten.</p>` : html`<table><thead><tr><th>Name</th><th>Quelle</th><th>Bedingung</th><th class="r">Letzter Wert</th><th>Zustand</th><th></th></tr></thead><tbody>
        ${a.rules.map(r => html`<tr><td>${r.name || "–"}</td><td>${r.device_id ? dev(r.device_id)?.name || r.device_id : "Anlage"}</td>
          <td>${METRIC[r.metric] || r.metric} ${r.op} ${nf1.format(r.threshold)}${r.delay_s ? html`<div class="muted small">für ${r.delay_s} s</div>` : ""}</td>
          <td class="r">${r.last_value != null ? nf1.format(r.last_value) : "–"}</td>
          <td>${!r.enabled ? html`<span class="badge"><i class="dot off"></i>aus</span>` : r.active ? html`<span class="badge"><i class="dot bad"></i>ausgelöst</span>` : html`<span class="badge"><i class="dot good"></i>ok</span>`}</td>
          <td class="r"><button class="ghost" onClick=${() => setForm({ ...r, enabled: !!r.enabled })}>Bearbeiten</button><button class="ghost" onClick=${() => delA(r)}>Löschen</button></td></tr>`)}</tbody></table>`}</div>
    <${SettingsCard} section="notify" data=${s.notify} onSaved=${reloadS}><button class="rw" onClick=${test}>Testnachricht senden</button></${SettingsCard}>
    ${form && html`<${Dialog} title=${form.id ? "Alarm bearbeiten" : "Neuer Alarm"} onClose=${() => setForm(null)} footer=${html`<button onClick=${() => setForm(null)}>Abbrechen</button><button class="primary" onClick=${save}>Speichern</button>`}>
      <${Fields} data=${form} onChange=${(p, v) => setForm(f => { const n = set(f, p, v); if (p === "device_id") n.metric = metricsOf(v)[0]?.[0] || ""; return n; })} fields=${[
        ["name", "Name", "text", { placeholder: "z. B. WR zu heiß" }],
        ["device_id", "Quelle", "sel", { options: [["", "Anlage"], ...devs.map(d => [d.id, d.name])] }],
        ["metric", "Messwert", "sel", { options: metricsOf(form.device_id) }],
        ["op", "Auslösen wenn Wert", "sel", { options: [[">", "größer als"], ["<", "kleiner als"]] }],
        ["threshold", "Grenzwert", "num", { nullable: false }], ["hysteresis", "Hysterese (Aufheben erst bei Abstand)", "num", { nullable: false }],
        ["delay_s", "Verzögerung", "num", { unit: "s", nullable: false }], ["enabled", "Aktiv", "bool"]]} /></${Dialog}>`}`;
}

function Events() {
  const [ev] = usePoll(() => api("/api/events?limit=300"), 10000);
  const LV = { info: "good", warning: "warn", alarm: "bad", error: "bad" };
  return html`<h1>Ereignisse</h1><div class="card scroll">${!ev ? "Lade …" : html`<table><thead><tr><th>Zeit</th><th>Ereignis</th><th>Details</th></tr></thead><tbody>
    ${ev.map(e => html`<tr><td class="small num" style="white-space:nowrap">${fmtTs(e.ts)}</td><td><i class=${`dot ${LV[e.level] || "off"}`}></i> ${e.title}</td><td class="muted small">${e.message}</td></tr>`)}</tbody></table>`}</div>`;
}

const LEVEL = { "": "Kein Zugriff", read: "Lesen", write: "Ändern" };
const permSummary = (m, pages) => {
  const w = pages.filter(p => m.perms[p.id] === "write").length, l = pages.filter(p => m.perms[p.id] === "read").length;
  return m.id === "admin" ? "darf alles" : [w && `${w} Menüpunkt${w > 1 ? "e" : ""} ändern`, l && `${l} lesen`].filter(Boolean).join(", ");
};

// Berechtigungsmodell: je Menüpunkt und Unterpunkt kein Zugriff, lesen oder ändern
function PermModelDialog({ model, pages, onClose, onSaved }) {
  const [name, setName] = useState(model.name), [perms, setPerms] = useState(model.perms), [busy, setBusy] = useState(false);
  const allowed = (p) => p.max === "write" ? ["", "read", "write"] : p.max === "read" ? ["", "read"] : [""];
  const best = (p, l) => { const a = allowed(p); return a.includes(l) ? l : a[a.length - 1]; };
  const setAll = (list, l) => setPerms(old => ({ ...old, ...Object.fromEntries(list.map(p => [p.id, best(p, l)])) }));
  const save = async () => { setBusy(true);
    const body = { name, perms: Object.fromEntries(Object.entries(perms).filter(([, v]) => v)) };
    try { await api(model.id ? `/api/perm-models/${model.id}` : "/api/perm-models", { method: model.id ? "PUT" : "POST", body }); toast("Gespeichert"); onSaved(); onClose(); }
    catch (e) { toast(e.message, true); setBusy(false); } };
  const pick = (p) => p.max == null ? html`<span class="muted small">nur Administrator</span>` : html`<div class="seg pm-seg" role="group" aria-label=${p.name}>${allowed(p).map(l =>
    html`<button type="button" class=${(perms[p.id] || "") === l ? "on" : ""} aria-pressed=${(perms[p.id] || "") === l} onClick=${() => setPerms({ ...perms, [p.id]: l })}>${LEVEL[l]}</button>`)}</div>`;
  return html`<${Dialog} title=${model.id ? `Berechtigungsmodell „${model.name}“` : "Neues Berechtigungsmodell"} onClose=${onClose} footer=${html`<button onClick=${onClose}>Abbrechen</button><button class="primary" disabled=${busy || !name.trim()} onClick=${save}>Speichern</button>`}>
    <label class="f"><span>Name</span><input value=${name} maxlength="60" placeholder="z. B. Familie, Elektriker" onInput=${e => setName(e.target.value)} /></label>
    ${model.users > 0 && html`<p class="small muted">Gilt sofort für ${model.users === 1 ? "einen Benutzer" : `${model.users} Benutzer`}.</p>`}
    <div class="row pm-all"><span class="small muted">Alle Menüpunkte:</span>${["", "read", "write"].map(l => html`<button type="button" class="small" onClick=${() => setAll(pages, l)}>${LEVEL[l]}</button>`)}</div>
    ${pages.filter(p => !p.parent).map(p => { const subs = pages.filter(x => x.parent === p.id); return html`<div class="pm-group" key=${p.id}>
      <div class="pm-row"><strong>${p.name}</strong>${pick(p)}</div>
      ${subs.map(x => html`<div class="pm-row sub" key=${x.id}><span>${x.name}</span>${pick(x)}</div>`)}
      ${subs.length > 1 && html`<div class="pm-sub"><button type="button" class="ghost small" onClick=${() => setAll(subs, perms[p.id] || "")}>Unterpunkte wie „${p.name}“ setzen</button></div>`}</div>`; })}
    <p class="small muted">Energie, Verlauf, Ereignisse und die Übersicht der Verbraucher zeigen nur an. Benutzer und Einrichtung ändert nur ein Administrator, ebenso API-Keys und Datensicherung.
      Die Seiten der Wirtschaftlichkeit greifen auf eine gemeinsame Berechnung zu: Wer eine davon lesen darf, kann über die Schnittstelle auch deren übrige Ergebnisse abrufen.</p><//>`;
}

function Users({ user }) {
  const [list, reload] = usePoll(() => api("/api/users"), 0);
  const [pm, reloadPm] = usePoll(() => api("/api/perm-models"), 0);
  const [form, setForm] = useState(null), [edit, setEdit] = useState(null);
  const admin = user.role === "admin", models = pm?.models || [], pages = pm?.pages || [];
  const refresh = () => { reload(); reloadPm(); };
  const run = async (fn, msg) => { try { await fn(); refresh(); if (msg) toast(msg); return true; } catch (e) { toast(e.message, true); } };
  const save = async () => {
    const body = { role: form.role, no_password: !!form.no_password, password: form.no_password ? null : form.password || null, email: form.email || "" };
    if (await run(() => form.id ? api(`/api/users/${form.id}`, { method: "PUT", body: { ...body, no_password: body.no_password && !form.had_none } }) : api("/api/users", { method: "POST", body: { ...body, username: form.username } }), "Gespeichert")) {
      setForm(null); if (form.id === user.id) dispatchEvent(new Event("ems-auth")); }
  };
  const del = (u) => confirm(`Benutzer „${u.username}“ löschen?`) && run(() => api(`/api/users/${u.id}`, { method: "DELETE" }));
  const delModel = (m) => confirm(`Berechtigungsmodell „${m.name}“ löschen?`) && run(() => api(`/api/perm-models/${m.id}`, { method: "DELETE" }));
  const copy = (m) => setEdit({ name: m.builtin ? "" : `${m.name} (Kopie)`, perms: Object.fromEntries(pages.filter(p => p.max && m.perms[p.id]).map(p => [p.id, p.max === "read" ? "read" : m.perms[p.id]])) });
  const isAdm = form?.role === "admin", none = !!form?.no_password && !isAdm;
  return html`<div class="topbar"><h1 style="margin:0">Benutzer</h1><span class="spacer"></span><button class="primary" onClick=${() => setForm({ username: "", password: "", email: "", role: "viewer" })}>+ Benutzer</button></div>
    <div class="card">${list && html`<table><thead><tr><th>Benutzer</th><th>Berechtigung</th><th>Passwort</th><th>Letzte Anmeldung</th><th></th></tr></thead><tbody>${list.map(u => html`<tr key=${u.id}><td><strong>${u.username}</strong>${u.id === user.id ? " (Sie)" : ""}${u.email && html`<div class="muted small">${u.email}</div>`}</td>
      <td>${u.role_name}</td><td class="small">${u.no_password ? "ohne, nur lesen" : u.recovery ? "ja, mit Wiederherstellungscode" : "ja"}</td><td class="small">${fmtTs(u.last_login)}</td>
      <td class="r">${admin && html`<button class="ghost" onClick=${() => setForm({ ...u, email: u.email || "", password: "", had_none: u.no_password })}>Bearbeiten</button>${u.id !== user.id && html`<button class="ghost" onClick=${() => del(u)}>Löschen</button>`}`}</td></tr>`)}</tbody></table>`}</div>
    <div class="card"><div class="as-head"><h2>Berechtigungsmodelle</h2><button class="primary small" onClick=${() => setEdit({ name: "", perms: {} })}>+ Modell</button></div>
      <p class="muted small">Ein Modell legt für jeden Menüpunkt und Unterpunkt fest, ob man ihn sieht (lesen) oder auch bedienen und ändern darf. Änderungen gelten sofort für alle Benutzer mit diesem Modell.</p>
      ${pm && html`<table><thead><tr><th>Modell</th><th>Rechte</th><th>Benutzer</th><th></th></tr></thead><tbody>${models.map(m => html`<tr key=${m.id}><td><strong>${m.name}</strong>${m.builtin && html`<div class="muted small">fest eingebaut</div>`}</td>
        <td class="small">${permSummary(m, pages)}</td><td>${m.users}</td>
        <td class="r">${admin && html`${!m.builtin && html`<button class="ghost" onClick=${() => setEdit(m)}>Bearbeiten</button>`}<button class="ghost" onClick=${() => copy(m)}>Kopieren</button>${!m.builtin && html`<button class="ghost" onClick=${() => delModel(m)}>Löschen</button>`}`}</td></tr>`)}</tbody></table>`}</div>
    ${edit && html`<${PermModelDialog} model=${edit} pages=${pages} onClose=${() => setEdit(null)} onSaved=${refresh} />`}
    ${form && html`<${Dialog} title=${form.id ? `${form.username} bearbeiten` : "Neuer Benutzer"} onClose=${() => setForm(null)} footer=${html`<button onClick=${() => setForm(null)}>Abbrechen</button><button class="primary" onClick=${save}>Speichern</button>`}>
      <${Fields} data=${form} onChange=${(p, v) => setForm(f => set(f, p, v))} fields=${[...(form.id ? [] : [["username", "Benutzername", "text"]]),
        ["role", "Berechtigungsmodell", "sel", { options: models.map(m => [m.id, m.name]) }]]} />
      ${!isAdm && html`<label class="check"><input type="checkbox" checked=${none} onChange=${e => setForm({ ...form, no_password: e.target.checked })} /><span>Ohne Passwort anmelden (darf nur lesen)</span></label>`}
      ${none ? html`<div class="alert warn small">Zum Anmelden genügt der Benutzername, das Passwortfeld bleibt leer. Wer den Namen kennt und die Anmeldeseite erreicht, sieht alles, was das Modell zum Lesen freigibt. Rechte zum Ändern gelten hier nicht. Nur verwenden, wenn das EMS nicht aus dem Internet erreichbar ist.</div>`
        : html`<${Fields} data=${form} onChange=${(p, v) => setForm(f => set(f, p, v))} fields=${[
          ["password", form.id && !form.had_none ? "Neues Passwort (leer = unverändert)" : "Passwort", "pw", { help: "mindestens 8 Zeichen" }],
          ["email", "E-Mail (für „Passwort vergessen“)", "text", { help: "freiwillig" }]]} />`}<//>`}`;
}

// Rückkehr zu einer früheren Version (falls ein Update Probleme macht)
function RollbackSection({ installed, busy, onStart }) {
  const [open, setOpen] = useState(false);
  const [v, setV] = useState(null);
  const [pick, setPick] = useState(null);        // gewählte Version
  const [restore, setRestore] = useState(false);
  const [all, setAll] = useState(false);
  useEffect(() => { if (open && !v) api("/api/system/update/versions").then(setV).catch(e => setV({ error: e.message, history: [], commits: [] })); }, [open]);
  const short = (c) => (c || "").slice(0, 7);
  const when = (d) => d ? new Date(d).toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short" }) : "";
  const cur = installed.commit || "";
  const hist = (v?.history || []).filter(h => h.commit !== cur);
  const known = new Set([cur, ...hist.map(h => h.commit)]);
  const idx = (v?.commits || []).findIndex(c => c.commit === cur);
  const older = (v?.commits || []).filter((c, i) => !known.has(c.commit) && (idx < 0 || i > idx));
  const start = () => {
    const what = `${short(pick.commit)} – ${pick.subject || ""}`;
    if (!confirm(`Zur Version ${what} zurückkehren?\n\nDas EMS ist dabei 1–3 Minuten nicht erreichbar.${restore ? "\n\nDie Datenbank wird auf den Stand der Sicherung zurückgesetzt – alles, was seitdem aufgezeichnet oder eingestellt wurde, geht verloren (die aktuelle Datenbank wird vorher gesichert)." : ""}`)) return;
    onStart({ action: "rollback", commit: pick.commit, restore_db: restore ? pick.backup : null }); setPick(null);
  };
  const row = (c, label) => html`<tr class=${pick?.commit === c.commit ? "hl" : ""}>
    <td><code>${short(c.commit)}</code>${c.version ? html` <span class="muted small">v${c.version}</span>` : ""}</td>
    <td>${c.subject}<div class="muted small">${label}</div></td>
    <td class="r"><button class="small" disabled=${busy} onClick=${() => { setPick(c); setRestore(false); }}>Auswählen</button></td></tr>`;
  return html`<details style="margin-top:12px" open=${open} onToggle=${e => setOpen(e.target.open)}><summary>Frühere Version wiederherstellen</summary>
    <p class="small muted">Macht ein Update Probleme, lässt sich hier eine frühere Version installieren. Vor jedem Update bzw. jeder Rückkehr merkt sich das EMS den bisherigen Stand und sichert die Datenbank (die letzten 5 Sicherungen bleiben erhalten). Mit „Jetzt aktualisieren“ geht es jederzeit wieder auf den neuesten Stand.</p>
    ${!v ? html`<p class="muted small">Lade …</p>` : html`
      ${v.error && html`<p class="small muted">${v.error}</p>`}
      <div class="scroll"><table class="small"><tbody>
        ${hist.map(h => row(h, `zuvor installiert${h.left_at ? `, bis ${when(h.left_at)}` : ""}${h.backup ? " · Datenbank-Sicherung vorhanden" : ""}`))}
        ${(all ? older : older.slice(0, 5)).map(c => row(c, when(c.date)))}
      </tbody></table></div>
      ${!hist.length && !older.length && html`<p class="small muted">Noch keine früheren Versionen bekannt.</p>`}
      ${older.length > 5 && html`<button class="ghost small" onClick=${() => setAll(!all)}>${all ? "weniger anzeigen" : `${older.length - 5} ältere Stände anzeigen`}</button>`}
      ${pick && html`<div class="card" style="margin-top:10px;padding:12px">
        <strong>Zurück zu <code>${short(pick.commit)}</code></strong><div class="small">${pick.subject}</div>
        ${pick.backup ? html`<label class="check small" style="margin-top:8px;align-items:flex-start"><input type="checkbox" style="width:auto;flex:none;margin-top:3px" checked=${restore} onChange=${e => setRestore(e.target.checked)} />
            <span>Auch die Datenbank auf den Stand vor dem damaligen Update zurücksetzen<br /><span class="muted">nur nötig, wenn das Update Daten oder Einstellungen beschädigt hat – Messwerte und Änderungen seitdem gehen verloren</span></span></label>`
          : html`<p class="small muted">Die aktuelle Datenbank bleibt erhalten (sie wird vorher gesichert).</p>`}
        <div class="row" style="margin-top:8px"><button class="primary" disabled=${busy} onClick=${start}>Diese Version installieren</button><button class="ghost" onClick=${() => setPick(null)}>Abbrechen</button></div>
      </div>`}`}
  </details>`;
}

// ====================================================================== Update-Fenster (bleibt offen, bis es geschlossen wird)
const UPD_KEY = "ems.updatePopup", UPD_SEEN = "ems.updateSeen";
const readUpdatePopup = () => { try { return JSON.parse(localStorage.getItem(UPD_KEY) || "null"); } catch { return null; } };
const openUpdatePopup = (state) => { localStorage.setItem(UPD_KEY, JSON.stringify(state)); dispatchEvent(new Event("ems-update-popup")); };

// Commit-Nachricht: Zeilen mit „- “ sind Punkte, eingerückte Folgezeilen gehören zum vorigen Punkt
function commitItems(body) {
  const out = [];
  for (const ln of body || []) {
    const t = ln.trim();
    if (/^[-*•] /.test(t)) out.push(t.slice(2));
    else if (out.length) out[out.length - 1] += " " + t;
    else out.push(t);
  }
  return out;
}

function ChangeList({ ch }) {
  if (!ch) return html`<p class="muted">Lade Änderungen …</p>`;
  if (ch.error) return html`<p class="muted small">${ch.error}</p>`;
  if (!ch.commits.length) return html`<p class="muted small">${ch.direction === "identical" ? "Keine Änderungen – gleicher Stand." : "Keine Änderungsliste verfügbar."}</p>`;
  const fmt = (d) => d ? new Date(d).toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short" }) : "";
  return html`<ol class="changes" style="padding-left:1.2em;margin:6px 0">${ch.commits.map(c => html`<li style="margin-bottom:10px">
      <strong>${c.subject}</strong> <span class="muted small">· ${fmt(c.date)} · <code>${(c.commit || "").slice(0, 7)}</code></span>
      ${commitItems(c.body).length > 0 && html`<ul class="small" style="margin:4px 0 0;padding-left:1.1em">${commitItems(c.body).map(t => html`<li>${t}</li>`)}</ul>`}</li>`)}</ol>
    ${ch.total > ch.commits.length && html`<p class="muted small">… und ${ch.total - ch.commits.length} ältere Änderungen</p>`}`;
}

function UpdatePopup() {
  const [p, setP] = useState(readUpdatePopup);
  const [st, setSt] = useState(null), [ch, setCh] = useState(null), [down, setDown] = useState(false), [busy, setBusy] = useState(false);
  const logRef = useRef();
  const save = (n) => { if (n) localStorage.setItem(UPD_KEY, JSON.stringify(n)); else localStorage.removeItem(UPD_KEY); setP(n); };
  useEffect(() => { const h = () => setP(readUpdatePopup()); addEventListener("ems-update-popup", h); return () => removeEventListener("ems-update-popup", h); }, []);
  // Nach einem Update (auch aus einer älteren Oberfläche gestartet): Ergebnis einmal anzeigen
  useEffect(() => {
    if (p) return;
    api("/api/system/update").then(s => { const u = s.update, seen = Number(localStorage.getItem(UPD_SEEN) || 0);
      if (["ok", "failed"].includes(u.state) && u.time > seen && Date.now() / 1000 - u.time < 3600)
        save({ phase: u.state === "ok" ? "done" : "failed", action: u.action || "update", started: u.time - 1 }); }).catch(() => {});
  }, []);
  // Vorschau bzw. Ergebnis: Änderungsliste laden
  useEffect(() => {
    if (!p) return;
    setCh(null);
    if (p.phase === "confirm") api("/api/system/update/changes").then(setCh).catch(e => setCh({ error: e.message, commits: [] }));
    if (p.phase === "done") api(`/api/system/update/changes${p.from ? `?base=${p.from}` : ""}`).then(setCh).catch(e => setCh({ error: e.message, commits: [] }));
    if (p.phase !== "running") api("/api/system/update").then(setSt).catch(() => {});
  }, [p?.phase]);
  // Fortschritt verfolgen
  useEffect(() => {
    if (p?.phase !== "running") return;
    const t = setInterval(async () => {
      try {
        const s = await api("/api/system/update"); setSt(s); setDown(false);
        const u = s.update;
        if (["ok", "failed"].includes(u.state) && u.time >= (p.started || 0)) {
          save({ ...p, phase: u.state === "ok" ? "done" : "failed" });
          if (u.state === "ok") setTimeout(() => location.reload(), 1500);    // neue Oberfläche laden – das Fenster bleibt
        }
      } catch { setDown(true); }
    }, 2000);
    return () => clearInterval(t);
  }, [p?.phase]);
  useEffect(() => { if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight; }, [st?.log]);
  if (!p) return null;
  const close = () => { if (st?.update?.time) localStorage.setItem(UPD_SEEN, String(st.update.time)); save(null); };
  const install = async () => {
    setBusy(true);
    try { const started = Date.now() / 1000 - 5; const s = await api("/api/system/update", { method: "POST" }); setSt(s);
      save({ phase: "running", action: "update", from: s.installed?.commit || null, started }); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const inst = st?.installed || {}, rem = st?.remote, u = st?.update || {};
  const rollback = p.action === "rollback";
  const title = { confirm: "Update installieren", running: rollback ? "Frühere Version wird installiert" : "Update läuft",
    done: rollback ? "Frühere Version installiert" : "Update abgeschlossen", failed: "Update fehlgeschlagen" }[p.phase];
  const log = st?.log && html`<details open=${p.phase !== "done"} style="margin-top:12px"><summary class="muted small">Protokoll</summary><pre class="log" ref=${logRef}>${st.log}</pre></details>`;
  return html`<${Dialog} title=${title} onClose=${p.phase === "running" ? () => {} : close} footer=${
    p.phase === "confirm" ? html`<span style="flex:1"></span><button onClick=${close}>Abbrechen</button><button class="primary" disabled=${busy || !rem?.available} onClick=${install}>Jetzt installieren</button>`
    : p.phase === "running" ? html`<span class="muted small">Bitte warten – das Fenster aktualisiert sich selbst.</span>`
    : html`<span style="flex:1"></span><button class="primary" onClick=${close}>Schließen</button>`}>
    ${p.phase === "confirm" && html`
      <p>Installiert: <strong>Version ${inst.version || "–"}</strong>${inst.commit ? html` · <code>${inst.commit.slice(0, 7)}</code>` : ""}${rem?.available ? html` → neu: <code>${(rem.commit || "").slice(0, 7)}</code>${rem.version && rem.version !== inst.version ? ` (Version ${rem.version})` : ""}` : ""}</p>
      <p class="muted small">Das EMS ist während des Updates 1–3 Minuten nicht erreichbar, die Geräte regeln in dieser Zeit selbst. Vorher wird die Datenbank gesichert; über „Frühere Version wiederherstellen“ geht es jederzeit zurück.</p>
      <h3 style="margin-bottom:4px">Diese Änderungen werden installiert${ch?.total ? ` (${ch.total})` : ""}</h3><${ChangeList} ch=${ch} />`}
    ${p.phase === "running" && html`
      <div class="alert warn">${down ? "EMS startet neu …" : u.state === "running" ? "Update wird installiert …" : "Update angefordert …"} Bitte diese Seite offen lassen.</div>${log}`}
    ${p.phase === "done" && html`
      <div class="alert">✓ ${u.message || title} – jetzt läuft <strong>Version ${inst.version || "–"}</strong>${inst.commit ? html` · <code>${inst.commit.slice(0, 7)}</code>` : ""}</div>
      <p class="muted small">Bitte die Änderungen kurz prüfen (z. B. Übersicht, Geräte, Regelung). Macht etwas Probleme: System → Update → „Frühere Version wiederherstellen“.</p>
      <h3 style="margin-bottom:4px">${ch?.direction === "behind" ? "Diese Änderungen sind nicht mehr enthalten" : "Neu in diesem Update"}${ch?.total ? ` (${ch.total})` : ""}</h3>
      <${ChangeList} ch=${ch} />${log}`}
    ${p.phase === "failed" && html`
      <div class="alert err">${u.message || "Das Update ist fehlgeschlagen."}</div>
      <p class="small">Das EMS läuft weiter mit dem bisherigen Stand (Version ${inst.version || "–"}). Details stehen im Protokoll; ein erneuter Versuch ist unter System → Update möglich.</p>${log}`}
  </${Dialog}>`;
}

function UpdateCard() {
  const [st, setSt] = useState(null);
  const [busy, setBusy] = useState(false);
  const [watch, setWatch] = useState(null);      // Startzeit eines laufenden Updates
  const [down, setDown] = useState(false);        // EMS startet gerade neu
  const logRef = useRef();
  const load = useCallback(() => api("/api/system/update").then(s => { setSt(s); setDown(false); return s; }), []);
  useEffect(() => {
    load().then(s => { if (["requested", "running"].includes(s.update.state)) setWatch(Date.now() / 1000 - 5); }).catch(() => {});
    if (pageWrite) api("/api/system/update/check", { method: "POST" }).then(setSt).catch(() => {});
  }, []);
  useEffect(() => {
    if (!watch) return;
    const t = setInterval(async () => {
      try {
        const s = await load();
        const u = s.update;
        if (["ok", "failed"].includes(u.state) && u.time >= watch) setWatch(null);   // Ergebnis zeigt das Update-Fenster
      } catch (e) { setDown(true); }
    }, 2000);
    return () => clearInterval(t);
  }, [watch]);
  useEffect(() => { if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight; }, [st?.log]);
  if (!st) return html`<div class="card"><h2>Update</h2><p class="muted">Lade …</p></div>`;
  const inst = st.installed, rem = st.remote, u = st.update;
  const short = (c) => (c || "").slice(0, 7);
  const fmtDate = (d) => d ? new Date(d).toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short" }) : "";
  const check = async () => { setBusy(true); try { const s = await api("/api/system/update/check", { method: "POST" }); setSt(s); if (!s.remote?.available) toast("Das EMS ist aktuell"); } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const start = () => openUpdatePopup({ phase: "confirm" });
  const running = !!watch;
  return html`<div class="card"><h2>Update</h2>
    <dl class="kv"><dt>Installiert</dt><dd>Version ${inst.version}${inst.commit ? html` · <code>${short(inst.commit)}</code>` : ""}</dd>
      ${inst.subject && html`<dt>Stand</dt><dd>${inst.subject}<div class="muted small">${fmtDate(inst.date)}</div></dd>`}
      ${rem && html`<dt>Verfügbar</dt><dd>${rem.available ? html`<strong>${rem.version && rem.version !== inst.version ? `Neue Version ${rem.version}` : "Neuer Stand"}</strong> · <code>${short(rem.commit)}</code><div class="small">${rem.subject}</div><div class="muted small">${fmtDate(rem.date)}</div>` : "✓ aktuell"}</dd>`}</dl>
    ${!st.supported && html`<p class="muted small">${st.reason}</p>`}
    ${running && html`<div class="alert warn" style="margin-top:10px">${down ? "EMS startet neu …" : "Update läuft …"} <button class="small" onClick=${() => openUpdatePopup({ ...(readUpdatePopup() || {}), phase: "running", started: watch })}>Fortschritt anzeigen</button></div>`}
    ${!running && u.state === "failed" && html`<div class="alert err" style="margin-top:10px">${u.message}</div>`}
    <div class="row" style="margin-top:12px">
      <button class="rw" disabled=${busy || running} onClick=${check}>Nach Updates suchen</button>
      <button class="primary" disabled=${busy || running || !st.supported || !(rem && rem.available)} onClick=${start}>Jetzt aktualisieren</button></div>
    ${!running && st.supported && html`<${RollbackSection} installed=${inst} busy=${busy} onStart=${async (body) => {
      setBusy(true);
      try { const started = Date.now() / 1000 - 5; setSt(await api("/api/system/update", { method: "POST", body })); setWatch(started);
        openUpdatePopup({ phase: "running", action: "rollback", from: inst.commit || null, to: body.commit, started }); }
      catch (e) { toast(e.message, true); } finally { setBusy(false); }
    }} />`}
    ${(running || (st.log && u.state === "failed")) && html`<details open style="margin-top:10px"><summary>Protokoll</summary><pre class="log" ref=${logRef}>${st.log || "…"}</pre></details>`}
    ${!running && st.log && u.state !== "failed" && html`<details style="margin-top:10px"><summary class="muted small">Protokoll des letzten Updates</summary><pre class="log" ref=${logRef}>${st.log}</pre></details>`}
  </div>`;
}

// System: Unterpunkte
const SYS_TABS = [["system", "Allgemein"], ["system-update", "Update"], ["colors", "Farben"]];
const SysTabs = ({ active }) => html`<${SubTabs} tabs=${SYS_TABS} active=${active} label="System" />`;
function SystemUpdate() {
  return html`<h1>Update</h1><${SysTabs} active="system-update" /><${UpdateCard} />`;
}

// HTTPS: einschalten, Zertifikat am Gerät installieren, dann die Oberfläche fest auf HTTPS umstellen
const HTTPS_HELP = [
  ["iPhone, iPad", ["Diese Seite in Safari öffnen, Zertifikat laden und „Zulassen“ wählen.", "Einstellungen → „Profil geladen“ → Installieren.",
    "Einstellungen → Allgemein → Info → Zertifikatsvertrauenseinstellungen: den Schalter beim EMS-Zertifikat einschalten.",
    "Ist das EMS schon als App am Home-Bildschirm, das Symbol löschen und über die https-Adresse neu anlegen."]],
  ["Android", ["Zertifikat laden.", "Einstellungen → Sicherheit → Verschlüsselung und Anmeldedaten → Zertifikat installieren → CA-Zertifikat, dann die Datei wählen. Der Weg heißt je nach Hersteller etwas anders.",
    "Android warnt dabei vor einer möglichen Überwachung. Dieses Zertifikat gilt nur für Adressen im Heimnetz."]],
  ["Windows", ["Zertifikat laden und doppelt anklicken → Zertifikat installieren → Aktueller Benutzer.",
    "„Alle Zertifikate in folgendem Speicher speichern“ → Vertrauenswürdige Stammzertifizierungsstellen.", "Browser neu starten."]],
  ["Mac", ["Zertifikat laden und doppelt anklicken, es kommt in die Schlüsselbundverwaltung.",
    "Dort das EMS-Zertifikat öffnen → Vertrauen → „Immer vertrauen“."]],
  ["Firefox", ["Einstellungen → Datenschutz & Sicherheit → Zertifikate anzeigen → Zertifizierungsstellen → Importieren.",
    "Haken bei „Dieser CA vertrauen, um Websites zu identifizieren“."]],
];
function HttpsCard({ web, reload }) {
  const [st, load] = usePoll(() => api("/api/https"), 5000);
  const [d, setD] = useState(web), [locked, setLocked] = useLock(), [busy, setBusy] = useState(false);
  useEffect(() => setD(web), [web]);
  const dirty = JSON.stringify(d) !== JSON.stringify(web);
  const secure = location.protocol === "https:";
  const url = `https://${location.hostname}${st && st.port !== 443 ? `:${st.port}` : ""}/`;
  const save = async () => {
    if (web.https && !d.https && secure && !confirm("HTTPS ausschalten? Die Oberfläche ist danach nur noch unverschlüsselt über http:// erreichbar.")) return;
    setBusy(true);
    try {
      const n = await api("/api/settings/web", { method: "PUT", body: d });
      toast("Gespeichert"); setLocked(true); reload(); setTimeout(load, 1500);
      if (secure && plainHost() && !n.https) location.replace(`http://${plainHost()}/#/system`);
      else if (secure && plainHost() && n.https_port !== web.https_port) setTimeout(() => location.replace(`https://${location.hostname}:${n.https_port}/#/system`), 3000);
    } catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const fresh = async () => {
    if (!confirm("Neues Zertifikat erstellen? Es muss danach auf jedem Handy und PC neu installiert werden.")) return;
    setBusy(true);
    try { await api("/api/https", { method: "POST" }); toast("Neues Zertifikat erstellt"); load(); } catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  return html`<div class=${`card${locked ? " is-locked" : ""}`}><${BlockHead} title="HTTPS" locked=${locked} setLocked=${setLocked} dirty=${dirty} busy=${busy} onSave=${save} onDiscard=${() => { setD(web); setLocked(true); }} />
    <p>${!web.https ? "HTTPS ist aus. Passwörter gehen unverschlüsselt durchs Heimnetz." : !st ? "Lade …" : st.running ? html`<i class="dot good"></i> läuft: <a href=${url + "#/system"}>${url}</a>` : st.error ? html`<i class="dot bad"></i> läuft nicht: ${st.error}. Die Oberfläche bleibt über HTTP erreichbar.` : "Zertifikat wird erstellt …"}</p>
    <${LockBox} locked=${locked}>
      <${Fields} fields=${[
        ["https", "HTTPS einschalten", "bool", { help: "HTTP läuft daneben weiter: Wallboxen, Loxone, Home Assistant und andere Programme brauchen keine Umstellung." }],
        ["https_port", "Port", "num", { nullable: false, show: x => x.https, help: "Mit 443 steht in der Adresse kein Port" }],
        ...(web.https && (secure || web.redirect) ? [["redirect", "Oberfläche nur noch über HTTPS", "bool", { show: x => x.https, help: "http:// leitet auf https:// um, Anmelden geht nur verschlüsselt. Läuft HTTPS nicht, ist die Oberfläche wieder über HTTP erreichbar." }]] : []),
      ]} data=${d} onChange=${(p, v) => setD(set(d, p, v))} />
    </${LockBox}>
    ${web.https && st?.running && html`<div class="https-steps">
      <h3>Einrichten je Handy oder PC</h3>
      <ol class="small"><li>Zertifikat laden und installieren (Anleitung unten). Ohne diesen Schritt warnt der Browser, verschlüsselt ist trotzdem.</li>
        <li>${secure ? "Diese Seite ist schon über HTTPS offen. ✓" : html`<a href=${url + "#/system"}>${url}</a> öffnen und anmelden.`}</li>
        <li>${web.redirect ? "Die Oberfläche gibt es nur noch über HTTPS. ✓" : secure ? "Läuft alles, oben „Oberfläche nur noch über HTTPS“ einschalten." : "Dort auf dieser Seite „Oberfläche nur noch über HTTPS“ einschalten."}</li></ol>
      <p><a class="btn" href="/ems-zertifikat.crt">Zertifikat herunterladen</a></p>
      ${HTTPS_HELP.map(([n, l]) => html`<details><summary>${n}</summary><ol class="small">${l.map(x => html`<li>${x}</li>`)}</ol></details>`)}
      <details><summary>Angaben zum Zertifikat</summary><dl class="kv small"><dt>Gilt für</dt><dd>${st.names.join(", ")}</dd>
        <dt>Gültig bis</dt><dd>${st.not_after ? new Date(st.not_after * 1000).toLocaleDateString("de-DE") : "—"}, wird vorher automatisch erneuert</dd>
        <dt>Fingerabdruck (SHA-256)</dt><dd style="overflow-wrap:anywhere"><code>${st.fingerprint}</code></dd></dl>
        <p class="muted small">Das Zertifikat hat das EMS selbst erstellt. Es gilt nur für Adressen und Namen im Heimnetz.</p>
        ${pageWrite && html`<button class="small" disabled=${busy} onClick=${fresh}>Neues Zertifikat erstellen</button>`}</details>
      ${st.missing.length > 0 && html`<div class="alert warn small">Für ${st.missing.join(", ")} gilt das installierte Zertifikat nicht. Dafür ein neues Zertifikat erstellen und neu installieren.</div>`}
    </div>`}
  </div>`;
}

function System({ onDemo }) {
  const [sys, reloadSys] = usePoll(() => api("/api/system"), 5000);
  const [s, reload] = usePoll(() => api("/api/settings"), 0);
  const [busy, setBusy] = useState(false);
  if (!sys || !s) return html`<p class="muted">Lade …</p>`;
  const demo = async (on) => {
    if (!on && !confirm("Demo-Modus beenden? Demo-Geräte und die im Demo-Modus aufgezeichneten Werte werden gelöscht.")) return;
    setBusy(true);
    try { await api("/api/settings/system", { method: "PUT", body: { ...s.system, demo: on } }); toast(on ? "Demo-Modus eingeschaltet" : "Demo-Modus beendet"); reload(); reloadSys(); onDemo(); } catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const days = Math.floor(sys.uptime_s / 86400), hrs = Math.floor(sys.uptime_s % 86400 / 3600);
  return html`<h1>System</h1><${SysTabs} active="system" />
    <div class="grid g2">
      <div class="card"><h2>Status</h2><dl class="kv"><dt>Version</dt><dd>${sys.version}</dd><dt>Laufzeit</dt><dd>${days} Tage, ${hrs} Std.</dd>
        <dt>Geräte aktiv</dt><dd>${sys.devices}</dd><dt>Regelzyklus</dt><dd>${nf1.format(sys.cycle_ms)} ms</dd><dt>Datenbank</dt><dd>${nf1.format(sys.database_size / 1048576)} MB</dd></dl>
        <p class="adm" style="margin-top:14px"><a class="btn" href="/api/system/backup" download>Datensicherung herunterladen</a></p>
        <p class="muted small">Enthält Geräte, Einstellungen, Benutzer und die komplette Statistik – auch Zugangsdaten, daher nicht weitergeben.</p>
        <div class="adm"><h3 style="margin-top:14px">Datenbank für Analyse exportieren</h3>
        <p class="muted small">Zum Weitergeben, etwa zur Fehlersuche: alle Energie-, Preis-, Import-, Gemeinschafts- und Gutschriftsdaten sowie Einstellungen und Geräte – <strong>ohne</strong> Passwörter, Sitzungen, Tokens, API-Schlüssel, Cookies und Zugangs-E-Mails. Benutzernamen werden ersetzt, das Belegarchiv (PDFs) ist nicht enthalten. Gzip-komprimiert.</p>
        <div class="row"><a class="btn" href="/api/system/dbexport" download>Analyse-Export herunterladen</a>
          <a class="btn ghost" href="/api/system/dbexport?series=false" download title="ohne 5-Minuten-Verläufe – deutlich kleiner; Energie je Stunde bleibt vollständig">ohne Verläufe (kleiner)</a></div></div></div>
      <div class="card"><h2>Demo-Modus</h2><p>${sys.demo ? "Der Demo-Modus ist aktiv: ein eingebauter Simulator stellt eine Beispielanlage mit PV, Speicher, Wallbox, Heizstab und Unterzähler bereit." : "Der Demo-Modus ist aus."}</p>
        <button class=${sys.demo ? "danger" : ""} disabled=${busy} onClick=${() => demo(!sys.demo)}>${sys.demo ? "Demo-Modus beenden" : "Demo-Modus einschalten"}</button></div>
      <div class="card"><h2>Schnittstelle für externe Systeme</h2><p class="muted small" style="margin-bottom:0">API-Keys für externe Systeme werden unter <a href="#/api">API</a> verwaltet.</p></div>
      ${s.web && html`<${HttpsCard} web=${s.web} reload=${reload} />`}
      <${SettingsCard} section="system" data=${s.system} onSaved=${reload} />
      <${SettingsCard} section="mqtt" data=${s.mqtt} onSaved=${() => { reload(); setTimeout(reloadSys, 1500); }}>
        <span class="muted small">${!sys.mqtt.enabled ? "" : sys.mqtt.connected ? `✓ verbunden${s.mqtt.ha_discovery ? ` · ${sys.mqtt.ha_entities} Entitäten in Home Assistant` : ""}` : `✗ nicht verbunden${sys.mqtt.error ? ": " + sys.mqtt.error : ""}`}</span>
      <//>
    </div>`;
}

// ====================================================================== Rahmen
function Login({ setup, onDone, siteName, mail }) {
  const [u, setU] = useState(setup ? "admin" : "");
  const [p, setP] = useState(""), [p2, setP2] = useState(""), [code, setCode] = useState("");
  const [err, setErr] = useState(null), [busy, setBusy] = useState(false), [info, setInfo] = useState(null);
  const [mode, setMode] = useState("login");             // login, forgot (Code anfordern), reset (Code eingeben)
  const go = (m, text = null) => { setMode(m); setErr(null); setInfo(text); setP(""); setP2(""); setCode(""); };
  const run = async (fn) => { setErr(null); setBusy(true); try { await fn(); } catch (e) { setErr(e.message); } finally { setBusy(false); } };
  const post = (path, body) => api(`/api/auth/${path}`, { method: "POST", body });
  const submit = (e) => {
    e.preventDefault();
    if ((setup || mode === "reset") && p !== p2) return setErr("Die Passwörter stimmen nicht überein");
    if (mode === "forgot") return run(async () => { await post("forgot", { username: u }); go("reset", "Ist für diesen Benutzer eine E-Mail-Adresse hinterlegt, kommt der Code in den nächsten Minuten. Er gilt 15 Minuten."); });
    if (mode === "reset") return run(async () => { await post("reset", { username: u, code, new_password: p }); go("login", "Das neue Passwort gilt. Bitte anmelden."); });
    return run(async () => { await post(setup ? "setup" : "login", { username: u, password: p }); if (setup) location.hash = "#/setup"; onDone(); });
  };
  const link = (text, fn) => html`<button type="button" class="ghost small" onClick=${fn}>${text}</button>`;
  const user = html`<label class="f"><span>Benutzername</span><input value=${u} onInput=${e => setU(e.target.value)} autocomplete="username" autocapitalize="none" required /></label>`;
  const alerts = html`${info && html`<div class="alert">${info}</div>`}${err && html`<div class="alert err">${err}</div>`}`;
  const btn = (text) => html`<button class="primary" disabled=${busy} style="width:100%;justify-content:center">${text}</button>`;
  const fresh = html`<label class="f"><span>Neues Passwort (mind. 8 Zeichen)</span><input type="password" value=${p} onInput=${e => setP(e.target.value)} autocomplete="new-password" required minLength="8" /></label>
    <label class="f"><span>Passwort wiederholen</span><input type="password" value=${p2} onInput=${e => setP2(e.target.value)} autocomplete="new-password" required /></label>`;
  if (mode === "forgot") return html`<div class="center"><form class="card login" onSubmit=${submit}><h1>Passwort vergessen</h1>
    ${mail ? html`<p class="muted small">Sie bekommen einen Code an die E-Mail-Adresse, die für Ihren Benutzer hinterlegt ist.</p>${user}${alerts}${btn("Code per E-Mail senden")}` : ""}
    ${mail ? "" : html`<p>Am EMS ist kein Mailserver eingerichtet, deshalb gibt es hier keinen Code per E-Mail.</p>`}
    <div class="login-links">${link("Ich habe schon einen Code", () => go("reset"))}${link("Zurück zur Anmeldung", () => go("login"))}</div>
    <p class="muted small">Weder E-Mail noch Wiederherstellungscode? Ein Administrator kann das Passwort unter „Benutzer“ neu setzen, am Gerät selbst geht es mit <code>sudo ems-setup</code>.</p></form></div>`;
  if (mode === "reset") return html`<div class="center"><form class="card login" onSubmit=${submit}><h1>Neues Passwort</h1>${alerts}${user}
    <label class="f"><span>Code aus der E-Mail oder Wiederherstellungscode</span><input value=${code} onInput=${e => setCode(e.target.value)} autocomplete="one-time-code" autocapitalize="characters" required /></label>
    ${fresh}${btn("Passwort setzen")}<div class="login-links">${link("Zurück zur Anmeldung", () => go("login"))}</div></form></div>`;
  return html`<div class="center"><form class="card login" onSubmit=${submit}>
    <h1>${setup ? "Willkommen" : siteName || "EMS"}</h1>
    ${setup && html`<p class="muted">Bitte zuerst ein Administrator-Konto anlegen. Weitere Benutzer (z. B. nur Ansicht) können später hinzugefügt werden.</p>`}
    ${user}
    <label class="f"><span>Passwort</span><input type="password" value=${p} onInput=${e => setP(e.target.value)} autocomplete=${setup ? "new-password" : "current-password"} required=${setup} minLength=${setup ? 8 : undefined} /></label>
    ${setup && html`<label class="f"><span>Passwort wiederholen</span><input type="password" value=${p2} onInput=${e => setP2(e.target.value)} autocomplete="new-password" required /></label>`}
    ${alerts}${btn(setup ? "Konto anlegen" : "Anmelden")}
    ${!setup && html`<div class="login-links">${link("Passwort vergessen?", () => go("forgot"))}</div>`}
    ${webTls && location.protocol === "http:" && html`<p class="muted small">Diese Verbindung ist nicht verschlüsselt. <a href=${tlsUrl()}>Verschlüsselt öffnen</a></p>`}</form></div>`;
}

// Eigenes Konto: Passwort, E-Mail-Adresse und Wiederherstellungscode
function AccountDialog({ user, mail, onClose, onSaved }) {
  const [d, setD] = useState({ old_password: "", new_password: "" });
  const [m, setM] = useState({ email: user.email || "", password: "" }), [rp, setRp] = useState(""), [code, setCode] = useState(null), [busy, setBusy] = useState(false);
  const run = async (fn) => { setBusy(true); try { await fn(); } catch (e) { toast(e.message, true); } finally { setBusy(false); } };
  const change = () => run(async () => { await api("/api/auth/password", { method: "PUT", body: d }); toast("Passwort geändert – bitte neu anmelden"); setTimeout(() => location.reload(), 1200); });
  const saveMail = () => run(async () => { await api("/api/auth/account", { method: "PUT", body: m }); toast("Gespeichert"); setM({ ...m, password: "" }); onSaved(); });
  const recovery = () => run(async () => { setCode((await api("/api/auth/recovery", { method: "POST", body: { password: rp } })).code); setRp(""); onSaved(); });
  return html`<${Dialog} title="Mein Konto" onClose=${onClose} footer=${html`<button onClick=${onClose}>Schließen</button>`}>
    <p class="small muted" style="margin-top:0">Angemeldet als <strong>${user.username}</strong>, Berechtigung: ${user.role_name}</p>
    <h3>Passwort ändern</h3>
    <${Fields} data=${d} onChange=${(p, v) => setD(set(d, p, v))} fields=${[["old_password", "Bisheriges Passwort", "pw"], ["new_password", "Neues Passwort (mind. 8 Zeichen)", "pw"]]} />
    <button class="primary" disabled=${busy || !d.old_password || d.new_password.length < 8} onClick=${change}>Passwort ändern</button>
    <h3 style="margin-top:20px">Wiederherstellungscode</h3>
    <p class="small muted">Damit setzen Sie ein vergessenes Passwort auf der Anmeldeseite selbst neu, auch ohne E-Mail. Der Code gilt einmal. ${user.recovery ? "Ein Code ist vorhanden; ein neuer ersetzt ihn." : "Sie haben noch keinen Code."}</p>
    ${code ? html`<div class="alert" style="display:block"><strong class="rec-code">${code}</strong><div class="small">Jetzt aufschreiben oder im Passwort-Manager speichern. Der Code wird nur dieses eine Mal angezeigt.</div></div>`
      : html`<div class="row"><input type="password" style="flex:1;min-width:180px" value=${rp} placeholder="Passwort zur Bestätigung" aria-label="Passwort zur Bestätigung" autocomplete="current-password" onInput=${e => setRp(e.target.value)} /><button disabled=${busy || !rp} onClick=${recovery}>${user.recovery ? "Neuen Code erzeugen" : "Code erzeugen"}</button></div>`}
    <h3 style="margin-top:20px">E-Mail-Adresse</h3>
    <p class="small muted">Für den Code bei „Passwort vergessen“.${mail ? "" : " Dafür muss unter Alarme ein Mailserver eingetragen sein; derzeit fehlt er."}</p>
    <${Fields} data=${m} onChange=${(p, v) => setM(set(m, p, v))} fields=${[["email", "E-Mail", "text"], ["password", "Passwort zur Bestätigung", "pw"]]} />
    <button disabled=${busy || !m.password || (m.email || "") === (user.email || "")} onClick=${saveMail}>E-Mail speichern</button><//>`;
}

// ====================================================================== Farben (System → Farben)
function Colors({ onDemo }) {
  const [s, reload] = usePoll(() => api("/api/settings"), 0);
  const [d, setD] = useState(null);
  const [busy, setBusy] = useState(false);
  const [locked, setLocked] = useLock();
  useEffect(() => { if (s) setD({ ...(s.system.colors || {}) }); }, [s]);
  if (!s || !d) return html`<p class="muted">Lade …</p>`;
  const std = (k) => cssVar(stdColor(k));
  const cur = (k) => d[k] || std(k);
  const dirty = JSON.stringify(d) !== JSON.stringify(s.system.colors || {});
  const save = async (colors) => {
    setBusy(true);
    try { await api("/api/settings/system", { method: "PUT", body: { ...s.system, colors } }); toast("Farben gespeichert"); setLocked(true); reload(); onDemo(); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const discard = () => { setD({ ...(s.system.colors || {}) }); setLocked(true); };
  const set1 = (k, v) => { const n = { ...d }; if (!v || v.toLowerCase() === std(k).toLowerCase()) delete n[k]; else n[k] = v.toLowerCase(); setD(n); };
  const bar = (keys) => html`<div class="colorbar">${keys.map(([k, n]) => html`<div style=${`background:${cur(k)}`} title=${n}></div>`)}</div>
    <div class="legend">${keys.map(([k, n]) => html`<span><i class="key" style=${`background:${cur(k)}`}></i>${n}</span>`)}</div>`;
  return html`<h1>Farben</h1><${SysTabs} active="colors" />
    <p class="muted">Farben der Datenpunkte in Übersicht, Energie und Verlauf. Der Energiefluss der klassischen Ansicht zeigt mit Grün und Orange die Richtung. Gilt für alle Benutzer; die Standardfarben passen sich hellem und dunklem Modus an, eigene Farben gelten in beiden.</p>
    <div class="grid g2">
      <div class="card"><${BlockHead} title="Datenpunkte" locked=${locked} setLocked=${setLocked} dirty=${dirty} busy=${busy} onSave=${() => save(d)} onDiscard=${discard} /><${LockBox} locked=${locked}>
        <div class="scroll"><table><thead><tr><th>Datenpunkt</th><th>Farbe</th><th></th></tr></thead><tbody>
          ${COLOR_POINTS.map(([k, n]) => html`<tr><td><span class="swatch" style=${`background:${cur(k)};margin-right:8px`}></span>${n}</td>
            <td><input type="color" aria-label=${`Farbe ${n}`} value=${cur(k)} onInput=${e => set1(k, e.target.value)} /> <code class="small">${cur(k)}</code></td>
            <td class="r">${d[k] ? html`<button class="ghost small" onClick=${() => set1(k, null)}>Standard</button>` : html`<span class="muted small">Standard</span>`}</td></tr>`)}
        </tbody></table></div></${LockBox}>
        <${BlockFoot} show=${!locked && dirty} busy=${busy} onSave=${() => save(d)} onDiscard=${discard} />
        ${!locked && Object.keys(s.system.colors || {}).length > 0 && html`<div class="row" style="margin-top:8px"><button class="ghost" disabled=${busy} onClick=${() => confirm("Alle Farben auf Standard zurücksetzen?") && save({})}>Alle auf Standard</button></div>`}</div>
      <div class="card"><h2>Vorschau</h2>
        <h3 class="small">Verbrauch gedeckt aus</h3>${bar([["grid_import", "Netzbezug"], ["pv_direct", "PV direkt"], ["battery_discharge", "Speicher-Entladung"]])}
        <h3 class="small" style="margin-top:12px">Überschuss geht in</h3>${bar([["grid_export", "Einspeisung"], ["battery_charge", "Speicher-Ladung"]])}
        <h3 class="small" style="margin-top:12px">Leistung</h3>${bar([["pv", "PV"], ["grid", "Netz"], ["battery", "Speicher"], ["home", "Haus"], ["ev", "Wallbox"], ["heater", "Heizung"]])}
        <p class="muted small" style="margin-top:12px">Tipp: Ladung und Entladung des Speichers gut unterscheidbar wählen, z. B. gleiche Farbe hell/dunkel oder zwei verschiedene Farbtöne.</p></div>
    </div>`;
}

// ---------------------------------------------------------------------- Modbus-Scanner
const FC_NAME = { holding: "Holding-Register (FC 3)", input: "Input-Register (FC 4)", coil: "Coils (FC 1)", discrete: "Discrete Inputs (FC 2)" };
const FC_SHORT = { holding: "Holding", input: "Input", coil: "Coil", discrete: "Discrete" };
const SCAN_PRESETS = [
  ["Holding 0–999", [{ fc: "holding", start: 0, end: 999 }]],
  ["Input 0–999", [{ fc: "input", start: 0, end: 999 }]],
  ["Holding + Input 0–9999", [{ fc: "holding", start: 0, end: 9999 }, { fc: "input", start: 0, end: 9999 }]],
  ["SunSpec 40000–40999", [{ fc: "holding", start: 40000, end: 40999 }]],
  ["30000–39999 (häufig bei Wechselrichtern)", [{ fc: "holding", start: 30000, end: 39999 }, { fc: "input", start: 30000, end: 39999 }]],
  ["Coils + Discrete 0–999", [{ fc: "coil", start: 0, end: 999 }, { fc: "discrete", start: 0, end: 999 }]],
];
const SCAN_TYPES = ["u16", "i16", "u32", "i32", "f32", "u64", "i64", "f64", "str"];
const REGS_OF = { u16: 1, i16: 1, u32: 2, i32: 2, f32: 2, u64: 4, i64: 4, f64: 4, bool: 1 };
const regCount = (t, count) => t === "str" ? (+count || 8) : REGS_OF[t] || 1;
const isBitFc = (fc) => fc === "coil" || fc === "discrete";
const nfScan = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 4 });
const fmtScan = (v) => v == null ? "–" : typeof v === "string" ? `„${v}“` : !Number.isFinite(v) ? String(v)
  : (Math.abs(v) >= 1e9 || (v !== 0 && Math.abs(v) < 1e-4)) ? v.toExponential(3).replace(".", ",") : nfScan.format(v);
const regAscii = (r) => [r >> 8, r & 255].map(c => c >= 32 && c < 127 ? String.fromCharCode(c) : "·").join("");

function decodeRegs(regs, type, wo = "big") {
  if (type === "bool") return regs[0] == null ? null : regs[0] ? 1 : 0;
  const n = regCount(type, regs.length);
  if (regs.length < n || regs.slice(0, n).some(r => r == null)) return null;
  if (type === "str") {
    let s = "";
    for (const r of regs.slice(0, n)) for (const c of [r >> 8, r & 255]) { if (c === 0) return s.trim(); s += c >= 32 && c < 127 ? String.fromCharCode(c) : "·"; }
    return s.trim();
  }
  const w = wo === "little" ? regs.slice(0, n).reverse() : regs.slice(0, n);
  const dv = new DataView(new ArrayBuffer(n * 2));
  w.forEach((r, i) => dv.setUint16(i * 2, r));
  switch (type) {
    case "u16": return dv.getUint16(0); case "i16": return dv.getInt16(0);
    case "u32": return dv.getUint32(0); case "i32": return dv.getInt32(0); case "f32": return dv.getFloat32(0);
    case "u64": return Number(dv.getBigUint64(0)); case "i64": return Number(dv.getBigInt64(0)); case "f64": return dv.getFloat64(0);
  }
  return null;
}

// Zusammenhängende Register mit druckbarem Text (z. B. Hersteller, Modell, Seriennummer)
function findStrings(rows) {
  const out = []; let run = [];
  const flush = () => {
    if (run.length >= 3) {
      const t = decodeRegs(run.map(r => r.value), "str");
      if (t && (t.match(/[A-Za-z]/g) || []).length >= 3 && !t.includes("·")) out.push({ unit: run[0].unit, fc: run[0].fc, addr: run[0].addr, count: run.length, text: t });
    }
    run = [];
  };
  for (const r of rows) {
    if (isBitFc(r.fc)) { flush(); continue; }
    const hi = r.value >> 8, lo = r.value & 255;
    const ok = (hi >= 32 && hi < 127 || hi === 0) && (lo >= 32 && lo < 127 || lo === 0) && r.value !== 0;
    const prev = run.at(-1);
    if (ok && prev && (prev.unit !== r.unit || prev.fc !== r.fc || prev.addr + 1 !== r.addr)) flush();
    if (ok) run.push(r); else flush();
  }
  flush();
  return out;
}

const VALUE_KEYS = {
  inverter: ["pv_power", "ac_power", "energy_total_wh", "temperature", "rated_power", "frequency", "reactive_power", "power_factor"],
  hybrid: ["pv_power", "ac_power", "battery_power", "battery_soc", "grid_power", "energy_total_wh", "temperature", "battery_voltage", "battery_temperature"],
  ems: ["pv_power", "ac_power", "grid_power", "battery_power", "battery_soc"],
  meter: ["power", "energy_import_wh", "energy_export_wh", "voltage_l1", "voltage_l2", "voltage_l3", "current_l1", "current_l2", "current_l3", "power_l1", "power_l2", "power_l3", "frequency", "reactive_power", "power_factor"],
  wallbox: ["power", "status", "enabled", "phases", "max_current", "session_energy_wh", "energy_total_wh"],
  heater: ["power", "temperature", "energy_total_wh"],
  switch: ["power", "enabled"],
  heatpump: ["power", "temperature", "energy_total_wh"],
};
const ALL_VALUE_KEYS = ["pv_power", "ac_power", "grid_power", "power", "battery_power", "battery_soc", "rated_power", "max_charge_w", "max_discharge_w", "temperature",
  "energy_total_wh", "energy_import_wh", "energy_export_wh", "current_l1", "current_l2", "current_l3", "voltage_l1", "voltage_l2", "voltage_l3",
  "power_l1", "power_l2", "power_l3", "frequency", "reactive_power", "power_factor", "status", "enabled", "phases", "max_current", "session_energy_wh",
  "battery_voltage", "battery_current", "battery_temperature", "battery_soh", "battery_capacity_wh", "battery_charge_wh", "battery_discharge_wh", "battery_cell_v_min", "battery_cell_v_max"];
const VALUE_HINT = { pv_power: "W, ≥ 0", ac_power: "W, + = Abgabe ins Hausnetz", grid_power: "W, + = Bezug, − = Einspeisung", power: "W (Zähler: + = Bezug)",
  battery_power: "W, + = Laden, − = Entladen", battery_soc: "%", energy_total_wh: "Wh", energy_import_wh: "Wh", energy_export_wh: "Wh", session_energy_wh: "Wh",
  status: "0 kein Fahrzeug, 1 verbunden, 2 lädt, 3 Fehler", temperature: "°C", frequency: "Hz", max_current: "A", reactive_power: "var", power_factor: "0…1" };
const UNIT_GUESS = { power: "W", energy: "Wh", voltage: "V", current: "A", frequency: "Hz", temperature: "°C", soc: "%" };
const emptyProfile = () => ({ id: null, name: "", vendor: "", kind: "meter", unit_id: 1, port: 502, word_order: "big", points: [], values: {} });

function Scanner() {
  const [form, setForm] = useState(() => { try { return { ...{ host: "", port: 502, units: "1", ranges: SCAN_PRESETS[0][1], block: 32, thorough: true, identify: true, delay_ms: 0, timeout_s: 1.5 }, ...JSON.parse(localStorage.getItem("ems.scan") || "{}") }; } catch { return { host: "", port: 502, units: "1", ranges: SCAN_PRESETS[0][1], block: 32, thorough: true, identify: true, delay_ms: 0, timeout_s: 1.5 }; } });
  const [st, setSt] = useState(null);
  const [res, setRes] = useState(null);
  const [cat] = usePoll(() => api("/api/catalog"), 0);
  const [customs, reloadCustoms] = usePoll(() => api("/api/profiles/custom"), 0);
  const [filt, setFilt] = useState({ unit: "", fc: "", nonzero: false, changing: false, q: "", wo: "big", t32: "f32", sel: false });
  const [sel, setSel] = useState({});
  const [limit, setLimit] = useState(300);
  const [cmp, setCmp] = useState(null);        // Vergleichsprofil
  const [prof, setProf] = useState(null);       // Profil-Editor
  const [takeType, setTakeType] = useState("u16");
  const wasRunning = useRef(false);

  const loadStatus = useCallback(async () => {
    try {
      const s = await api("/api/scan"); setSt(s);
      if (wasRunning.current && !s.running) setRes(await api("/api/scan/results"));
      wasRunning.current = s.running;
    } catch (e) { toast(e.message, true); }
  }, []);
  useEffect(() => { loadStatus(); api("/api/scan/results").then(setRes).catch(() => {}); }, []);
  useEffect(() => { if (!st?.running) return; const t = setInterval(loadStatus, 800); return () => clearInterval(t); }, [st?.running]);

  const upd = (k, v) => setForm(f => { const n = { ...f, [k]: v }; localStorage.setItem("ems.scan", JSON.stringify(n)); return n; });
  const setRange = (i, k, v) => upd("ranges", form.ranges.map((r, j) => j === i ? { ...r, [k]: k === "fc" ? v : Math.max(0, Math.min(65535, parseInt(v, 10) || 0)) } : r));
  const total = form.ranges.reduce((a, r) => a + Math.max(0, r.end - r.start + 1), 0);
  const start = async () => {
    try { wasRunning.current = true; setSel({}); setLimit(300); setSt(await api("/api/scan", { method: "POST", body: form })); }
    catch (e) { wasRunning.current = false; toast(e.message, true); }
  };
  const refresh = async () => { try { wasRunning.current = true; setSt(await api("/api/scan/refresh", { method: "POST" })); } catch (e) { wasRunning.current = false; toast(e.message, true); } };
  const cancel = async () => { try { setSt(await api("/api/scan", { method: "DELETE" })); } catch (e) { toast(e.message, true); } };

  const rows = res?.results || [];
  const byKey = useMemo(() => { const m = new Map(); rows.forEach(r => m.set(`${r.unit}:${r.fc}:${r.addr}`, r.value)); return m; }, [res]);
  const regsAt = (unit, fc, addr, n) => Array.from({ length: n }, (_, i) => byKey.get(`${unit}:${fc}:${addr + i}`));
  const strings = useMemo(() => findStrings(rows), [res]);
  const units = [...new Set(rows.map(r => r.unit))];
  const cmpMap = useMemo(() => {
    const m = {}; if (!cmp) return m;
    Object.entries(cmp.points || {}).forEach(([k, p]) => {
      if (typeof p.addr !== "number") return;
      const n = regCount(p.type, p.count);
      for (let i = 0; i < n; i++) m[`${p.fc || "holding"}:${p.addr + i}`] = (p.label || k) + (n > 1 ? ` (${i + 1}/${n})` : "");
    });
    return m;
  }, [cmp]);
  const shown = rows.filter(r => (filt.unit === "" || r.unit === +filt.unit) && (!filt.fc || r.fc === filt.fc) && (!filt.nonzero || r.value !== 0)
    && (!filt.changing || r.changes > 0) && (!filt.sel || sel[`${r.unit}:${r.fc}:${r.addr}`])
    && (!filt.q || String(r.addr).startsWith(filt.q.trim()) || (cmpMap[`${r.fc}:${r.addr}`] || "").toLowerCase().includes(filt.q.trim().toLowerCase())));
  const selKeys = Object.keys(sel).filter(k => sel[k]);

  const openCmp = async (id) => { if (!id) { setCmp(null); return; } try { setCmp(await api(`/api/profiles/${id}`)); } catch (e) { toast(e.message, true); } };
  const fromProfile = (p, keepId) => ({
    id: keepId ? p.id : null, name: keepId ? p.name : `${p.name} (erweitert)`, vendor: p.vendor || "", kind: p.kind || "meter",
    unit_id: p.defaults?.unit_id ?? 1, port: p.defaults?.port ?? 502, word_order: p.defaults?.word_order || "big",
    points: Object.entries(p.points || {}).filter(([, q]) => typeof q.addr === "number").map(([k, q]) => ({ key: k, label: q.label || "", addr: q.addr, fc: q.fc || "holding", type: q.type || "u16", count: q.count || "", scale: q.scale ?? "", uom: q.uom || "", word_order: q.word_order || "", unit: q.unit ?? "" })),
    values: Object.fromEntries(Object.entries(p.values || {}).filter(([, v]) => typeof v === "string" || typeof v === "number").map(([k, v]) => [k, String(v)])),
  });
  const takeSelected = () => {
    const base = prof || { ...emptyProfile(), unit_id: +(filt.unit || units[0] || 1), port: st?.params?.port || 502, word_order: filt.wo };
    const pts = [...base.points];
    const used = new Set(pts.map(p => p.key));
    selKeys.map(k => k.split(":")).sort((a, b) => a[0] - b[0] || +a[2] - +b[2]).forEach(([u, fc, a]) => {
      const addr = +a; if (pts.some(p => p.addr === addr && p.fc === fc)) return;
      let key = `${fc === "holding" ? "r" : fc === "input" ? "i" : fc === "coil" ? "c" : "d"}${addr}`; let n = 2; while (used.has(key)) key = `${key}_${n++}`; used.add(key);
      pts.push({ key, label: cmpMap[`${fc}:${addr}`]?.replace(/ \(\d+\/\d+\)$/, "") || "", addr, fc, type: isBitFc(fc) ? "bool" : takeType, count: takeType === "str" ? 8 : "", scale: "", uom: "", word_order: "", unit: +u !== base.unit_id ? +u : "" });
    });
    setProf({ ...base, points: pts }); setSel({});
    toast(`${pts.length - base.points.length} Datenpunkte übernommen – unten im Profil benennen`);
  };

  const presetDevice = (drv, extra = {}) => {
    sessionStorage.setItem("ems.addPreset", JSON.stringify({ driver: drv, host: st?.params?.host || form.host, port: st?.params?.port || form.port, ...extra }));
    location.hash = "#/devices";
  };
  const delCustom = async (p) => {
    if (!confirm(`Eigenes Profil „${p.name}“ löschen?`)) return;
    try { await api(`/api/profiles/custom/${p.id}`, { method: "DELETE" }); toast("Profil gelöscht"); reloadCustoms(); } catch (e) { toast(e.message, true); }
  };
  const editCustom = async (p) => { try { setProf(fromProfile(await api(`/api/profiles/${p.id}`), true)); setTimeout(() => document.getElementById("scan-prof")?.scrollIntoView({ behavior: "smooth" }), 50); } catch (e) { toast(e.message, true); } };
  const profiles = (cat || []).filter(c => c.protocol === "modbus").sort((a, b) => `${a.vendor} ${a.name}`.localeCompare(`${b.vendor} ${b.name}`));

  return html`<h1>Modbus-Scanner</h1>
    <p class="muted">Sucht in einem Gerät nach vorhandenen Modbus-Registern (nur lesen). Gefundene Register lassen sich benennen und als eigenes Geräteprofil speichern; das Profil steht danach unter „Gerät hinzufügen“ zur Auswahl. Bekannte Geräte werden zusätzlich erkannt, und ein vorhandenes Profil kann als Vergleich und Vorlage dienen.</p>
    <div class="card"><h2>1 · Suche</h2>
      <div class="fields">
        <label class="f"><span>IP-Adresse / Hostname</span><input value=${form.host} placeholder="192.168.1.50" onInput=${e => upd("host", e.target.value.trim())} /></label>
        <label class="f"><span>Port</span><input type="number" min="1" max="65535" value=${form.port} onInput=${e => upd("port", +e.target.value || 502)} /></label>
        <label class="f"><span>Unit-IDs</span><input value=${form.units} placeholder="1, 3-5, 247" onInput=${e => upd("units", e.target.value)} /><small class="muted">mehrere mit Komma, Bereiche mit Bindestrich</small></label>
      </div>
      <h3 class="small" style="margin:14px 0 6px">Adressbereiche (0-basiert, wie im Profil)</h3>
      <div class="scroll"><table><thead><tr><th>Registerart</th><th>von</th><th>bis</th><th class="r">Adressen</th><th></th></tr></thead><tbody>
        ${form.ranges.map((r, i) => html`<tr>
          <td><select aria-label="Registerart" value=${r.fc} onChange=${e => setRange(i, "fc", e.target.value)}>${Object.entries(FC_NAME).map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select></td>
          <td><input type="number" aria-label="von" style="width:100px" min="0" max="65535" value=${r.start} onInput=${e => setRange(i, "start", e.target.value)} /></td>
          <td><input type="number" aria-label="bis" style="width:100px" min="0" max="65535" value=${r.end} onInput=${e => setRange(i, "end", e.target.value)} /></td>
          <td class="r">${nf0.format(Math.max(0, r.end - r.start + 1))}</td>
          <td class="r">${form.ranges.length > 1 && html`<button class="ghost small" onClick=${() => upd("ranges", form.ranges.filter((_, j) => j !== i))}>Entfernen</button>`}</td></tr>`)}
      </tbody></table></div>
      <div class="row" style="margin-top:8px;flex-wrap:wrap">
        <button class="ghost rw" onClick=${() => upd("ranges", [...form.ranges, { fc: "holding", start: 0, end: 99 }])}>+ Bereich</button>
        <select aria-label="Vorlage für Bereiche" value="" onChange=${e => { const p = SCAN_PRESETS[+e.target.value]; if (p) upd("ranges", p[1]); }}>
          <option value="">Vorlage wählen …</option>${SCAN_PRESETS.map(([n], i) => html`<option value=${i}>${n}</option>`)}</select>
      </div>
      <details style="margin-top:12px"><summary>Erweitert</summary>
        <div class="fields" style="margin-top:8px">
          <label class="f"><span>Blockgröße (Register je Anfrage)</span><input type="number" min="1" max="125" value=${form.block} onInput=${e => upd("block", Math.max(1, Math.min(125, +e.target.value || 32)))} /><small class="muted">kleiner wählen, wenn das Gerät große Anfragen ablehnt</small></label>
          <label class="f"><span>Pause zwischen Anfragen (ms)</span><input type="number" min="0" max="5000" value=${form.delay_ms} onInput=${e => upd("delay_ms", +e.target.value || 0)} /></label>
          <label class="f"><span>Zeitlimit je Anfrage (s)</span><input type="number" min="0.3" max="10" step="0.1" value=${form.timeout_s} onInput=${e => upd("timeout_s", +e.target.value || 1.5)} /></label>
          <label class="check"><input type="checkbox" checked=${form.thorough} onChange=${e => upd("thorough", e.target.checked)} /><span>Gründlich – jedes einzelne Register eingrenzen <small class="muted">(ausschalten für große Bereiche: schneller, überspringt aber Lücken in Gruppen von 8 Registern)</small></span></label>
          <label class="check"><input type="checkbox" checked=${form.identify} onChange=${e => upd("identify", e.target.checked)} /><span>Bekannte Geräte erkennen</span></label>
        </div></details>
      <div class="row" style="margin-top:12px;flex-wrap:wrap">
        ${st?.running ? html`<button onClick=${cancel}>Abbrechen</button>` : html`<button class="primary" disabled=${!form.host || !total} onClick=${start}>Suche starten</button>`}
        <span class="muted small">${nf0.format(total)} Adressen je Unit-ID · nur lesend · bei Geräten, die das EMS schon abfragt, wird deren Verbindung mitbenutzt</span></div>
      ${st?.running && html`<div class="meter" style="margin-top:10px"><div style=${`width:${st.progress * 100}%`}></div></div>
        <p class="small muted">${st.phase} · ${Math.round(st.progress * 100)} % · ${nf0.format(st.found)} Register · ${nf0.format(st.requests)} Anfragen</p>`}
      ${st?.error && html`<div class="alert">${st.error}</div>`}
      ${st?.log?.length > 0 && html`<details style="margin-top:8px" open=${!res?.results?.length}><summary>Protokoll</summary><pre class="small" style="white-space:pre-wrap;max-height:180px;overflow:auto">${st.log.join("\n")}</pre></details>`}
    </div>

    ${(st?.identified?.length > 0 || strings.length > 0) && html`<div class="card"><h2>Erkannt</h2>
      ${st.identified.map(r => html`<div class="row" style="margin-bottom:6px"><span class="badge">${KIND[r.kind] || r.kind || "Gerät"}</span><strong>${r.name}</strong><span class="muted small">Unit ${r.unit_id}${r.detail ? ` · ${r.detail}` : ""}</span>
        <span class="spacer"></span><button class="ghost small" onClick=${() => openCmp(r.driver.split("@")[0])} disabled=${!profiles.some(p => p.id === r.driver.split("@")[0])}>Vergleichen</button>
        <button class="small" onClick=${() => presetDevice(r.driver, { unit_id: r.unit_id, name: r.name })}>Als Gerät anlegen</button></div>`)}
      ${strings.length > 0 && html`<h3 class="small" style="margin:10px 0 4px">Texte im Gerät</h3><ul class="small" style="margin:0;padding-left:18px">
        ${strings.slice(0, 12).map(s => html`<li>Unit ${s.unit} · ${FC_SHORT[s.fc]} ${s.addr}–${s.addr + s.count - 1}: <strong>${s.text}</strong></li>`)}</ul>`}
    </div>`}

    ${rows.length > 0 && html`<div class="card"><h2>2 · Gefundene Register <span class="muted small">(${nf0.format(rows.length)}${res.refreshes ? `, ${res.refreshes}× neu gelesen` : ""})</span></h2>
      <div class="row" style="flex-wrap:wrap;gap:8px;margin-bottom:8px">
        <select aria-label="Unit-ID" value=${filt.unit} onChange=${e => setFilt({ ...filt, unit: e.target.value })}><option value="">alle Units</option>${units.map(u => html`<option value=${u}>Unit ${u}</option>`)}</select>
        <select aria-label="Registerart" value=${filt.fc} onChange=${e => setFilt({ ...filt, fc: e.target.value })}><option value="">alle Arten</option>${Object.entries(FC_SHORT).map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select>
        <input aria-label="Adresse oder Name suchen" placeholder="Adresse / Name" style="width:140px" value=${filt.q} onInput=${e => setFilt({ ...filt, q: e.target.value })} />
        <label class="small"><input type="checkbox" checked=${filt.nonzero} onChange=${e => setFilt({ ...filt, nonzero: e.target.checked })} /> nur ≠ 0</label>
        <label class="small" title="Erst „Werte neu lesen“"><input type="checkbox" checked=${filt.changing} onChange=${e => setFilt({ ...filt, changing: e.target.checked })} /> nur veränderliche</label>
        <label class="small"><input type="checkbox" checked=${filt.sel} onChange=${e => setFilt({ ...filt, sel: e.target.checked })} /> nur ausgewählte</label>
        <span class="spacer"></span>
        <button onClick=${refresh} disabled=${st?.running} title="Gefundene Register erneut lesen: veränderliche Werte sind meist Messwerte">Werte neu lesen</button>
      </div>
      <div class="row" style="flex-wrap:wrap;gap:8px;margin-bottom:8px">
        <label class="small">32 Bit als <select aria-label="32-Bit-Darstellung" value=${filt.t32} onChange=${e => setFilt({ ...filt, t32: e.target.value })}>${["f32", "u32", "i32"].map(t => html`<option value=${t}>${t}</option>`)}</select></label>
        <label class="small">Wortfolge <select aria-label="Wortreihenfolge" value=${filt.wo} onChange=${e => setFilt({ ...filt, wo: e.target.value })}><option value="big">high word zuerst</option><option value="little">low word zuerst</option></select></label>
        <label class="small">Vergleich mit Profil <select aria-label="Vergleichsprofil" style="max-width:260px" value=${cmp?.id || ""} onChange=${e => openCmp(e.target.value)}>
          <option value="">–</option>${profiles.map(p => html`<option value=${p.id.split("@")[0]}>${p.vendor} – ${p.name}</option>`)}</select></label>
        ${cmp && html`<button class="ghost small" onClick=${() => { setProf(fromProfile(cmp, !!cmp.custom)); setTimeout(() => document.getElementById("scan-prof")?.scrollIntoView({ behavior: "smooth" }), 50); }}>Als Vorlage für eigenes Profil</button>`}
      </div>
      <div class="scroll"><table class="small"><thead><tr>
        <th><input type="checkbox" aria-label="alle sichtbaren auswählen" checked=${shown.length > 0 && shown.slice(0, limit).every(r => sel[`${r.unit}:${r.fc}:${r.addr}`])}
          onChange=${e => { const n = { ...sel }; shown.slice(0, limit).forEach(r => { n[`${r.unit}:${r.fc}:${r.addr}`] = e.target.checked; }); setSel(n); }} /></th>
        <th>Unit</th><th>Art</th><th class="r">Adresse</th><th>Hex</th><th class="r">u16</th><th class="r">i16</th><th>Text</th><th class="r">${filt.t32} (ab hier)</th><th class="r">Änd.</th>${cmp && html`<th>${cmp.name}</th>`}</tr></thead><tbody>
        ${shown.slice(0, limit).map(r => { const k = `${r.unit}:${r.fc}:${r.addr}`; const bit = isBitFc(r.fc);
          return html`<tr class=${r.changes ? "hl" : ""}>
            <td><input type="checkbox" aria-label=${`Register ${r.addr} auswählen`} checked=${!!sel[k]} onChange=${e => setSel({ ...sel, [k]: e.target.checked })} /></td>
            <td>${r.unit}</td><td>${FC_SHORT[r.fc]}</td><td class="r"><code>${r.addr}</code></td>
            <td><code>${bit ? (r.value ? "1" : "0") : r.value.toString(16).toUpperCase().padStart(4, "0")}</code></td>
            <td class="r">${r.value}</td><td class="r">${bit ? "" : (r.value << 16) >> 16}</td><td><code>${bit ? "" : regAscii(r.value)}</code></td>
            <td class="r">${bit ? "" : fmtScan(decodeRegs(regsAt(r.unit, r.fc, r.addr, 2), filt.t32, filt.wo))}</td>
            <td class="r">${r.changes ? html`<span title=${`erster Wert ${r.first}`}>${r.changes}×</span>` : ""}</td>
            ${cmp && html`<td>${cmpMap[`${r.fc}:${r.addr}`] || ""}</td>`}</tr>`; })}
      </tbody></table></div>
      ${shown.length > limit && html`<p><button class="ghost" onClick=${() => setLimit(limit + 500)}>Weitere ${nf0.format(Math.min(500, shown.length - limit))} von ${nf0.format(shown.length - limit)} anzeigen</button></p>`}
      ${!shown.length && html`<p class="muted">Keine Register für diese Auswahl.</p>`}
      <div class="row" style="margin-top:10px;flex-wrap:wrap">
        <label class="small">Übernehmen als <select aria-label="Datentyp für Übernahme" value=${takeType} onChange=${e => setTakeType(e.target.value)}>${SCAN_TYPES.map(t => html`<option value=${t}>${t}</option>`)}</select></label>
        <button class="primary" disabled=${!selKeys.length} onClick=${takeSelected}>${selKeys.length ? `${selKeys.length} ausgewählte Register ins Profil übernehmen` : "Register auswählen und ins Profil übernehmen"}</button>
        ${selKeys.length > 0 && html`<button class="ghost" onClick=${() => setSel({})}>Auswahl aufheben</button>`}
      </div>
      <p class="small muted">Tipp: Erst suchen, dann am Gerät etwas ändern (z. B. Verbraucher einschalten) und „Werte neu lesen“ – veränderliche Register werden markiert. Bei 32-Bit-Werten das erste Register auswählen und den Datentyp passend wählen.</p>
    </div>`}

    <div class="card" id="scan-prof"><h2>3 · Eigenes Geräteprofil</h2>
      ${prof ? html`<${ProfileEditor} prof=${prof} setProf=${setProf} regsAt=${regsAt} hasScan=${rows.length > 0}
          onSaved=${(id) => { reloadCustoms(); setProf(p => ({ ...p, id })); }} onDevice=${(id) => presetDevice(id, { unit_id: prof.unit_id, name: prof.name })} />`
        : html`<p class="muted">Register oben auswählen und übernehmen, ein vorhandenes Profil als Vorlage verwenden oder <button class="ghost small rw" onClick=${() => setProf({ ...emptyProfile(), port: st?.params?.port || 502 })}>leer beginnen</button>.</p>`}
      ${customs?.length > 0 && html`<h3 class="small" style="margin:16px 0 6px">Gespeicherte eigene Profile</h3>
        <div class="scroll"><table class="small"><thead><tr><th>Profil</th><th>Art</th><th class="r">Punkte</th><th>verwendet von</th><th></th></tr></thead><tbody>
          ${customs.map(p => html`<tr><td><strong>${p.name}</strong> <span class="muted">${p.vendor || ""}</span>${p.error && html`<div class="alert small">${p.error}</div>`}</td><td>${KIND[p.kind] || p.kind || ""}</td><td class="r">${p.points ?? ""}</td>
            <td>${(p.used_by || []).join(", ") || html`<span class="muted">–</span>`}</td>
            <td class="r" style="white-space:nowrap"><button class="ghost small" onClick=${() => editCustom(p)}>Bearbeiten</button>
              <a class="small" href=${`/api/profiles/${p.id}/yaml`} download>YAML</a>
              <button class="ghost small" onClick=${() => presetDevice(p.id, { name: p.name })}>Gerät anlegen</button>
              <button class="ghost small" onClick=${() => delCustom(p)}>Löschen</button></td></tr>`)}
        </tbody></table></div>`}
    </div>`;
}

function ProfileEditor({ prof, setProf, regsAt, hasScan, onSaved, onDevice }) {
  const [busy, setBusy] = useState(false);
  const [allValues, setAllValues] = useState(false);
  const [exprMode, setExprMode] = useState({});
  const upd = (k, v) => setProf({ ...prof, [k]: v });
  const updPt = (i, k, v) => setProf({ ...prof, points: prof.points.map((p, j) => j === i ? { ...p, [k]: v } : p) });
  const preview = (p) => {
    if (!hasScan) return null;
    const unit = p.unit !== "" && p.unit != null ? +p.unit : +prof.unit_id;
    const v = decodeRegs(regsAt(unit, p.fc, +p.addr, regCount(p.type, p.count)), p.type, p.word_order || prof.word_order);
    if (v == null || typeof v === "string") return v;
    const s = parseFloat(String(p.scale).replace(",", "."));
    return Number.isFinite(s) && p.scale !== "" ? v * s : v;
  };
  const pointVals = Object.fromEntries(prof.points.map(p => [p.key, preview(p)]));
  const keys = allValues ? ALL_VALUE_KEYS : [...new Set([...(VALUE_KEYS[prof.kind] || []), ...Object.keys(prof.values).filter(k => prof.values[k])])];
  const simple = (e) => { const m = /^\s*(-?)\s*([a-z][a-z0-9_]*)\s*$/.exec(e || ""); return m && prof.points.some(p => p.key === m[2]) ? { neg: !!m[1], key: m[2] } : null; };
  const setVal = (k, v) => setProf({ ...prof, values: { ...prof.values, [k]: v } });
  const save = async () => {
    setBusy(true);
    try {
      const r = await api("/api/profiles/custom", { method: "PUT", body: { ...prof, new: !prof.id } });
      toast("Profil gespeichert – steht jetzt unter „Gerät hinzufügen“ zur Auswahl"); onSaved(r.id);
    } catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  return html`
    <div class="fields">
      <label class="f"><span>Profilname</span><input value=${prof.name} placeholder="z. B. Wärmepumpe Keller" onInput=${e => upd("name", e.target.value)} />${prof.id && html`<small class="muted">gespeichert als ${prof.id}</small>`}</label>
      <label class="f"><span>Hersteller</span><input value=${prof.vendor} placeholder="Eigenes Profil" onInput=${e => upd("vendor", e.target.value)} /></label>
      <label class="f"><span>Geräteart</span><select value=${prof.kind} onChange=${e => upd("kind", e.target.value)}>${Object.entries(KIND).filter(([k]) => VALUE_KEYS[k]).map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select></label>
      <label class="f"><span>Unit-ID</span><input type="number" min="0" max="255" value=${prof.unit_id} onInput=${e => upd("unit_id", +e.target.value)} /></label>
      <label class="f"><span>Port</span><input type="number" min="1" max="65535" value=${prof.port} onInput=${e => upd("port", +e.target.value || 502)} /></label>
      <label class="f"><span>Wortreihenfolge (32/64 Bit)</span><select value=${prof.word_order} onChange=${e => upd("word_order", e.target.value)}><option value="big">high word zuerst (üblich)</option><option value="little">low word zuerst</option></select></label>
    </div>
    <h3 class="small" style="margin:14px 0 6px">Datenpunkte</h3>
    ${!prof.points.length && html`<p class="muted small">Noch keine Datenpunkte – oben Register auswählen und übernehmen, oder einen leeren Punkt anlegen.</p>`}
    ${prof.points.length > 0 && html`<div class="scroll"><table class="small"><thead><tr><th>Kurzname</th><th>Bezeichnung</th><th>Art</th><th>Adresse</th><th>Typ</th><th>Faktor</th><th>Einheit</th><th class="r">${hasScan ? "Wert (Scan)" : ""}</th><th></th></tr></thead><tbody>
      ${prof.points.map((p, i) => html`<tr>
        <td><input aria-label="Kurzname" style="width:110px" value=${p.key} onInput=${e => updPt(i, "key", e.target.value.toLowerCase().replace(/[^a-z0-9_]/g, "_"))} /></td>
        <td><input aria-label="Bezeichnung" style="width:160px" value=${p.label} placeholder="Anzeigename" onInput=${e => updPt(i, "label", e.target.value)} /></td>
        <td><select aria-label="Registerart" value=${p.fc} onChange=${e => updPt(i, "fc", e.target.value)}>${Object.entries(FC_SHORT).map(([k, n]) => html`<option value=${k}>${n}</option>`)}</select></td>
        <td><input aria-label="Adresse" type="number" style="width:80px" min="0" max="65535" value=${p.addr} onInput=${e => updPt(i, "addr", +e.target.value)} /></td>
        <td>${isBitFc(p.fc) ? html`<span class="muted">bool</span>` : html`<select aria-label="Datentyp" value=${p.type} onChange=${e => updPt(i, "type", e.target.value)}>${SCAN_TYPES.map(t => html`<option value=${t}>${t}</option>`)}</select>
          ${p.type === "str" && html` <input aria-label="Anzahl Register" type="number" min="1" max="64" style="width:52px" title="Register" value=${p.count || 8} onInput=${e => updPt(i, "count", +e.target.value)} />`}
          ${REGS_OF[p.type] > 1 && html` <select aria-label="Wortreihenfolge" title="Wortreihenfolge" value=${p.word_order || ""} onChange=${e => updPt(i, "word_order", e.target.value)}><option value="">Profil</option><option value="big">high</option><option value="little">low</option></select>`}`}</td>
        <td><input aria-label="Faktor" style="width:64px" placeholder="1" value=${p.scale} onInput=${e => updPt(i, "scale", e.target.value)} /></td>
        <td><input aria-label="Einheit" style="width:52px" list="scan-units" value=${p.uom} onInput=${e => updPt(i, "uom", e.target.value)} /></td>
        <td class="r">${hasScan ? fmtScan(pointVals[p.key]) : ""}</td>
        <td class="r"><button class="ghost small" aria-label="Datenpunkt entfernen" onClick=${() => setProf({ ...prof, points: prof.points.filter((_, j) => j !== i) })}>×</button></td></tr>`)}
    </tbody></table></div>`}
    <datalist id="scan-units">${["W", "kW", "Wh", "kWh", "V", "A", "Hz", "°C", "%", "var", "VA", "s"].map(u => html`<option value=${u} />`)}</datalist>
    <button class="ghost small" style="margin-top:6px" onClick=${() => setProf({ ...prof, points: [...prof.points, { key: `p${prof.points.length + 1}`, label: "", addr: 0, fc: "holding", type: "u16", count: "", scale: "", uom: "", word_order: "", unit: "" }] })}>+ Datenpunkt</button>
    <p class="small muted">Faktor = Umrechnung in die Einheit (z. B. 0,1 bei Zehntel-Werten). Alle Datenpunkte erscheinen mit Bezeichnung in der Geräteansicht und lassen sich als Kachel wählen.</p>

    <h3 class="small" style="margin:14px 0 6px">Werte für die Anlage <span class="muted">(was das EMS für Bilanz und Regelung nutzt)</span></h3>
    <div class="scroll"><table class="small"><thead><tr><th>Wert</th><th>Datenpunkt</th><th>Vorzeichen</th><th class="r">${hasScan ? "Ergebnis" : ""}</th></tr></thead><tbody>
      ${keys.map(k => { const e = prof.values[k] || ""; const s = simple(e); const free = exprMode[k] || (e && !s);
        const res = s && pointVals[s.key] != null && typeof pointVals[s.key] === "number" ? (s.neg ? -pointVals[s.key] : pointVals[s.key]) : null;
        return html`<tr><td>${METRIC[k] || k}<div class="muted">${VALUE_HINT[k] || ""}</div></td>
          <td>${free ? html`<input aria-label=${`Ausdruck ${k}`} style="width:220px" value=${e} placeholder="z. B. bezug - einspeisung" onInput=${ev => setVal(k, ev.target.value)} />
              <button class="ghost small" onClick=${() => { setExprMode({ ...exprMode, [k]: false }); if (!simple(e)) setVal(k, ""); }}>Liste</button>`
            : html`<select aria-label=${`Datenpunkt für ${k}`} value=${s?.key || ""} onChange=${ev => ev.target.value === "__expr" ? setExprMode({ ...exprMode, [k]: true }) : setVal(k, ev.target.value ? (s?.neg ? "-" : "") + ev.target.value : "")}>
              <option value="">– nicht verwenden –</option>${prof.points.map(p => html`<option value=${p.key}>${p.label || p.key}</option>`)}<option value="__expr">Ausdruck …</option></select>`}</td>
          <td>${!free && s && html`<label><input type="checkbox" checked=${s.neg} onChange=${ev => setVal(k, (ev.target.checked ? "-" : "") + s.key)} /> umkehren</label>`}</td>
          <td class="r">${hasScan && res != null ? fmtScan(res) : ""}</td></tr>`; })}
    </tbody></table></div>
    <label class="small"><input type="checkbox" checked=${allValues} onChange=${e => setAllValues(e.target.checked)} /> alle Werte anzeigen</label>
    <p class="small muted">Ausdrücke rechnen mit den Kurznamen, z. B. <code>bezug - einspeisung</code> oder <code>p_dc1 + p_dc2</code>. Ein Gerät mit eigenem Profil wird wie jedes neue Gerät nur gelesen.</p>
    <div class="row" style="margin-top:10px;flex-wrap:wrap">
      <button class="primary" disabled=${busy || !prof.name.trim() || !prof.points.length} onClick=${save}>${prof.id ? "Profil speichern" : "Als neues Profil speichern"}</button>
      ${prof.id && html`<button onClick=${() => onDevice(prof.id)}>Gerät mit diesem Profil anlegen</button>`}
      <button class="ghost" onClick=${() => confirm("Profil-Editor leeren? Nicht gespeicherte Änderungen gehen verloren.") && setProf(null)}>Schließen</button>
    </div>`;
}

// ====================================================================== Fahrzeuge & Ladekarten
const VEH_FIELDS = (cfg) => [
  ["name", "Name", "text", { placeholder: "z. B. Familienauto" }],
  ["plate", "Kennzeichen", "text", { placeholder: "optional" }],
  ["capacity_kwh", "Akkukapazität", "num", { unit: "kWh", help: "für die Anzeige der Reichweite/Restladung" }],
  ["mode", "Lademodus an der Wallbox", "sel", { nullable: true, options: MODES.wallbox, help: "leer = Einstellung der Wallbox bleibt" }],
  ["priority", "Priorität", "num", { digits: 0, help: "höher = bekommt Überschuss zuerst; gleiche Priorität = Leistung wird gleichmäßig geteilt. Leer = Priorität der Wallbox" }],
  ["min_current", "Mindeststrom", "num", { unit: "A", help: "manche Fahrzeuge laden erst ab 8 A zuverlässig" }],
  ["max_current", "Höchststrom", "num", { unit: "A", help: "z. B. Ladegerät des Fahrzeugs nur 16 A" }],
  ["phases", "Phasen", "sel", { nullable: true, num: true, options: [[1, "1-phasig"], [3, "3-phasig"]], help: "wie das Fahrzeug lädt" }],
  ["min_soc", "Mindest-SOC (sofort laden bis)", "num", { unit: "%", help: "darunter lädt die Wallbox sofort mit voller Leistung – braucht eine Wallbox/ein Fahrzeug, das den SOC meldet (ISO 15118, OCPP SoC)" }],
  ["target_soc", "Ziel-SOC (Laden beenden bei)", "num", { unit: "%", help: "danach wird die Ladung gestoppt" }],
];
const CARD_FIELDS = (vehicles, types) => [
  ["token", "Kennung", "text", { placeholder: "z. B. 04A1B2C3 (RFID-UID), VID:… oder eMAID", help: "Groß-/Kleinschreibung und Leerzeichen egal" }],
  ["type", "Art", "sel", { options: Object.entries(types) }],
  ["label", "Bezeichnung", "text", { placeholder: "z. B. Karte Partner" }],
  ["vehicle_id", "Fahrzeug", "sel", { nullable: true, options: vehicles.map(v => [v.id, v.name]), help: "Wird mit dieser Kennung geladen, gilt das Fahrzeugprofil" }],
  ["valid_to", "Gültig bis", "text", { placeholder: "JJJJ-MM-TT, leer = unbegrenzt" }],
  ["allowed", "Laden erlaubt", "bool", { help: "aus = Karte gesperrt" }],
];

const EV_TRANSFER = { AC_single_phase: "AC 1-phasig", AC_two_phase: "AC 2-phasig", AC_three_phase: "AC 3-phasig", DC: "DC", AC_BPT: "AC bidirektional", DC_BPT: "DC bidirektional", AC_BPT_DER: "AC bidirektional (Netz)", AC_DER: "AC (Netz)", DC_BPT_DER: "DC bidirektional (Netz)", DC_ACDP: "DC (Pantograf)", DC_ACDP_BPT: "DC bidirektional (Pantograf)", WPT: "induktiv" };

function Vehicles({ user }) {
  const admin = user.role === "admin";
  const [d, reload] = usePoll(() => api("/api/vehicles"), 5000);
  const [form, setForm] = useState(null);           // {what: "vehicle"|"card", idx, data}
  const [range, setRange] = useState({ start: new Date(Date.now() - 30 * 864e5).toISOString().slice(0, 10), end: "", vehicle: "" });
  const qs = `start=${range.start || ""}&end=${range.end || ""}&vehicle=${range.vehicle || ""}`;
  const [ses, reloadS] = usePoll(() => api(`/api/charge-sessions?${qs}`), 30000, [qs]);
  if (!d) return html`<p class="muted">Lade …</p>`;
  const vname = (id) => d.vehicles.find(v => v.id === id)?.name;
  const save = async (next, msg = "Gespeichert") => {
    try { await api("/api/vehicles", { method: "PUT", body: next }); toast(msg); setForm(null); reload(); return true; } catch (e) { toast(e.message, true); return false; } };
  const cfg = { settings: d.settings, vehicles: d.vehicles, cards: d.cards };
  const submit = () => {
    const list = [...cfg[form.what === "vehicle" ? "vehicles" : "cards"]];
    if (form.idx == null) list.push(form.data); else list[form.idx] = form.data;
    save({ ...cfg, [form.what === "vehicle" ? "vehicles" : "cards"]: list });
  };
  const remove = (what, idx, name) => {
    if (!confirm(`${what === "vehicle" ? "Fahrzeug" : "Kennung"} „${name}“ löschen?${what === "vehicle" ? " Zugeordnete Karten bleiben, ohne Fahrzeug." : ""}`)) return;
    const key = what === "vehicle" ? "vehicles" : "cards";
    save({ ...cfg, [key]: cfg[key].filter((_, i) => i !== idx) }, "Gelöscht");
  };
  const newVehicle = () => { let n = d.vehicles.length + 1; while (d.vehicles.some(v => v.id === `ev${n}`)) n++;
    setForm({ what: "vehicle", data: { id: `ev${n}`, name: "", mode: null, priority: null, min_current: null, max_current: null, phases: null, capacity_kwh: null, target_soc: null, min_soc: null } }); };
  const newCard = (token = "", type = "rfid") => setForm({ what: "card", data: { token, type, label: "", vehicle_id: null, allowed: true, valid_to: null } });
  const assign = async (wb, vid) => { try { await api(`/api/devices/${wb.id}/vehicle`, { method: "PUT", body: { vehicle_id: vid || null } }); reload(); } catch (e) { toast(e.message, true); } };
  const sumE = (ses?.sessions || []).reduce((a, r) => a + (r.energy_wh || 0), 0), sumPv = (ses?.sessions || []).reduce((a, r) => a + (r.pv_wh || 0), 0);
  const dur = (r) => { const s = ((r.stop_ts || Date.now() / 1000) - r.start_ts) / 60; return s >= 60 ? `${Math.floor(s / 60)} h ${pad(Math.round(s % 60))} min` : `${Math.round(s)} min`; };
  return html`<div class="topbar"><h1 style="margin:0">Fahrzeuge & Ladekarten</h1><span class="spacer"></span>
      ${admin && html`<button onClick=${() => newCard()}>+ Ladekarte</button><button class="primary" onClick=${newVehicle}>+ Fahrzeug</button>`}</div>

    <div class="card"><h2>Wallboxen</h2>
      ${!d.wallboxes.length ? html`<p class="muted">Noch keine Wallbox angelegt.</p>` : html`<div class="scroll"><table><thead><tr><th>Wallbox</th><th>Status</th><th>Kennung</th><th>Fahrzeug</th><th class="r">Leistung</th><th class="r">SOC</th></tr></thead><tbody>
        ${d.wallboxes.map(wb => html`<tr><td>${wb.name}${wb.ocpp && html`<div class="muted small">OCPP ${wb.ocpp}</div>`}</td>
          <td>${!wb.online ? html`<span class="badge"><i class="dot bad"></i>offline</span>` : WB_STATUS[wb.status] ?? "–"}</td>
          <td class="small">${wb.token || "–"}${wb.token && !d.cards.some(c => c.token === wb.token) && admin ? html` <button class="ghost small" onClick=${() => newCard(wb.token)}>übernehmen</button>` : ""}</td>
          <td>${admin ? html`<select style="min-width:160px" value=${wb.source === "manual" ? wb.vehicle_id : ""} onChange=${e => assign(wb, e.target.value)} aria-label="Fahrzeug zuweisen">
              <option value="">${wb.source === "card" ? `${wb.vehicle_name} (Karte)` : "– automatisch (Karte) –"}</option>
              ${d.vehicles.map(v => html`<option value=${v.id}>${v.name} (von Hand)</option>`)}</select>` : wb.vehicle_name || "–"}
            ${wb.note && wb.note !== wb.vehicle_name && html`<div class="muted small">${wb.note}</div>`}</td>
          <td class="r num">${W(wb.power)}</td><td class="r num">${pct(wb.soc)}</td></tr>
          ${wb.ev && html`<tr><td colspan="6" class="small muted">ISO 15118 – Fahrzeug meldet: ${[
            wb.ev.ev_energy_request_wh != null && `Energiebedarf ${kWh(wb.ev.ev_energy_request_wh)}`,
            wb.ev.ev_capacity_wh != null && `Akku ${kWh(wb.ev.ev_capacity_wh)}`,
            wb.ev.ev_min_current != null && `${nf1.format(wb.ev.ev_min_current)}–${nf1.format(wb.ev.ev_max_current ?? 0)} A`,
            wb.ev.ev_max_power != null && `max. ${W(wb.ev.ev_max_power)}`,
            wb.ev.departure && `Abfahrt ${new Date(wb.ev.departure).toLocaleString("de-DE")}`,
            wb.ev.requested && (EV_TRANSFER[wb.ev.requested] || wb.ev.requested)].filter(Boolean).join(" · ") || "–"}</td></tr>`}`)}</tbody></table></div>
        <p class="muted small">Das Fahrzeug wird über die Kennung erkannt, mit der an der Wallbox gestartet wurde (Ladekarte, Autocharge, Plug & Charge), oder hier von Hand zugewiesen. Die Zuweisung von Hand gilt, bis das Fahrzeug abgesteckt wird.</p>`}</div>

    <div class="card"><h2>Fahrzeuge</h2>
      ${!d.vehicles.length ? html`<p class="muted">Noch keine Fahrzeuge. Ein Fahrzeugprofil legt fest, wie geladen wird, sobald das Fahrzeug an einer Wallbox erkannt wird (Priorität, Lademodus, Strom, Ziel-SOC).</p>` : html`<div class="scroll"><table><thead><tr><th>Fahrzeug</th><th>Lademodus</th><th class="r">Priorität</th><th>Strom</th><th>SOC</th><th>Kennungen</th><th></th></tr></thead><tbody>
        ${d.vehicles.map((v, i) => html`<tr><td><strong>${v.name}</strong>${v.plate && html`<div class="muted small">${v.plate}</div>`}</td>
          <td>${v.mode ? Object.fromEntries(MODES.wallbox)[v.mode] : html`<span class="muted">wie Wallbox</span>`}</td>
          <td class="r">${v.priority ?? html`<span class="muted">–</span>`}</td>
          <td class="small">${v.min_current || v.max_current ? `${v.min_current ? nf1.format(v.min_current) : "…"}–${v.max_current ? nf1.format(v.max_current) : "…"} A` : "–"}${v.phases ? ` · ${v.phases}-phasig` : ""}</td>
          <td class="small">${[v.min_soc != null && `sofort bis ${v.min_soc} %`, v.target_soc != null && `Stopp bei ${v.target_soc} %`].filter(Boolean).join(" · ") || "–"}</td>
          <td class="small">${d.cards.filter(c => c.vehicle_id === v.id).map(c => c.label || c.token).join(", ") || "–"}</td>
          <td class="r">${admin && html`<button class="ghost" onClick=${() => setForm({ what: "vehicle", idx: i, data: { ...v } })}>Bearbeiten</button><button class="ghost" onClick=${() => remove("vehicle", i, v.name)}>Löschen</button>`}</td></tr>`)}</tbody></table></div>`}</div>

    <div class="card"><h2>Ladekarten & Kennungen</h2>
      ${!d.cards.length ? html`<p class="muted">Noch keine Kennungen. Neue Karten erscheinen nach dem ersten Vorhalten unter „Unbekannte Kennungen“ und lassen sich mit einem Klick übernehmen.</p>` : html`<div class="scroll"><table><thead><tr><th>Kennung</th><th>Art</th><th>Bezeichnung</th><th>Fahrzeug</th><th>Zustand</th><th></th></tr></thead><tbody>
        ${d.cards.map((c, i) => { const exp = c.valid_to && c.valid_to < new Date().toISOString().slice(0, 10);
          return html`<tr><td class="num">${c.token}</td><td class="small">${d.token_types[c.type] || c.type}</td><td>${c.label || "–"}</td><td>${vname(c.vehicle_id) || "–"}</td>
          <td>${!c.allowed ? html`<span class="badge"><i class="dot bad"></i>gesperrt</span>` : exp ? html`<span class="badge"><i class="dot warn"></i>abgelaufen</span>` : html`<span class="badge"><i class="dot good"></i>erlaubt</span>`}${c.valid_to && html`<div class="muted small">bis ${fmtDate(c.valid_to)}</div>`}</td>
          <td class="r">${admin && html`<button class="ghost" onClick=${() => setForm({ what: "card", idx: i, data: { ...c } })}>Bearbeiten</button><button class="ghost" onClick=${() => remove("card", i, c.label || c.token)}>Löschen</button>`}</td></tr>`; })}</tbody></table></div>`}
      ${d.seen.length > 0 && html`<h3>Unbekannte Kennungen</h3><div class="scroll"><table><thead><tr><th>Kennung</th><th>Art</th><th>Zuletzt</th><th>Wo</th><th class="r">Anzahl</th><th></th></tr></thead><tbody>
        ${d.seen.map(s => html`<tr><td class="num">${s.token}</td><td class="small">${d.token_types[s.type] || s.type}</td><td class="small">${fmtTs(s.last)}</td><td class="small">${s.where || "–"}${s.status !== "Accepted" ? html` <span class="badge"><i class="dot bad"></i>abgewiesen</span>` : ""}</td><td class="r">${s.count}</td>
          <td class="r">${admin && html`<button class="ghost" onClick=${() => newCard(s.token, s.type)}>Übernehmen</button><button class="ghost" onClick=${async () => { await api(`/api/vehicles/seen/${encodeURIComponent(s.token)}`, { method: "DELETE" }); reload(); }}>Verwerfen</button>`}</td></tr>`)}</tbody></table></div>`}
      ${admin && html`<h3>Freigabe</h3>
        <div class="seg" role="group" aria-label="Freigabe">${[["open", "Jede Karte darf laden"], ["list", "Nur bekannte Karten"]].map(([m, l]) => html`<button class=${d.settings.auth_mode === m ? "on" : ""} onClick=${() => (m !== "list" || d.cards.some(c => c.allowed) || confirm("Es ist noch keine erlaubte Karte eingetragen – dann kann an OCPP-Wallboxen niemand laden. Trotzdem umstellen?")) && save({ ...cfg, settings: { ...d.settings, auth_mode: m } })}>${l}</button>`)}</div>
        <label class="check" style="margin-top:8px"><input type="checkbox" checked=${d.settings.learn} onChange=${e => save({ ...cfg, settings: { ...d.settings, learn: e.target.checked } })} /><span>Unbekannte Kennungen merken (zum Übernehmen)</span></label>
        <p class="muted small">Gilt für Wallboxen, die über OCPP mit dem EMS verbunden sind: die Wallbox fragt bei jeder Karte beim EMS nach. „Nur bekannte Karten“ schaltet auch den automatischen Fernstart durch das EMS ab – geladen wird erst nach dem Vorhalten einer erlaubten Karte. Plug & Charge (ISO 15118): die Vertrags-ID (eMAID) des Fahrzeugs wird wie eine Karte geprüft; die Zertifikate dafür stellt das EMS nicht aus.</p>`}</div>

    <div class="card"><h2>Ladevorgänge</h2>
      <div class="row" style="flex-wrap:wrap;gap:8px;align-items:end">
        <label class="f"><span>Von</span><input type="date" value=${range.start} onChange=${e => setRange({ ...range, start: e.target.value })} /></label>
        <label class="f"><span>Bis</span><input type="date" value=${range.end} onChange=${e => setRange({ ...range, end: e.target.value })} /></label>
        <label class="f"><span>Fahrzeug</span><select value=${range.vehicle} onChange=${e => setRange({ ...range, vehicle: e.target.value })}><option value="">alle</option>${d.vehicles.map(v => html`<option value=${v.id}>${v.name}</option>`)}</select></label>
        <a class="btn" href=${`/api/charge-sessions?${qs}&format=csv`} download>CSV exportieren</a>
        <button class="ghost" onClick=${reloadS}>Aktualisieren</button></div>
      ${ses?.by_vehicle?.length > 0 && html`<div class="tiles" style="margin-top:10px">${ses.by_vehicle.map(b => html`<div class="tile"><div class="label">${b.name}</div><div class="value">${kWh(b.energy_wh)}</div>
        <div class="sub">${b.sessions} Ladevorgänge · ${b.energy_wh ? pct(100 * b.pv_wh / b.energy_wh) : "–"} PV · ${money(b.cost)}</div></div>`)}</div>`}
      ${!ses ? html`<p class="muted">Lade …</p>` : !ses.sessions.length ? html`<p class="muted">Keine Ladevorgänge im Zeitraum.</p>` : html`<div class="scroll"><table><thead><tr><th>Beginn</th><th>Dauer</th><th>Wallbox</th><th>Fahrzeug / Karte</th><th class="r">Energie</th><th class="r">PV-Anteil</th><th class="r">Kosten</th><th>SOC</th><th>Ende</th></tr></thead><tbody>
        ${ses.sessions.map(r => html`<tr><td class="small num" style="white-space:nowrap">${fmtTs(r.start_ts)}</td><td class="small">${dur(r)}${r.open ? html` <span class="badge"><i class="dot good"></i>läuft</span>` : ""}</td><td>${r.device_name}</td>
          <td>${r.vehicle_name || html`<span class="muted">–</span>`}${r.token && html`<div class="muted small">${r.card_label || r.token}</div>`}</td>
          <td class="r num">${kWh(r.energy_wh)}</td><td class="r num">${r.energy_wh ? pct(100 * r.pv_wh / r.energy_wh) : "–"}</td><td class="r num">${money(r.cost)}</td>
          <td class="small">${r.soc_start != null || r.soc_end != null ? `${pct(r.soc_start)} → ${pct(r.soc_end)}` : "–"}</td><td class="small">${r.stop_reason || ""}</td></tr>`)}</tbody>
          <tfoot><tr><th colspan="4">Summe</th><th class="r num">${kWh(sumE)}</th><th class="r num">${sumE ? pct(100 * sumPv / sumE) : "–"}</th><th class="r num">${money(ses.sessions.reduce((a, r) => a + (r.cost || 0), 0))}</th><th colspan="2"></th></tr></tfoot></table></div>
        <p class="muted small">Kosten: Netzbezug zum Bezugspreis, PV-Strom zum entgangenen Einspeisetarif – mit den Tarifen der <a href="#/economy-tariffs">Wirtschaftlichkeit</a>, wie auf der Energie-Seite. Energiegemeinschaften zählen beim Netzbezug mit ihrem Anteil am Bezug des Monats, PV-Überschuss immer nur mit dem Einspeisetarif. Kommt später eine Gutschrift, eine Abrechnung oder ein Tarif dazu, ändern sich die Kosten auch rückwirkend.</p><${CommunityNotice} list=${[ses.communities]} until="der Bezugstarif" />`}</div>

    ${form && html`<${Dialog} title=${form.what === "vehicle" ? (form.idx == null ? "Neues Fahrzeug" : "Fahrzeug bearbeiten") : (form.idx == null ? "Neue Kennung" : "Kennung bearbeiten")} onClose=${() => setForm(null)}
      footer=${html`<button onClick=${() => setForm(null)}>Abbrechen</button><button class="primary" onClick=${submit}>Speichern</button>`}>
      <${Fields} data=${form.data} onChange=${(p, v) => setForm(f => ({ ...f, data: set(f.data, p, v) }))}
        fields=${form.what === "vehicle" ? VEH_FIELDS(cfg) : CARD_FIELDS(d.vehicles, d.token_types)} />
      ${form.what === "vehicle" && html`<p class="muted small">Leere Felder übernehmen die Einstellung der Wallbox. Das Profil gilt, solange das Fahrzeug an einer Wallbox erkannt ist.</p>`}</${Dialog}>`}`;
}

// ====================================================================== Einrichtungsassistent (erste Inbetriebnahme)
const WIZ_STEPS = [["site", "Anlage & Standort"], ["devices", "Geräte"], ["planes", "Modulflächen"], ["communities", "Energiegemeinschaften"],
  ["invest", "Investitionen"], ["done", "Fertig"]];
const TIMEZONES = [["Europe/Vienna", "Österreich (Europe/Vienna)"], ["Europe/Berlin", "Deutschland (Europe/Berlin)"], ["Europe/Zurich", "Schweiz (Europe/Zurich)"],
  ["Europe/Rome", "Italien (Europe/Rome)"]];
function SetupWizard({ user }) {
  const [s, reload] = useSettings();
  const [step, setStep] = useState(0);
  const [d, setD] = useState(null);          // Entwurf aller betroffenen Bereiche
  const [busy, setBusy] = useState(false);
  const [addr, setAddr] = useState(""), [hits, setHits] = useState(null), [gf, setGf] = useState(true), [gfHint, setGfHint] = useState("");
  const [eco, setEco] = useState(null);      // Zustand EG-Austria / eg.info (Schritt Energiegemeinschaften)
  const loadEco = () => api("/api/economy").then(setEco).catch(() => setEco({}));
  useEffect(() => { if (WIZ_STEPS[step][0] === "communities") loadEco(); }, [step]);
  // Abruf aus einem Portal ändert die Gemeinschaften auf dem Server – Entwurf nachziehen
  const synced = async () => { const ss = await api("/api/settings"); setD(x => ({ ...x, economy: { ...x.economy, communities: ss.economy.communities } })); reload(); loadEco(); };
  useEffect(() => { if (s && !d) { setD({ site: { ...s.site }, forecast: { ...s.forecast }, economy: { ...s.economy } }); setAddr(s.forecast.address || ""); } }, [s]);
  if (user.role !== "admin") return html`<h1>Einrichtung</h1><p class="muted">Nur für Administratoren.</p>`;
  if (!s || !d) return html`<h1>Einrichtung</h1><p class="muted">Lade …</p>`;
  const [id, title] = WIZ_STEPS[step];
  const put = (section, body) => api(`/api/settings/${section}`, { method: "PUT", body });
  const search = async () => {
    setBusy(true);
    try { const r = await api("/api/forecast/geocode", { method: "POST", body: { address: addr } }); setHits(r.results);
      if (r.results.length === 1) pick(r.results[0]); else if (!r.results.length) toast("Adresse nicht gefunden", true); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const pick = (h) => { setD({ ...d, forecast: { ...d.forecast, address: addr, latitude: h.lat, longitude: h.lon } }); setHits(null); };
  // Speichern des aktuellen Schritts; true = weiter
  const saveStep = async () => {
    if (id === "site") {
      await put("site", d.site);
      const fc = { ...d.forecast, address: addr || d.forecast.address };
      await put("forecast", fc);
      setD({ ...d, forecast: fc });
      if (gf && addr.trim().length >= 3) {
        try { const r = await api("/api/gridfees/detect", { method: "POST", body: { address: addr } });
          const g = await api("/api/gridfees");
          await put("grid_fees", { ...g.config, enabled: true, postcode: r.postcode, area: r.area });
          setGfHint(`Netzentgelte: ${r.area_name} (${r.postcode})`); }
        catch (e) { setGfHint(`Netzentgelte nicht zugeordnet: ${e.message}`); }
      }
      dispatchEvent(new Event("ems-auth"));        // Anlagenname in der Navigation
    } else if (id === "planes") {
      const fc = { ...d.forecast, enabled: d.forecast.enabled || (d.forecast.planes || []).some(p => p.kwp > 0) };
      await put("forecast", fc); setD({ ...d, forecast: fc });
    } else if (id === "communities" || id === "invest") {
      const cur = (await api("/api/settings")).economy;          // andere Bereiche der Wirtschaftlichkeit unverändert lassen
      // leere Zeilen (ohne Namen bzw. ohne Bezeichnung und Betrag) nicht speichern
      const eco = id === "communities" ? { ...cur, communities: (d.economy.communities || []).filter(c => (c.name || "").trim()) }
        : { ...cur, investments: (d.economy.investments || []).filter(x => (x.label || "").trim() || Number(x.amount) > 0) };
      await put("economy", eco); setD({ ...d, economy: { ...d.economy, ...eco } });
    }
    return true;
  };
  const go = async (to, save = true) => {
    setBusy(true);
    try { if (save) await saveStep(); reload(); setStep(to); scrollTo(0, 0); }
    catch (e) { toast(e.message, true); } finally { setBusy(false); }
  };
  const finish = () => { location.hash = "#/overview"; };
  const body = {
    site: html`<p class="muted">Name der Anlage, Zeitzone und Adresse. Die Adresse wird für die PV-Prognose (Wetter am Standort) und für die Netzentgelte (Netzbereich nach Postleitzahl, Österreich) verwendet.</p>
      <div class="fields"><label class="f"><span>Name der Anlage</span><input value=${d.site.name} onInput=${e => setD({ ...d, site: { ...d.site, name: e.target.value } })} /></label>
        <label class="f"><span>Zeitzone</span><select value=${d.site.timezone} onChange=${e => setD({ ...d, site: { ...d.site, timezone: e.target.value } })}>
          ${TIMEZONES.map(([v, l]) => html`<option value=${v}>${l}</option>`)}${!TIMEZONES.some(t => t[0] === d.site.timezone) && html`<option value=${d.site.timezone}>${d.site.timezone}</option>`}</select></label></div>
      <label class="f" style="margin-top:8px"><span>Adresse</span><div class="row" style="gap:8px"><input style="flex:1;min-width:220px" value=${addr} placeholder="Straße Hausnummer, PLZ Ort"
          onInput=${e => setAddr(e.target.value)} onKeyDown=${e => e.key === "Enter" && search()} />
        <button disabled=${busy || addr.trim().length < 3} onClick=${search}>Adresse suchen</button></div></label>
      ${hits && hits.length > 1 && html`<div class="card" style="margin:8px 0;padding:8px">${hits.map(h => html`<div><button class="ghost small" onClick=${() => pick(h)}>${h.name}</button></div>`)}</div>`}
      <p class="muted small">${d.forecast.latitude != null ? html`Standort: ${nf2.format(d.forecast.latitude)}, ${nf2.format(d.forecast.longitude)} · <a href=${`https://www.openstreetmap.org/?mlat=${d.forecast.latitude}&mlon=${d.forecast.longitude}#map=17/${d.forecast.latitude}/${d.forecast.longitude}`} target="_blank" rel="noopener">auf der Karte prüfen</a>` : "Noch kein Standort – „Adresse suchen“."}
        ${" "}Die Adresse wird nur zur Suche an OpenStreetMap gesendet.</p>
      <label class="check"><input type="checkbox" checked=${gf} onChange=${e => setGf(e.target.checked)} /><span>Netzentgelte nach der Adresse berechnen (Österreich, Netzebene 7)</span></label>
      ${gfHint && html`<p class="small muted">${gfHint}</p>`}`,
    devices: html`<p class="muted">Wechselrichter, Zähler, Speicher, Wallboxen und Verbraucher hinzufügen – „Gerät hinzufügen“ durchsucht das Netzwerk und findet die meisten automatisch.
        Neue Geräte werden nur gelesen; die Regelung wird später je Gerät eingeschaltet. Die Aufzeichnung beginnt, sobald ein Gerät Werte liefert.</p>
      <div class="wiz-embed"><${Devices} user=${user} /></div>`,
    planes: html`<p class="muted">Die Modulflächen (kWp, Neigung, Ausrichtung) für die PV-Prognose. Je Dachseite eine Fläche anlegen. Ohne Flächen bleibt die Prognose aus.</p>
      ${d.forecast.latitude == null && html`<div class="alert warn">Für die Prognose fehlt noch der Standort – im ersten Schritt die Adresse suchen.</div>`}
      <${ForecastSetup} d=${{ ...d.forecast, enabled: true }} setD=${fc => setD({ ...d, forecast: { ...fc, enabled: d.forecast.enabled || (fc.planes || []).some(p => p.kwp > 0) } })} />`,
    communities: html`<p class="muted">Teilnahme an Energiegemeinschaften (EEG, BEG, GEA) mit Preisen. Monatswerte lassen sich später über den Import der Netzbetreiber-Daten,
        EG-Austria bzw. eg.info oder die Abrechnungen (PDF) übernehmen. Keine Teilnahme? Einfach „Überspringen“.</p>
      <${CommunityEditor} list=${d.economy.communities || []} onChange=${l => setD({ ...d, economy: { ...d.economy, communities: l } })} />
      ${eco && s && html`<h3 class="small" style="margin-top:16px">Portale der Gemeinschaften (optional)</h3>
        <div class="grid g2"><${EgAustriaCard} e=${eco} s=${s} onSynced=${synced} /><${EgInfoCard} e=${eco} s=${s} onSynced=${synced} /></div>`}`,
    invest: html`<p class="muted">Anschaffungen mit Datum, Betrag und Förderung (PV-Anlage, Speicher, Wallbox …) – Grundlage für Amortisation und Rendite unter Wirtschaftlichkeit.</p>
      <${InvestEditor} list=${d.economy.investments || []} onChange=${l => setD({ ...d, economy: { ...d.economy, investments: l } })} />`,
    done: html`<p>Die Grundeinrichtung ist abgeschlossen. Alles lässt sich später unter den jeweiligen Menüpunkten ändern; der Assistent ist unter System → Einrichtung erneut aufrufbar.</p>
      <h3 class="small" style="margin-top:12px">Als Nächstes (optional)</h3><ul class="small">
        <li><a href="#/energy-import">Energie → Datenimport</a>: Viertelstundenwerte des Netzbetreibers zuerst, danach z. B. Solar.web-Exporte</li>
        <li><a href="#/economy-tariffs">Tarife</a> für Bezug und Einspeisung eintragen oder importieren</li>
        <li><a href="#/economy-documents">Belege</a>: Stromrechnungen und OeMAG-Gutschriften als PDF einlesen</li>
        <li><a href="#/control">Regelung</a> je Gerät einschalten (PV-Begrenzung, Speicher, Wallboxen, Verbraucher)</li>
        <li><a href="#/users">Benutzer</a> zum Nur-Ansehen anlegen</li></ul>`,
  }[id];
  const last = step === WIZ_STEPS.length - 1;
  return html`<h1>Einrichtung</h1>
    <ol class="wiz-steps">${WIZ_STEPS.map(([k, t], i) => html`<li class=${i === step ? "active" : i < step ? "done" : ""}><button class="ghost" disabled=${busy} onClick=${() => i !== step && go(i, i > step)}>${i + 1}. ${t}</button></li>`)}</ol>
    <div class="card"><h2>${title}</h2>${body}
      <div class="row wiz-nav" style="margin-top:16px;gap:8px">
        ${step > 0 && html`<button disabled=${busy} onClick=${() => go(step - 1, id !== "devices" && id !== "done")}>Zurück</button>`}
        <span class="spacer"></span>
        ${!last && html`<button class="ghost" disabled=${busy} onClick=${finish} title="Assistent beenden – die bisher gespeicherten Schritte bleiben">Später einrichten</button>`}
        ${!last && id !== "devices" && id !== "site" && html`<button class="ghost" disabled=${busy} onClick=${() => go(step + 1, false)}>Überspringen</button>`}
        ${last ? html`<button class="primary" onClick=${finish}>Zur Übersicht</button>`
          : html`<button class="primary" disabled=${busy} onClick=${() => go(step + 1, id !== "devices")}>${busy ? "Speichere …" : "Speichern & weiter"}</button>`}</div></div>`;
}

const PAGES = [
  ["overview", "Übersicht", "◉", Overview, false], ["energy", "Energie", "▦", Energy, false], ["energy-compare", "Vergleich & Analyse", "⇋", EnergyCompare, false, "energy"], ["energy-import", "Datenimport", "⇪", EnergyImport, true, "energy"], ["economy", "Wirtschaftlichkeit", "€", Economy, false],
  ["economy-invest", "Investitionen", "⊕", EconomyInvest, true, "economy"], ["economy-tariffs", "Strompreise & Tarife", "%", EconomyTariffs, true, "economy"],
  ["economy-feedin", "Einspeisevergütung", "↗", EconomyFeedIn, true, "economy"], ["economy-communities", "Gemeinschaften", "⌂", EconomyCommunities, false, "economy"],
  ["economy-costs", "Kostenstellen", "⊟", EconomyCosts, false, "economy"], ["economy-gridfees", "Netzentgelte", "⚖", EconomyGridFees, false, "economy"], ["economy-documents", "Belege", "🗎", EconomyDocuments, true, "economy"],
  ["history", "Verlauf", "∿", History, false],
  ["devices", "Geräte", "⚙", Devices, false], ["assign", "Zuordnung", "⇄", Assignments, true, "devices"], ["scanner", "Modbus-Scanner", "⌕", Scanner, true, "devices"], ["vehicles", "Fahrzeuge & Ladekarten", "🚗", Vehicles, false, "devices"], ["control", "Regelung", "⇅", Control, true], ["control-pv", "PV-Begrenzung", "☀", ControlPv, true, "control"], ["control-battery", "Speicher", "▮", ControlBattery, true, "control"], ["control-peak", "Netzspitze", "⎍", ControlPeak, true, "control"], ["control-wallbox", "Wallboxen", "🔌", ControlWallbox, true, "control"],
  ["control-loads", "Verbraucher", "⏻", ControlLoads, true, "control"], ["control-logic", "Logik & Regeln", "⧉", ControlLogic, true, "control"], ["control-forecast", "Prognose", "⛅", ControlForecast, true, "control"],
  ["control-gridop", "Netzbetreiber", "⚠", ControlGridOperator, true, "control"], ["control-nak", "Netzanschluss (NAK)", "✓", ControlNak, true, "control"], ["alerts", "Alarme", "⚑", Alerts, true],
  ["events", "Ereignisse", "☰", Events, false], ["notices", "Meldungsarchiv", "✓", NoticeArchive, false, "events"], ["users", "Benutzer", "☺", Users, true], ["api", "API", "⇄", Integrations, true], ["modbusserver", "Modbus-Server", "⇆", ModbusServer, true, "api"], ["loxone", "Loxone", "▣", Loxone, true, "api"], ["system", "System", "⛭", System, true],
  ["system-update", "Update", "⟳", SystemUpdate, true, "system"], ["setup", "Einrichtung", "✦", SetupWizard, true, "system"], ["colors", "Farben", "◐", Colors, true, "system"],
];

// Neue Ansicht: sechs Hauptpunkte. Verlauf liegt bei Energie, alles Seltene unter „Mehr“
const MORE = ["alerts", "events", "notices", "users", "api", "modbusserver", "loxone", "system", "system-update", "setup", "colors"];
const navPages = (pages) => uiDesign !== "neu" ? pages
  : [...pages.map(p => p[0] === "history" ? [...p.slice(0, 5), "energy"] : MORE.includes(p[0]) ? [...p.slice(0, 5), "more"] : p).map(p => p[5] === "energy" && !pages.some(x => x[0] === "energy") ? p.slice(0, 5) : p),
    ...(pages.some(p => MORE.includes(p[0])) ? [["more", "Mehr", "", null, false]] : [])];
const NAV_ICON = {        // eigene Strichzeichnungen, 24 × 24
  overview: "M2 17.5A10 10 0 0 1 14.2 7.8M21.2 13.6A10 10 0 0 1 22 17.5M16 9.8a2.4 2.4 0 1 0 4.8 0a2.4 2.4 0 1 0-4.8 0M2 21h20",
  energy: "M4 20h16M6.5 20v-6M12 20V5M17.5 20v-9",
  economy: "M17.5 6.5A7 7 0 1 0 17.5 17.5M3.5 10.5H13M3.5 13.5H12", devices: "M5 4h14v7H5zM5 13h14v7H5zM8 7.5h3M8 16.5h3M16 7.5h.01M16 16.5h.01",
  control: "M4 7h9M17 7h3M4 17h3M11 17h9M15 5v4M9 15v4", more: "M5 12h.01M12 12h.01M19 12h.01",
};
const navIcon = (id) => NAV_ICON[id] && html`<svg class="ni" viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path d=${NAV_ICON[id]} /></svg>`;

// Reihenfolge der Menüpunkte je Benutzer: flache Liste der Seiten-IDs, leer = Standard. Seiten, die in der Liste fehlen
// (z. B. nach einem Update neu), reihen sich hinter ihrem Vorgänger in der Standardreihenfolge ein.
let menuOrder = [];
function sortMenu(items, order = menuOrder) {
  if (!order.length) return items;
  const out = items.filter(p => order.includes(p[0])).sort((a, b) => order.indexOf(a[0]) - order.indexOf(b[0]));
  items.forEach((p, i) => { if (!order.includes(p[0])) out.splice(i ? out.indexOf(items[i - 1]) + 1 : 0, 0, p); });
  return out;
}

function MenuOrderDialog({ pages, onClose, onSaved }) {
  const [list, setList] = useState(() => sortMenu(pages));
  const [open, setOpen] = useState(null);
  const [drag, setDrag] = useState(null);
  const [busy, setBusy] = useState(false);
  const siblings = (p) => list.filter(x => x[5] === p[5]);
  const place = (p, target) => {            // p an die Stelle von target setzen (nur innerhalb derselben Ebene)
    if (!target || p === target || p[5] !== target[5]) return;
    const down = list.indexOf(p) < list.indexOf(target), l = list.filter(x => x !== p);
    l.splice(l.indexOf(target) + (down ? 1 : 0), 0, p); setList(l);
  };
  const save = async (order) => {
    setBusy(true);
    try { await api("/api/auth/menu-order", { method: "PUT", body: { order } }); toast(order.length ? "Reihenfolge gespeichert" : "Standardreihenfolge wiederhergestellt"); await onSaved(); onClose(); }
    catch (e) { toast(e.message, true); setBusy(false); }
  };
  const flat = () => list.filter(p => !p[5]).flatMap(p => [p[0], ...list.filter(x => x[5] === p[0]).map(x => x[0])]);
  const row = (p) => {
    const sib = siblings(p), i = sib.indexOf(p), subs = list.filter(x => x[5] === p[0]);
    return html`<div key=${p[0]}><div class=${`mo-row${p[5] ? " sub" : ""}${drag === p ? " drag" : ""}`} draggable="true"
        onDragStart=${e => { e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", p[0]); setDrag(p); }} onDragEnd=${() => setDrag(null)}
        onDragOver=${e => { if (drag && drag[5] === p[5]) { e.preventDefault(); } }} onDrop=${e => { e.preventDefault(); if (drag) place(drag, p); setDrag(null); }}>
        <span class="mo-grip" aria-hidden="true">⠿</span>${uiDesign === "neu" ? navIcon(p[0]) : html`<span aria-hidden="true">${p[2]}</span>`}<span class="mo-name">${p[1]}</span>
        ${subs.length > 0 && html`<button type="button" class="ghost small" aria-expanded=${open === p[0]} onClick=${() => setOpen(open === p[0] ? null : p[0])}>${subs.length}<span class="mo-word"> ${subs.length === 1 ? "Unterpunkt" : "Unterpunkte"}</span> ${open === p[0] ? "▾" : "▸"}</button>`}
        <button type="button" class="ghost" aria-label=${`${p[1]} nach oben`} disabled=${i === 0} onClick=${() => place(p, sib[i - 1])}>↑</button>
        <button type="button" class="ghost" aria-label=${`${p[1]} nach unten`} disabled=${i === sib.length - 1} onClick=${() => place(p, sib[i + 1])}>↓</button></div>
      ${open === p[0] && subs.map(row)}</div>`;
  };
  return html`<${Dialog} title="Menü sortieren" onClose=${onClose} footer=${html`<button disabled=${busy} onClick=${() => save([])} title="Standardreihenfolge wiederherstellen">Zurücksetzen</button><span style="flex:1"></span>
      <button disabled=${busy} onClick=${onClose}>Abbrechen</button><button class="primary" disabled=${busy} onClick=${() => save(flat())}>Speichern</button>`}>
    <p class="small muted" style="margin-top:0">Mit den Pfeilen oder durch Ziehen verschieben. Die Reihenfolge gilt für Ihren Benutzer auf allen Geräten.</p>
    ${list.filter(p => !p[5]).map(row)}</${Dialog}>`;
}

// Seitenmenü: Unterpunkte sind eingeklappt; offen ist nur die Gruppe der aktuellen Seite oder die per Pfeil geöffnete
function SideNav({ pages, active }) {
  const neu = uiDesign === "neu", navGroup = (id) => pages.find(p => p[0] === id)?.[5] || id;
  const [open, setOpen] = useState(navGroup(active));
  useEffect(() => setOpen(navGroup(active)), [active, neu]);
  const link = ([id, name, icon, , , parent], cls = "", onClick) => html`<a href=${`#/${id}`} onClick=${onClick} aria-current=${id === active ? "page" : null}
    class=${[id === active ? "active" : "", parent ? "sub" : "", cls].join(" ").trim()}>${neu ? navIcon(id) : html`<span aria-hidden="true">${icon}</span>`}${name}</a>`;
  pages = sortMenu(pages);
  return pages.filter(p => !p[5]).map(p => {
    const id = p[0], subs = pages.filter(x => x[5] === id), isOpen = open === id;
    if (!subs.length) return html`<div key=${id}>${link(p)}</div>`;
    const toggle = () => setOpen(isOpen ? null : id);
    if (id === "more") return html`<div class="nav-group" key=${id}><button type="button" class=${`nav-more${!isOpen && navGroup(active) === id ? " within" : ""}`} aria-expanded=${isOpen} onClick=${toggle}>${navIcon(id)}${p[1]}<span class="nav-car" aria-hidden="true">${isOpen ? "▾" : "▸"}</span></button>
      ${isOpen && subs.map(x => link(x))}</div>`;
    return html`<div class="nav-group" key=${id}><div class="nav-head">
        ${link(p, !isOpen && active !== id && navGroup(active) === id ? "within" : "", id === active ? (e) => { e.preventDefault(); toggle(); } : null)}
        <button type="button" class=${`nav-toggle${id === active ? " on" : ""}`} aria-expanded=${isOpen} aria-label=${`Unterpunkte von ${p[1]} ${isOpen ? "einklappen" : "ausklappen"}`} onClick=${toggle}>${isOpen ? "▾" : "▸"}</button></div>
      ${isOpen && subs.map(x => link(x))}</div>`;
  });
}

// verschobene Seiten: alte Adressen (Lesezeichen) weiter bedienen
const MOVED = { "control-prices": "economy-tariffs", "control-gridfees": "economy-gridfees" };

function App() {
  const [auth, setAuth] = useState(null);
  const [route, setRoute] = useState(location.hash.slice(2) || "overview");
  const [toastMsg, setToast] = useState(null);
  const [menu, setMenu] = useState(false);
  const [pw, setPw] = useState(false);
  const [sorting, setSorting] = useState(false);
  toastSet = setToast;
  const loadAuth = () => api("/api/auth/state").then(a => {
    webTls = a.https || null;
    if (webTls?.only && location.protocol === "http:") location.replace(tlsUrl() + location.hash);     // Oberfläche nur noch über HTTPS
    setAuth(a);
  }).catch(() => setAuth(a => a || { offline: true }));   // Aussetzer: nicht abmelden
  const [online, setOnline] = useState(true);
  const [install, setInstall] = useState(false);
  useEffect(() => {
    const net = () => { setOnline(server.ok); if (server.ok) loadAuth(); };
    const back = () => { if (!document.hidden) loadAuth(); };
    addEventListener("ems-server", net); document.addEventListener("visibilitychange", back);
    // Seiten ohne laufende Abfragen: trotzdem merken, wenn das EMS nicht mehr antwortet
    const stop = repeat(() => { if (Date.now() - server.seen > 12000) checkServer(); }, 15000);
    return () => { stop(); removeEventListener("ems-server", net); document.removeEventListener("visibilitychange", back); };
  }, []);
  useEffect(() => { loadAuth(); const h = () => { setRoute(location.hash.slice(2) || "overview"); setMenu(false); }; addEventListener("hashchange", h); addEventListener("ems-auth", loadAuth); return () => { removeEventListener("hashchange", h); removeEventListener("ems-auth", loadAuth); }; }, []);
  useEffect(() => { if (!toastMsg) return; const t = setTimeout(() => setToast(null), toastMsg.err ? 6000 : 2500); return () => clearTimeout(t); }, [toastMsg]);
  useEffect(() => { if (auth?.site_name) document.title = `${auth.site_name} – EMS`; }, [auth]);
  const T = toastMsg && html`<div class=${`toast ${toastMsg.err ? "err" : ""}`} role="status">${toastMsg.msg}</div>`;
  const loaded = new URL(import.meta.url).searchParams.get("v");
  const N = html`<div>${!online ? html`<div class="netbar" role="status">EMS nicht erreichbar – neuer Versuch läuft …</div>`
    : auth?.ui && loaded && auth.ui !== loaded ? html`<div class="netbar new" role="status">Neue Version verfügbar <button class="small" onClick=${() => location.reload()}>Neu laden</button></div>` : ""}</div>`;
  if (!auth || auth.offline) return html`<div class="center"><p class="muted">${auth ? "Warte auf das EMS …" : ""}</p></div>${N}`;
  if (!auth.user) me = null;
  if (!auth.user) return html`<${Login} setup=${auth.setup_required} siteName=${auth.site_name} mail=${auth.reset_mail} onDone=${loadAuth} />${T}${N}`;
  const user = me = auth.user, admin = user.role === "admin";
  colorOverrides = auth.colors || {};
  menuOrder = auth.menu_order || []; uiPicture = auth.picture || uiPicture;
  if (auth.design && auth.design !== uiDesign) setDesign(auth.design);
  const neu = uiDesign === "neu";
  // Unterpunkte ohne Recht auf den Hauptpunkt stehen selbst in der ersten Ebene
  const pages = PAGES.filter(p => mayRead(p[0])).map(p => p[5] && !mayRead(p[5]) ? p.slice(0, 5) : p);
  const page = pages.find(p => p[0] === (MOVED[route] || route)) || pages[0];
  if (!page) return html`<div class="center"><div class="card login"><h1>${auth.site_name}</h1><p>Für Ihren Benutzer ist kein Menüpunkt freigegeben. Bitte an einen Administrator wenden.</p>
    <button onClick=${async () => { await api("/api/auth/logout", { method: "POST" }); loadAuth(); }}>Abmelden</button></div></div>${N}`;
  pageWrite = mayWrite(page[0]);
  // Die Seiten fragen nur „admin oder nicht“: Hier zählt das Recht auf der gerade offenen Seite
  const pageUser = { ...user, role: pageWrite ? "admin" : "viewer" };
  const switchDesign = async () => {
    try { await api("/api/auth/design", { method: "PUT", body: { design: neu ? "klassisch" : "neu" } }); setMenu(false); await loadAuth(); toast(neu ? "Klassische Ansicht – zurück über das Menü unten" : "Neue Ansicht"); }
    catch (e) { toast(e.message, true); }
  };
  const logout = async () => { await api("/api/auth/logout", { method: "POST" }); loadAuth(); };
  return html`${N}<div class="shell">
    <nav class=${`side ${menu ? "open" : ""}`} aria-label="Navigation">
      <div class="brand">${auth.site_name}<small>Energie-Management</small></div>
      <div class="nav"><${SideNav} pages=${navPages(pages)} active=${page[0]} />
        <div class="sep"></div>
        <a href="#" onClick=${e => { e.preventDefault(); setMenu(false); setSorting(true); }}>${!neu && html`<span aria-hidden="true">↕</span>`}Menü sortieren</a>
        <a href="#" onClick=${e => { e.preventDefault(); switchDesign(); }}>${!neu && html`<span aria-hidden="true">◫</span>`}${neu ? "Klassische Ansicht" : "Neue Ansicht"}</a>
        ${!user.guest && html`<a href="#" onClick=${e => { e.preventDefault(); setMenu(false); setPw(true); }}>${!neu && html`<span aria-hidden="true">🔑</span>`}Mein Konto</a>`}
        ${isIOS && !standalone && html`<a href="#" onClick=${e => { e.preventDefault(); setMenu(false); setInstall(true); }}>${!neu && html`<span aria-hidden="true">＋</span>`}Als App installieren</a>`}
        <a href="#" onClick=${e => { e.preventDefault(); logout(); }}>${!neu && html`<span aria-hidden="true">⎋</span>`}Abmelden (${user.username})</a></div>
    </nav>
    ${menu && html`<div class="side-bg" onClick=${() => setMenu(false)}></div>`}
    <main class=${`main${pageWrite ? "" : " ro"}${admin ? "" : " no-admin"}`}>
      <div class="topbar"><button class="menu-btn" aria-label="Menü" onClick=${() => setMenu(!menu)}>☰</button>
        ${standalone && html`<button class="reload-btn" aria-label="Neu laden" title="Neu laden" onClick=${() => location.reload()}>↻</button>`}
        ${auth.demo && html`<span class="badge"><i class="dot warn"></i>Demo-Modus – simulierte Werte</span>`}
        ${!pageWrite && html`<span class="badge">Nur Ansicht</span>`}</div>
      <${page[3]} key=${page[0]} user=${pageUser} onDemo=${loadAuth} />
    </main></div>${install && html`<${Dialog} title="Als App installieren" onClose=${() => setInstall(false)}>
      <ol><li>Diese Seite in <strong>Safari</strong> öffnen.</li><li><strong>Teilen</strong> antippen (Quadrat mit Pfeil nach oben, je nach iOS-Version unter „…“).</li>
        <li><strong>Zum Home-Bildschirm</strong> wählen und mit <strong>Hinzufügen</strong> bestätigen. Gibt es dort den Schalter „Als Web-App öffnen“, muss er eingeschaltet sein.</li></ol>
      <p class="muted small">In der App einmal neu anmelden. Sie erreicht das EMS nur dort, wo auch diese Seite erreichbar ist (Heimnetz oder VPN).</p><//>`}${pw && html`<${AccountDialog} user=${user} mail=${auth.reset_mail} onClose=${() => setPw(false)} onSaved=${loadAuth} />`}${sorting && html`<${MenuOrderDialog} pages=${navPages(pages)} onClose=${() => setSorting(false)} onSaved=${loadAuth} />`}${mayWrite("system-update") && html`<${UpdatePopup} />`}${T}`;
}

// Schmale Bildschirme: Tabellen mit Eingabefeldern werden je Zeile zur Karte (CSS: table[data-stack]), ebenso Tabellen mit
// Text oder Knöpfen, die sonst rechts abgeschnitten wären. Reine Zahlentabellen (mindestens die Hälfte der Spalten
// rechtsbündig) bleiben Tabellen zum Wischen, damit sich die Werte untereinander vergleichen lassen. Die Spaltenüberschrift steht dann über jedem Wert (data-l).
const narrow = matchMedia("(max-width: 640px)");
function adaptTables() {
  document.querySelectorAll("table").forEach(t => {
    const heads = [...(t.tHead?.rows || [])], body = [...t.tBodies].flatMap(b => [...b.rows]), box = t.parentElement;
    const has = (q) => body.some(row => row.querySelector(q));
    const stack = narrow.matches && heads.length === 1 && (has("input, select, textarea") || ((has("button") || heads[0].querySelectorAll("th.r").length * 2 < heads[0].cells.length) && (t.hasAttribute("data-stack") || box.scrollWidth > box.clientWidth + 1 || t.scrollWidth > box.clientWidth + 1)));
    if (!stack) { t.removeAttribute("data-stack"); return; }
    t.setAttribute("data-stack", "");
    const names = [...heads[0].cells].flatMap(th => { const c = th.cloneNode(true); c.querySelectorAll(".itip").forEach(x => x.remove()); return Array(th.colSpan).fill(c.textContent.trim()); });
    body.forEach(row => { let i = 0; [...row.cells].forEach(td => { const l = td.colSpan === 1 ? names[i] || "" : ""; if (td.getAttribute("data-l") !== l) td.setAttribute("data-l", l); i += td.colSpan; }); });
  });
  // gewählten Reiter ins Bild holen
  document.querySelectorAll(".ctabs").forEach(n => { const a = n.querySelector("a.on"); if (a && n.dataset.on !== a.hash) { n.dataset.on = a.hash; n.scrollLeft = a.offsetLeft - n.offsetLeft - (n.clientWidth - a.offsetWidth) / 2; } });
}
let adapting = 0;
const adaptSoon = () => { if (!adapting) adapting = requestAnimationFrame(() => { adapting = 0; adaptTables(); }); };
new MutationObserver(adaptSoon).observe(document.body, { childList: true, subtree: true });
narrow.addEventListener("change", adaptSoon);

render(html`<${App} />`, document.getElementById("app"));
