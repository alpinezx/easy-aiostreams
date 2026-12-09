// The Scripts tab: the stack's setup scripts, whether each is on this server and matches
// GitHub's main, and the commands to run or update them over SSH.
import { $, h, api, clear, toast, ago, extIcon, greyed, andList, spotlight } from "./util.js";
import { ask } from "./actions.js";
import { openChangelog } from "./releases.js";

const REPO = "https://github.com/alpinezx/easy-aiostreams";
const ADDONS_GUIDE = `${REPO}/blob/main/docs/other-scripts.md`;
const RAW_BASE = "https://raw.githubusercontent.com/alpinezx/easy-aiostreams/refs/heads/main/scripts/";
const FALLBACK = [
  { id: "aiostreams", label: "AIOStreams", file: "setup-aiostreams.sh", present: true },
  { id: "aiometadata", label: "AIOMetadata", file: "setup-aiometadata.sh", present: false },
  { id: "aiomanager", label: "AIOManager", file: "setup-aiomanager.sh", present: false },
  { id: "watchdog", label: "Phone alerts", file: "setup-watchdog.sh", present: false },
  { id: "vpn", label: "VPN (Gluetun)", file: "setup-vpn-gluetun.sh", present: false },
  { id: "mediaflow", label: "MediaFlow", file: "setup-mediaflow.sh", present: false },
];
// The AIOStreams menu runs backup and restore through setup-backup.sh,
// Maintenance through setup-maintenance.sh and the Cloudflare Tunnel through
// setup-tunnel.sh, and only downloads them when they're missing, so its Update
// refreshes them all (one not on this server doesn't count as differing).
const UPDATE_WITH = { aiostreams: ["setup-backup.sh", "setup-maintenance.sh", "setup-tunnel.sh"] };
// On GitHub the AIOStreams script and those three sit in scripts/core, the add-ons in scripts/others.
const CORE = ["setup-aiostreams.sh", ...UPDATE_WITH.aiostreams];
const rawUrl = (f) => `${RAW_BASE}${CORE.includes(f) ? "core" : "others"}/${f}`;

let cmp = null, cmpLoading = false, cmpAsked = false, last = null;

// ---------------- the panel's own version and update ----------------
let ver = null, verLoading = false, verRecheck = 0;

// GitHub couldn't be reached: one amber toast on the Scripts page (the row has no chip for it), again only after
// a check has worked or Check now has said so
let failToasted = false;
function warnIfFailed() {
  if (failToasted || !ver || !ver.error || ver.latest) return;
  failToasted = true;
  toast(`Couldn't check. ${ver.error}`, "warn");
}

// An update that is running but wasn't started from this page (this page's own shows its overlay): a toast, like
// Maintenance's Check now, kept until the update is over
let updToast = null;
function syncUpdateToast() {
  const on = !!(ver && ver.running) && !document.querySelector(".veil");
  if (on && !updToast) updToast = toast("Updating the control panel. This can take a while.", false, 15 * 60 * 1000);
  else if (!on && updToast) { updToast.remove(); updToast = null; }
}

export async function loadPanelVersion(force) {
  verLoading = true;
  if (last) render();
  try { ver = await api(`/api/panel/version${force ? "?force=1" : ""}`); }
  catch (e) { ver = { ...(ver || {}), latest: null, newer: false, error: e.message }; }
  verLoading = false;
  if (!ver.error) failToasted = false;
  versionChip();
  if (last) { render(); warnIfFailed(); }
  syncUpdateToast();
  // An update still running (started elsewhere, or just ending): ask again until it's over
  if (ver && ver.running) { clearTimeout(verRecheck); verRecheck = setTimeout(() => loadPanelVersion(false), 3000); }
}

export function versionChip(current) {
  const chip = $("#panel-version");
  const cur = current || (ver && ver.current);
  if (!chip || !cur) return;
  chip.hidden = false;
  const newer = ver && ver.newer;
  chip.className = "chip ver-chip" + (newer ? " warn" : "");
  // Kept short: the rail is narrow. The tooltip and the Scripts tab name the new version.
  chip.textContent = newer ? `v${cur} ↑` : `v${cur}`;
  chip.title = newer ? `Control panel v${ver.latest} is available. Update it on the Scripts tab.` : "The control panel's version. Updates are on the Scripts tab.";
}

