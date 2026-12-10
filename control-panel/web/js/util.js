// Tiny helpers. Everything dynamic goes in through textContent, never innerHTML:
// container names and log lines are untrusted text.

export const $ = (sel, root = document) => root.querySelector(sel);

export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

// A box with an arrow out of it, after a link that opens a new tab
export function extIcon() {
  const s = document.createElement("span");
  s.className = "ext";
  s.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 3h6v6M10 14 21 3M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></svg>';
  return s;
}

export function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); }

export function setText(root, sel, text) {
  const el = root.querySelector(sel);
  if (el && el.textContent !== text) el.textContent = text;
}

export function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  const d = Math.floor(sec / 86400), hr = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  if (d) return `${d}d ${hr}h`;
  if (hr) return `${hr}h ${m}m`;
  if (m) return `${m}m`;
  return `${sec}s`;
}

// Sizes in KB, MB and GB of 1000, as AIOStreams' dashboard writes them, so the two agree
export function fmtBytes(n) {
  if (n == null) return "";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < u.length - 1) { n /= 1000; i++; }
  return `${n >= 100 || i === 0 ? Math.round(n) : n.toFixed(1)}\u00a0${u[i]}`;   // a no-break space: "479 MB" never splits
}

// A 24-hour time ("04:00") typed into a plain box, the same in every browser, like the
// scripts and alerts. Digits only; the colon goes in by itself ("2057" becomes 20:57).
// Its .value is "HH:MM" once it's a real time, or what was typed, which the caller's
// check then turns down.
export function timePicker(value, label = "Time") {
  const pad = (n) => String(n).padStart(2, "0");
  const input = h("input", { class: "input time-box", type: "text", inputmode: "numeric", maxlength: "5",
    autocomplete: "off", spellcheck: "false", placeholder: "HH:MM", "aria-label": `${label}, 24-hour HH:MM` });
  const read = () => {
    const m = input.value.match(/^(\d{1,2}):?(\d{2})$/);
    return m && Number(m[1]) < 24 && Number(m[2]) < 60 ? `${pad(Number(m[1]))}:${m[2]}` : null;
  };
  input.addEventListener("input", () => {
    const d = input.value.replace(/\D/g, "").slice(0, 4);
    input.value = d.length > 2 ? `${d.slice(0, 2)}:${d.slice(2)}` : d;
  });
  input.addEventListener("blur", () => { const t = read(); if (t) input.value = t; });
  const el = h("span", { class: "time-pick" }, input);
  Object.defineProperty(el, "value", {
    get: () => read() || input.value,
    set: (v) => { input.value = String(v || ""); const t = read(); if (t) input.value = t; },
  });
  el.value = value;
  return el;
}

// ago() starting a line or standing alone as a value: "Just now"
export const Ago = (ts) => { const s = ago(ts); return s[0].toUpperCase() + s.slice(1); };

export function ago(ts) {
  const s = Date.now() / 1000 - ts;
  // No-break spaces: "5 hours ago" moves to the next line as one piece
  if (s < 45) return "just\u00a0now";
  if (s < 3600) return `${Math.round(s / 60)}\u00a0min\u00a0ago`;
  if (s < 86400) { const n = Math.round(s / 3600); return `${n}\u00a0hour${n === 1 ? "" : "s"}\u00a0ago`; }
  { const n = Math.round(s / 86400); return `${n}\u00a0day${n === 1 ? "" : "s"}\u00a0ago`; }
}

// The same, short, for Activity's lines: "now", "5m", "3h", "2d"
export function agoShort(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 45) return "now";
  if (s < 3600) return `${Math.round(s / 60)}m`;
  if (s < 86400) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}

export const OUT_OF_REACH = "The panel is briefly out of reach while things restart. It comes back by itself.";

// One "out of reach" notice per outage: a restart cuts off every request in flight, and one can fail
// long after the panel is back (stuck in the tunnel, say). So the notice isn't repeated within 30s,
// and a request that fails after another has got through since it was sent says nothing.
let lastOk = 0, reachNoticeAt = 0, staleFailAt = 0;

export async function api(path, opts = {}) {
  const sent = Date.now();
  const res = await fetch(path, {
    credentials: "same-origin",
    ...opts,
    headers: { "X-UI-Request": "1", ...(opts.body ? { "Content-Type": "application/json" } : {}), ...(opts.headers || {}) },
  });
  if (res.status === 401) { location.href = "/login"; throw new Error("signed out"); }
  if (!res.ok) {
    // A gateway error with no reason from the panel: Caddy (or the tunnel) couldn't reach it for a
    // moment, as when the VPN is switched or the stack restarts. Not a fault, so not worded like one.
    let msg = [502, 503, 504].includes(res.status) ? OUT_OF_REACH : `Request failed (${res.status})`;
    if (msg === OUT_OF_REACH && lastOk > sent) staleFailAt = Date.now();
    try { const body = await res.json(); msg = body.detail || body.error || msg; } catch (_) {}
    const err = new Error(msg); err.status = res.status; throw err;
  }
  lastOk = Date.now();
  return res.json();
}

// "a", "a and b", "a, b and c"
export function andList(items) {
  return items.length > 1 ? `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}` : items.join("");
}

