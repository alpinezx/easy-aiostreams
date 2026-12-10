import { $, h, clear, api, ago, Ago, toast, fmtBytes, timePicker, greyed } from "./util.js";
import { runAction, rebootServer } from "./actions.js";
import { openUpdates, openOutput, openReleases } from "./releases.js";
import { setMaint } from "./scripts.js";

// Maintenance: upkeep that's easy to forget. Each card says what it found, coloured
// only when something needs a look, with its one button at the bottom right. The
// buttons run setup-aiostreams.sh's free-space, system-updates and log-limits.
let last = null, loading = false, status = null;

// The line under a value can carry an explanation on hover
function stat(label, value, sub, tone, why) {
  return h("div", { class: "stat" }, h("div", { class: "ver-label", text: label }),
    h("div", { class: "stat-value" + (tone ? " " + tone : ""), text: value }),
    h("div", { class: "ver-sub", text: sub || "", title: why || null }));
}

function card(title, grid, note, ...btns) {
  // A title can carry a quiet word on its right: System updates' system
  const [name, corner] = Array.isArray(title) ? title : [title, ""];
  return h("section", { class: "panel maint-card" },
    h("div", { class: "card-head" }, h("h3", { text: name }), corner ? h("span", { class: "dim card-corner", text: corner }) : null),
    h("div", { class: "stat-grid" }, ...grid),
    // A note given as two sentences: one line on a computer, a line each on a phone
    h("div", { class: "card-foot" }, h("div", { class: "maint-foot" }, Array.isArray(note)
      ? h("span", { class: "dim note-2" }, h("span", { text: note[0] }), " ", h("span", { text: note[1] }))
      : h("span", { class: "dim", text: note || "" }), ...btns)));
}

// Phones: Free up space and Container logs fold to their title and one word on the right, like
// Scheduled server reboot: folded until opened, remembered per browser (key "aios.<id>Open")
const PHONE_Q = window.matchMedia("(max-width: 720px)");
function phoneFold(el, id, title, word) {
  if (!PHONE_Q.matches) return el;
  let open = false;
  try { open = localStorage.getItem(`aios.${id}Open`) === "1"; } catch (_) {}
  el.classList.add("mfold");
  el.classList.toggle("folded", !open);
  const chev = h("span", { class: "path-chev", "aria-hidden": "true" });
  chev.innerHTML = '<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>';
  const tog = h("button", { class: "path-toggle fold-toggle", type: "button", "aria-expanded": String(open), onclick: () => {
    open = !open;
    try { localStorage.setItem(`aios.${id}Open`, open ? "1" : "0"); } catch (_) {}
    el.classList.toggle("folded", !open);
    tog.setAttribute("aria-expanded", String(open));
  } }, title, chev);
  el.querySelector(".card-head").replaceWith(h("div", { class: "card-head sched-head" }, h("h3", {}, tog),
    h("span", { class: "rs-word sched-fold-word fold-word " + word[1], text: word[0] })));
  return el;
}

// Not enabled: greyed, and with a reason a tap says why; while a job runs it's plainly disabled
function button(id, enabled, why) {
  const a = ((status && status.actions) || []).find((x) => x.id === id);
  if (!a || !a.available) return null;
  const busy = !!(status && status.busy) || !!(last && last.last && last.last.running);
  const b = h("button", { class: "btn small", type: "button", text: a.label,
    disabled: busy || (!enabled && !why), onclick: () => runAction(a) });
  return !enabled && !busy && why ? greyed(b, why) : b;
}

function space(m) {
  const s = m.space;
  const total = s.images + s.build + s.journal;
  const worth = total > 20 * 1024 * 1024;
  const el = card("Free up space", [
    stat("Old images", fmtBytes(s.images), s.image_count ? `${s.image_count} nothing uses any more` : "None left over"),
    stat("Build leftovers", fmtBytes(s.build), "Panel rebuilds"),
    stat("System logs", fmtBytes(s.journal), "Over the 100 MB kept"),
  // Short, so it fits beside the button on one line on a phone too
  ], worth ? `${fmtBytes(total)} can go.` : "Nothing to clear.",
  button("maint.space", worth, "There's under 20 MB to free, so nothing to clear yet."));
  el.classList.add("fs-spread");   // desktop: three figures spread across the card, the last at its right edge
  // Phones: Container logs between Build leftovers and System logs (System logs moves into a grid of
  // its own under it); a computer: above the foot, so Free up space ends the card like Scheduled
  // server reboot's note beside it
  if (PHONE_Q.matches) {
    const grid = el.querySelector(".stat-grid");
    const sys = h("div", { class: "stat-grid fs-sys" }, grid.lastElementChild);
    grid.after(logsBlock(m), sys);
  } else el.insertBefore(logsBlock(m), el.querySelector(".card-foot"));
  return phoneFold(el, "space", "Free up space", worth ? [fmtBytes(total), ""] : ["Nothing to clear", "dim"]);
}