// The note at the top of the page: when GitHub was last asked and the panel's last update. Check now
// goes in the page heading, on the right (on a phone, on a line under the title).
// One Check now covers the panel and the scripts.
function statusLine() {
  const v = ver || {};
  const branch = v.branch && v.branch !== "main" ? ` (${v.branch} branch, for testing)` : "";
  const busy = verLoading || cmpLoading;
  const times = [v.checked_at, cmp && !cmp.error ? cmp.checked_at : null].filter(Boolean);
  const checked = busy ? "Checking GitHub…"
    : cmp && cmp.error ? `Couldn't compare the scripts with GitHub: ${cmp.error}`
    : times.length ? `Checked ${ago(Math.min(...times))}${branch}.` : "";
  // Only a panel update that didn't finish: the panel restarted since, so this is the one place its output is left.
  // One that finished needs no line.
  const lastLine = v.last && !v.last.ok && !v.running
    ? h("details", {}, h("summary", { text: v.last.rolled_back
        ? `Last update ${ago(v.last.at)}: the new version didn't build or start, so the panel went back to ${v.current}. Show its output`
        : `Last update ${ago(v.last.at)}: didn't finish. Show its output` }),
        h("pre", { text: v.last.tail.join("\n") }))
    : null;
  return h("div", { class: "scripts-status" },
    h("div", { class: "scripts-status-text" }, checked ? h("p", { class: "dim", text: checked }) : null,
      lastLine));
}
// Check now sits at the right of the Checked line, computer and phone (in the same row, so the browser
// lines up the baselines); the heading's own box stays empty and hidden
function checkNow(status) {
  const busy = verLoading || cmpLoading;
  const acts = $("#scripts-acts");
  if (!acts) return;
  clear(acts);
  const btn = h("button", { class: "btn small", type: "button", text: busy ? "Checking…" : "Check now", disabled: busy,
    title: "Check the panel's version and compare the scripts here with GitHub's copies now", onclick: checkAll });
  status.append(h("span", { class: "scripts-acts scripts-acts-row", id: "scripts-acts-row" }, btn));
}

async function checkAll() {
  failToasted = true;   // this function says it itself, below
  await Promise.all([loadPanelVersion(true), loadCompare(true)]);
  const problem = (ver && ver.error) || (cmp && cmp.error);
  if (problem) { toast(`Couldn't check. ${problem}`, "warn"); return; }
  const n = ((last && last.status && last.status.scripts) || []).filter((x) => x.present && differs(x)).length;
  const found = [ver && ver.newer ? `Control panel v${ver.latest} is available` : "",
    n ? `${n === 1 ? "A script differs" : `${n} scripts differ`} from GitHub` : ""].filter(Boolean);
  toast(found.length ? `${found.join(". ")}.` : "Everything matches GitHub.");
}

// The panel's own row. Its Update rebuilds the panel, so unlike a script's it only appears when
// there's a newer version.
function panelRow(cmd) {
  const v = ver || {};
  // No chips, so the row looks like any other: a newer panel is amber words like "Differs from GitHub" on the
  // script rows (beside the name on a computer, under it on a phone) and the lit Update button, a failed check is
  // an amber toast, and an update under way (started elsewhere) is a toast too (syncUpdateToast)
  const newer = v.newer && !v.running
    ? h("span", { class: "sdot-word", "data-s": "warn", text: `v${v.latest} available`, title: `Control panel v${v.latest} is available. Update installs it.` }) : null;
  return h("li", {},
    h("span", { class: "cmd-label" }, sdot("ok", "Running"), "Control panel", newer ? h("span", { class: "lbl-brk", "aria-hidden": "true" }) : null, newer),
    h("span", { class: "cmd-btns" },
      copyBtn("Copy", cmd, "Copied. Paste it into an SSH session.", cmd),
      // Always there, like AIOStreams' row: its words in the link colour when a newer panel is out, plain
      // otherwise (it then just says there's nothing to do), greyed while an update runs
      v.newer && !v.running ? h("button", { class: "btn small upd-new", type: "button", text: "Update",
          title: `Update the control panel to v${v.latest}`, onclick: () => updatePanel(v) })
        : ((b) => (v.latest && !v.running ? greyed(b, `Control panel v${v.current} is up to date. Nothing to do.`) : b))(
          h("button", { class: "btn small", type: "button", text: "Update", disabled: !!v.running,
          title: "Update the control panel when a newer version is out", onclick: () => panelUpToDate(v) })),
      removeOff("The control panel needs this script. To remove the panel, uninstall it over SSH.")));
}

