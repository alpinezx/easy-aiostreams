import { $, h, clear, setText, fmtDur, fmtBytes, api, toast, ago, Ago, extIcon, greyed, andList, spotlight } from "./util.js";
import { runAction, openJob, rebootServer, restartService, restartPanel, ask } from "./actions.js";
import { openReleases, remember, behind } from "./releases.js";
import { days, todayLine, parseCheck } from "./alerts.js";
import { pill as scriptsPill, setAddons, showChangelog } from "./scripts.js";
import { scheduleText } from "./activity.js";
import { applyLayout, openLayout } from "./layout.js";
import { countryName } from "./vpn.js";
import { scan } from "./logs.js";
import { loadTraffic, trafficData, trafficStale, feedNet, nowRate, today, fmtRate } from "./traffic.js";

// ---------------- update check ----------------
let rel = null, relLoading = false, relFor = null, lastSt = null;

const relChannel = (st) => (st.channel === "nightly" ? "nightly" : "stable");

// The release tag of the build actually running. A nightly is only known by the tag in its metadata.json.
function runningTag(st) {
  if (!st.version) return null;
  const t = st.build_tag || "";
  if (relChannel(st) === "nightly") return t.endsWith("-nightly") ? t : null;
  return t.startsWith("v") ? t : `v${st.version}`;
}

// Kept 3 hours on the server, so the card has no Check now: it would only repeat what it shows
async function loadReleases() {
  const chan = relFor;
  relLoading = true;
  if (lastSt) hero(lastSt);
  let got;
  try { got = await api(`/api/aiostreams-releases?channel=${chan}`); }
  catch (e) { got = { channel: chan, releases: [], error: e.message }; }
  if (chan !== relFor) return;      // the build channel changed while this was out
  rel = got;
  relLoading = false;
  remember(rel, lastSt && runningTag(lastSt));
  if (lastSt) hero(lastSt);
}

// The version card's Latest column: [value, line under it, buttons, whether a newer release is out]
function updateBits(st) {
  const running = runningTag(st);
  if (!running) {
    return [h("span", { class: "warn", text: "Can't tell",
      title: "The running image has no nightly tag in its metadata, so there's nothing to compare. An Update usually fixes it." }),
      "Which nightly is running is unknown", [], false];
  }
  const nightly = relChannel(st) === "nightly";
  let value, sub = "", fresh = false;
  if (!rel) {
    value = h("span", { class: "dim", text: "Checking…" });
  } else if (!rel.releases.length) {
    value = h("span", { class: "warn", title: rel.error || "GitHub listed no releases for this channel.", text: "Couldn't check" });
    sub = "GitHub didn't answer";
  } else {
    const { newer, count } = behind(rel, running);
    sub = rel.checked_at ? `Checked ${ago(rel.checked_at)}` : "";
    if (!newer.length) {
      value = h("span", { class: "ok", text: "Up to date" });
    } else {
      const top = newer[0];
      if (isMuted("aiostreams")) {
        value = h("button", { class: "linkish dim", type: "button", title: "Update alerts are off. Click for what's new.",
          onclick: () => openReleases(rel, running) }, nightly ? "Newer nightly out" : `${top.tag} out`);
        const btns0 = rel && rel.releases.length ? [h("button", { class: "btn small", type: "button", text: "All releases",
          onclick: () => openReleases(rel, running) })] : [];
        return [value, sub, btns0, false];
      }
      fresh = true;
      const when = top.published ? `, newest released ${ago(Date.parse(top.published) / 1000)}` : "";
      value = h("button", { class: "linkish warn", type: "button", title: `${count} behind${when}. Click for what's new; use Update to get it.`,
        onclick: () => openReleases(rel, running) }, stIcon("up"), nightly ? "Newer nightly out" : `${top.tag} available`);
    }
  }
  const btns = [];
  if (rel && rel.releases.length) {
    btns.push(h("button", { class: "btn small", type: "button", text: "All releases",
      title: `What changed in each AIOStreams ${nightly ? "nightly build" : "release"}`, onclick: () => openReleases(rel, running) }));
  }
  return [value, sub, btns, fresh];
}

// When the running release came out, if GitHub's list has it
function releasedAgo(running) {
  const r = rel && running && rel.releases.find((x) => x.tag === running);
  return r && r.published ? `Released ${ago(Date.parse(r.published) / 1000)}` : "";
}

const RESTARTABLE = new Set(["tunnel", "aiostreams", "mediaflow", "aiometadata", "aiomanager"]);
const hist = {};          // cpu history per service, for the sparklines
const keys = {};          // last structure key per region, so we only rebuild on real changes
const SVG = "http://www.w3.org/2000/svg";

const STATE_WORD = {
  running: "Running", starting: "Starting", stopped: "Stopped", missing: "Not created",
  unhealthy: "Unhealthy", restarting: "Restarting", paused: "Stopped manually", resuming: "Resuming",
  planned: "Starting",
};
// Resuming: running, just back from a backup's pause, waiting for its next health check. Grey, not red:
// counted as running everywhere (buttons, figures, the headline), only its dot and word differ.
// Planned: still starting after the panel started or restarted it. Grey "Starting"; amber when nothing
// from the panel explains it (after a crash, say).
const stateOf = (s) => (s.resuming ? "resuming" : s.planned ? "planned"
  : s.on_purpose && s.state !== "running" ? "paused" : s.state);

// A container's CPU history is Docker's figure, up to 100% per CPU. Shown, and coloured,
// by its share of the whole server, like This server's CPU, and only once the last 3 readings were all that
// high, so a short burst (a search) doesn't flash amber.
function cpuTone(h, cpus) {
  if (!h || h.length < 3) return "";
  const low = Math.min(...h.slice(-3)) / cpus;
  return low >= 90 ? "bad" : low >= 75 ? "warn" : "";
}

function uptime(s) {
  if (s.state !== "running" || s.resuming || !s.started_at) return "";
  return fmtDur((Date.now() - Date.parse(s.started_at)) / 1000);
}

function rebuild(region, key, build) {
  const el = $(region);
  if (keys[region] === key) return el;
  keys[region] = key;
  clear(el); build(el);
  return el;
}

// Called once per status poll (not per repaint) so sparklines get one point per poll.
export function record(st) {
  feedNet(st.net);
  for (const s of st.services) {
    if (s.state !== "running") { hist[s.key] = []; continue; }
    if (s.cpu == null) continue;   // no figure yet, the first few seconds after a login
    (hist[s.key] ||= []).push(s.cpu);
    if (hist[s.key].length > 70) hist[s.key].shift();   // about 3.5 minutes at a look every 3s
  }
}

// ---------------- folding ----------------
// Every card folds to one line holding what matters most, and anything that needs a look
// stays on that line. Remembered per browser, so a phone can keep cards folded and a
// desktop open. On a phone every card starts folded (the folded line says enough there); on
// a desktop only the request flow, Recent log alerts and the lists inside This server do.
const FOLD_KEYS = { flow: "aios.flowFolded" };
const DEFAULT_FOLDED = new Set(["flow", "warn", "certs"]);
const PHONE_FOLDED = window.matchMedia("(max-width: 720px)").matches;
const foldKey = (id) => FOLD_KEYS[id] || `aios.fold.${id}`;
const folds = {};
function isFolded(id) {
  if (!(id in folds)) {
    let v = null;
    try { v = localStorage.getItem(foldKey(id)); } catch (_) {}
    folds[id] = v == null ? PHONE_FOLDED || DEFAULT_FOLDED.has(id) : v !== "0";
  }
  return folds[id];
}
// Edit's Reset to default: forget this browser's folds, so each card is back to how it starts
window.addEventListener("layout-reset", () => {
  for (const id of Object.keys(folds)) {
    delete folds[id];
    try { localStorage.removeItem(foldKey(id)); } catch (_) {}
  }
  if (lastSt) render(lastSt, lastGoLogs);
});
// The title tapped stays where it was on screen, so a section opens downwards. Left alone, the
// browser's scroll anchoring keeps a card below it still instead, near the page's foot, and
// everything above shoots up.
function setFold(id) {
  folds[id] = !isFolded(id);
  try { localStorage.setItem(foldKey(id), folds[id] ? "1" : "0"); } catch (_) {}
  const at = (el) => (el ? el.getBoundingClientRect().top : null);
  const before = at(document.querySelector(`.fold-toggle[data-fold="${id}"]`));
  if (lastSt) render(lastSt, lastGoLogs);
  const after = at(document.querySelector(`.fold-toggle[data-fold="${id}"]`));
  if (before != null && after != null && after !== before) window.scrollBy(0, after - before);
}
function chev() {
  const c = h("span", { class: "path-chev", "aria-hidden": "true" });
  c.innerHTML = '<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>';
  return c;
}
// Fold all / Open all, beside What's new: every card on the Overview at once, as if each title
// were tapped (saved per browser the same way). Open all when every card is folded.
const CARD_FOLDS = ["flow", "warn", "aiostreams", "aiometadata", "aiomanager", "mediaflow", "vpn", "alerts", "server", "services"];
const shownFolds = () => {
  const on = CARD_FOLDS.filter((id) => document.querySelector(`.fold-toggle[data-fold="${id}"]`));
  return on.length ? on : CARD_FOLDS;
};
const allFolded = () => shownFolds().every(isFolded);
function foldAll() {
  const fold = !allFolded();
  for (const id of CARD_FOLDS) {
    folds[id] = fold;
    try { localStorage.setItem(foldKey(id), fold ? "1" : "0"); } catch (_) {}
  }
  if (lastSt) render(lastSt, lastGoLogs);
}
// The title as the fold button, as on the request flow
function foldTitle(id, label) {
  const f = isFolded(id);
  return h("button", { class: "path-toggle fold-toggle", type: "button", "data-fold": id, "aria-expanded": String(!f),
    title: f ? `Show all of ${label}` : `Fold ${label} to one line`, onclick: () => setFold(id) }, label, chev());
}
// A folded card's button (Update, Restart stack) is a quiet link in the card's top right,
// like Details, so a page of folded cards has no buttons on it
// On a phone it's an icon alone (the word stays as its label); wider screens show the word.
const ICONS = {
  "Update": '<path d="M12 15V3"/><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/>',
  "Restart stack": '<path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/>',
  "Reboot server": '<path d="M12 2v10"/><path d="M18.4 6.6a9 9 0 1 1-12.77.04"/>',
  "Details": '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
  "Clear": '<path d="M4 7h16M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12M9 7V4h6v3"/>',
  // The Logs icon from the side rail
  "Logs": '<path d="M9 6h12M9 12h12M9 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
};
function iconize(b) {
  const word = b.textContent.trim();
  if (!ICONS[word] || b.querySelector(".fa-icon")) return b;
  b.textContent = "";
  const i = h("span", { class: "fa-icon", "aria-hidden": "true" });
  i.innerHTML = `<svg viewBox="0 0 24 24">${ICONS[word]}</svg>`;
  b.append(i, h("span", { class: "fa-word", text: word }));
  b.setAttribute("aria-label", word);
  if (!b.title) b.title = word;
  return b;
}
function foldAct(b) {
  if (b) { b.classList.add("fold-act"); iconize(b); }
  return b;
}
// Open, phones keep a card's corner icon (wider screens keep the button below instead):
// make(), called twice, gives the corner copy; the one below is marked to hide on phones
function phCorner(below, make) {
  if (!below) return null;
  const b = foldAct(make());
  b.classList.add("ph-corner");
  below.classList.add("ver-upd");
  return b;
}
// Update on a card already running the newest release (as checked): greyed, a tap says so, as every button with
// nothing to do. Not checked, or couldn't check: usable, as an update is still a fair way out. (AIOStreams' Update
// never greys: it also switches between stable and nightly.)
function updOrSay(b, name, list, top, running) {
  return list && running && !top && !b.disabled ? greyed(b, `${name} is up to date (${running}). Nothing to do.`) : b;
}
// The folded line: [text or element, tone, tooltip], empty ones left out
// An update waiting has to stand out by shape, not only colour (amber and green can look alike):
// "available" gets an up arrow, and the card's Update becomes the filled button.
const ST_ICONS = { up: '<path d="M12 19V5"/><path d="m5 12 7-7 7 7"/>' };
function stIcon(kind) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("viewBox", "0 0 24 24");
  s.setAttribute("aria-hidden", "true");
  s.setAttribute("class", "st-i");
  s.innerHTML = ST_ICONS[kind];
  return s;
}
// The All releases icon (same drawing as btnicons.js)
const REL_ICON = '<path d="M12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83z"/><path d="M2 12a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 12"/><path d="M2 17a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 17"/>';
// The corner icon for a card's All releases (phones only): it hides the text button, which is the same button. With no
// release list yet (still checking, or GitHub didn't answer) there's no text button; the icon is still drawn,
// greyed with why, so the bell and Update beside it don't shift when the list arrives
function relIcon(textBtn, onclick, why) {
  if (textBtn) textBtn.classList.add("ph-hide");
  const b = h("button", { class: "btn small quiet fold-act rel-corner", type: "button",
    "aria-label": "All releases", title: textBtn ? textBtn.title : why, onclick });
  const i = h("span", { class: "fa-icon", "aria-hidden": "true" });
  i.innerHTML = `<svg viewBox="0 0 24 24">${REL_ICON}</svg>`;
  b.append(i);
  return textBtn ? b : greyed(b, why);
}
const relWhy = (loaded) => loaded ? "Couldn't get the release list" : "Still checking for releases";
const hot = (b, on) => { if (b && on) b.classList.add("primary"); return b; };