function updates(m) {
  const u = m.updates;
  if (!u.available) return card(["System updates", u.os], [stat("Waiting", "Can't tell", "This server doesn't use apt")], "", null);
  const pk = u.packages || [];
  const j = m.last && m.last.what === "Install updates" ? m.last : null;   // another job's output keeps its card at the page's foot
  // With nothing waiting and something installed, the line saying when and how the last install ended heads the preview, with
  // "Show last" under it on a phone, and on a computer beside Show output and List updates in the card's foot
  const hasLast = !pk.some((p) => !p.phased) && u.installed && u.installed.packages.length;
  const lastDone = !PHONE_Q.matches && hasLast ? u.installed : null;
  // The lines under Waiting ("2 for security, 3 phasing in") and Checked ("The package lists") are hidden by CSS:
  // the list under the figures shows the same
  const checked = stat("Checked", u.checked_at ? Ago(u.checked_at) : "Unknown", "The package lists");
  checked.classList.add("upd-checked");
  const waiting = stat("Waiting", u.count ? `${u.count} update${u.count === 1 ? "" : "s"}` : "Up to date",
      (u.count ? (u.security ? `${u.security} for security` : "None for security") + (u.phased ? `, ${u.phased} phasing in` : "")
        : u.phased ? `${u.phased} more phasing in` : ""), u.security ? "warn" : u.count ? "" : "ok",
      u.phased ? `Ubuntu rolls some updates out gradually, a few servers at a time. ${u.phased} ${u.phased === 1 ? "isn't" : "aren't"} offered to this server yet, `
        + "so Install updates leaves them until its turn, usually within days." : null);
  waiting.classList.add("upd-waiting");
  // Its explanation sits on the figure too, for a desktop card without the line under it
  if (u.phased) waiting.querySelector(".stat-value").title = waiting.querySelector(".ver-sub").title;
  const desk = !PHONE_Q.matches;
  const install = button("maint.updates", u.count > 0, "No updates are waiting. They show here when there are some.");
  // Updates waiting: its words in the link colour, like Caddy's Update when a newer release is out
  if (install && u.count > 0) install.classList.add("upd-new");
  const reboot = u.reboot ? h("button", { class: "btn small danger", type: "button", text: "Reboot server", onclick: rebootServer,
    disabled: !!(status && status.busy) || !!(last && last.last && last.last.running) }) : null;
  const plain = [
    // The last install's output, in the same drawer
    j ? h("button", { class: "btn small maint-list maint-out", type: "button", text: "Show output",
      title: "What the last install printed", onclick: () => openOutput(j) }) : null,
    lastDone ? lastOpen(u) : null,   // before List updates: what was installed sits beside its output
    // What's waiting, by name, in a drawer: nothing is installed from it
    ((b) => (pk.length ? b : greyed(b, "No updates are waiting, so there's nothing to list.")))(
      h("button", { class: "btn small maint-list", type: "button", text: "List updates",
        title: "Which packages are waiting, and their versions", onclick: () => openUpdates(u) })),
    desk ? checkBtn(m) : null,
  ];
  // A computer: the plain buttons from the card's left edge, Reboot server (when needed) then Install updates at the right.
  // The last install's line sits in the preview: beside its first row on a computer, beside Check now on a phone
  const c = card(["System updates", u.os], [
    waiting,
    stat("Restart", u.reboot ? "Needed" : "Not needed", "", u.reboot ? "warn" : ""),
    checked,
  ], "", ...(desk ? [...plain, reboot, install] : [install, ...plain, reboot]));
  c.classList.add("fs-spread");   // desktop: the three figures spread across the card, Checked at its right edge
  if (desk) {
    c.classList.add("upd-split");
    c.querySelector(".maint-foot > .maint-list").classList.add("maint-first");   // its icon starts on the card's text line
  }
  c.insertBefore(updPeek(u, pk, j, desk ? null : checkBtn(m, true)), c.querySelector(".card-foot"));
  // a failed install is seen without opening anything
  const failLine = j && !j.running && j.code !== 0
    ? c.querySelector(".upd-last") || c.querySelector(".upd-peek-last") || c.querySelector(".upd-peek-head") : null;
  if (failLine) failLine.classList.add("warn");
  return c;
}

// Check now: apt update on the server, only when pressed (apt refreshes its lists by itself about once a day,
// later when the server was off). Hidden until the server's setup-maintenance.sh has the command.
let checking = false;
// A computer: in the card's foot. A phone: at the right of the last install's lines (or Show last), drawn like Show last.
function checkBtn(m, phone) {
  if (!m.can_check) return null;
  const word = checking ? "Checking…" : "Check now";
  const title = "Ask for the newest package lists, as apt update would. Nothing is installed.";
  let b;
  if (phone) {
    const ic = h("span", { class: "upd-tog-ic", "aria-hidden": "true" });
    ic.innerHTML = '<svg viewBox="0 0 24 24"><path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/>'
      + '<path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/></svg>';
    b = h("button", { class: "upd-tog upd-check", type: "button", title, disabled: checking, onclick: checkNow }, ic, word);
  } else {
    b = h("button", { class: "btn small maint-list", type: "button", text: word, title, disabled: checking, onclick: checkNow });
  }
  const busy = !!(status && status.busy) || !!(m.last && m.last.running);
  return busy && !checking ? greyed(b, "A job is running. Check again when it finishes.") : b;
}
async function checkNow() {
  if (checking) return;
  checking = true;
  // Redrawn only when no schedule or time zone is being edited (a forced redraw would throw that away);
  // otherwise the card catches up when the edit is saved or the page next refreshes
  if (!editing) render(true);
  // apt can take a minute or more: say so, and keep saying it until it answers, so it doesn't look hung
  const working = toast("Checking for updates. This can take a while.", false, 10 * 60 * 1000);
  try {
    const u = await api("/api/maintenance/check-updates", { method: "POST" });
    working.remove();
    if (last) { last.updates = u; setMaint(last); }
    toast(u.count ? `${u.count} update${u.count === 1 ? "" : "s"} waiting.` : "Up to date.");
  } catch (e) { working.remove(); toast(e.message || "Couldn't check.", true); }
  checking = false;
  if (!editing) render(true);
}