// What's new: the project's changelog, entries since this panel's version marked (the Overview's button)
let logLoading = false;
export async function showChangelog(e) {
  if (logLoading) return;
  logLoading = true;
  // GitHub can take up to 10s to fail; say so on the button meanwhile
  const btn = e && e.currentTarget;
  // The Overview's button keeps its word in a span (hidden on phones, where the star shows alone):
  // change just that, or the word comes back as plain text after loading
  const word = btn && (btn.querySelector(".fa-word") || btn);
  if (btn) { btn.disabled = true; word.textContent = "Loading…"; }
  try {
    const log = await api("/api/panel/changelog");
    if (!log.entries.length) toast(`Couldn't load the changelog. ${log.error || "It's empty."}`, true);
    else openChangelog(log);
  } catch (err) { toast(`Couldn't load the changelog. ${err.message}`, true); }
  finally {
    logLoading = false;
    if (btn) { btn.disabled = false; word.textContent = "What's new"; }
  }
}

// Update pressed with no newer panel out
function panelUpToDate(v) {
  if (v.latest) toast(`Control panel v${v.current} is up to date. Nothing to do.`);
  else toast("Couldn't check for a newer control panel. Try Check now.", true);
}

async function updatePanel(v) {
  const ok = await ask({ title: `Update the control panel to v${v.latest}?`, confirmLabel: "Update",
    body: "It downloads the new version from GitHub and rebuilds the panel. The panel is away for about a minute and this page reloads by itself. AIOStreams and your add-ons aren't touched." });
  if (!ok) return;
  let res;
  try { res = await api("/api/panel/update", { method: "POST", body: JSON.stringify({ confirm: "update" }) }); }
  catch (e) { toast(e.message || "Couldn't start the update.", true); return; }
  if (res.demo) { toast("Demo mode: nothing was updated."); return; }
  waitForNewPanel(v.current);
}

// The update runs outside the panel and replaces it. Wait for the new one to answer, or for the
// update's own log to say it stopped, whichever comes first.
function waitForNewPanel(oldVersion) {
  const note = h("p", { class: "dim", text: "Downloading and rebuilding. This page reloads when the new version answers." });
  const box = h("div", { class: "veil-box" }, h("h3", { text: "Updating the control panel" }), note);
  const veil = h("div", { class: "veil", role: "alert" }, box);
  document.body.append(veil);
  const started = Date.now() / 1000;
  let wasDown = false;
  const poll = async () => {
    let j = null;
    try {
      const r = await fetch("/api/panel/version", { credentials: "same-origin", cache: "no-store", headers: { "X-UI-Request": "1" } });
      if (r.ok) j = await r.json(); else wasDown = true;
    } catch (_) { wasDown = true; }
    if (j) {
      const thisOne = !j.running && j.last && j.last.at >= started - 5;
      // The new panel can answer a second or two before the update job writes its last line and ends:
      // reload only once the job is over, or the page shows Updating and "didn't finish" until a refresh.
      // An update that went back to the earlier panel isn't reloaded: it says so here.
      if (!j.running && (j.current !== oldVersion || wasDown) && !(thisOne && j.last.rolled_back)) { location.reload(); return; }
      if (thisOne && !j.last.ok) {
        note.textContent = j.last.rolled_back
          ? `The new version didn't build or start, so the panel went back to ${j.current}. Nothing else changed. Its output:`
          : "The update stopped before the new panel was built. Nothing was changed. Its output:";
        box.append(h("pre", { class: "veil-log", text: j.last.tail.join("\n") }),
          h("button", { class: "btn small", type: "button", text: "Close", onclick: () => { veil.remove(); loadPanelVersion(false); } }));
        return;
      }
    }
    if (Date.now() / 1000 - started > 900) {
      note.textContent = "Taking longer than usual. Over SSH, /opt/aiostreams/ui-state/last-update.log shows how far it got.";
      return;
    }
    setTimeout(poll, 3000);
  };
  setTimeout(poll, 4000);
}