// Update alerts per add-on: a bell in the card's corner (never on the VPN, Caddy or Cloudflare). Muted, a newer
// release is a plain grey line and Update isn't coloured; muting also turns that add-on's phone release alert off,
// and unmuting puts it back if the mute had turned it off (the server remembers). Kept on the server.
const BELL_ON = '<path d="M10.268 21a2 2 0 0 0 3.464 0"/><path d="M3.262 15.326A1 1 0 0 0 4 17h16a1 1 0 0 0 .74-1.673C19.41 13.956 18 12.499 18 8A6 6 0 0 0 6 8c0 4.499-1.411 5.956-2.738 7.326"/>';
const BELL_OFF = '<path d="M10.268 21a2 2 0 0 0 3.464 0"/><path d="M17 17H4a1 1 0 0 1-.74-1.673C4.59 13.956 6 12.499 6 8a6 6 0 0 1 .258-1.742"/><path d="m2 2 20 20"/><path d="M8.668 3.01A6 6 0 0 1 18 8c0 2.687.77 4.653 1.707 6.05"/>';
const isMuted = (id) => !!(lastSt && (lastSt.muted || []).includes(id));
let belling = false;
async function toggleBell(id, name) {
  if (belling || !lastSt) return;
  const off = isMuted(id);
  if (!off) {
    const phone = (lastSt.phone_alerts || []).includes(id);
    const ok = await ask({ title: `Mute ${name} updates?`,
      body: `Its card stops highlighting new releases${phone ? `, and its phone alert is turned off too` : ""}. Update still works.`,
      confirmLabel: "Mute" });
    if (!ok) return;
  }
  belling = true;
  try {
    const r = await api("/api/update-mutes", { method: "POST", body: JSON.stringify({ id, muted: !off }) });
    lastSt.muted = (lastSt.muted || []).filter((x) => x !== id).concat(off ? [] : [id]);
    if (r.phone === "off") lastSt.phone_alerts = (lastSt.phone_alerts || []).filter((x) => x !== id);
    if (r.phone === "on") lastSt.phone_alerts = (lastSt.phone_alerts || []).concat([id]);
    toast(off ? `${name}: update alerts on${r.phone === "on" ? ", phone alert back on" : ""}` : `${name}: update alerts off`);
  } catch (e) {
    toast(`Couldn't change it: ${e.message}`, true);
  } finally {
    belling = false;
  }
  keys["#hero"] = null;
  hero(lastSt);
}
function bellBtn(id, name) {
  const off = isMuted(id);
  const b = h("button", { class: "btn small quiet fold-act bell-act" + (off ? " muted" : ""), type: "button",
    "aria-pressed": String(!off), "aria-label": off ? `${name} update alerts off` : `${name} update alerts on`,
    title: off ? `Update alerts off for ${name}. Tap to turn them on.` : `Update alerts on for ${name}. Tap to turn them off.`,
    onclick: () => toggleBell(id, name) });
  const i = h("span", { class: "fa-icon", "aria-hidden": "true" });
  i.innerHTML = `<svg viewBox="0 0 24 24">${off ? BELL_OFF : BELL_ON}</svg>`;
  b.append(i);
  return b;
}
// Muted and a newer one out: a plain grey line, no arrow
const mutedLine = (tag) => h("span", { class: "dim", title: "Update alerts are off for this add-on", text: `${tag} out` });

function foldSum(items) {
  return h("ul", { class: "path-sum fold-sum" }, ...items.filter((x) => x && x[0]).map(([v, tone, title]) =>
    h("li", { class: tone || null, title: title || null }, v)));
}

let lastGoLogs = null;
export function render(st, goLogs) {
  window.__channel = st.channel;
  window.__vpn = st.vpn;   // "off": set up but switched off, which Start, Restart and Update ask about
  window.__tunnel = !!st.tunnel;
  window.__addons = (st.services || []).some((s) => s.addon);   // Restart stack leaves them alone, and says so
  lastSt = st;
  lastGoLogs = goLogs;
  if (st.version && relFor !== relChannel(st)) { relFor = relChannel(st); rel = null; loadReleases(); }
  remember(rel, runningTag(st));
  hero(st); path(st); rows(st, goLogs); side(st);
  applyLayout(st);
  $("#view-overview").classList.add("drawn");
}

// Caddy renews a certificate with about a third of its life left, so it only gets
// this low when renewal has failed for a while: amber under a quarter, red under 7 days.
// Relative, so shorter certificates (45 days) don't turn amber on every renewal.
function certTone(c) {
  const d = c.days_left;
  return d < 7 ? "bad" : d < (c.days_total ? c.days_total / 4 : 21) ? "warn" : "";
}

// Every certificate to show: the per-site list when the server sends it, else the single main one
function allCerts(st) {
  return st.certs && st.certs.length ? st.certs : st.cert ? [st.cert] : [];
}

// The certificate most in need of attention: a failed check first, then the fewest days left
function worstCert(st) {
  const cs = allCerts(st);
  return cs.find((c) => !c.ok) || cs.slice().sort((a, b) => a.days_left - b.days_left)[0] || null;
}

function certChip(st, long) {
  const c = worstCert(st);
  if (!c.ok) return h("span", { class: "chip warn", title: c.host ? `For ${c.host}` : null, text: long ? "Couldn't check HTTPS certificate" : "Couldn't check" });
  const d = c.days_left;
  return h("span", { class: "chip " + (certTone(c) || "ok"), title: c.host ? `For ${c.host}. Caddy renews it by itself.` : null,
    text: long ? `HTTPS certificate good for ${d} days` : `${d} days left` });
}

// ---------------- hero ----------------
function hero(st) {
  const avail = Object.fromEntries(st.actions.map((a) => [a.id, a]));
  const aio = st.services.find((s) => s.key === "aiostreams");
  const key = [st.overall, st.headline, st.domain, st.channel, st.version, st.build_tag, st.vpn, !!st.busy, aio && aio.state,
    allCerts(st).map((c) => `${c.host}:${c.ok}:${c.days_left}:${c.days_total}`).join(","), st.installed, st.docker_ok, relLoading, rel && rel.checked_at, rel && rel.error, isFolded("aiostreams"),
    JSON.stringify(st.aiometadata || null), isFolded("aiometadata"),
    JSON.stringify(st.aiomanager || null), isFolded("aiomanager"), mgrRel.loading, mgrRel.list && mgrRel.list.checked_at,
    JSON.stringify(st.mediaflow || null), isFolded("mediaflow"), mfRel.loading, mfRel.list && mfRel.list.checked_at,
    CARD_FOLDS.map(isFolded).join(""), (st.muted || []).join(","),
    // gluetun's version and releases, and which cards are hidden, for the updates pill
    vpnInfo && vpnInfo.version, glRel.list && glRel.list.checked_at, hiddenCards()].join("|");
  rebuild("#hero", key, (el) => {
    // The headline, and after it the "Script updates" pill while a setup script here differs
    // from GitHub (it drops below the headline when they don't fit on one line).
    // Opening AIOStreams is the version card's title.
    el.append(h("div", { class: "hero-head" },
      // The lamp and headline as one piece, so a long headline wraps beside its lamp, never under it
      h("div", { class: "hero-title" },
        h("span", { class: "lamp", dataset: { s: st.overall }, "aria-hidden": "true" }),
        h("h1", { class: "headline", "aria-live": "polite", text: st.headline })),
      h("a", { class: "chip warn scripts-pill", id: "scripts-pill", href: "#scripts", hidden: true }),
      // Fold all under the headline. What's new and Edit are on its line: on desktop CSS lifts them to
      // the top right (the panel's name line); on phones they're icons at the line's right end
      st.installed ? h("span", { class: "hero-btns hero-fold" },
        // Its arrow points the way the cards' own do: up while they're open, down once folded
        h("button", { class: "btn small quiet fold-all", type: "button", "aria-expanded": String(!allFolded()),
          title: allFolded() ? "Open every card" : "Fold every card to one line", onclick: foldAll },
          allFolded() ? "Open all cards" : "Fold all cards", chev()),
        h("span", { class: "hero-btns hero-tools" },
          // Its word in a span, so phones can show the star alone (as Edit's pencil); the name stays for screen readers
          h("button", { class: "btn small quiet", type: "button", "aria-label": "What's new",
            title: "The changes since this panel's version, from the project's changelog", onclick: showChangelog },
            h("span", { class: "fa-word", text: "What's new" })),
          editBtn())) : null));
    setAddons(addonUpdates(st));
    scriptsPill();
    // The certificate lives in This server; it comes up here only when it needs attention.
    const wc = worstCert(st);
    if (wc && (!wc.ok || certTone(wc))) el.append(h("div", { class: "hero-meta" }, certChip(st, true)));
    // The version card has a slot of its own, so wide screens can put the request flow above it
    const ver = $("#ver");
    clear(ver);
    if (st.version) ver.append(versionCard(st, avail));
    // AIOMetadata's card, only once it's installed (it isn't nudged)
    const meta = $("#meta");
    clear(meta);
    if (st.aiometadata) meta.append(metaCard(st, avail));
    // And AIOManager's
    const mgr = $("#mgr");
    clear(mgr);
    if (st.aiomanager) mgr.append(mgrCard(st, avail));
    // And MediaFlow's
    const mf = $("#mf");
    clear(mf);
    if (st.mediaflow) mf.append(mfCard(st, avail));

    if (!st.installed) {
      el.append(h("p", { class: "empty", text: "AIOStreams isn't installed on this server yet. Run setup-aiostreams.sh over SSH first." }));
      return;
    }
    // Start and Stop sit on AIOStreams' row in Services, and Restart stack on the request path.
    if (st.busy) {
      el.append(h("div", { class: "toolbar" }, h("span", { class: "busy-note" }, h("span", { class: "spin", "aria-hidden": "true" }), "An action is running",
        h("button", { class: "btn small", type: "button", text: "View output", onclick: () => openJob(st.busy) }))));
    }
  });
}

