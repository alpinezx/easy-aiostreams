import { $, h, clear, api, toast, fmtDur } from "./util.js";
import { openKnown, whatsNewLine } from "./releases.js";

// ---------- modal dialog ----------
let lastFocus = null;

function closeDialog() {
  const d = $("#dialog");
  d.hidden = true; clear(d);
  $("#scrim").hidden = !$("#drawer").hidden ? false : true;
  if (lastFocus && lastFocus.focus) lastFocus.focus();
}

function openDialog(content) {
  const d = $("#dialog");
  lastFocus = document.activeElement;
  clear(d); d.append(...content.filter(Boolean));
  d.hidden = false; $("#scrim").hidden = false;
  const first = d.querySelector("input, select, button.primary, button");
  if (first) first.focus();
}

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!$("#dialog").hidden) closeDialog();
  else if (!$("#drawer").hidden) closeDrawer();
});
$("#scrim").addEventListener("click", () => { if (!$("#dialog").hidden) closeDialog(); else closeDrawer(); });

export function ask({ title, body, confirmLabel, danger, options, alt }) {
  return new Promise((resolve) => {
    const done = (v) => { closeDialog(); resolve(v); };
    const gate = options && options.gate;
    const btns = h("div", { class: "btns" },
      h("button", { class: "btn", type: "button", text: "Cancel", onclick: () => done(null) }),
      alt ? h("button", { class: "btn", type: "button", text: alt.label, onclick: () => done(alt.value) }) : null,
      h("button", { class: "btn primary" + (danger ? " danger" : ""), type: "button", text: confirmLabel,
        disabled: !!gate,
        onclick: () => done(options ? options.read() : true) }));
    // The box to type the word in goes with the buttons (its label too), pinned at the bottom: on a phone with the
    // keyboard up only the text above scrolls, so the box never scrolls out of sight
    const gateBox = gate && gate.parentElement && gate.parentElement.classList.contains("field") ? gate.parentElement : gate;
    // A "\n" in the body starts a new line
    const text = body ? h("p", {}, ...body.split("\n").flatMap((t, i) => i ? [h("br"), t] : [t])) : null;
    // options.first: the tick boxes straight under the title, the text after them (Uninstall: with a phone's
    // keyboard up only the top of the scrolling part shows, and the boxes are what matter while typing)
    const first = options && options.first;
    if (first) options.el.classList.add("opts-first");
    openDialog([
      h("h3", { id: "dialog-title", text: title }),
      first ? options.el : text,
      first ? text : options ? options.el : null,
      gate ? h("div", { class: "dlg-foot" }, gateBox, btns) : btns,
    ]);
    if (gate) {          // confirm stays off until the word is typed
      const btn = $("#dialog .btn.primary");
      gate.addEventListener("input", () => { btn.disabled = gate.value.trim().toLowerCase() !== options.word; });
      gate.focus({ preventScroll: true });
      $("#dialog").scrollTop = 0;          // the title first; the text scrolls behind the pinned box
    }
  });
}

// ---------- running an action ----------
// With the VPN set up but switched off, Start, Restart and Update would ask whether to go on
// without it: the dialog says so, and confirming answers yes (without_vpn)
const VPN_OFF_NOTE = "The VPN is switched off, so AIOStreams' traffic, debrid included, goes out through this server's own IP.";

// Restart stack names only what it restarts here: "Restart AIOStreams, Caddy and the VPN?"
function restartWhat(act) {
  if (act.id !== "stack.restart") return null;
  const parts = ["AIOStreams", "Caddy"];
  if (window.__vpn === "on") parts.push("the VPN");
  if (window.__tunnel) parts.push("Cloudflare");
  return `Restart ${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}?`;
}