async function loadCompare(force) {
  cmpLoading = true;
  if (last) render();
  try { cmp = await api(`/api/scripts/compare${force ? "?force=1" : ""}`); }
  catch (e) { cmp = { files: {}, error: e.message }; }
  cmpLoading = false;
  pill();
  if (last) render();
}

// The "Script updates" pill at the top: how many rows here differ from GitHub's copy.
// Checked once when the panel opens (GitHub's answer is kept for hours), and again
// whenever the Scripts tab compares or updates.
let statusScripts = null;
export function checkScripts(status) {
  statusScripts = (status && status.scripts) || statusScripts;
  if (!cmpAsked) { cmpAsked = true; loadCompare(false); } else pill();
}

// The updates pill at the top of the Overview. It names everything waiting in short words ("1 security update + 2 scripts";
// the amber and the arrow already say update) and links straight to the first one's page. Order: security updates,
// a cloudflared near the end of Cloudflare's support, Caddy, cloudflared, scripts, then a restart on its own.
// Only security updates count from System updates, or the pill would hardly ever go away.
let maint = null, maintAsked = false;
// The Maintenance page passes on what it loaded, so the pill follows an update without a reload
export function setMaint(m) {
  maintAsked = true;
  maint = m;
  pill();
}
// The Overview passes on which add-ons have a newer release (it holds their release lists)
let addons = [];
export function setAddons(a) { addons = a || []; }
function upItems() {
  const rows = (last && last.status && last.status.scripts) || statusScripts || [];
  const n = cmp && cmp.files && !cmp.error ? rows.filter((x) => x.present && differs(x)).length : 0;
  const branch = cmp && cmp.branch && cmp.branch !== "main" ? ` (${cmp.branch} branch)` : "";
  const items = [];
  const u = maint && maint.updates;
  // Where each item's card is once its page shows it, for the click's scroll and flash
  const sysCard = () => $("#maint-root .upd-card"), proxCard = () => $("#maint-root .prox-card");
  const diffPanels = () => [...document.querySelectorAll("#scripts-root .scripts-panel")].filter((p) => p.querySelector(".upd-new"));
  const sys = { title: "System updates", page: "maint", spot: sysCard,
    line: [u && u.security ? `${u.security} for security, of ${u.count} waiting` : "", u && u.reboot ? "a restart is needed to finish" : ""].filter(Boolean).join("; ") + "." };
  if (u && u.security) items.push({ ...sys, short: `${u.security} security update${u.security === 1 ? "" : "s"}` });
  const prox = ((maint && maint.proxies && maint.proxies.items) || []).filter((i) => i.newer);
  const row = (i) => ({ short: i.id === "caddy" ? "Caddy" : "Cloudflare", title: i.name, page: "maint", spot: proxCard,
    line: `${i.latest} is out; this server runs ${i.running}.` });
  for (const i of prox.filter((x) => x.old)) {
    items.push({ ...row(i),
      line: `${i.running} is over 10 months old, and Cloudflare stops supporting a release after about a year. ${i.latest} is out.` });
  }
  // Add-ons with a newer release: one is named, more are counted, so the pill stays short however many are installed.
  // Those whose card is hidden on the Overview come after, as a part of their own ("MediaFlow (hidden)", "2 hidden").
  const shown = addons.filter((a) => !a.hidden), hid = addons.filter((a) => a.hidden);
  if (shown.length === 1) {
    const a = shown[0];
    items.push({ short: a.name, title: a.name, line: a.line, page: "overview", go: a.go });
  } else if (shown.length) {
    items.push({ short: `${shown.length} add-ons`, title: "Add-ons", page: "overview", go: shown[0].go,
      line: shown.map((a) => `${a.name} ${a.tag}`).join(", ") + " out." });
  }
  if (hid.length) {
    items.push({ short: hid.length === 1 ? `${hid[0].name} (hidden)` : `${hid.length} hidden`, page: "overview", go: hid[0].go,
      title: hid.length === 1 ? hid[0].name : "Hidden add-ons",
      line: hid.length === 1 ? `${hid[0].line.slice(0, -1)}; its card is hidden on the Overview.`
        : hid.map((a) => `${a.name} ${a.tag}`).join(", ") + " out; their cards are hidden on the Overview." });
  }
  for (const i of prox.filter((x) => !x.old).sort((a, b) => (a.id === "caddy" ? 0 : 1) - (b.id === "caddy" ? 0 : 1))) {
    items.push(row(i));
  }
  if (n) items.push({ short: `${n} script${n === 1 ? "" : "s"}`, title: "Scripts", page: "scripts", spot: diffPanels,
    line: `${n === 1 ? "A script" : `${n} scripts`} here ${n === 1 ? "differs" : "differ"} from GitHub's copy${branch}.` });
  // A restart on its own goes last: the pill can't do it, and the scheduled reboot often will
  if (u && u.reboot && !u.security) items.push({ ...sys, short: items.length ? "restart needed" : "Restart needed" });
  return items;
}