// Edit: which cards the Overview shows, and their order, in a drawer
function editBtn() {
  const b = h("button", { class: "btn small quiet hero-edit", type: "button", "aria-label": "Edit Overview", title: "Edit Overview: show, hide or reorder its cards", onclick: () => openLayout() });
  b.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20h4L19 9l-4-4L4 16v4zM14 6l4 4"/></svg><span class="fa-word">Edit</span>';
  b.setAttribute("aria-label", "Edit Overview");
  return b;
}

// The build in a card of its own, laid out like AIOStreams' own Version card:
// the version here, the latest, and the buttons, with the channel in the corner. No
// labels: the values say what they are ("v2.36.0", "Up to date", "v2.36.1 available").
// A card's own pages, in blue beside its title, each opening in a new tab
function cardPages(domain, pages) {
  return h("span", { class: "card-pages" }, ...pages.map(([label, path]) => h("a", { class: "card-page",
    href: `https://${domain}${path}`, target: "_blank", rel: "noopener noreferrer",
    title: `Opens https://${domain}${path} in a new tab` }, label, extIcon())));
}

// AIOMetadata's releases, from GitHub, kept 3 hours like AIOStreams'
let metaRel = null, metaRelLoading = false;
async function loadMetaReleases() {
  if (metaRelLoading) return;
  metaRelLoading = true;
  if (lastSt) { keys["#hero"] = null; hero(lastSt); }
  try { metaRel = await api("/api/aiometadata-releases"); }
  catch (e) { metaRel = { channel: "aiometadata", releases: [], error: e.message }; }
  metaRel.name = "AIOMetadata";
  metaRel.page = "https://github.com/cedya77/aiometadata/releases";
  metaRelLoading = false;
  if (lastSt) { keys["#hero"] = null; hero(lastSt); }
}

// AIOMetadata's card, laid out like AIOStreams'. Its releases come up to twice a day, so a
// newer one is a plain line, never amber or a blue button: Update only when pressed.
function metaCard(st, avail) {
  const m = st.aiometadata;
  const running = `v${m.version}`;
  if (!metaRel) loadMetaReleases();
  const list = metaRel && metaRel.releases.length ? metaRel : null;
  const top = list ? behind(list, running).newer[0] : null;
  const mine = list && list.releases.find((r) => r.tag === running);
  const latest = !metaRel ? h("span", { class: "dim", text: "Checking…" })
    : !list ? h("span", { class: "warn", title: metaRel.error || "", text: "Couldn't check" })
    : top && isMuted("aiometadata") ? mutedLine(top.tag)
    : h("span", { class: top ? "quiet" : "ok" }, top ? stIcon("up") : null, top ? `${top.tag} available` : "Up to date");
  const upd = avail["aiometadata.update"];
  const mkUpd = () => upd && upd.available ? hot(updOrSay(h("button", { class: "btn small", type: "button", text: "Update", disabled: !!st.busy,
    title: "Update AIOMetadata to its newest release, with a backup first", onclick: () => runAction(upd) }), "AIOMetadata", list, top, running), top && !isMuted("aiometadata")) : null;
  const updBtn = mkUpd();
  const relText = list ? h("button", { class: "btn small", type: "button", text: "All releases",
    title: "What changed in each AIOMetadata release", onclick: () => openReleases(list, running) }) : null;
  const relCorner = relIcon(relText, () => openReleases(list, running), relWhy(!!metaRel));
  const title = h("div", { class: "fold-title" },
    h("h2", {}, foldTitle("aiometadata", "AIOMetadata")),
    m.domain ? cardPages(m.domain, [["Dashboard", "/dashboard"], ["Configure", "/configure"]]) : null);
  if (isFolded("aiometadata")) {
    return h("section", { class: "panel ver-card folded", "aria-label": "AIOMetadata version" },
      h("div", { class: "ver-head" }, title, foldSum([[running], [latest]]), bellBtn("aiometadata", "AIOMetadata"), relCorner, foldAct(updBtn)));
  }
  const col = (value, sub) => h("div", {}, h("div", { class: "ver-value" }, value), h("div", { class: "ver-sub", text: sub || "" }));
  return h("section", { class: "panel ver-card", "aria-label": "AIOMetadata version" },
    h("div", { class: "ver-head" }, title, bellBtn("aiometadata", "AIOMetadata"), relCorner, phCorner(updBtn, mkUpd)),
    h("div", { class: "ver-grid" },
      col(running, mine && mine.published ? `Released ${ago(Date.parse(mine.published) / 1000)}` : ""),
      h("div", { class: "ver-right" },
        col(latest, top && top.published ? `Released ${ago(Date.parse(top.published) / 1000)}` : list ? `Checked ${ago(metaRel.checked_at)}` : ""),
        h("div", { class: "ver-btns" }, updBtn, relText))));
}

// An add-on's releases from GitHub, kept 3 hours like AIOStreams'.
// AIOManager's, MediaFlow's and gluetun's cards each keep one. key is its entry in the status.
function addonReleases(key, name, page) {
  const r = { key, name, page, list: null, loading: false };
  r.load = async () => {
    if (r.loading) return;
    r.loading = true;
    if (lastSt) { keys["#hero"] = null; hero(lastSt); }
    try { r.list = await api(`/api/${key}-releases`); }
    catch (e) { r.list = { channel: key, releases: [], error: e.message }; }
    r.list.name = name;
    r.list.page = page;
    r.loading = false;
    if (lastSt) { keys["#hero"] = null; hero(lastSt); }
  };
  return r;
}
const mgrRel = addonReleases("aiomanager", "AIOManager", "https://github.com/sonicx161/aiomanager/releases");
const mfRel = addonReleases("mediaflow", "MediaFlow", "https://github.com/mhdzumair/MediaFlow-Proxy-Light/releases");
const glRel = addonReleases("gluetun", "gluetun", "https://github.com/qdm12/gluetun/releases");
// Its version sits on the VPN card, among the side cards, so those draw again too
const glLoad = glRel.load;
glRel.load = async () => {
  if (glRel.loading) return;   // a redraw while it's checking mustn't start another check
  await glLoad();
  if (lastSt) side(lastSt);
};

// An add-on's version card, laid out like AIOMetadata's: its version, the newest
// release, Update and All releases. A newer release is a plain line, not a
// to-do. o: { id, name, rel, version (null while unpinned), pages, corner, foldCorner }
function addonVerCard(st, avail, o) {
  const running = o.version ? `v${o.version}` : null;
  if (!o.rel.list) o.rel.load();
  const rel = o.rel.list;
  const list = rel && rel.releases.length ? rel : null;
  // Unpinned (a MediaFlow set up before pinning): its newest is what Update would pin it to
  const top = list ? (running ? behind(list, running).newer[0] : list.releases[0]) : null;
  const mine = list && running && list.releases.find((r) => r.tag === running);
  const latest = !rel ? h("span", { class: "dim", text: "Checking…" })
    : !list ? h("span", { class: "warn", title: rel.error || "", text: "Couldn't check" })
    : top && isMuted(o.id) ? mutedLine(top.tag)
    : h("span", { class: top ? "quiet" : "ok" }, top ? stIcon("up") : null, top ? `${top.tag} available` : "Up to date");
  const upd = avail[`${o.id}.update`];
  const mkUpd = () => upd && upd.available ? hot(updOrSay(h("button", { class: "btn small", type: "button", text: "Update", disabled: !!st.busy,
    title: `Update ${o.name} to its newest release, with a backup first`, onclick: () => runAction(upd) }), o.name, list, top, running), top && !isMuted(o.id)) : null;
  const updBtn = mkUpd();
  const relText = list ? h("button", { class: "btn small", type: "button", text: "All releases",
    title: `What changed in each ${o.name} release`, onclick: () => openReleases(list, running) }) : null;
  const relCorner = relIcon(relText, () => openReleases(list, running), relWhy(!!rel));
  const title = h("div", { class: "fold-title" },
    h("h2", {}, foldTitle(o.id, o.name)), o.pages || null);
  const shown = running || "Latest image";
  if (isFolded(o.id)) {
    return h("section", { class: "panel ver-card folded", "aria-label": `${o.name} version` },
      h("div", { class: "ver-head" }, title, foldSum([[shown], [latest]]), o.foldCorner || null, bellBtn(o.id, o.name), relCorner, foldAct(updBtn)));
  }
  // A computer: o.deskNote (AIOManager's Sign-ups open) sits above the middle value, in its size
  const col = (value, sub, note) => h("div", {}, note ? h("div", { class: "ver-value ver-note" }, note) : null,
    h("div", { class: "ver-value" }, value), h("div", { class: "ver-sub", text: sub || "" }));
  return h("section", { class: "panel ver-card", "aria-label": `${o.name} version` },
    // Phones show Update in the corner as folded does, so a corner only for the open card (Details) goes
    h("div", { class: "ver-head" }, title, o.corner && updBtn && o.corner !== o.foldCorner ? cls(o.corner, "ph-hide") : o.corner || null,
      bellBtn(o.id, o.name), relCorner, phCorner(updBtn, mkUpd)),
    h("div", { class: "ver-grid" },
      col(shown, mine && mine.published ? `Released ${ago(Date.parse(mine.published) / 1000)}`
        : running ? "" : "Pinned to a release at its next Update or Start"),
      h("div", { class: "ver-right" },
        col(latest, top && top.published ? `Released ${ago(Date.parse(top.published) / 1000)}` : list ? `Checked ${ago(rel.checked_at)}` : "", o.deskNote),
        h("div", { class: "ver-btns" }, updBtn, relText))));
}