// The card's spare room on a desktop (a phone's card is long enough already, so it only gets the drawer's line): the first few waiting
// updates, as List updates shows them, or with nothing waiting, what the last install brought.
const PEEK = 4;
function peekRows(list) {
  const shown = list.slice(0, PEEK);
  const sec = shown.filter((p) => p.security), rest = shown.filter((p) => !p.security);
  const row = (p) => [
    h("span", { class: "upd-name mono", text: p.name }),
    h("span", { class: "upd-ver mono dim", title: `${p.from} → ${p.to}`, text: `${p.from} → ${p.to}` })];
  // Security updates under a label of their own (and the others under "Other" when both are shown), as in the drawer,
  // so a row needs no tag
  const label = (text, kind) => h("div", { class: "ver-label upd-peek-label" + (kind ? ` ${kind}` : ""), text });
  return h("div", { class: "upd-peek-grid" },
    ...(sec.length ? [label("Security", "sec")] : []), ...sec.flatMap(row),
    ...(sec.length && rest.length ? [label("Other")] : []), ...rest.flatMap(row));
}
// The line that opens the full list in a drawer: the list icon and a bold word, like Show output and List updates, so it
// reads as something to press. On a phone it is all there is (the rows would take half the screen); on a desktop it heads the preview.
function peekOpen(label, open) {
  const ic = h("span", { class: "upd-tog-ic", "aria-hidden": "true" });
  ic.innerHTML = '<svg viewBox="0 0 24 24"><path d="M3 6h.01"/><path d="M3 12h.01"/><path d="M3 18h.01"/><path d="M8 6h13"/><path d="M8 12h13"/><path d="M8 18h13"/></svg>';
  return h("button", { class: "upd-tog", type: "button", onclick: open }, ic, label);
}
// A computer's button for what the last update installed: beside Show output and List updates, the list icon and the words
function lastOpen(u) {
  return listOpen("Show last", "What the last update installed", () => openUpdates(u, true));   // no time: the heading above already says when
}
function listOpen(label, title, onclick) {
  const ic = h("span", {});
  ic.innerHTML = '<svg class="bi" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 6h.01"/><path d="M3 12h.01"/><path d="M3 18h.01"/><path d="M8 6h13"/><path d="M8 12h13"/><path d="M8 18h13"/></svg>';
  return h("button", { class: "btn small maint-list btn-i", type: "button", title, onclick }, ic.firstChild, h("span", { text: label }));
}
function updPeek(u, pk, j, chk) {
  const now = pk.filter((p) => !p.phased);
  // A phone's Check now at the right of the line that opens the drawer
  const pair = (open) => (chk ? h("div", { class: "upd-pair" }, open, chk) : open);
  // A phone with updates waiting (or nothing to show): the last install on two lines, Check now at their right.
  // The full list is List updates in the card's foot.
  const lastRow = () => {
    const [a, b] = lastLines(j);
    if (!a && !chk) return h("div", { class: "upd-peek empty" });   // nothing for the row (hidden on a phone)
    const last = a ? h("p", { class: "upd-last" }, h("span", { text: a }), h("span", { text: b })) : h("span", {});
    return h("div", { class: "upd-peek upd-peek-row" }, chk ? h("div", { class: "upd-pair upd-last-pair" }, last, chk) : last);
  };
  if (now.length) {
    const hidden = Math.max(0, now.length - PEEK);
    const bits = [hidden ? `${hidden} more waiting` : "", u.phased ? `${u.phased} phasing in` : ""].filter(Boolean).join(", ");
    const open = () => openUpdates(u);
    if (PHONE_Q.matches) return lastRow();
    // The full list is List updates in the card's foot; the last install's line sits at the right of the first row
    const grid = peekRows(now);
    if (j) {
      const line = h("span", { class: "dim upd-peek-last", text: lastLine(j) });
      const first = grid.firstChild;
      if (first && first.classList.contains("upd-peek-label")) { first.classList.add("upd-label-half"); first.after(line); }
      else grid.prepend(h("span", {}), line);   // no labels: a row of its own
    }
    return h("div", { class: "upd-peek" }, grid,
      bits ? h("button", { class: "linkish upd-more", type: "button", text: bits, onclick: open }) : null);
  }
  const done = u.installed;
  const phasing = u.phased ? ` ${u.phased} more ${u.phased === 1 ? "is" : "are"} phasing in.` : "";
  if (!done || !done.packages.length) {
    if (PHONE_Q.matches && (chk || j)) return lastRow();
    return h("div", { class: "upd-peek empty" }, h("p", { class: "dim", text: `Nothing waiting.${phasing}` }));
  }
  const more = done.count - PEEK;
  const when = `${done.at ? ` ${ago(done.at)}` : ""}${done.auto ? ", by Ubuntu's automatic updates" : ""}`;
  const open = () => openUpdates(u, true);
  // The heading says how the last install ended; the button that opens it is under it on a phone, in the card's foot on a computer
  const head = j ? lastLine(j) : `Last update${when}`;
  if (PHONE_Q.matches) return h("div", { class: "upd-peek upd-peek-row" }, h("p", { class: "upd-peek-head" }, head), pair(peekOpen("Show last", open)));
  return h("div", { class: "upd-peek" },
    h("p", { class: "upd-peek-head" }, head, phasing ? h("span", { class: "dim", text: phasing }) : null),
    peekRows(done.packages),
    more > 0 ? h("button", { class: "linkish upd-more", type: "button", text: `${more} more installed`, onclick: open }) : null);
}