// The Overview rebuilds its top row now and then; it calls this to fill the pill in again
export function pill() {
  if (!maintAsked) { maintAsked = true; api("/api/update-notice").then((m) => { maint = m; pill(); }).catch(() => {}); }
  const items = upItems();
  for (const el of [$("#scripts-pill")]) {
    if (!el) continue;
    el.hidden = !items.length;
    clear(el);
    if (!items.length) continue;
    const ic = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    ic.setAttribute("viewBox", "0 0 24 24"); ic.setAttribute("aria-hidden", "true"); ic.setAttribute("class", "st-i");
    ic.innerHTML = '<path d="M12 19V5"/><path d="m5 12 7-7 7 7"/>';
    // Each part kept whole, so a long pill on a phone wraps only between parts
    el.append(ic, h("span", {}, ...items.flatMap((i, k) => [k ? " + " : "", h("span", { class: "up-part", text: i.short })])));
    el.title = items.map((i) => `${i.title}: ${i.line}`).join(" · ");
    // Straight to the most important one's page; once that's dealt with, the pill moves on to the next
    el.href = `#${items[0].page}`;
    // An add-on first: its cards on the Overview. Otherwise its page, where the first of everything waiting there
    // is scrolled to and each one flashes (security updates and Caddy are both on Maintenance)
    const page = items[0].page;
    const spots = items.filter((i) => i.page === page && i.spot).map((i) => i.spot);
    el.onclick = (e) => {
      // Ctrl, Shift or middle click: the plain link, for a new tab or window
      if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button !== 0) return;
      e.preventDefault();
      if (items[0].go) { items[0].go(); return; }
      location.hash = `#${page}`;
      if (spots.length) spotlight(spots);
    };
  }
}

export function show(status) {
  last = { status };
  if (!cmpAsked) { cmpAsked = true; loadCompare(false); }
  if (!ver && !verLoading) loadPanelVersion(false);
  render();
  warnIfFailed();
}

// Whether this row's script(s) differ from main: true, false, or null when it can't be told.
function differs(x) {
  if (!cmp || !cmp.files) return null;
  const files = [x.file, ...(UPDATE_WITH[x.id] || [])].map((f) => cmp.files[f]).filter((f) => f && f.present);
  if (!files.length || files.some((f) => f.differs == null)) return files.some((f) => f.differs) ? true : null;
  return files.some((f) => f.differs);
}

function copyBtn(text, cmd, msg, title) {
  return h("button", { class: "btn small quiet", type: "button", text, title, onclick: async () => {
    try { await navigator.clipboard.writeText(cmd); toast(msg); } catch (_) { toast(cmd); }
  } });
}

// An invisible stand-in keeps the buttons lined up down the list.
const spacer = (text) => h("span", { class: "btn small quiet btn-spacer", "aria-hidden": "true", "data-for": text, text });

// Each row's state as a dot before its name: green, set up here; amber, the script is here but
// its add-on isn't set up (Remove deletes it); grey, not on this server
function sdot(s, why) {
  return h("span", { class: "sdot-tag", "data-s": s, title: why }, h("i", { class: "sdot", "aria-hidden": "true" }), h("span", { class: "sr-only", text: why }));
}