// lead: an opening line for the confirm, such as why the VPN's Restart in Services restarts the stack
export async function runAction(act, params, lead) {
  const vpnOff = window.__vpn === "off" && ["stack.start", "stack.restart", "stack.update"].includes(act.id);
  if (act.id === "stack.update") {
    const channelNow = window.__channel || "latest";
    const backup = h("input", { type: "checkbox", id: "up-backup", checked: true });
    // Only real choices: staying put, or moving to the channel you are not on.
    const onStable = channelNow === "latest", onNightly = channelNow === "nightly";
    const sel = h("select", { class: "input", id: "up-channel" },
      h("option", { value: "", text: `Stay on ${onStable ? "stable" : channelNow}` }),
      onStable ? null : h("option", { value: "latest", text: "Switch to stable" }),
      onNightly ? null : h("option", { value: "nightly", text: "Switch to nightly" }));
    // "See what's new" swaps the dialog for the releases drawer; Update is one click away after.
    let wantNotes = false;
    const notes = whatsNewLine(() => { wantNotes = true; $("#dialog .btns .btn:not(.primary)").click(); });
    // Nightly can migrate AIOStreams' database past what stable understands, and stable then won't start.
    // The way back is the backup taken before the switch to nightly, which Update notes as such
    // (before panel 1.76.18 as "stable → nightly").
    let wayBack = null;
    if (onNightly) {
      try {
        const list = await api("/api/backups");
        wayBack = list.filter((b) => /^Before switching (AIOStreams from stable to|stable →) nightly/.test(b.note || ""))
          .sort((a, b) => b.mtime - a.mtime)[0] || null;
      } catch (_) {}
    }
    const warn = h("p", { class: "switch-warn", hidden: true });
    sel.addEventListener("change", () => {
      backup.disabled = sel.value === "nightly";
      if (sel.value === "nightly") {
        backup.checked = true;
        warn.textContent = "Nightly can upgrade the database so stable won't start on it. Restoring this backup is then "
          + "the way back, so Back up first stays on.";
      } else if (sel.value === "latest") {
        warn.textContent = "If nightly upgraded the database, stable won't start. Then restore the backup from before nightly"
          + (wayBack ? `: ${wayBack.name}.` : ".");
      }
      warn.hidden = !sel.value;
    });
    const el = h("div", { class: "opts" },
      notes,
      h("label", { class: "check" }, backup, h("span", { text: "Back up first" })),
      h("label", { class: "field" }, h("span", { text: "Build channel" }), sel),
      warn);
    const res = await ask({
      title: "Update or switch build",
      body: "Pulls the newest image and recreates the container. Streams stop loading for a minute or so." + (vpnOff ? " " + VPN_OFF_NOTE : ""),
      confirmLabel: "Update", options: { el, read: () => ({ backup: backup.checked, channel: sel.value || null, without_vpn: vpnOff }) },
    });
    if (wantNotes) { openKnown(); return; }
    if (!res) return;
    if (res.channel && res.channel === channelNow) res.channel = null;
    params = res;
  } else if (["aiometadata.update", "aiomanager.update", "mediaflow.update"].includes(act.id)) {
    const [name, effect] = {
      "aiometadata.update": ["AIOMetadata", "its catalogs stop loading for a minute or so"],
      "aiomanager.update": ["AIOManager", "its site is offline for a minute or so"],
      "mediaflow.update": ["MediaFlow", "streams through it pause for a few seconds"],
    }[act.id];
    const backup = h("input", { type: "checkbox", id: "meta-backup", checked: true });
    const res = await ask({
      title: `Update ${name}`,
      body: `Gets its newest release and restarts it, so ${effect}. If it doesn't start, the previous one comes back.`,
      confirmLabel: "Update",
      options: { el: h("div", { class: "opts" }, h("label", { class: "check" }, backup, h("span", { text: "Back up first" }))),
        read: () => ({ backup: backup.checked }) },
    });
    if (!res) return;
    params = res;
  } else if (act.id === "vpn.update" && act.backup) {
    const backup = h("input", { type: "checkbox", id: "vpn-backup", checked: true });
    const res = await ask({
      title: "Update VPN",
      body: "Gets the newest gluetun v3. If the VPN is on, streams pause for up to a minute. If it doesn't connect, "
        + "the previous one comes back.",
      confirmLabel: "Update",
      options: { el: h("div", { class: "opts" }, h("label", { class: "check" }, backup, h("span", { text: "Back up first" }))),
        read: () => ({ backup: backup.checked }) },
    });
    if (!res) return;
    params = res;
  } else if (act.confirm || vpnOff) {
    const addonsNote = act.id === "stack.restart" && window.__addons ? "Add-ons aren't restarted: use Restart on their row in Services." : null;
    const body = [lead, restartWhat(act), act.confirm, addonsNote, vpnOff ? VPN_OFF_NOTE : null].filter(Boolean).join(" ");
    // The stack's own action is labelled Restart (beside Start and Stop), but its confirm names what it is
    const label = act.id === "stack.restart" ? "Restart stack" : act.label;
    const ok = await ask({ title: `${label}?`, body, confirmLabel: label, danger: /stop|forget|delete|uninstall/i.test(act.id) });
    if (!ok) return;
    if (vpnOff) params = { ...(params || {}), without_vpn: true };
  }
  try {
    const job = await api(`/api/actions/${act.id}`, { method: "POST", body: JSON.stringify({ params: params || {} }) });
    openJob(job.id);
    window.dispatchEvent(new CustomEvent("job-started"));
  } catch (e) {
    toast(e.message, true);
  }
}