// Container logs as the foot of Free up space, a line above it: its state on the right, what it
// uses and Set limits under it. Not set stays in view on a folded phone card (amber).
function logsBlock(m) {
  const l = m.logs;
  const word = l.limited ? ["Limit set", "ok"] : ["No size limit", "warn"];
  const what = !l.limited ? `Using ${fmtBytes(l.size)}.`
    : l.pending ? `Using ${fmtBytes(l.size)}. 10 MB per container; some take it when next recreated.` : "Capped at 10 MB per container.";
  const blk = h("div", { class: "cl-block" + (l.limited ? "" : " cl-keep") },
    h("div", { class: "cl-line" }, h("span", { class: "ver-label", text: "Container logs" }), h("span", { class: "cl-word " + word[1], text: word[0] })),
    h("div", { class: "maint-foot" }, h("span", { class: "dim", text: what }), l.limited ? null : button("maint.logs", true)));
  return blk;
}

// Scheduled server reboot: setup-maintenance.sh's timer restarts the server at a set time, only when an
// update needs it or every time. With it, the clock that time goes by, and its time zone.
const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
let rs = null, editing = false;
// Phones: whether Scheduled server reboot is open (folded until opened, remembered per browser)
let rebootOpen = false;
try { rebootOpen = localStorage.getItem("aios.rebootOpen") === "1"; } catch (_) {}
// The card is a list: Schedule, Clock, then Next reboot and Last, each with its state on the
// right and its controls under it. On a phone the buttons are full width under the controls;
// on a desktop they sit at the end of the controls' row.
const PHONE = window.matchMedia("(max-width: 720px)");
PHONE.addEventListener("change", () => { if (last) render(true); });