function row(x, cmd, updateCmd) {
  const idle = x.present && x.in_use === false && x.id !== "aiostreams";
  const dot = !x.present ? sdot("off", "Not on this server") : idle ? sdot("warn", `The script is here, but ${x.label} isn't set up`) : sdot("ok", "Set up on this server");
  const tags = [!x.present ? h("span", { class: "sdot-word", "data-s": "off", text: "Not downloaded or installed" })
    : idle ? h("span", { class: "sdot-word", "data-s": "warn", text: "Downloaded, not set up",
      title: `${x.file} is on this server, but ${x.label} isn't set up. Copy gives the command to set it up over SSH, or Remove deletes the script.` }) : null];
  if (x.present && differs(x)) {
    // Plain amber words like "Downloaded, not set up" (no pill): beside the name on a computer, under it on a phone
    tags.push(h("span", { class: "sdot-word", "data-s": "warn", text: "Differs from GitHub",
      title: `This copy doesn't match the one on GitHub (${(cmp && cmp.branch) || "main"} branch). Update fetches GitHub's.` }));
  }
  // An add-on's script that's still here once the add-on is uninstalled can go
  const removable = idle;
  // The command itself is on Copy's tooltip; spelt out, it crowded the row (and phones)
  return h("li", { class: idle ? "idle" : !x.present ? "absent" : "" },
    // On a phone the state words go on a line of their own under the name, on every row alike,
    // however long the name or the words (a break only phones show, put before the words by CSS
    // order); Differs from GitHub stays beside the name
    h("span", { class: "cmd-label" }, dot, x.label, tags.some(Boolean) ? h("span", { class: "lbl-brk", "aria-hidden": "true" }) : null, ...tags),
    h("span", { class: "cmd-btns" },
      copyBtn("Copy", cmd, "Copied. Paste it into an SSH session.", cmd),
      // Its words in the link colour, like the Control panel row's, when this copy differs from GitHub's
      updateCmd ? h("button", { class: `btn small quiet${x.present && differs(x) ? " upd-new" : ""}`, type: "button", text: "Update",
          title: `Replace it with GitHub's newest copy (${(cmp && cmp.branch) || "main"} branch)`, onclick: () => updateScript(x, updateCmd) })
        : spacer("Update"),
      ...(removable ? [h("button", { class: "btn small quiet danger", type: "button", text: "Remove",
        title: `Deletes ${x.file} from this server. ${x.label} isn't set up, so nothing else changes.`, onclick: () => removeScript(x) })]
        : x.present ? [removeOff(x.id === "aiostreams" ? "AIOStreams needs this script. To remove AIOStreams, uninstall it over SSH."
          : `Uninstall ${x.label} on the Add-ons page first. Then Remove deletes its script here.`)] : [spacer("Remove")])));
}

// Every row with its script here shows Update and Remove: where nothing can be removed, Remove is greyed out,
// and a tap says why in a toast, the same words on every device: someone here may think Remove takes the
// add-on itself away, so it says where that's done (Add-ons, or SSH for the panel and AIOStreams)
const removeOff = (why) => greyed(h("button", { class: "btn small quiet rm-off", type: "button", text: "Remove" }), why);

// Update replaces the script here with GitHub's main copy, checked before anything changes.
// The command is still offered, for anyone who'd rather run it over SSH.
async function updateScript(x, cmd) {
  const files = [x.file, ...(UPDATE_WITH[x.id] || [])];
  const copy = h("button", { class: "btn small quiet", type: "button", text: "Copy the command instead", onclick: async () => {
    try { await navigator.clipboard.writeText(cmd); toast("Copied. Paste it into an SSH session."); } catch (_) { toast(cmd); }
  } });
  const ok = await ask({ title: `Update ${x.label}?`, confirmLabel: "Update",
    body: `Replaces ${andList(files)} with GitHub's newest copy (${(cmp && cmp.branch) || "main"} branch). It's checked first, so a failed download changes nothing.`,
    options: { el: h("div", { class: "opts upd-opts" }, copy), read: () => true } });
  if (!ok) return;
  try {
    const r = await api(`/api/scripts/${encodeURIComponent(x.id)}/update`, { method: "POST" });
    toast(`Updated ${andList(r.updated)}.` + (r.note ? ` ${r.note}` : ""), false);
    await loadCompare(false);
    show(await api("/api/status?bg=1"));
  } catch (e) { toast(e.message || "Couldn't update it.", true); }
}

async function removeScript(x) {
  const ok = await ask({ title: "Remove script?", confirmLabel: "Remove", danger: true,
    body: `${x.label} isn't set up on this server, so its script (${x.file}) only takes up a line here. Copy gives the command to fetch it again any time.` });
  if (!ok) return;
  try {
    await api(`/api/scripts/${encodeURIComponent(x.id)}/remove`, { method: "POST" });
    toast(`Removed ${x.file}.`);
    show(await api("/api/status?bg=1"));
  } catch (e) { toast(e.message || "Couldn't remove it.", true); }
}