// The add-ons with a newer release out, for the updates pill at the top, in card order. Left out: one whose
// update alerts are off (its bell), one still being checked or that couldn't be, and an unpinned MediaFlow.
function addonUpdates(st) {
  const out = [];
  const add = (id, name, list, running, nightly) => {
    if (!list || !list.releases || !list.releases.length || !running || isMuted(id)) return;
    const top = behind(list, running).newer[0];
    if (!top) return;
    out.push({ id, name, tag: nightly ? "(newer nightly)" : top.tag,
      line: nightly ? "A newer nightly is out." : `${top.tag} is out; this server runs ${running}.` });
  };
  if (st.version) add("aiostreams", "AIOStreams", rel, runningTag(st), relChannel(st) === "nightly");
  if (st.aiometadata) add("aiometadata", "AIOMetadata", metaRel, `v${st.aiometadata.version}`);
  if (st.aiomanager && st.aiomanager.version) add("aiomanager", "AIOManager", mgrRel.list, `v${st.aiomanager.version}`);
  if (st.mediaflow && st.mediaflow.version) add("mediaflow", "MediaFlow", mfRel.list, `v${st.mediaflow.version}`);
  // gluetun, from the VPN card (it has no bell, so it always counts while the VPN is on)
  if (st.vpn === "on" && vpnInfo && vpnInfo.version) add("vpn", "gluetun", glRel.list, `v${vpnInfo.version}`);
  // Those whose card is hidden (Edit the Overview) are marked, so the pill can say so. Shown ones go to the
  // highest of their cards, worked out at the click as the layout may have changed since; hidden ones to Edit.
  const hide = new Set(hiddenCards().split(" "));
  for (const a of out) a.hidden = hide.has(a.id);
  const ids = out.filter((a) => !a.hidden).map((a) => a.id);
  const names = out.filter((a) => a.hidden).map((a) => a.name);
  for (const a of out) a.go = a.hidden ? () => openHidden(names) : () => openFirst(ids);
  return out;
}

// The Overview's cards hidden with Edit, as layout.js leaves them on the view ("" when none)
function hiddenCards() {
  const v = $("#view-overview");
  return (v && v.dataset.hide) || "";
}

// Only hidden add-ons are waiting: Edit the Overview, where their cards can be shown again
function openHidden(names) {
  openLayout();
  const of = (n) => (n.endsWith("s") ? `${n}'` : `${n}'s`);
  toast(`${names.length === 1 ? `${of(names[0])} card is` : `The cards of ${andList(names)} are`} hidden. Show ${names.length === 1 ? "it" : "them"} here to update or mute.`);
}

// A card as it stands on the page: its section, or null when it isn't there or is hidden (Edit the Overview)
function shownCard(id) {
  const t = document.querySelector(`.fold-toggle[data-fold="${id}"]`);
  const card = t && t.closest("section");
  return card && card.getClientRects().length ? card : null;
}

// The pill's click: the highest of the waiting add-ons' cards is scrolled to, and each of them flashes, so it
// follows the user's own order. A folded card stays folded (its one line has the new version and Update).
// When every one of them is hidden, their page instead (gluetun's is VPN, the rest Add-ons).
function openFirst(ids) {
  if (ids.some(shownCard)) spotlight(ids.map((id) => () => shownCard(id)));
  else location.hash = ids.every((id) => id === "vpn") ? "#vpn" : "#addons";
}

// When sign-ups close, in the viewer's own time
const untilTime = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

// AIOManager's card. Its corner says, amber, when sign-ups are open (switched on the
// Add-ons page); how many logins there are is on that page.
function mgrCard(st, avail) {
  const m = st.aiomanager;
  const open = m.signups === "open";
  // Short, so it fits beside the title on a phone; when they close is in its tooltip and on the Add-ons page
  const chip = () => h("a", { class: "chip warn", href: "#addons", text: "Sign-ups open",
    title: `Anyone with the address can make a login${m.signups_until ? ` until ${untilTime(m.signups_until)}` : ""}. Close sign-ups on the Add-ons page.` });
  const corner = open ? chip() : null;
  const pages = m.domain ? cardPages(m.domain, [["Dashboard", "/"]]) : null;
  // A phone: the chip sits to the right of Dashboard, on that line, as a second page link would (a computer keeps it in the corner)
  if (corner && pages) {
    corner.classList.add("ph-hide");
    pages.append(cls(chip(), "pages-chip"));
  }
  // A computer, open card: the same words above the middle value instead of beside Dashboard (folded keeps the corner)
  const deskNote = open ? cls(chip(), "linkish") : null;
  if (deskNote) { deskNote.classList.remove("chip", "warn"); }
  return addonVerCard(st, avail, { id: "aiomanager", name: "AIOManager", rel: mgrRel, version: m.version,
    pages, corner, deskNote, foldCorner: open ? corner : null });
}

// MediaFlow's card. It has no pages of its own to open; Details opens its row on the
// Add-ons page. Its speed is with the others, under This server's Network.
function mfCard(st, avail) {
  const m = st.mediaflow;
  return addonVerCard(st, avail, { id: "mediaflow", name: "MediaFlow", rel: mfRel, version: m.version,
    corner: iconize(h("a", { href: "#addons", class: "dim card-link card-detail", text: "Details" })) });
}

function versionCard(st, avail) {
  const nightly = relChannel(st) === "nightly";
  const running = runningTag(st);
  const [latest, latestSub, btns, fresh] = updateBits(st);
  const col = (value, sub) => h("div", {},
    h("div", { class: "ver-value" }, ...[value].flat()), h("div", { class: "ver-sub", text: sub || "" }));
  const upd = st.installed && avail["stack.update"];
  // Update sits with All releases, plain like every card's: the amber "available" already says a newer one is out
  const mkUpd = () => hot(h("button", { class: "btn small", type: "button", text: "Update",
    disabled: !!st.busy, title: "Update AIOStreams, or switch between stable and nightly", onclick: () => runAction(upd) }), fresh);
  if (upd && upd.available) btns.unshift(mkUpd());
  // The title folds the card like the others; its two pages are links beside it
  const title = h("div", { class: "fold-title" },
    h("h2", {}, foldTitle("aiostreams", "AIOStreams")),
    st.domain ? cardPages(st.domain, [["Dashboard", "/dashboard"], ["Configure", "/stremio/configure"]]) : null);
  // All releases as an icon between the bell and Update, folded or open (an open card on a phone hides the text button below)
  const relBtn = btns.find((b) => b.textContent === "All releases");
  const relCorner = relIcon(relBtn, () => openReleases(rel, running), running ? relWhy(!!rel) : "Which release is running isn't known");
  if (isFolded("aiostreams")) {
    // One line: the version running, whether a newer one is out, and Update
    return h("section", { class: "panel ver-card folded", "aria-label": "AIOStreams version" },
      h("div", { class: "ver-head" }, title,
        foldSum([[nightly && running ? `Nightly ${running.slice(0, -8)}` : `v${st.version}`], [latest]]),
        bellBtn("aiostreams", "AIOStreams"), relCorner,
        btns[0] && btns[0].textContent === "Update" ? foldAct(btns[0]) : null));
  }
  return h("section", { class: "panel ver-card", "aria-label": "AIOStreams version" },
    h("div", { class: "ver-head" }, title, bellBtn("aiostreams", "AIOStreams"), relCorner, upd && upd.available ? phCorner(btns[0], mkUpd) : null),
    h("div", { class: "ver-grid" },
      // The channel as a word beside the version, not a pill
      col([`v${st.version}`, h("span", { class: "ver-chan", text: nightly ? "Nightly" : "Stable",
        title: nightly ? "AIOStreams' nightly builds (Docker tag: nightly). Switch with Update." : "AIOStreams' stable releases (Docker tag: latest). Switch with Update." })], nightly ? (running ? `Nightly ${running.slice(0, -8)}` : "") : releasedAgo(running)),
      h("div", { class: "ver-right" }, col(latest, latestSub), h("div", { class: "ver-btns" }, ...btns))));
}

// ---------------- signal path ----------------
// Folded until someone opens it (see folding above)
function path(st) {
  const folded = isFolded("flow");
  // The panel isn't on a stream's way through, so the flow leaves it out
  const svcs = st.services.filter((s) => !s.panel);
  const main = svcs.filter((s) => !s.addon);
  const addons = svcs.filter((s) => s.addon);
  const restart = st.installed && st.actions.find((a) => a.id === "stack.restart");
  const key = svcs.map((s) => `${s.key}:${stateOf(s)}:${!!s.via_vpn}`).join(",") + st.docker_ok + !!st.busy + !!(restart && restart.available) + folded;
  const restartBtn = () => restart && restart.available ? h("button", { class: "btn small", type: "button", text: "Restart stack", disabled: !!st.busy,
    title: "Restart Caddy, AIOStreams and anything in between", onclick: () => runAction(restart) }) : null;
  const el = rebuild("#path", key, (el) => {
    el.classList.toggle("folded", folded);
    const head = h("div", { class: "path-head" }, h("h2", { class: "path-title" }, foldTitle("flow", "Request flow")));
    el.append(head);
    if (folded) {
      // One line: a dot per service, coloured like the boxes, and Restart stack beside them
      head.append(h("ul", { class: "path-sum" }, ...svcs.map((s) => {
        const sx = stateOf(s);
        return h("li", { dataset: { s: sx }, title: `${s.name}: ${STATE_WORD[sx] || sx}` }, h("i", { "aria-hidden": "true" }), s.name);
      })), foldAct(restartBtn()));
      return;
    }
    // One tree on every screen: who hands on to whom, a light for each service
    // A line is "live", "coming" (grey: it or something above it is only starting after the panel
    // started it) or "broken" (red)
    const up = (s, above) => (above === "broken" ? "broken"
      : s.state === "running" ? above : s.planned ? "coming" : "broken");
    const row = (s, ok) => {
      const sx = stateOf(s);
      return h("li", { class: ok },
        h("div", { class: "t-row", dataset: { s: sx, svc: s.key }, title: `${s.name}: ${STATE_WORD[sx] || sx}` },
          h("span", { class: "t-name", text: s.name }),
          h("span", { class: "t-state" }, sx === "resuming"
            ? h("span", { class: "word", text: "Resuming" })
            : h("span", { class: "word", text: STATE_WORD[sx] || sx }),
            " ", h("span", { class: "dim", dataset: { up: s.key }, text: uptime(s) }))));
    };
    // What each service hands on to: the next in the main line, then its add-ons
    const after = (i, ok) => {
      const s = main[i];
      const li = row(s, up(s, ok));
      const here = up(s, ok);
      const kids = [];
      if (i + 1 < main.length) kids.push(after(i + 1, here));
      const vpnKey = main.some((m) => m.key === "gluetun");
      for (const a of addons) {
        const via = vpnKey && a.via_vpn ? "gluetun" : "caddy";
        if (via === s.key) kids.push(row(a, up(a, here)));
      }
      if (kids.length) li.append(h("ul", {}, ...kids));
      return li;
    };
    // Phones keep the corner icon open too, in place of the button under the flow
    const corner = foldAct(restartBtn());
    if (corner) { corner.classList.add("ph-corner"); head.append(corner); }
    const tree = h("ul", { class: "flow-tree" },
      h("li", { class: "t-root" }, h("div", { class: "t-row t-start", text: "Visitors" }),
        main.length ? h("ul", {}, after(0, "live")) : null));
    el.append(tree);
    // Under the flow at the bottom right, like Reboot server on This server
    const b = restartBtn();
    if (b) el.append(h("div", { class: "path-acts" }, b));
  });
  for (const s of svcs) setText(el, `[data-up="${s.key}"]`, uptime(s));
}