function restart(r) {
  const on = r.mode !== "off";
  const when = r.every === "daily" ? `Daily ${r.time}` : `${DAYS[r.day - 1]} ${r.time}`;
  const next = !on ? stat("Next reboot", "Off", "Reboots are up to you")
    : !r.timer ? stat("Next reboot", "Not running", "Press Set to start it again", "warn")
    : stat("Next reboot", when, r.mode === "always" ? "Every time" : r.needed ? "An update needs one" : "Only if needed");
  const l = r.last;
  const last = stat("Last", l ? Ago(l.at) : "Not yet",
    !l ? "" : l.status === "restarted" ? "Restarted" : /^Not needed/.test(l.text) ? "Skipped: not needed" : "Skipped", "", l ? l.text : null);
  const phone = PHONE.matches;
  const cards = [next, last];

  const mode = h("select", { class: "input", "aria-label": "When" },
    ...[["off", "Off"], ["needed", "When needed"], ["always", "Always"]].map(([v, t]) => h("option", { value: v, text: t })));
  const every = h("select", { class: "input", "aria-label": "How often" },
    ...[["daily", "Daily"], ["weekly", "Weekly"]].map(([v, t]) => h("option", { value: v, text: t })));
  const day = h("select", { class: "input", "aria-label": "Day" }, ...DAYS.map((d, i) => h("option", { value: String(i + 1), text: d.slice(0, 3) })));
  const time = timePicker(r.time);
  const onLbl = h("span", { class: "dim", text: "on" }), atLbl = h("span", { class: "dim", text: "at" });
  mode.value = r.mode; every.value = r.every; day.value = String(r.day);
  const setBtn = h("button", { class: "btn small" + (phone ? " rs-wide" : ""), type: "button", text: "Set schedule" });
  const show = () => {
    const o = mode.value !== "off";
    for (const el of [every, atLbl, time, setBtn]) el.hidden = !o;
    onLbl.hidden = day.hidden = !o || every.value !== "weekly";
    // Each box says what it is, so the little words go
    onLbl.hidden = atLbl.hidden = true;
  };
  const save = async (body) => {
    setBtn.disabled = mode.disabled = true;
    try {
      const n = await api("/api/restart-schedule", { method: "PUT", body: JSON.stringify(body) });
      toast(n.mode === "off" ? "Scheduled reboot: off."
        : `Scheduled reboot: ${n.mode === "always" ? "always" : "when needed"}, ${n.every === "daily" ? `daily at ${n.time}` : `${DAYS[n.day - 1]}s at ${n.time}`}.`);
      rs = n;
    } catch (e) { toast(e.message || "Couldn't save it.", true); }
    render(true);
  };
  mode.addEventListener("change", () => { show(); if (mode.value === "off" && r.mode !== "off") save({ mode: "off" }); });
  every.addEventListener("change", show);
  setBtn.addEventListener("click", () => {
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(time.value)) { toast("Type a 24-hour time, for example 04:30.", true); return; }
    save({ mode: mode.value, every: every.value, day: Number(day.value), time: time.value });
  });
  show();

  // With no time sync service at all (some Debian images) there's nothing to switch on, so say how to add one
  const noSync = r.clock.known && !r.clock.synced && !r.clock.can_ntp;
  const note = r.toolkit
    ? h("span", { class: "warn", text: `linux-aio-toolkit also restarts this server, ${r.toolkit}. Remove one so they don't both run.` })
    : noSync ? h("span", { class: "warn", text: "The clock isn't kept in sync: this server has no time sync service. Over SSH: sudo apt install systemd-timesyncd" })
    : h("span", { class: "dim", text: on ? "Never during a backup or update." : "" });
  const ntp = r.clock.known && !r.clock.ntp && r.clock.can_ntp
    ? h("button", { class: "btn small", type: "button", text: "Turn on time sync", onclick: async (e) => {
      e.target.disabled = true;
      try { await api("/api/server/ntp", { method: "POST", body: "{}" }); toast("Time sync: on."); rs = await api("/api/restart-schedule"); }
      catch (err) { toast(err.message || "Couldn't switch it on.", true); }
      render(true);
    } }) : null;
  {
    // Schedule: On, Off or Not running, then its choices and Set; Clock: Synced or not, then the time zone
    // (why it isn't synced in its tooltip)
    const word = !on ? ["Off", "dim"] : !r.timer ? ["Not running", "warn"] : ["On", "ok"];
    const c = r.clock;
    const clock = !c.known ? ["Can't tell", "dim"] : c.synced ? ["Synced", "ok"] : ["Not synced", "warn"];
    const [tzWrap, tzGo] = tzEditor(r, true);
    if (!phone) tzGo.classList.remove("rs-wide");
    if (ntp && phone) ntp.classList.add("rs-wide");
    const sched = h("div", { class: "rs-block" },
      h("div", { class: "rs-line" }, h("span", { class: "ver-label", text: "Schedule" }), h("span", { class: "rs-word " + word[1], text: word[0] })),
      h("div", { class: "rs-ctl" }, h("div", { class: "wd-when-row restart-row" }, mode, every, onLbl, day, atLbl, time), setBtn));
    // Once a choice is changed or a zone typed, the page's own refreshes leave the card alone until Set
    // On a phone the title folds the card to one line with Schedule's state beside it, as on Scheduled
    // backups: folded until opened, remembered per browser. A clock out of sync or a warning still shows.
    const cardEl = h("section", { class: "panel maint-card rs-list " + (phone ? "rs-phone" : "rs-desk") + (phone && !rebootOpen ? " folded" : ""),
      oninput: () => { editing = true; }, onchange: () => { editing = true; } });
    let head = h("div", { class: "card-head" }, h("h3", { text: "Scheduled reboot" }));
    if (phone) {
      const chev = h("span", { class: "path-chev", "aria-hidden": "true" });
      chev.innerHTML = '<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>';
      const tog = h("button", { class: "path-toggle fold-toggle", type: "button", "aria-expanded": String(rebootOpen), onclick: () => {
        rebootOpen = !rebootOpen;
        try { localStorage.setItem("aios.rebootOpen", rebootOpen ? "1" : "0"); } catch (_) {}
        cardEl.classList.toggle("folded", !rebootOpen);
        tog.setAttribute("aria-expanded", String(rebootOpen));
      } }, "Scheduled reboot", chev);
      head = h("div", { class: "card-head sched-head" }, h("h3", {}, tog), h("span", { class: "rs-word sched-fold-word " + word[1],
        text: word[0] === "On" ? (r.every === "daily" ? "Daily" : "Weekly") : word[0] }));
    }
    const clockBlk = h("div", { class: "rs-block" },
      h("div", { class: "rs-line" }, h("span", { class: "ver-label", text: "Clock" }), h("span", { class: "rs-word " + clock[1], text: clock[0],
        title: c.known && !c.synced ? (c.ntp ? "Time sync is on but hasn't reached a time server yet." : "Time sync is off, so the clock can drift.") : null })),
      h("div", { class: "rs-ctl" }, tzWrap, tzGo, ntp));
    const stats = h("div", { class: "stat-grid" }, ...cards);
    // Schedule first, as on Backup & Restore's Scheduled backups, then Clock; Next reboot and Last close the card
    cardEl.append(head, sched, clockBlk, stats,
      ...(note.textContent ? [h("div", { class: "card-foot" }, h("div", { class: "maint-foot" }, note))] : []));
    // Clock kept in view on a folded card when it's out of sync
    if (clock[1] === "warn") clockBlk.classList.add("rs-keep");
    return cardEl;
  }
}