// After a restore: the panel restarts itself onto the restored install. Waits until a new
// process answers (its boot id changes), then says so in the drawer. A restored backup with a
// different login signs this browser out: then it says to sign in again.
async function awaitPanelRestart() {
  const sub = $("#drawer-sub");
  sub.textContent = "Restarting the panel so it uses the restored install…";
  const me = async () => {
    try {
      const r = await fetch("/api/me", { credentials: "same-origin", cache: "no-store" });
      return r.status === 401 ? { out: true } : r.ok ? await r.json() : null;
    } catch (_) { return null; }
  };
  const before = await me();
  const started = Date.now();
  (async function poll() {
    const now = await me();
    if (now && now.out) {
      sub.textContent = "The panel restarted with the restored install, which has a different login. Sign in again.";
      $("#drawer-foot").append(h("button", { class: "btn small primary", type: "button", text: "Sign in",
        onclick: () => { location.href = "/login"; } }));
      return;
    }
    if (now && (!before || now.boot !== before.boot || now.demo)) {
      sub.textContent = "The panel restarted itself and is using the restored install.";
      window.dispatchEvent(new CustomEvent("job-finished"));
      return;
    }
    if (Date.now() - started > 120000) {
      sub.textContent = "The panel hasn't come back yet. Reload this page in a minute.";
      return;
    }
    setTimeout(poll, 1500);
  })();
}

// The panel restarts itself and this page reloads once the new process answers.
export async function restartPanel() {
  try {
    await api("/api/panel/restart", { method: "POST" });
  } catch (e) { toast(e.message || "Couldn't restart the panel.", true); return; }
  toast("Restarting the panel. This page will reload in a few seconds.");
  setTimeout(async function poll(n = 0) {
    try { await fetch("/api/me", { credentials: "same-origin" }); location.reload(); }
    catch (_) { if (n < 30) setTimeout(() => poll(n + 1), 1500); }
  }, 4000);
}

export async function restartService(s) {
  const ok = await ask({ title: `Restart ${s.name}?`, confirmLabel: "Restart",
    body: `Only ${s.name} restarts. Everything else keeps running. It can take up to 15 seconds.` });
  if (!ok) return;
  toast(`Restarting ${s.name}...`);
  try {
    await api(`/api/services/${encodeURIComponent(s.key)}/restart`, { method: "POST", body: "{}" });
    toast(`${s.name} restarted.`);
    window.dispatchEvent(new CustomEvent("job-started"));
  } catch (e) {
    toast(e.message, true);
  }
}

// ---------- job drawer ----------
let es = null;
let openId = null;

export function currentJobId() { return $("#drawer").hidden ? null : openId; }

export function closeDrawer() {
  if (es) { es.close(); es = null; }
  openId = null;
  $("#drawer").hidden = true;
  if ($("#dialog").hidden) $("#scrim").hidden = true;
  if (lastFocus && lastFocus.focus) lastFocus.focus();
}
$("#drawer-x").addEventListener("click", closeDrawer);

// The log follows its end until the reader scrolls up. When the heading or the bar under the log
// changes height (the job finishes, "No restart needed" appears), the log's box resizes without a
// scroll event, so the end slipped a line or two out of view: follow the resize too.
let stuck = true;
const drawerTerm = $("#drawer-term");
drawerTerm.addEventListener("scroll", () => {
  stuck = drawerTerm.scrollTop + drawerTerm.clientHeight >= drawerTerm.scrollHeight - 30;
});
if (window.ResizeObserver) {
  new ResizeObserver(() => { if (stuck) drawerTerm.scrollTop = drawerTerm.scrollHeight; }).observe(drawerTerm);
}

function addLine(term, k, t) {
  term.append(h("div", { class: `ln ${k}`, text: t || " " }));
  if (stuck) term.scrollTop = term.scrollHeight;
}