// ---------------- service rows ----------------
const SPARK_W = 170;   // the Recent CPU graph's width, as .spark in app.css
function spark(values) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("class", "spark"); svg.setAttribute("viewBox", `0 0 ${SPARK_W} 28`); svg.setAttribute("aria-hidden", "true");
  const area = document.createElementNS(SVG, "path"); area.setAttribute("class", "area");
  const line = document.createElementNS(SVG, "path"); line.setAttribute("class", "line");
  svg.append(area, line);
  fillSpark(svg, values);
  return svg;
}
function fillSpark(svg, values) {
  const v = values.length > 1 ? values : [0, 0];
  // Scaled to at least 50%, so a small burst stays small and a busy service still stands out
  const max = Math.max(50, ...v);
  const pts = v.map((y, i) => [(i / (v.length - 1)) * SPARK_W, 26 - (y / max) * 22]);
  const d = pts.map((p, i) => `${i ? "L" : "M"}${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ");
  svg.querySelector(".line").setAttribute("d", d);
  svg.querySelector(".area").setAttribute("d", `${d} L${SPARK_W} 28 L0 28 Z`);
}

// Beside the title, folded or open: how many are running and any that aren't, by name, then
// their CPU and memory together (a line of their own on a phone), CPU as a share of the whole
// server as in the rows. Open, it's the totals the table itself doesn't show.
function svcHead(st) {
  const f = isFolded("services");
  $("#rows").hidden = f;
  const up = st.services.filter((s) => s.state === "running");
  const mem = up.reduce((n, s) => n + (s.mem || 0), 0);
  const cpu = up.reduce((n, s) => n + (s.cpu || 0), 0) / ((st.host && st.host.cpus) || 1);
  const el = rebuild("#svc-head", st.services.map((s) => `${s.key}:${stateOf(s)}`).join(",") + f, (el) => {
    el.classList.toggle("folded", f);
    el.append(h("h2", { class: "sec" }, foldTitle("services", "Services")));
    el.append(foldSum([[`${up.length} of ${st.services.length} running`, up.length === st.services.length ? "ok" : ""],
      ...st.services.filter((s) => s.state !== "running").map((s) => {
        const sx = stateOf(s);
        // the same colours as the dots: amber worth a look, grey planned, red broken. Each on its own line on
        // a phone (svc-st), so none wraps halfway
        return [`${s.name}: ${(STATE_WORD[sx] || sx).toLowerCase()}`,
          (sx === "paused" || sx === "starting" ? "warn" : sx === "planned" ? "" : "bad") + " svc-st"];
      }),
      // Grey, no colour: running, only waiting for its next health check
      ...st.services.filter((s) => s.resuming).map((s) => [`${s.name}: ${STATE_WORD.resuming.toLowerCase()}`, "svc-st"]),
      [h("span", { class: "svc-pair" }, h("span", { dataset: { cpu: "1" } }), h("span", { dataset: { mem: "1" } })), "svc-load"]]));
  });
  setText(el, "[data-cpu]", up.some((s) => s.cpu != null) ? `CPU ${Math.round(cpu * 10) / 10}%` : "");
  setText(el, "[data-mem]", mem ? `Memory ${fmtBytes(mem)}` : "");
}

// The panel restarts itself and this page reloads once it answers again. No Stop: nothing here could start it again.
async function confirmPanelRestart() {
  const ok = await ask({ title: "Restart the control panel?", confirmLabel: "Restart",
    body: "Only the panel restarts, and this page reloads by itself in a few seconds. AIOStreams and everything else keep running." });
  if (ok) restartPanel();
}

// Services in order of their buttons, so they line up: none (Caddy), then Restart only (the Cloudflare Tunnel, the
// panel), then Stop and Restart: AIOStreams and the other AIOs together, the VPN tunnel, then any other add-on.
// Otherwise in the server's order.
const buttons = (s) => (s.addon || s.key === "aiostreams" || s.key === "gluetun") ? 2 : (RESTARTABLE.has(s.key) || s.panel) ? 1 : 0;
const SVC_FIRST = ["caddy", "tunnel", "aiostreams", "aiometadata", "aiomanager", "gluetun"];
const place = (s) => { const i = SVC_FIRST.indexOf(s.key); return i < 0 ? SVC_FIRST.length : i; };
// The VPN can't stop or restart alone (AIOStreams runs inside its network): its Stop is Turn VPN off (AIOStreams goes
// direct) and its Restart is Restart stack, each confirm opening with why
const VPN_RESTART_LEAD = "The VPN can't restart on its own, as AIOStreams runs inside it.";
const VPN_STOP_LEAD = "Stopping the VPN turns it off, as Turn VPN off on its card does.";
const VPN_START_LEAD = "Starting the VPN turns it on, as the button on its card does.";
// Switched off, the VPN has no container, so the server lists no row for it: one is drawn here instead, "Off" with
// Start (Turn VPN on), so it can be started where it was stopped. Not when no config is saved: only its page asks for one.
function servicesWithVpn(st) {
  const noConfig = vpnInfo && vpnInfo.mode === "off" && vpnInfo.has_config === false;
  if (st.vpn !== "off" || noConfig || st.services.some((s) => s.key === "gluetun")) return st.services;
  return [...st.services, { key: "gluetun", container: "gluetun", name: "VPN", role: "gluetun, WireGuard",
    present: false, state: "off", vpnOff: true }];
}
const byButtons = (services) => services.map((s, i) => [s, i])
  .sort((a, b) => buttons(a[0]) - buttons(b[0]) || place(a[0]) - place(b[0]) || a[1] - b[1]).map(([s]) => s);

function rows(st, goLogs) {
  svcHead(st);
  const avail = Object.fromEntries(st.actions.map((a) => [a.id, a]));
  const list = servicesWithVpn(st);
  const key = list.map((s) => `${s.key}:${stateOf(s)}`).join(",") + !!st.busy;
  const el = rebuild("#rows", key, (el) => {
    el.append(h("div", { class: "row row-head" }, h("span", { text: "Service" }), h("span", { text: "Status and image" }),
      h("span", { class: "num", text: "CPU" }), h("span", { class: "num", text: "Memory" }), h("span", { class: "spark-cell", text: "Recent CPU" }), h("span")));
    for (const s of byButtons(list)) {
      const sx = stateOf(s);
      // Two fixed slots (Start/Stop, Restart), left empty when a service lacks one, so the buttons line up down the
      // table. No Logs here: the Logs page, the Recent warnings card and the rail all reach them.
      const slot = [h("span", { class: "slot" }), h("span", { class: "slot" })];
      const acts = h("div", { class: "acts" }, ...slot);
      // A stopped service's Restart is greyed but a tap says why (Start is what gets it going); while a job
      // runs it's plainly disabled, as everything else is
      const hasStart = !!(s.addon || s.key === "aiostreams");
      const stoppedWhy = `${s.name} isn't running, so there's nothing to restart.${hasStart ? " Use Start instead." : ""}`;
      const offIfStopped = (b) => (!st.busy && s.state !== "running" ? greyed(b, stoppedWhy) : b);
      if ((RESTARTABLE.has(s.key) || s.panel) && s.present) {
        slot[1].append(offIfStopped(h("button", { class: "btn small", type: "button", text: "Restart",
          disabled: !!st.busy, title: `Restart only ${s.name}`,
          onclick: () => (s.panel ? confirmPanelRestart() : restartService(s)) })));
      } else if (s.key === "gluetun" && s.present && avail["stack.restart"] && avail["stack.restart"].available) {
        slot[1].append(offIfStopped(h("button", { class: "btn small", type: "button", text: "Restart", disabled: !!st.busy,
          onclick: () => runAction({ ...avail["stack.restart"], label: "Restart stack" }, null, VPN_RESTART_LEAD) })));
      }
      // AIOStreams' Start / Stop are the stack's (Stop leaves Caddy up); the add-ons have their own
      if (s.addon || s.key === "aiostreams") {
        const id = `${s.addon ? s.key : "stack"}.${s.state === "running" ? "stop" : "start"}`;
        const a = avail[id];
        if (a && a.available) slot[0].append(h("button", { class: "btn small" + (s.state === "running" ? " danger" : ""), type: "button", text: a.label, disabled: !!st.busy, onclick: () => runAction(a) }));
      } else if (s.key === "gluetun" && s.present && s.state === "running") {
        const a = avail["vpn.off"];
        if (a && a.available) slot[0].append(h("button", { class: "btn small danger", type: "button", text: "Stop", disabled: !!st.busy,
          onclick: () => runAction(a, null, VPN_STOP_LEAD) }));
      } else if (s.vpnOff) {
        const a = avail["vpn.on"];
        if (a && a.available) slot[0].append(h("button", { class: "btn small", type: "button", text: "Start", disabled: !!st.busy,
          onclick: () => runAction(a, null, VPN_START_LEAD) }));
        // Greyed like a stopped service's Restart, so the row matches the others
        slot[1].append(greyed(h("button", { class: "btn small", type: "button", text: "Restart" }),
          "The VPN is off, so there's nothing to restart. Use Start instead."));
      }
      el.append(h("div", { class: "row", dataset: { svc: s.key } },
        // What the service does is on hover, keeping each row to the name
        // On a phone, where the CPU and Memory columns don't fit, both sit under the name
        // On a phone the status dot sits before the name (data-s colours it), like the headline's
        h("div", {}, h("div", { class: "name", text: s.name, title: s.role || null, dataset: { s: sx } }), h("div", { class: "sub pstat", dataset: { pstat: "1" } })),
        h("div", {}, h("div", { class: "state-word", dataset: { s: sx } }, h("span", { dataset: { w: "1" }, text: s.vpnOff ? "VPN off" : "" })),
          h("div", { class: "img", dataset: { img: "1" }, title: s.image || "" })),
        h("div", { class: "num", dataset: { cpu: "1" } }),
        h("div", { class: "num", dataset: { mem: "1" } }),
        h("div", { class: "spark-cell" }, s.vpnOff ? null : spark(hist[s.key] || [])),
        acts));
    }
  });
  for (const s of st.services) {
    const row = el.querySelector(`.row[data-svc="${s.key}"]`);
    if (!row) continue;
    const sx = stateOf(s);
    const up = uptime(s);
    // "Up 27m" rather than "Running for 27m", and "Unhealthy 5m": short enough to stay on one line.
    const word = sx === "running" && up ? `Up ${up}` : (STATE_WORD[sx] || sx) + (up ? ` ${up}` : "");
    setText(row, "[data-w]", word + (s.restarts ? `, restarted ${s.restarts}×` : ""));
    setText(row, "[data-img]", s.image || "");
    // Docker's figure from the last look (about every 3s), not an average, so a burst settles
    // as quickly here as it does in This server's CPU. Docker counts 100% per core (a busy
    // service can read 120%); shown as its share of the whole server instead, the scale of
    // This server's CPU, so 100% is the real ceiling and the rows add up to that figure.
    const cpus = (st.host && st.host.cpus) || 1;
    setText(row, "[data-cpu]", s.state === "running" && s.cpu != null ? `${Math.round((s.cpu / cpus) * 10) / 10}%` : "");
    const cpuEl = row.querySelector("[data-cpu]");
    if (cpuEl) cpuEl.className = "num " + cpuTone(hist[s.key], cpus);
    setText(row, "[data-mem]", s.state === "running" && s.mem != null ? fmtBytes(s.mem) : "");
    // Phones: CPU and memory on two lines under the name (pre-line in the CSS)
    setText(row, "[data-pstat]", s.state === "running" && s.cpu != null ? `CPU ${Math.round((s.cpu / cpus) * 10) / 10}%` + (s.mem != null ? `
Mem ${fmtBytes(s.mem)}` : "") : "");
    const sv = row.querySelector("svg.spark");
    if (sv) fillSpark(sv, hist[s.key] || []);
  }
}

// The Phone alerts card's 14-day strip comes from the watchdog's own page data,
// fetched at most once a minute (the status poll runs every few seconds). The Phone alerts page
// passes on what it reads ("wd-tally"), so a Reset there shows here at once.
let wdDays = null, wdDaysAt = 0, wdDaysLoading = false;
window.addEventListener("wd-tally", (e) => { wdDays = e.detail; wdDaysAt = Date.now(); });
async function loadWdDays() {
  if (wdDaysLoading || Date.now() - wdDaysAt < 60000) return;
  wdDaysLoading = true;
  const was = wdDaysAt;
  try {
    const got = (await api("/api/watchdog")).tally || [];
    if (wdDaysAt !== was) return;   // the Phone alerts page passed on newer ones meanwhile
    wdDays = got; wdDaysAt = Date.now();
    if (lastSt) side(lastSt);
  }
  catch (_) { wdDaysAt = Date.now(); }
  finally { wdDaysLoading = false; }
}

// The VPN card's details come from the VPN page's own data (the server asks from inside
// gluetun at most once a minute), fetched again within a minute, or at once when it's switched.
// It refreshes itself, so the card has no Check now.
let vpnInfo = null, vpnAt = 0, vpnFor = null, vpnLoading = false;
async function loadVpn(mode) {
  if (vpnLoading || (mode === vpnFor && Date.now() - vpnAt < 60000)) return;
  vpnLoading = true;
  try { vpnInfo = await api("/api/vpn"); }
  catch (_) { vpnInfo = null; }
  vpnAt = Date.now(); vpnFor = mode; vpnLoading = false;
  if (lastSt) side(lastSt);
}

// ---------------- side panels ----------------
// One labelled value with a quiet line under it, like the version card and
// AIOStreams' own System card. Coloured only when it needs a look.
function stat(label, value, sub, tone) {
  return h("div", { class: "stat" }, h("div", { class: "ver-label", text: label }),
    h("div", { class: "stat-value" + (tone ? " " + tone : ""), text: value }),
    h("div", { class: "ver-sub", text: sub || "" }));
}
const tone = (pct, warn, bad) => (pct >= bad ? "bad" : pct >= warn ? "warn" : "");
const dayMonth = (ms) => new Date(ms).toLocaleDateString([], { day: "numeric", month: "short" });

// This server folded: CPU, memory, disk and the network's speed now, plus the certificate
// and backups only when they need a look
function hostSum(st) {
  const hs = st.host || {};
  const pct = (u, t) => Math.round((u / t) * 100);
  const bk = st.backup;
  const bad = bk && bk.every !== "off" && bk.last && (bk.last.status === "failed" || bk.last.status === "skipped");
  const cpu = hs.cpu_pct != null ? hs.cpu_pct : hs.load ? (hs.load[0] / (hs.cpus || 1)) * 100 : null;
  const wc = worstCert(st);
  const n = st.net && st.net.host ? nowRate(trafficData("host"), "host") : null;
  const sum = foldSum([
    [wc && !wc.ok ? "Certificate: couldn't check" : wc && certTone(wc) ? `Certificate: ${wc.days_left} days left` : "",
      wc && !wc.ok ? "warn" : wc && certTone(wc)],
    [cpu == null ? "" : hs.cpu_pct != null ? `CPU ${Math.round(cpu)}%` : `Load ${hs.load[0].toFixed(2)}`, cpu != null && tone(cpu, 75, 90)],
    [hs.mem_total ? `Memory ${fmtBytes(hs.mem_used)} / ${fmtBytes(hs.mem_total)}` : "", hs.mem_total && tone(pct(hs.mem_used, hs.mem_total), 80, 90)],
    // Disk only once it needs a look (80% full or more); the open card always has it
    [hs.disk_total && tone(pct(hs.disk_used, hs.disk_total), 80, 90) ? `Disk ${pct(hs.disk_used, hs.disk_total)}%` : "", hs.disk_total && tone(pct(hs.disk_used, hs.disk_total), 80, 90)],
    // Down and up together with their label (as the open card's tile), so they wrap as one
    [n ? h("span", { class: "net-pair" }, h("span", { text: "Network" }), h("span", { text: `↓ ${fmtRate(n[0])}` }), h("span", { text: `↑ ${fmtRate(n[1])}` })) : "",
      "", "The whole server's network now, down and up"],
    // A scheduled backup that failed or was skipped is amber; none made yet shows only on the open card
    bad ? [`Last scheduled backup ${bk.last.status === "skipped" ? "skipped" : "failed"}`, "warn"] : null]);
  // On a phone always two lines, CPU and Memory then Network (with Disk before it when shown),
  // whatever the text size: a break that only phones show (CSS)
  const second = [...sum.children].find((li) => li.textContent.startsWith("Disk ") || li.querySelector(".net-pair"));
  if (second && second.previousElementSibling) second.before(h("li", { class: "sum-brk", "aria-hidden": "true" }));
  return sum;
}

// HTTPS certificates. One site: a single tile. Several: one tile with the soonest expiry,
// whose chevron opens a tile per site in a section of their own under the card's values,
// so however many sites there are the values above don't move. A cert that needs a look
// keeps that section open. Returns the section, or null.
function certTiles(grid, st) {
  const certs = allCerts(st);
  if (!certs.length) return null;
  if (certs.length === 1) {
    const c = certs[0], d = c.days_left;
    const one = c.ok
      ? stat("HTTPS certificate", `${d} day${d === 1 ? "" : "s"} left`, certTone(c) ? "Not renewed yet: check Caddy's logs" : st.tunnel ? "Cloudflare's, auto-renews" : "Auto-renews", certTone(c))
      : stat("HTTPS certificate", "Couldn't check", "", "warn");
    one.classList.add("cert-tile");
    grid.append(one);
    return null;
  }
  const needsLook = certs.some((c) => !c.ok || certTone(c));
  const w = worstCert(st);
  grid.append(h("div", { class: "stat cert-tile" },
    h("div", { class: "ver-label cert-fold" }, needsLook ? "HTTPS certificates" : foldTitle("certs", "HTTPS certificates")),
    w.ok ? h("div", { class: "stat-value " + certTone(w), text: `${w.days_left} day${w.days_left === 1 ? "" : "s"} left` })
      : h("div", { class: "stat-value warn", text: "Couldn't check" }),
    h("div", { class: "ver-sub", text: `${w.ok ? "Soonest" : "One"} of ${certs.length} sites` })));
  if (isFolded("certs") && !needsLook) return null;
  // Five sites (every add-on and the panel) get five columns on a wide screen, so none wraps alone onto a second line
  return h("div", { class: "cert-sec stat-grid" + (certs.length === 5 ? " cert-five" : "") }, ...certs.map((c) => {
    const d = c.days_left, label = c.label || c.host;
    return c.ok
      ? stat(label, `${d} day${d === 1 ? "" : "s"} left`, certTone(c) ? "Not renewed yet: check Caddy's logs" : c.host, certTone(c))
      : stat(label, "Couldn't check", c.host, "warn");
  }));
}

function side(st) {
  const el = $("#side");
  const w = st.watchdog || {};
  const avail = Object.fromEntries(st.actions.map((a) => [a.id, a]));
  clear(el);   // small and cheap; its only buttons are the watchdog ones, rebuilt rarely enough below
  const hs = st.host || {};
  const hostFolded = isFolded("server");
  const host = h("section", { class: "panel host" + (hostFolded ? " folded" : "") },
    h("div", { class: "card-head" }, h("h3", {}, foldTitle("server", "This server"))));
  // Folded, Reboot server stays as a quiet link in the corner, as Restart stack does on the flow
  if (hostFolded) host.firstChild.append(hostSum(st),
    foldAct(h("button", { class: "btn small danger", type: "button", text: "Reboot server", onclick: rebootServer })));
  // Open, phones keep that icon in the corner instead of the button at the bottom
  else host.firstChild.append(foldAct(h("button", { class: "btn small danger ph-corner", type: "button", text: "Reboot server", onclick: rebootServer })));
  const grid = h("div", { class: "stat-grid" });
  // Top row: what you look at first. What folds out (Network, certificates) is on the
  // bottom row, so it opens under the values
  // CPU busy as a percentage, as AIOStreams' dashboard shows it, with Linux's load average under it
  const cpus = `${hs.cpus} CPU${hs.cpus > 1 ? "s" : ""}`;
  if (hs.cpu_pct != null) {
    grid.append(stat("CPU", `${Math.round(hs.cpu_pct)}%`, hs.load ? `Load ${hs.load[0].toFixed(2)} on ${cpus}` : `On ${cpus}`, tone(hs.cpu_pct, 75, 90)));
  } else if (hs.load) {
    const pct = (hs.load[0] / (hs.cpus || 1)) * 100;
    grid.append(stat("Load", hs.load[0].toFixed(2), `On ${cpus}`, tone(pct, 75, 90)));
  }
  for (const [label, used, total, warn] of [["Memory", hs.mem_used, hs.mem_total, 80], ["Disk", hs.disk_used, hs.disk_total, 80]]) {
    if (!total) continue;
    const pct = (used / total) * 100;
    grid.append(stat(label, `${fmtBytes(used)} / ${fmtBytes(total)}`, `${Math.round(pct)}% used, ${fmtBytes(total - used)} free`, tone(pct, warn, 90)));
  }
  if (hs.uptime != null) grid.append(stat("Uptime", fmtDur(hs.uptime), `Since ${dayMonth(Date.now() - hs.uptime * 1000)}`));
  // Maintenance's scheduled server reboot, only while it's switched on; its label opens Maintenance
  const rb = st.reboot;
  if (rb && rb.mode !== "off") {
    const next = stat("Next reboot", rb.every === "daily" ? `Daily ${rb.time}` : `${["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][rb.day - 1]} ${rb.time}`,
      rb.mode === "always" ? "Every time" : rb.needed ? "An update needs one" : "Only if needed");
    const go = chev();
    go.classList.add("go-chev");
    next.firstChild.textContent = "";
    next.firstChild.append(h("a", { class: "stat-link", href: "#maint", title: "Scheduled reboot, on the Maintenance page" }, "Next reboot", go));
    grid.append(next);
  }
  // The newest backup, any kind, and the schedule, only while scheduled backups are on; amber when the
  // last scheduled one failed or was skipped
  const bk = st.backup;
  if (bk && bk.every !== "off") {
    const bad = bk.last && (bk.last.status === "failed" || bk.last.status === "skipped");
    grid.append(stat("Last backup", bk.newest ? Ago(bk.newest) : "None yet",
      bad ? `The last scheduled one ${bk.last.status === "skipped" ? "was skipped" : "failed"}` : scheduleText(bk), bad ? "warn" : ""));
  }
  // The server's own network card, everything in and out (the VPN's tunnel travels through it
  // too): the speed now and today's totals
  if (st.net && st.net.host) {
    if (trafficStale("host")) loadTraffic(false, "host").then(() => { if (lastSt) side(lastSt); }).catch(() => {});
    const n = nowRate(trafficData("host"), "host"), t = today(trafficData("host"));
    const net = stat("Network", n ? "" : "Measuring…", t && (t[0] || t[1]) ? `Today ↓ ${fmtBytes(t[0])} ↑ ${fmtBytes(t[1])}` : "");
    // Its label opens the Network page (each service's speed and the graphs), as Next reboot's opens Maintenance
    const go = chev();
    go.classList.add("go-chev");
    net.firstChild.textContent = "";
    net.firstChild.append(h("a", { class: "stat-link", href: "#net", title: "Each service's speed and the graphs, on the Network page" }, "Network", go));
    // Down and up on a line each, so the value keeps its height however long the numbers are
    if (n) net.children[1].append(h("span", { class: "nowrap", text: `↓ ${fmtRate(n[0])}` }), h("span", { class: "nowrap", text: `↑ ${fmtRate(n[1])}` }));
    grid.append(net);
  }
  // Last among the values, right above the section its chevron opens
  const certList = certTiles(grid, st);
  // Reboot on a line of its own at the bottom right, after the opened certificates too
  grid.append(h("div", { class: "grid-btn own-row host-reboot" },
    h("button", { class: "btn small danger", type: "button", text: "Reboot server", onclick: rebootServer })));
  // The opened certificates go in the grid too, so on phones CSS can put them (and their
  // tile) after the other values, with Reboot last
  if (certList) grid.append(certList);
  if (!hostFolded) host.append(grid);
  el.append(host);
  vpnCard(el, st, avail);
  warnCard(el);

  // Phone alerts are an optional add-on: the card only appears once they're set up, so it never
  // reads as something missing. The Scripts tab lists the add-on for anyone who wants it.
  if (!w.configured) return;
  const wdFolded = isFolded("alerts");
  const chk = parseCheck(w.last_check, w.running);
  const nowOk = w.running && chk.result === "OK";
  // The last check failed but everything's back up by the panel's own look: say so, rather than
  // a failure that only clears when the next check runs (up to 2 minutes later)
  const settling = /^FAIL/.test(chk.result) && w.running && st.overall === "ok";
  const failed = /^FAIL/.test(chk.result) && !settling;
  const wd = h("section", { class: "panel wd" + (wdFolded ? " folded" : "") }, h("div", { class: "card-head" },
    h("h3", {}, foldTitle("alerts", "Phone alerts")),
    // Stopped is someone's choice, not a fault: plain, as on the Add-ons and Phone alerts pages
    wdFolded ? foldSum([[w.running ? "Running" : "Stopped", w.running ? "ok" : ""],
      [w.running ? (settling ? "Looks fine now" : failed ? "Last check failed" : nowOk ? "All passed" : "") : "", failed ? "warn" : settling ? "" : "ok"],
      [w.running && chk.at ? `Checked ${ago(chk.at)}` : "", "wd-chk"]]) : null,
    iconize(h("a", { href: "#alerts", class: "dim card-link card-detail", text: "Details" }))));
  if (wdFolded) { el.append(wd); return; }
  wd.append(h("div", { class: "stat-grid" },
    stat("Watchdog", w.running ? "Running" : "Stopped", w.running ? "Checks every 2 min" : "No checks running", w.running ? "ok" : ""),
    stat("Last check", chk.at ? Ago(chk.at) : chk.starting ? "Running now" : "None yet", chk.at ? new Date(chk.at * 1000).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : ""),
    stat("Result", !w.running ? "Stopped" : settling ? "Looks fine now" : failed ? "Failed" : nowOk ? "All passed" : "—",
      settling ? "The last check failed. The next one should confirm it's passing."
        : failed ? chk.result.replace(/^FAIL:\s*/, "").slice(0, 70) : "", failed ? "warn" : nowOk ? "ok" : "")));
  loadWdDays();
  const btns = h("div", { class: "card-foot" });
  const id = w.running ? "watchdog.stop" : "watchdog.start";
  for (const [aid, cls] of [[id, ""], ["watchdog.test", ""]]) {
    const a = avail[aid];
    if (a && a.available) btns.append(h("button", { class: `btn small ${cls}`, type: "button", text: a.label, disabled: !!st.busy, onclick: () => runAction(a) }));
  }
  // The buttons share the 14-day strip's row, at its right, rather than a row of their own
  if (wdDays) {   // none yet (just reset): empty squares, as on the Phone alerts page
    wd.append(h("div", { class: "wd-mini" },
      h("div", { class: "wd-mini-main" }, h("div", { class: "vpn-label", text: "Last 14 days" }), days(wdDays, nowOk || settling),
        h("div", { class: "dim wd-today", text: todayLine(wdDays, nowOk || settling) })), btns));
  } else wd.append(btns);
  el.append(wd);
}

// Recent log alerts: the latest from every service's log over the last day (or since
// its Clear), sorted by the Logs page's own rules so noise stays out. The same message from the
// same service is one row with a count. A row opens that log.
let warnData = null, warnAt = 0, warnLoading = false;
async function loadWarnings() {
  if (warnLoading || Date.now() - warnAt < 60000) return;
  warnLoading = true;
  try {
    const r = await api("/api/log-warnings");
    const rows = new Map();
    for (const s of r.services || []) {
      for (const l of scan(s.lines || [])) {
        if (l.noise || (l.cls !== "warn" && l.cls !== "error") || isNaN(l.at)) continue;
        // cloudflared's own time and INF / WRN / ERR lead its lines: the dot and "ago" say both already
        const text = ([l.mod ? `[${l.mod}]` : "", l.msg, l.extra].filter(Boolean).join(" ").trim() || l.text)
          .replace(/^\d{4}-\d\d-\d\dT[\d:.]+Z?\s+(?:(?:DBG|INF|WRN|ERR)\s+)?/, "");
        const key = [s.container, l.cls, text].join("|");
        const row = rows.get(key);
        if (row) { row.n++; row.at = Math.max(row.at, l.at); }
        else rows.set(key, { container: s.container, name: s.name, cls: l.cls, text, at: l.at, n: 1 });
      }
    }
    warnData = [...rows.values()].sort((x, y) => y.at - x.at);
    warnHidden = r.hidden || [];
    warnOffByDefault = r.off_by_default || [];
  } catch (_) { if (!warnData) warnData = null; }
  warnAt = Date.now(); warnLoading = false;
  if (lastSt) side(lastSt);
}
// The cog: which services' logs feed the card, a switch for each one set up here
let warnHidden = [];
let warnOffByDefault = [];   // the services that start switched off (main.py WARN_OFF_BY_DEFAULT)
async function warnPick() {
  const svcs = (lastSt ? lastSt.services : []).filter((s) => s.container);
  const boxes = svcs.map((s) => {
    const input = h("input", { type: "checkbox", "aria-label": `Show ${s.name}` });
    input.checked = !warnHidden.includes(s.container);
    return [s, input];
  });
  const off = (s) => warnOffByDefault.includes(s.container);
  boxes.sort((a, b) => off(a[0]) - off(b[0]));   // the services that start on first, the rest after (stable)
  // A heads-up before the first that starts off: AIOStreams' and the add-ons' warnings are often harmless
  const el = h("div", { class: "warn-pick" }, ...boxes.flatMap(([s, input], i) => {
    const row = h("label", { class: "warn-pick-row" }, h("span", { text: s.name }), h("span", { class: "sw" }, input, h("i", { "aria-hidden": "true" })));
    return off(s) && !(i && off(boxes[i - 1][0]))
      ? [h("div", { class: "warn-pick-note", text: "Off by default. The services below can be noisy when enabled. Expect some harmless warnings and errors." }), row] : [row];
  }));
  const res = await ask({ title: "Show warnings from", body: "Which services' logs this card reads. Every device shows the same.",
    confirmLabel: "Save", options: { el, read: () => ({
      hidden: boxes.filter(([, i]) => !i.checked).map(([s]) => s.container),
      shown: boxes.filter(([, i]) => i.checked).map(([s]) => s.container) }) } });
  if (!res) return;
  // Only the switches shown are sent: services not set up here keep their choice or default
  try {
    const r = await api("/api/log-warnings/hidden", { method: "PUT", body: JSON.stringify(res) });
    warnHidden = r.hidden;
  } catch (e) { toast(e.message, true); return; }
  warnAt = 0; warnData = null;
  if (lastSt) side(lastSt);
}
// The card's bin: its rows leave the card (every device), the Logs page keeps them
async function warnClear() {
  const ok = await ask({ title: "Clear these alerts?", body: "They leave this card on every device.\nThe Logs page keeps them.",
    confirmLabel: "Clear" });
  if (!ok) return;
  try { await api("/api/log-warnings/clear", { method: "POST" }); }
  catch (e) { toast(e.message, true); return; }
  warnAt = 0; warnData = null; warnMore = false;
  if (lastSt) side(lastSt);
}
function cogBtn() {
  const b = h("button", { class: "card-cog", type: "button", title: "Choose which services' warnings show here",
    "aria-label": "Choose services", onclick: warnPick });
  // The same sliders as the Settings buttons on the Phone alerts and Add-ons pages
  b.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 7h-9"/><path d="M14 17H5"/><circle cx="17" cy="17" r="3"/><circle cx="7" cy="7" r="3"/></svg><span class="fa-word">Settings</span>';
  return b;
}
// Five rows, and up to five more behind Show more (opened in place: no scrolling box inside
// the page, which phones handle badly). Open for this visit only.
// A Clear on the Logs page makes the card read again, rather than show the cleared rows for a minute
window.addEventListener("logs-cleared", () => { warnAt = 0; warnData = null; });
const WARN_SHOWN = 5, WARN_MAX = 10;
let warnMore = false;
function warnCard(el) {
  loadWarnings();
  const folded = isFolded("warn");
  const rows = warnData || [];
  const errs = rows.filter((r) => r.cls === "error").length, warns = rows.length - errs;
  const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
  const card = h("section", { class: "panel warnc" + (folded ? " folded" : "") + (rows.length ? " has-rows" : "") }, h("div", { class: "card-head" },
    h("h3", {}, foldTitle("warn", "Log alerts")),
    folded ? foldSum([[errs ? plural(errs, "error") : "", "bad"], [warns ? plural(warns, "warning") : "", "warn"],
      [warnData && !rows.length ? "None today" : "", "ok"]]) : null,
    // The corner: Clear (only with rows), Choose services and Logs; icons on phones and once folded
    h("span", { class: "card-acts" },
      rows.length ? iconize(h("button", { class: "card-link warn-clear dim", type: "button", text: "Clear", onclick: warnClear })) : null,
      cogBtn(), iconize(h("a", { href: "#logs", class: "dim card-link warn-logs", text: "Logs" })))));
  el.append(card);
  if (folded) return;
  // The card's last line: what it says, or Show more
  const foot = (...kids) => card.append(h("div", { class: "warn-foot" }, ...kids));
  if (!warnData) { foot(h("p", { class: "dim warn-none", text: warnLoading ? "Reading the logs…" : "Couldn't read the logs." })); return; }
  if (!rows.length) {
    const none = lastSt && lastSt.services.filter((s) => s.container).every((s) => warnHidden.includes(s.container));
    foot(h("p", { class: "dim warn-none", text: none ? "No services picked." : "None in the last day." }));
    return;
  }
  const now = Date.now() / 1000;
  card.append(h("div", { class: "warn-list" }, ...rows.slice(0, warnMore ? WARN_MAX : WARN_SHOWN).map((r) =>
    h("a", { class: `warn-row ${r.cls}`, href: "#logs", title: r.text,
      onclick: (e) => { e.preventDefault(); if (lastGoLogs) lastGoLogs(r.container); } },
      h("i", { class: "warn-dot", "aria-label": r.cls === "error" ? "Error" : "Warning" }),
      h("span", { class: "warn-svc", text: r.name }),
      h("span", { class: "warn-msg", text: r.text }),
      h("span", { class: "warn-ago dim", text: (r.n > 1 ? `${r.n}× · ` : "") + (r.n > 1 ? ago : Ago)(Math.min(r.at, now)) })))));
  if (rows.length > WARN_SHOWN) {
    const extra = Math.min(rows.length, WARN_MAX) - WARN_SHOWN;
    foot(h("button", { class: "linkish warn-more", type: "button", "aria-expanded": String(warnMore),
      text: warnMore ? "Show fewer" : `Show ${extra} more`, onclick: () => { warnMore = !warnMore; if (lastSt) side(lastSt); } }));
  } else foot(h("span"));
}

// The VPN, once it's set up (on or off), like Phone alerts: whether it's connected, where
// traffic leaves and the server, with Turn VPN off/on. The rest is on its page.
const cls = (el, c) => { el.classList.add(c); return el; };
function vpnCard(el, st, avail) {
  const mode = st.vpn;
  if (mode !== "on" && mode !== "off") return;
  loadVpn(mode);
  const v = vpnInfo && vpnInfo.mode === mode ? vpnInfo : null;
  const up = mode === "on" && v && v.connected;
  const country = up ? countryName(v.country) : "";
  const where = up ? v.city || country : "";
  const [word, sub, tn] = mode === "off" ? ["Off", "A direct connection", ""]
    : vpnLoading && !v ? ["On", "Checking…", ""]
    : !v ? ["On", "Couldn't check", "warn"]
    : v.connected ? ["Connected", v.checked_at ? `Checked ${ago(v.checked_at)}` : "", "ok"]
    : ["Disconnected", (v.error || "").slice(0, 70), "bad"];
  // gluetun's release, and the newest on GitHub, as on the add-ons' cards: a newer one is a plain line
  const running = v && v.version ? `v${v.version}` : null;
  if (running && !glRel.list) glRel.load();
  const rel = glRel.list, list = rel && rel.releases.length ? rel : null;
  const top = running && list ? behind(list, running).newer[0] : null;
  const latest = !running ? null : !rel ? ["Checking…", ""] : !list ? ["Couldn't check", "warn"]
    : top ? [`${top.tag} available`, "warn"] : ["Up to date", "ok"];
  const upd = avail["vpn.update"];
  const mkUpd = () => upd && upd.available ? hot(updOrSay(h("button", { class: "btn small", type: "button", text: "Update", disabled: !!st.busy,
    title: "Update gluetun to its newest v3 release, with a backup first", onclick: () => runAction(upd) }), "gluetun", list, top, running), top) : null;
  const updBtn = mkUpd();
  const folded = isFolded("vpn");
  // Phones always show Update in the corner, open or folded, filled when a newer gluetun is out, as the
  // version cards do (wider screens keep Details there unless a folded card has a newer one)
  const corner = updBtn && !(folded && top) ? phCorner(updBtn, mkUpd) : null;
  const details = iconize(h("a", { href: "#vpn", class: "dim card-link card-detail" + (corner ? " ph-hide" : ""), text: "Details" }));
  // All releases, as on the version cards: an icon beside Update, and its text button in the foot (not on phones)
  const relText = running && list ? h("button", { class: "btn small vs-all", type: "button", text: "All releases",
    title: "What changed in each gluetun release", onclick: () => openReleases(list, running) }) : null;
  // (no gluetun version to compare: no icon, as the card has nothing to open)
  const relCorner = running ? relIcon(relText, () => openReleases(list, running), relWhy(!!rel)) : null;
  // The tunnel's state, open or folded: Connected or Disconnected
  const shortWord = word;
  // Off reads grey, folded or open, like something switched off (tn stays "" so no note is shown)
  const wordTone = tn || (mode === "off" ? "dim" : "");
  // Open, the tunnel's state sits beside the title, which leaves the card's middle to gluetun's
  // status, where AIOStreams' card has its own
  const card = h("section", { class: "panel vpnc" + (folded ? " folded" : "") }, h("div", { class: "card-head" },
    h("h3", {}, foldTitle("vpn", "VPN")),
    folded ? null : h("span", { class: "vpnc-tunnel" }, h("span", { class: "ver-label", text: "Tunnel" }),
      h("span", { class: "vpnc-word" + (wordTone ? " " + wordTone : ""), text: shortWord })),
    // Folded, gluetun's version and whether a newer one is out, as the version cards show theirs
    // (one item, so the two stay together; on a phone it's a line of its own)
    folded ? foldSum([[shortWord, wordTone], [where], running ? [h("span", { class: "gl-sum" }, h("span", {}, h("span", { class: "gl-name", text: "Gluetun" }), ` ${running}`),
      top ? h("span", { class: "warn" }, stIcon("up"), `${top.tag} available`)
        : list ? h("span", { class: "ok", text: "Up to date" }) : null)] : [""]]) : null,
    relCorner, folded && top && updBtn ? foldAct(updBtn) : details, corner));
  el.append(card);
  if (folded) return;
  // Short values, so they fit beside their labels on a phone: the city with the country under it,
  // the server's address with its name under it (that can break at its dots, never mid-word)
  let server = null;
  if (v && (v.endpoint_ip || v.endpoint_host)) {
    server = stat("VPN server", v.endpoint_ip || v.endpoint_host, "");
    server.classList.add("vs-server");
    const host = v.endpoint_ip && v.endpoint_host;
    if (host) server.lastChild.append(...host.split(".").flatMap((p, i) => i ? [".", h("wbr"), p] : [p]));
  }
  let ver = null, status = null;
  if (running) {
    // A phone's list: the version, its status under it. Desktop: the status in the middle of the
    // card, as on AIOStreams' card, naming the version in use only when a newer one is out.
    const whatsNew = () => openReleases(list, running);
    // the version white, as on the other cards; the line under it green or amber
    ver = stat("Gluetun", running, "");
    ver.classList.add("vs-ver");
    const s = ver.lastChild;
    // append() writes a null out as "null", so only what's there
    // (no What's new link: All releases, under it, opens the same list)
    s.append(h("span", { class: latest[1] }, latest[1] === "warn" && top ? stIcon("up") : null, latest[0]));
    const said = top ? h("button", { class: "linkish", type: "button", title: "What changed in each gluetun release", onclick: whatsNew }, stIcon("up"), latest[0])
      : h("span", { class: latest[1] }, latest[1] === "ok" ? `${running} up to date` : latest[0]);
    const checked = list ? `checked ${ago(rel.checked_at)}` : "";
    status = h("div", { class: "vs-status" },
      h("div", { class: "ver-label", text: "Gluetun" }),
      h("div", { class: "ver-value" }, said),
      h("div", { class: "ver-sub", text: top ? `On ${running} · ${checked}` : checked.replace(/^c/, "C") }));
  }
  // Disconnected, or not checked: why, under the title's word
  const why = tn && tn !== "ok" && sub ? h("p", { class: "vpn-note", text: sub }) : null;
  let exit = null;
  if (up) {
    exit = cls(stat("Exit location", where || "Unknown", [where !== country ? country : "", v.exit_ip].filter(Boolean).join(", ")), "vs-exit");
    // How long the tunnel has been up (gluetun reconnecting by itself starts it again). On a phone
    // it's a line of its own, "Up 2h 14m", with no comma before it
    if (v.tunnel_since) exit.lastChild.append(exit.lastChild.textContent ? h("span", { class: "vs-up-sep", text: ", " }) : "",
      h("span", { class: "nowrap vs-up", text: `up ${fmtDur(Date.now() / 1000 - v.tunnel_since)}` }));
  }
  card.append(why || "", h("div", { class: "stat-grid" },
    exit ? exit
      : mode === "off" ? cls(stat("Exit location", "This server", "A direct connection", "dim"), "vs-exit") : null,
    server, ver, status));
  // Turning it on with no config saved asks for one, which only the VPN page does
  // A phone: the tunnel's state at the foot's left, level with Turn VPN off (the head's copy hides there)
  const btns = h("div", { class: "card-foot vpnc-foot" },
    h("span", { class: "vpnc-word vpnc-foot-word" + (wordTone ? " " + wordTone : ""), text: shortWord }));
  const a = avail[mode === "on" ? "vpn.off" : "vpn.on"];
  if (a && a.available && !(mode === "off" && v && v.has_config === false)) {
    // A computer: on the foot's left. A phone: ending on the right under gluetun's version, All releases on the left
    btns.append(h("button", { class: "btn small vpnc-switch", type: "button", text: a.label, disabled: !!st.busy, onclick: () => runAction(a) }));
  }
  if (updBtn) btns.append(updBtn);
  // As on the version cards
  if (relText) btns.append(relText);
  card.append(btns);
}