// The time zone box and its Set button. Our own list of suggestions rather than the browser's, so it
// looks like the panel: up to 8 zones matching what's typed, a city's start first ("paris", "new
// york"). The zone in use is its placeholder.
function tzEditor(r, phone) {
  {
    let zones = [], shown = [], pick = -1;
    const box = h("input", { class: "input tz-box", type: "text", autocomplete: "off", spellcheck: "false", role: "combobox",
      "aria-autocomplete": "list", "aria-expanded": "false", placeholder: (phone && r.timezone) || "Europe/London",
      "aria-label": phone && r.timezone ? `Time zone, now ${r.timezone}` : "Time zone, for example Europe/London" });
    // Its zones load the first time it's used
    let asked = false;
    box.addEventListener("focus", () => { if (!asked) { asked = true; api("/api/server/timezones").then((z) => { zones = z; }).catch(() => {}); } });
    const list = h("ul", { class: "tz-sugg", role: "listbox", hidden: true });
    const draw = () => {
      clear(list);
      shown.forEach((z, i) => list.append(h("li", { role: "option", class: i === pick ? "on" : "", "aria-selected": String(i === pick), text: z.replace(/_/g, " "),
        onmousedown: (e) => { e.preventDefault(); fill(z); } })));
      list.hidden = !shown.length;
      box.setAttribute("aria-expanded", String(!list.hidden));
    };
    const close = () => { shown = []; pick = -1; draw(); };
    box.addEventListener("input", () => {
      const q = box.value.trim().toLowerCase().replace(/ /g, "_");
      const rank = (z) => { const l = z.toLowerCase(), city = l.slice(l.lastIndexOf("/") + 1);
        return city.startsWith(q) ? 0 : l.startsWith(q) ? 1 : l.includes(q) ? 2 : 3; };
      shown = q ? zones.map((z) => [rank(z), z]).filter(([r]) => r < 3).sort((a, b) => a[0] - b[0] || a[1].localeCompare(b[1]))
        .slice(0, 8).map(([, z]) => z) : [];
      pick = -1; draw(); ready();
    });
    box.addEventListener("blur", close);
    // Set changes the zone; picking a suggestion only fills the box, and Set stays greyed until it has something.
    // Greyed as greyed() does (looks disabled, still takes a tap), but on and off as the box fills: a tap on an
    // empty box says what to do
    const emptyWhy = "Type a new time zone in the box first. Then press Set to change it.";
    const go = h("button", { class: "btn small" + (phone ? " rs-wide" : ""), type: "button", text: phone ? "Set time zone" : "Set" });
    const ready = () => {
      const off = !box.value.trim();
      if (off) go.setAttribute("aria-disabled", "true"); else go.removeAttribute("aria-disabled");
      go.title = off ? emptyWhy : "";
    };
    ready();
    const fill = (z) => { box.value = z; close(); ready(); };
    const done = async () => {
      const tz = box.value.trim();
      if (!tz) return;
      go.disabled = true;
      try {
        const n = await api("/api/server/timezone", { method: "PUT", body: JSON.stringify({ timezone: tz }) });
        toast(`Time zone: ${n.timezone}.`);
        rs = await api("/api/restart-schedule");
      } catch (e) { toast(e.message || "Couldn't set it.", true); go.disabled = false; return; }
      render(true);
    };
    box.addEventListener("keydown", (e) => {
      if ((e.key === "ArrowDown" || e.key === "ArrowUp") && shown.length) {
        e.preventDefault();
        pick = (pick + (e.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length;
        draw();
      } else if (e.key === "Enter") {
        // Enter on a highlighted suggestion picks it; Enter on a filled box sets it, as a form would
        if (pick >= 0) fill(shown[pick]); else { close(); done(); }
      } else if (e.key === "Escape") {
        if (shown.length) close(); else { box.value = ""; render(true); }
      }
    });
    go.addEventListener("click", () => (box.value.trim() ? done() : toast(emptyWhy, false, 7000)));
    return [h("span", { class: "tz-wrap" }, box, list), go, box];
  }
}

// Caddy and the Cloudflare Tunnel's cloudflared, each with its version, whether a newer release is out
// (with its notes), and its own Update; then whether they update by themselves each month (off unless
// chosen). Without a tunnel the card is Caddy's alone.
let proxOpen = false;
try { proxOpen = localStorage.getItem("aios.proxOpen") === "1"; } catch (_) {}
function upIcon() {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("aria-hidden", "true"); s.setAttribute("class", "st-i");
  s.innerHTML = '<path d="M12 19V5"/><path d="m5 12 7-7 7 7"/>';
  return s;
}
function proxies(m) {
  const p = m.proxies;
  if (!p) return null;
  const phone = PHONE.matches;
  const newer = p.items.filter((i) => i.newer);
  const cardEl = h("section", { class: "panel maint-card rs-list prox-card " + (phone ? "rs-phone" : "rs-desk") + (phone && !proxOpen ? " folded" : "") });
  const word = newer.length ? [`${newer.length} update${newer.length === 1 ? "" : "s"}`, "warn"] : ["Up to date", "ok"];
  const tunnel = p.items.length > 1;
  const title = tunnel ? "Caddy and Cloudflare" : "Caddy";
  let head = h("div", { class: "card-head" }, h("h3", { text: title }));
  if (phone) {
    const chev = h("span", { class: "path-chev", "aria-hidden": "true" });
    chev.innerHTML = '<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>';
    const tog = h("button", { class: "path-toggle fold-toggle", type: "button", "aria-expanded": String(proxOpen), onclick: () => {
      proxOpen = !proxOpen;
      try { localStorage.setItem("aios.proxOpen", proxOpen ? "1" : "0"); } catch (_) {}
      cardEl.classList.toggle("folded", !proxOpen);
      tog.setAttribute("aria-expanded", String(proxOpen));
    } }, title, chev);
    head = h("div", { class: "card-head sched-head" }, h("h3", {}, tog), h("span", { class: "rs-word sched-fold-word " + word[1], text: word[0] }));
  }
  cardEl.append(head);
  const checked = p.error ? `Couldn't check for new releases: ${p.error}`
    : `Checked ${ago(p.checked_at)}.`;
  // Caddy alone or with cloudflared, the same layout: the Checked line under the title, Automatic updates, then
  // on a computer a row each at the foot (name, version, what's newer, its All releases, its Update), on a
  // phone a block each
  const duoRows = [], phoneRows = [];
  cardEl.classList.add(phone ? "prox-pduo" : "prox-duo");
  cardEl.append(h("div", { class: "prox-top" }, h("span", { class: "dim" },
    h("span", { class: "prox-ln", text: checked }), p.error ? null : " ", p.error ? null : h("span", { class: "prox-ln", text: "Failed updates are rolled back." }))));
  const busy = !!(status && status.busy) || !!(last && last.last && last.last.running);
  for (const i of p.items) {
    const fresh = i.newer;
    const state = fresh ? h("span", { class: "rs-word warn" }, upIcon(), `${i.latest} available`)
      : i.running ? h("span", { class: "rs-word ok", text: "Up to date" }) : h("span", { class: "rs-word dim", text: "Not running" });
    const a = ((status && status.actions) || []).find((x) => x.id === `maint.${i.id}`);
    const old = !a || !a.available;   // the server's scripts are from before this button: greyed, a tap says so
    const btn0 = h("button", { class: "btn small" + (fresh ? " upd-new" : "") + (phone ? " rs-wide" : ""), type: "button", text: "Update",
      disabled: busy,
      title: fresh && !old ? `Update ${i.name} to ${i.latest}. A failed update is rolled back.` : null,
      onclick: () => runAction(a) });
    // Up to date (and the check worked): greyed, a tap says so, as every button with nothing to do
    const btn = busy ? btn0 : old ? greyed(btn0, "This server's scripts are older than this button. Update them on the Scripts tab first.")
      : !fresh && i.running && i.latest ? greyed(btn0, `${i.name} is up to date (${i.running}). Nothing to do.`) : btn0;
    const notes = h("button", { class: "btn small quiet prox-notes", type: "button", text: "All releases",
      onclick: () => releaseNotes(i) });
    const blk = h("div", { class: "rs-block" },
      h("div", { class: "rs-line" }, h("span", { class: "ver-label", text: i.name }), state),
      h("div", { class: "rs-ctl" }, h("span", { class: "prox-ver" }, h("span", { class: "mono", text: i.running || "Unknown" }),
        h("span", { class: "dim", text: " · " }), notes), btn));
    if (!phone) {
      duoRows.push(h("div", { class: "maint-foot prox-row" },
        h("span", { class: "prox-ver" }, h("span", { class: "prox-name", text: i.name }), h("span", { class: "mono", text: i.running || "Unknown" }),
          h("span", { class: "prox-dot", text: " · " }), state, h("span", { class: "prox-dot", text: " · " }), notes),
        btn));
      continue;
    }
    if (fresh) blk.classList.add("rs-keep");   // a folded phone card still shows what's waiting
    phoneRows.push(blk);   // a phone: a block each, under Automatic updates
  }
  const auto = h("select", { class: "input", "aria-label": "Automatic updates", disabled: !p.can_auto,
    title: p.can_auto ? null : "This server's scripts are from before automatic updates. Update them on the Scripts tab." },
    h("option", { value: "off", text: "Only when I press Update" }), h("option", { value: "monthly", text: "Automatically, once a month" }));
  auto.value = p.auto;
  const both = title;   // the card's own heading: "Caddy and Cloudflare", or just "Caddy"
  auto.addEventListener("change", async () => {
    auto.disabled = true;
    try {
      last.proxies = await api("/api/auto-updates", { method: "PUT", body: JSON.stringify({ mode: auto.value }) });
      setMaint(last);
      toast(auto.value === "off" ? `${both} ${tunnel ? "update" : "updates"} only when you press Update.`
        : `${both} ${tunnel ? "update themselves" : "updates itself"} once a month, on the first Wednesday at 03:15 server time. Activity says when it ran.`);
    } catch (e) { toast(e.message || "Couldn't change it."); }
    render(true);
  });
  const autoWord = p.auto !== "monthly" ? ["Off", "dim"] : p.timer ? ["Monthly", "ok"] : ["Not running", "warn"];
  // Beside the select, so switching it never changes the card's height (the foot stays one line)
  const autoNote = p.auto !== "monthly" ? "Nothing updates until you press Update."
    : "First Wednesday of the month at 03:15." + (p.last ? ` Last run ${ago(p.last.at)}: ${p.last.text}` : "");
  cardEl.append(h("div", { class: "rs-block prox-auto-block" + (autoWord[1] === "warn" ? " rs-keep" : "") },
    h("div", { class: "rs-line" }, h("span", { class: "ver-label", text: "Automatic updates" }), h("span", { class: "rs-word " + autoWord[1], text: autoWord[0] })),
    h("div", { class: "rs-ctl" }, auto, h("span", { class: "dim prox-auto", text: autoNote }))));
  if (duoRows.length) cardEl.append(h("div", { class: "card-foot" }, ...duoRows));
  else if (phoneRows.length) cardEl.append(...phoneRows);
  return cardEl;
}

// Its releases from GitHub in the release drawer, with the running one marked
async function releaseNotes(i) {
  try {
    const rel = await api(`/api/${i.id}-releases`);
    openReleases({ ...rel, name: i.id === "caddy" ? "Caddy" : "Cloudflare",
      page: i.id === "caddy" ? "https://github.com/caddyserver/caddy/releases" : "https://github.com/cloudflare/cloudflared/releases" }, i.running || "");
  } catch (e) { toast(e.message || "Couldn't load the release notes."); }
}

// How the last job ended: it may have outlived a panel restart (Docker restarts it)
// The updates card's quiet line: what the last install did, amber when it failed
function lastLine(j) {
  if (!j) return "";
  const when = `${j.running ? "started " : ""}${ago(j.at)}`;
  return j.running ? `Installing, ${when}` : j.code === 0 ? `Last install ${when}, finished` : `Last install ${when}, failed`;
}

// The same, as a phone's two lines: what happened, then when (the second line never wraps)
function lastLines(j) {
  if (!j) return ["", ""];
  if (j.running) return ["Installing", `started ${ago(j.at)}`];
  return ["Last install", `${ago(j.at)}, ${j.code === 0 ? "finished" : "failed"}`];
}

function lastRun(m) {
  const j = m.last;
  if (!j || j.what === "Install updates") return null;   // shown by the System updates card
  const state = j.running ? ["Running", ""] : j.code === 0 ? ["Finished", "ok"] : ["Failed", "bad"];
  // What ran and when, its state at the right like a card's, then a plain Show output toggle
  const chev = h("span", { class: "path-chev", "aria-hidden": "true" });
  chev.innerHTML = '<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>';
  return h("details", { class: "panel maint-last" },
    h("summary", {},
      h("span", { class: "ml-head" }, h("span", { class: "ml-what", text: `${j.what}, ${j.running ? "started " : ""}${ago(j.at)}` }),
        h("span", { class: "chip small-chip " + state[1], text: state[0] })),
      h("span", { class: "ml-toggle" }, h("span", { class: "ml-show", text: "Show output" }),
        h("span", { class: "ml-hide", text: "Hide output" }), chev)),
    h("pre", { text: j.tail.join("\n") }));
}

async function load(force) {
  if (loading) return;
  loading = true;
  const root = $("#maint-root");
  if (!last) { clear(root); root.append(h("p", { class: "dim", text: "Looking around the server…" })); }
  try {
    [last, rs] = await Promise.all([api(`/api/maintenance${force ? "?force=1" : ""}`),
      api("/api/restart-schedule").catch(() => null)]);
  }
  catch (e) { if (!last) { clear(root); root.append(h("p", { class: "empty", text: e.message || "Couldn't load it." })); } return; }
  finally { loading = false; }
  setMaint(last);
  render();
}

function render(force) {
  if (!last) return;
  const root = $("#maint-root");
  // A schedule being chosen or a time zone being typed survives the page's own refreshes
  if (editing && !force) return;
  editing = false;
  const open = !!(root.querySelector(".maint-last") || {}).open;   // keep the output open across refreshes
  clear(root);
  const upd = updates(last);
  upd.classList.add("upd-card");   // for the Overview's updates pill, which flashes it
  root.append(h("div", { class: "maint-grid" }, upd, proxies(last), rs && rs.available ? restart(rs) : null, space(last)));
  const run = lastRun(last);
  if (run) root.append(run);
  if (open && root.querySelector(".maint-last")) root.querySelector(".maint-last").open = true;
}

export function show(st, force) {
  status = st;
  render();
  return load(force);
}

// A job just ended, or one is running: look again
let wasBusy = false;
export function setStatus(st) {
  status = st;
  const busy = !!st.busy || !!(last && last.last && last.last.running);
  if (wasBusy && !busy) load(true);
  else if (busy && last && last.last && last.last.running) load(false);
  if (busy !== wasBusy) render();   // buttons follow; otherwise leave the page be
  wasBusy = busy;
}