// Phones: whether Optional add-ons is open (folded until opened, remembered per browser)
let addonsOpen = false;
try { addonsOpen = localStorage.getItem("aios.addonsOpen") === "1"; } catch (_) {}

function render() {
  const { status } = last;
  const box = $("#scripts-root");
  clear(box);
  const dir = (status && status.install_dir) || "/opt/aiostreams";
  const scripts = (status && status.scripts) || FALLBACK;
  const uc = status && status.user_copy;
  const asUser = !!uc;   // over SSH as the login user, so the install folder needs sudo
  // Scripts live in the install folder, which only root can write to, so as the user every step
  // goes through sudo. Fetch to a temporary name first, so a failed download never leaves a broken script.
  const fetchCmd = (f) => `curl -fsSL ${rawUrl(f)} -o ${f}.new && chmod 755 ${f}.new && mv ${f}.new ${f}`;
  const fetchTo = (f) => asUser ? `sudo sh -c 'cd ${dir} && ${fetchCmd(f)}'` : `cd ${dir} && ${fetchCmd(f)}`;
  const updateOf = (x) => {
    const files = [x.file, ...(UPDATE_WITH[x.id] || [])];
    return `${files.map(fetchTo).join(" && ")} && echo "Updated ${andList(files)}"`;
  };
  const rowOf = (x) => x.present
    ? row(x, `sudo bash ${dir}/${x.file}`, updateOf(x))
    : row(x, `${fetchTo(x.file)} && sudo bash ${dir}/${x.file}`, null);
  // The panel and the AIOStreams script come with every install; the rest are optional extras, kept apart
  // so the list doesn't read as a checklist to complete.
  const core = scripts.filter((x) => x.id === "aiostreams"), addons = scripts.filter((x) => x.id !== "aiostreams");

  const statusRow = statusLine();
  checkNow(statusRow);
  box.append(statusRow);
  box.append(h("section", { class: "panel scripts-panel scripts-core" },
    h("ul", { class: "cmds" }, panelRow(`sudo bash ${dir}/control-panel/setup-ui.sh`), ...core.map(rowOf))));
  if (addons.length) {
    // On a phone the title folds the card to one line with a summary on the right (kept there when open):
    // how many differ from GitHub (amber) if any, else how many are active. Folded until opened, remembered per browser.
    // A computer shows it all, with a plain title.
    const nDiff = addons.filter((x) => x.present && differs(x)).length;
    const nUp = addons.filter((x) => x.present && x.in_use !== false).length;
    // Short, so it fits beside the title on a phone (each row says "Differs from GitHub")
    const word = nDiff ? [`${nDiff} differ${nDiff === 1 ? "s" : ""}`, "warn"] : nUp ? [`${nUp} active`, "ok"] : ["None active", "dim"];
    const card = h("section", { class: "panel scripts-panel addons-card" + (addonsOpen ? "" : " folded") });
    const chev = h("span", { class: "path-chev", "aria-hidden": "true" });
    chev.innerHTML = '<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>';
    const tog = h("button", { class: "path-toggle fold-toggle", type: "button", "aria-expanded": String(addonsOpen), onclick: () => {
      addonsOpen = !addonsOpen;
      try { localStorage.setItem("aios.addonsOpen", addonsOpen ? "1" : "0"); } catch (_) {}
      card.classList.toggle("folded", !addonsOpen);
      tog.setAttribute("aria-expanded", String(addonsOpen));
    } }, "Optional add-ons", chev);
    box.append(card);
    card.append(
      h("div", { class: "addons-head" }, h("h3", { class: "sub-head addons-lbl", text: "Optional add-ons" }), h("h3", { class: "sub-head addons-tog" }, tog),
        h("span", { class: "fold-word addons-word " + word[1], text: word[0] })),
      h("p", { class: "addons-note" }, h("b", { text: "Most setups need none of these." }), " ",
        // "Read" and the link wrap together, so the link never starts a line alone
        h("a", { class: "guide-link nowrap", href: ADDONS_GUIDE, target: "_blank", rel: "noopener noreferrer" }, "Read what each one does first", extIcon())),
      h("ul", { class: "cmds" }, ...addons.map(rowOf)));
  }
}