function finish(job, code, restart = false) {
  const ok = code === 0;
  $("#drawer-title").textContent = ok ? job.done : `${job.label} failed`;
  $("#drawer-sub").textContent = ok ? "Finished without errors." : "Open the lines marked red to see why.";
  const foot = $("#drawer-foot"); clear(foot);
  // A restore leaves this panel looking at the folder it moved aside, so the panel restarts
  // itself a few seconds after one succeeds. This waits for it to come back.
  if (ok && job.action === "stack.restore" && restart) awaitPanelRestart();
  if (!ok && job.action === "stack.restore") {
    $("#drawer-sub").textContent = "If the output ends with Nothing was changed, nothing was. Otherwise your previous install is kept as a set-aside folder on Backup & Restore.";
  }
  // The drawer's own Close, top right, closes it: no second Close down here
  foot.append(h("span", { class: "result " + (ok ? "ok" : "bad"), text: ok ? "Done" : `Exited with code ${code}` }));
  // After System updates, say whether a restart is needed, with Reboot server when it is
  if (ok && job.action === "maint.updates") restartNote(job.id, "Finished without errors.");
}

// lead: what the drawer already says. wait: apt may still be running (the panel lost track of the
// update), so ask every 2s until the server says it isn't, and only then say "No restart needed".
async function restartNote(id, lead, wait = false, tries = 0) {
  let r = null;
  try { r = await api("/api/server/reboot-needed"); } catch (_) { /* the panel may be settling */ }
  const foot = $("#drawer-foot");
  if (openId !== id || foot.querySelector(".danger")) return;
  // The answer on a line of its own under the note: green when none is needed, amber when one is
  const answer = (text, cls) => { const sub = $("#drawer-sub"); sub.textContent = lead;
    sub.append(h("span", { class: `restart-line ${cls}`, text })); };
  if (r && r.needed) {
    answer("A restart is needed to finish installing them.", "warn");
    const btn = h("button", { class: "btn small danger", type: "button", text: "Reboot server", onclick: rebootServer });
    btn.style.marginLeft = "auto";
    foot.append(btn);
    return;
  }
  if (r && (!wait || !r.busy)) { answer("No restart needed.", "ok"); return; }
  if (!wait) return;
  if (tries < 90) { setTimeout(() => restartNote(id, lead, true, tries + 1), 2000); return; }
  $("#drawer-sub").textContent = `${lead} The updates are taking a while; System updates shows whether a restart is needed.`;
}

// The panel restarted while a job ran (a System update that updates Docker restarts every
// container, this panel too) and the new panel doesn't know the job. The job carried on on the
// server, so the drawer stays open and says so rather than vanishing. After System updates it
// still says whether a restart is needed, with Reboot server when it is.
let seenJob = null;
function lostJob(id) {
  const job = seenJob && seenJob.id === id ? seenJob : null;
  $("#drawer-title").textContent = job ? `${job.label}: the panel restarted` : "The panel restarted";
  $("#drawer-sub").textContent = job && job.action === "maint.updates"
    ? "Docker was updated, which restarted this panel, so the output stops here. The updates carry on by themselves; System updates shows what's left."
    : "Docker restarted while this ran, and this panel with it, so the output stops here. The job keeps running on the server; the cards on this page show how it ended.";
  const foot = $("#drawer-foot"); clear(foot);
  foot.append(h("span", { class: "result", text: "Output cut short" }));
  window.dispatchEvent(new CustomEvent("job-finished"));
  // The heading and the bar under the log change height: show where the output stopped
  const term = $("#drawer-term");
  requestAnimationFrame(() => { term.scrollTop = term.scrollHeight; });
  setTimeout(() => { term.scrollTop = term.scrollHeight; }, 100);
  // apt may still be finishing: say whether a restart is needed once it has
  if (job && job.action === "maint.updates") {
    const lead = "Docker was updated, which restarted this panel, so the output stops here.";
    $("#drawer-sub").textContent = `${lead} The updates carry on by themselves. Checking whether a restart is needed…`;
    restartNote(id, lead, true);
  }
}