// A greyed-out button that still answers a tap: it says why in a toast (a phone has no hover for the
// tooltip). The same words on every device, toast and tooltip alike; it stays 7 s, as it's often two
// sentences. A capture listener, so the button's own onclick never runs while it's greyed.
export function greyed(btn, why) {
  btn.setAttribute("aria-disabled", "true");
  btn.title = why;
  btn.addEventListener("click", (e) => { e.preventDefault(); e.stopImmediatePropagation(); toast(why, false, 7000); }, true);
  return btn;
}

export function toast(text, bad = false, ms = 0) {
  if (text === OUT_OF_REACH) {
    bad = false;   // expected during a restart, so never shown as an error
    const now = Date.now();
    if (now - staleFailAt < 1500 || now - reachNoticeAt < 30000) return;
    reachNoticeAt = now;
  }
  // Starts with a capital (a name like gluetun too: it reads cleaner), each sentence on a line of its own
  // A single sentence with a "Label: details" shape breaks after the colon, so the details (with their commas) stay together
  // (not when the details are one or two words, such as "on.": those just wrap)
  // One line when it fits. Otherwise the sentence split above, and each line keeps its last two words (and a pair of
  // times) together so nothing ends on one stray word or splits "04:00 or 20:57"
  const whole = text.charAt(0).toUpperCase() + text.slice(1);
  // bad: true for red, "warn" for amber (a check that couldn't be done, not a failure)
  const t = h("div", { class: "toast" + (bad === "warn" ? " warn" : bad ? " bad" : ""), text: whole });
  t.style.whiteSpace = "nowrap";
  const box = $("#toasts");
  box.append(t);
  // A nowrap toast can widen its grid column rather than overflow, so compare with the container, not itself
  if (Math.max(t.scrollWidth, t.offsetWidth) > box.clientWidth + 1) {
    const lines = whole.split(/(?<=[.!?])\s+(?=[A-Z0-9"'(])/);
    if (lines.length === 1) {
      // only when the details are a few words: "Label: on." would leave "on." alone on its line
      const parts = lines[0].split(/(?<=^[^:]{3,40}:)\s+/);
      if (parts.length === 2 && parts[1].split(/\s+/).length >= 3) lines.splice(0, 1, ...parts);
    }
    t.style.whiteSpace = "";
    t.textContent = lines.map(l => l.replace(/(\d\d:\d\d) or (\d\d:\d\d)/, "$1\u00a0or\u00a0$2").replace(/\s+(\S+)$/, "\u00a0$1")).join("\n");
  } else t.style.whiteSpace = "";
  setTimeout(() => t.remove(), ms || (bad ? 7000 : 4000));
  return t;   // a caller that waits on something long keeps it to remove when the wait is over
}

const FLASH_DELAY = 220;   // ms; the same as app.css's default for --flash-delay

// One soft accent glow around a card (app.css .card-flash), so the eye finds it; a second call restarts it
// `elapsed` (ms): the flash is carrying on from a card that was drawn again, so it joins at that point
export function flash(el, elapsed = 0) {
  el.classList.remove("card-flash");
  el.style.setProperty("--flash-delay", `${FLASH_DELAY - elapsed}ms`);
  void el.offsetWidth;
  el.classList.add("card-flash");
  // Only its own flash's end: animations inside the card bubble up here too
  const done = (e) => {
    if (e.target !== el || e.animationName !== "card-flash") return;
    el.classList.remove("card-flash");
    el.removeEventListener("animationend", done);
  };
  el.addEventListener("animationend", done);
}

// The updates pill's way to what it names: once the page shows them, the highest is scrolled to the middle
// and every one flashes. finders each return a card, a list of them, or nothing. A page that draws its cards
// again while it loads (Maintenance shows what it had, then what it found) gets its new ones caught too.
export function spotlight(finders) {
  const find = () => finders.map((f) => [].concat(f() || []).filter((e) => e && e.getClientRects().length));
  const seen = new WeakSet();
  const started = {};   // "finder.position" -> the card flashing there and when its flash began
  let lead = null, since = null, tries = 0;
  const look = () => {
    const found = find();
    const els = found.flat();
    if (!els.length) return;
    if (since == null) since = Date.now();
    const first = els.slice().sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top)[0];
    if (first !== lead) { lead = first; first.scrollIntoView({ behavior: "smooth", block: "center" }); }
    // A card drawn again mid-flash (Maintenance shows what it had, then what it found) carries the flash on
    // from where its predecessor was, so it doesn't pulse twice
    found.forEach((list, i) => list.forEach((e, j) => {
      if (seen.has(e)) return;
      seen.add(e);
      const prev = started[`${i}.${j}`];
      const elapsed = prev && !prev.el.isConnected ? Date.now() - prev.at : 0;
      flash(e, elapsed);
      started[`${i}.${j}`] = { el: e, at: Date.now() - elapsed };
    }));
  };
  // Redraws are caught as they happen (before the next frame is drawn), so a new card never shows a frame
  // without the glow; waiting for the next tick left a gap where it blinked out and came back
  const watch = new MutationObserver(look);
  watch.observe(document.body, { childList: true, subtree: true });
  const tick = () => {
    look();
    // Up to 9 s for a slow page to load (Maintenance asks the server), then 2.5 s of catching its redraws
    if (since == null ? ++tries < 60 : Date.now() - since < 2500) setTimeout(tick, 150);
    else watch.disconnect();
  };
  tick();
}