// before: { text, id } for a job that ran first and led to this one (Back up first, before an
// uninstall). Its line opens this drawer, with a link to its output, so it isn't lost.
export async function openJob(id, reconnecting, before) {
  if (es) { es.close(); es = null; }
  if (!reconnecting) lastFocus = document.activeElement;
  openId = id;
  let job;
  try { job = await api(`/api/jobs/${id}`); seenJob = job; }
  catch (e) {
    if (!reconnecting) { toast(e.message, true); return; }
    // The panel itself restarted (a maintenance job restarts Docker). A job it ran
    // outside itself carries on; once the panel's back it no longer knows this one.
    if (openId !== id || $("#drawer").hidden) return;
    const foot = $("#drawer-foot"); clear(foot);
    if (e.status === 404) { lostJob(id); return; }
    $("#drawer-sub").textContent = "The panel is restarting with Docker. The job keeps running on the server; this reconnects by itself.";
    foot.append(h("span", { class: "spin", "aria-hidden": "true" }), h("span", { class: "dim", text: "Reconnecting" }));
    setTimeout(() => openJob(id, true, before), 3000);
    return;
  }
  const term = $("#drawer-term"); clear(term);
  stuck = true;
  if (before) {
    term.append(h("div", { class: "ln job-before" }, `${before.text} `,
      h("a", { href: "#", text: "View its output", onclick: (e) => { e.preventDefault(); openJob(before.id); } })));
  }
  $("#drawer").hidden = false; $("#scrim").hidden = false;
  $("#drawer-x").focus();
  const foot = $("#drawer-foot"); clear(foot);

  if (job.ended) {
    job.lines.forEach((l) => addLine(term, l.k, l.t));
    finish(job, job.code);
    // Looking back at a finished job: from the top. A failed one opens at its end, where the red lines are
    stuck = job.code !== 0;
    term.scrollTop = stuck ? term.scrollHeight : 0;
    return;
  }
  $("#drawer-title").textContent = `${job.running}…`;
  const sub = $("#drawer-sub"); sub.textContent = "";
  sub.append(h("span", { class: "sub-ssh", text: "Running the same script you'd run over SSH. " }), "You can close this; it keeps going.");
  // A quiet log looked like a crash: say a long job is expected to pause
  const wait = job.action === "stack.restore"
    ? "Working. A restore takes a few minutes, and the output pauses while things restart."
    : "Working. Some jobs take a few minutes, and the output can pause along the way.";
  foot.append(h("span", { class: "spin", "aria-hidden": "true" }), h("span", { class: "dim", text: wait }));
  es = new EventSource(`/api/jobs/${id}/stream`);
  es.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.done) { es.close(); es = null; finish(job, m.code, m.restart && Date.now() / 1000 - m.ended < 60); window.dispatchEvent(new CustomEvent("job-finished")); return; }
    addLine(term, m.k, m.t);
  };
  es.onerror = () => { /* EventSource reconnects by itself; stream resumes from the start, so avoid duplicates */
    if (es) { es.close(); es = null; openJob(id, true, before); }
  };
}

// ---------- reboot the whole server ----------
export async function rebootServer() {
  const ok = await ask({ title: "Reboot the server?", confirmLabel: "Reboot now", danger: true,
    body: "The whole server restarts. AIOStreams, the VPN and this panel are offline for a minute or two, and streams already playing will drop. They all start again by themselves." });
  if (!ok) return;
  try { await api("/api/server/reboot", { method: "POST", body: JSON.stringify({ confirm: "reboot" }) }); }
  catch (e) { toast(e.message || "Couldn't start the reboot.", true); return; }
  const note = h("p", { class: "dim", text: "This page reconnects by itself when the server is back." });
  const veil = h("div", { class: "veil", role: "alert" }, h("div", { class: "veil-box" },
    h("h3", { text: "Rebooting the server" }), note));
  document.body.append(veil);
  const started = Date.now();
  let wasDown = false;
  const poll = async () => {
    let up = true;
    try { const r = await fetch("/api/me", { credentials: "same-origin", cache: "no-store" }); up = r.status < 500; }
    catch (_) { up = false; }
    if (!up) { wasDown = true; note.textContent = "Server is restarting. Waiting for it to come back..."; }
    if ((up && wasDown) || Date.now() - started > 40000 && up && !wasDown) { location.reload(); return; }
    if (Date.now() - started > 600000) { note.textContent = "Taking longer than usual. Check the server's console if this doesn't clear."; return; }
    setTimeout(poll, 3000);
  };
  setTimeout(poll, 6000);
}
