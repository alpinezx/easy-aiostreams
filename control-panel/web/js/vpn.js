import { $, h, clear, api, ago, toast, greyed, andList } from "./util.js";
import { runAction, ask } from "./actions.js";
import { behind } from "./releases.js";

// Update on the newest release already: say so in a banner, as the Overview does, instead of opening
// a backup and an update with nothing to fetch. Couldn't check: carry on to the update as before.
async function updateOrSay(upd, v) {
  let list = null;
  try { list = v && v.version ? await api("/api/gluetun-releases") : null; } catch (e) { list = null; }
  const running = v && v.version ? `v${v.version}` : null;
  if (running && list && list.releases && list.releases.length && !behind(list, running).newer[0]) {
    toast(`gluetun is up to date (${running}). Nothing to do.`);
    return;
  }
  runAction(upd);
}
// Up to date (and the check worked): greyed once the release list answers (the server keeps it 3 hours), a tap
// says so, as every button with nothing to do. updateOrSay stays for a tap before the list answers.
function greyIfCurrent(b, v) {
  const running = v && v.version ? `v${v.version}` : null;
  if (!running || b.disabled) return b;
  api("/api/gluetun-releases").then((list) => {
    if (list && list.releases && list.releases.length && !behind(list, running).newer[0])
      greyed(b, `gluetun is up to date (${running}). Nothing to do.`);
  }).catch(() => {});
  return b;
}

// The VPN page. Whether the tunnel is up, where traffic leaves (asked from
// inside the VPN container), which server address the config points at, and
// the buttons, each running setup-vpn-gluetun.sh with all its own checks:
// Turn VPN on / off, Change server (another address for the same config) and
// Update VPN. Changing the config itself stays in the script for now.

let checking = false, last = null, st = null;
const REGION = (() => { try { return new Intl.DisplayNames([], { type: "region" }); } catch (_) { return null; } })();
export const countryName = (code) => { try { return (code && REGION && REGION.of(code)) || code; } catch (_) { return code; } };

const actFor = (id) => { const a = st && st.actions.find((x) => x.id === id); return a && a.available ? a : null; };

// The buttons follow the panel's status: which way to switch, and greyed out
// while any action runs.
export function setStatus(status) {
  st = status;
  toggle();
}

function toggle() {
  const b = $("#vpn-toggle");
  const mode = (st && st.vpn) || (last && last.mode);   // the live status first: it follows a switch within seconds
  const id = mode === "on" ? "vpn.off" : mode === "off" ? "vpn.on" : null;
  const act = id && st && st.actions.find((a) => a.id === id);
  for (const x of document.querySelectorAll("#vpn-root .vpn-card-acts .btn, #vpn-root .conf-acts .btn, #vpn-root .vpn-remove .btn")) x.disabled = !!(st && st.busy);
  b.hidden = !(act && act.available);
  if (b.hidden) return;
  b.textContent = act.label;
  b.disabled = !!st.busy;
  const noConfig = id === "vpn.on" && last && last.has_config === false;
  b.onclick = noConfig ? () => changeConfig(true) : () => runAction(act);
}

// Turn VPN off/on is the last of the card's boxed buttons (the most disruptive, bottom right). Under an error
// it waits in the page (phones) or the heading (computer). Moved home before the page is cleared, or it'd go
// with it.
const PHONE = matchMedia("(max-width: 720px)");
const acts = () => $("#vpn-acts");
const homeActs = () => { const a = acts(); a.append($("#vpn-toggle")); $("#view-vpn .vpn-headrow").append(a); };
function placeActs() {
  const card = $("#vpn-root .vpn-card");
  if (card) card.querySelector(".vpn-card-acts").append($("#vpn-toggle"));
  else if (!PHONE.matches) homeActs();
  else $("#vpn-root").append(acts());
}
PHONE.addEventListener("change", placeActs);

// A "working on it" line with the spinner, so a few seconds' wait doesn't look like a hang
const waiting = (text) => h("p", { class: "dim addr-wait", role: "status" }, h("span", { class: "spin", "aria-hidden": "true" }), h("span", { text }));

// The address list in Change server and Change config: fastest first, the
// fastest one not in use picked to start with, or the first if all are in use.
// pick(a) runs on each choice.
function fillAddresses(list, r, pick, before) {
  clear(list);
  let rows = r.addresses;
  // The address a config used before goes in even if the lookup didn't return it, and is picked to start with
  if (before && !rows.some((a) => a.ip === before)) rows = [...rows, { ip: before, ms: undefined, in_use: false, recommended: false }];
  if (!rows.length) list.append(h("p", { class: "vpn-note", text: r.error || "The lookup found no addresses." }));
  let first = null, only = null;
  for (const a of rows) {
    const radio = h("input", { type: "radio", name: "vpn-addr", value: a.ip });
    radio.addEventListener("change", () => pick(a));
    if (before ? a.ip === before : !first && !a.in_use) first = radio;
    only ||= radio;
    list.append(h("label", { class: "addr" }, radio,
      h("span", { class: "mono", text: a.ip }),
      h("span", { class: "addr-tags" },
        a.recommended ? h("span", { class: "chip small-chip ok", text: "Recommended" }) : null,
        a.in_use ? h("span", { class: "chip small-chip", text: "In use now" }) : null,
        before && a.ip === before ? h("span", { class: "chip small-chip", text: "Used before" }) : null),
      h("span", { class: "addr-ms", text: a.ms === undefined ? "" : a.ms == null ? "no reply" : `${a.ms} ms` })));
  }
  // Every address in use (a config with just the one): picked anyway, so nothing sits greyed out unexplained
  first ||= only;
  if (first) { first.checked = true; first.dispatchEvent(new Event("change")); }
}

// A quick look in the browser, so a half-copied config is caught while
// pasting; the server checks it again properly before anything is saved.
function looksLikeWireGuard(t) {
  return ["[Interface]", "[Peer]"].every((x) => t.includes(x))
    && ["PrivateKey", "Address", "PublicKey", "Endpoint"].every((k) => new RegExp(`^\\s*${k}\\s*=\\s*\\S`, "mi").test(t));
}

// A new WireGuard config, pasted or from a file. The server checks it and
// keeps it where only root can read it; the key never comes back to the
// page. With a name as its endpoint, the addresses are listed as in Change
// server. The config in use now is kept, as Previous config in the list.
async function changeConfig(turnOn = false) {
  const act = actFor("vpn.config");
  if (!act || !last) return;
  let checked = null, chosen = null, timer = null;
  const area = h("textarea", { class: "input mono conf-paste", rows: "8", spellcheck: "false", autocomplete: "off",
    "aria-label": "WireGuard config", placeholder: "[Interface]\nPrivateKey = ...\nAddress = ...\n\n[Peer]\nPublicKey = ...\nEndpoint = ..." });
  const file = h("input", { type: "file", accept: ".conf,text/plain", hidden: true });
  const note = h("span", { class: "conf-note dim", text: "Your current config is kept, so you can go back to it." });
  const pasteBox = h("div", { class: "conf-box" }, area,
    h("div", { class: "conf-row" }, h("button", { class: "btn small", type: "button", text: "Choose file", onclick: () => file.click() }), file, note));
  const summary = h("div", { class: "conf-sum", hidden: true });
  const list = h("div", { class: "addr-list", role: "radiogroup", "aria-label": "Server addresses", hidden: true });
  const then = turnOn ? "There's no VPN config saved, so add one: the VPN turns on with it, and streams pause for up to a minute."
    : last.mode === "on" ? "The stack restarts with it, so streams pause for up to a minute."
    : "It's used the next time the VPN is turned on.";
  if (turnOn) note.textContent = "Your traffic goes through the VPN once it connects.";
  const answer = ask({ title: turnOn ? "Turn VPN on" : "Change config", confirmLabel: turnOn ? "Turn VPN on" : "Use this config",
    body: turnOn ? then : `Paste your VPN provider's WireGuard config, or choose its .conf file. ${then}`,
    options: { el: h("div", { class: "conf-wrap" }, pasteBox, summary, list), read: () => ({ ip: chosen, ...(turnOn ? { on: true } : {}) }) } });
  const ok = document.querySelector("#dialog .btn.primary");
  ok.disabled = true;

  const check = async () => {
    const text = area.value;
    if (!looksLikeWireGuard(text)) {
      note.textContent = text.trim() ? "That doesn't look like a whole WireGuard config yet."
        : turnOn ? "Your traffic goes through the VPN once it connects." : "Your current config is kept, so you can go back to it.";
      note.className = "conf-note " + (text.trim() ? "warn-text" : "dim");
      return;
    }
    clear(note); note.className = "conf-note dim conf-checking";
    note.append(h("span", { class: "spin", "aria-hidden": "true" }), h("span", { text: "Checking it…" }));
    try {
      checked = await api("/api/vpn/config", { method: "POST", body: JSON.stringify({ conf: text }) });
    } catch (e) {
      note.textContent = e.message; note.className = "conf-note warn-text";
      return;
    }
    area.value = "";                 // the key leaves the page once the server has it
    pasteBox.hidden = true;
    clear(summary);
    summary.append(
      h("div", { class: "vpn-grid conf-grid" },
        cell("Endpoint", `${checked.endpoint_host || checked.endpoint_ip}:${checked.endpoint_port}`, true),
        cell("Address", checked.address, true),
        cell("Private key", "Saved, not shown")),
      h("button", { class: "btn small quiet conf-again", type: "button", text: "Use a different one",
        onclick: () => { summary.hidden = true; list.hidden = true; pasteBox.hidden = false; ok.disabled = true; chosen = null; area.focus(); } }));
    summary.hidden = false;
    if (checked.endpoint_ip) { chosen = checked.endpoint_ip; ok.disabled = false; return; }
    list.hidden = false;
    clear(list);
    list.append(waiting(`Looking up ${checked.endpoint_host} and timing each address from this server. This takes a few seconds.`));
    try {
      fillAddresses(list, await api("/api/vpn/config/addresses"), (a) => { chosen = a.ip; ok.disabled = false; });
    } catch (e) {
      clear(list);
      list.append(h("p", { class: "vpn-note", text: e.message || "Couldn't look the addresses up." }));
    }
  };
  area.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(check, 400); });
  file.addEventListener("change", async () => {
    const f = file.files[0];
    file.value = "";
    if (!f) return;
    if (f.size > 8192) { note.textContent = "That file is too big to be a WireGuard config."; note.className = "conf-note warn-text"; return; }
    area.value = await f.text();
    check();
  });
  const res = await answer;
  if (res && res.ip) runAction(act, res);
}

// ---- the configs on the server ----
// Every WireGuard config the script finds: the one in use, the ones the page
// keeps, and .conf files in /root and the login user's home. Never the keys.
const KIND = {
  pasted: "Pasted config", previous: "Previous config", "prev-paste": "Pasted before that",
  upload: "Pasted, not used yet",
};
const isIp = (x) => /^\d{1,3}(\.\d{1,3}){3}$/.test(x || "");

async function useFile(c) {
  if (!last) return;
  let chosen = isIp(c.endpoint) ? c.endpoint : null;
  const before = c.kind === "previous" && last.previous ? last.previous.endpoint_ip : null;
  const list = h("div", { class: "addr-list", role: "radiogroup", "aria-label": "Server addresses" });
  const then = last.mode === "on" ? "The stack restarts with it, so streams pause for up to a minute."
    : "It's used the next time the VPN is turned on.";
  const answer = ask({ title: "Use this config", confirmLabel: "Use this config",
    body: c.kind === "file"
      ? `${c.path}${c.endpoint ? `, for ${c.endpoint}` : ""}. It's copied into the VPN's own folder, so the file can be deleted afterwards, and the config in use now becomes Previous config. ${then}`
      : `${KIND[c.kind] || c.kind}${c.endpoint ? `, for ${c.endpoint}` : ""}. The config in use now becomes Previous config, so you can switch back. ${then}`,
    options: { el: chosen ? null : list, read: () => ({ path: c.path, ip: chosen }) } });
  if (chosen) {
    const res = await answer;
    if (res) runAction({ id: "vpn.file", label: "Use this config" }, res);
    return;
  }
  const ok = document.querySelector("#dialog .btn.primary");
  ok.disabled = true;
  list.append(waiting(`Looking up ${c.endpoint} and timing each address from this server. This takes a few seconds.`));
  try {
    fillAddresses(list, await api(`/api/vpn/configs/addresses?path=${encodeURIComponent(c.path)}`), (a) => { chosen = a.ip; ok.disabled = false; }, before);
  } catch (e) {
    clear(list);
    list.append(h("p", { class: "vpn-note", text: e.message || "Couldn't look the addresses up." }));
  }
  const res = await answer;
  if (res && res.ip) runAction({ id: "vpn.file", label: "Use this config" }, res);
}

function deleteFile(c) {
  const what = c.kind === "previous" ? "The previous config" : c.path;
  const rest = c.in_use ? "It's the config the VPN uses when it's on, so none is left: Turn VPN on will ask for a new one."
    : "The config in use isn't touched.";
  runAction({ id: "vpn.delete", label: "Delete this config",
    confirm: `${what} will be deleted, private key and all. ${rest} This can't be undone.` }, { path: c.path });
}

async function showConfigs(box) {
  let rows;
  try { rows = await api("/api/vpn/configs"); } catch (_) { return; }
  if (!rows.length || !box.isConnected) return;
  clear(box);
  const busy = !!(st && st.busy);
  const off = last && last.mode === "off";
  // A card that folds to its title and a count, folded until opened and remembered
  let open = false;
  try { open = localStorage.getItem("aios.vpnConfsOpen") === "1"; } catch (_) {}
  const card = h("div", { class: "panel conf-list conf-card" + (open ? "" : " folded") });
  const chev = h("span", { class: "path-chev", "aria-hidden": "true" });
  chev.innerHTML = '<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>';
  const tog = h("button", { class: "path-toggle fold-toggle", type: "button", "aria-expanded": String(open), onclick: () => {
    open = !open;
    try { localStorage.setItem("aios.vpnConfsOpen", open ? "1" : "0"); } catch (_) {}
    card.classList.toggle("folded", !open);
    tog.setAttribute("aria-expanded", String(open));
  } }, "Configs on this server", chev);
  const list = h("div", { class: "conf-body" });
  for (const c of rows) {
    const name = c.kind === "file" ? c.path.split("/").pop() : KIND[c.kind] || c.kind;
    list.append(h("div", { class: "conf-item" },
      h("div", { class: "conf-what" },
        h("div", { class: "conf-name" }, h("span", { text: name }),
          // With the VPN off, no pill: the name says which config it is
          c.in_use && !off ? h("span", { class: "chip ok", text: "In use" }) : null),
        h("div", { class: "conf-path mono", text: c.path })),
      h("div", { class: "conf-ep mono", text: c.endpoint || "" }),
      h("div", { class: "conf-acts" },
        !c.in_use ? h("button", { class: "btn small", type: "button", text: "Use", disabled: busy, onclick: () => useFile(c) }) : null,
        !c.in_use || off ? h("button", { class: "btn small danger", type: "button", text: "Delete", disabled: busy, onclick: () => deleteFile(c) }) : null)));
  }
  card.append(h("h3", { class: "conf-title" }, tog, h("span", { class: "conf-count", text: String(rows.length) })), list);
  box.append(card);
}

// Another address for the same config: the script looks the endpoint's name
// up again and times each address from this server, fastest first.
async function changeServer() {
  const act = actFor("vpn.use");
  if (!act || !last) return;
  let chosen = null;
  const list = h("div", { class: "addr-list", role: "radiogroup", "aria-label": "Server addresses" },
    waiting("Looking the addresses up and timing each one from this server. This takes a few seconds."));
  const then = last.mode === "on" ? "Switching restarts the stack, so streams pause for up to a minute."
    : "It's used the next time the VPN is turned on.";
  const answer = ask({ title: "Change server", confirmLabel: "Use this server",
    body: `Same config and keys, a different address for ${last.endpoint_host}. ${then}`,
    options: { el: list, read: () => chosen } });
  const ok = document.querySelector("#dialog .btn.primary");
  ok.disabled = true;
  try {
    const r = await api("/api/vpn/addresses");
    // One address, already in use (Cloudflare WARP's name has just the one): say so in place of the
    // intro (which talks of switching), with only Close
    if (r.addresses.length && r.addresses.every((a) => a.in_use)) {
      clear(list);
      const intro = document.querySelector("#dialog p");   // ask()'s body, the first paragraph
      if (intro) intro.textContent = `${last.endpoint_host} has only one address, and it's the one in use, so there's no other server to change to.`;
      else list.append(h("p", { class: "vpn-note", text: `${last.endpoint_host} has only one address, and it's the one in use.` }));
      ok.hidden = true;
      const cancel = [...document.querySelectorAll("#dialog .btn")].find((b) => b !== ok && b.textContent === "Cancel");
      if (cancel) cancel.textContent = "Close";
    } else
    fillAddresses(list, r, (a) => { chosen = a.ip; ok.disabled = a.in_use; });
  } catch (e) {
    clear(list);
    list.append(h("p", { class: "vpn-note", text: e.message || "Couldn't look the addresses up." }));
  }
  const ip = await answer;
  if (ip) runAction(act, { ip });
}

export async function show(fresh = false, status) {
  if (status) st = status;
  const box = $("#vpn-root");
  if (checking) return;
  checking = true;
  if (!box.firstChild) box.append(h("p", { class: "empty", text: "Checking the VPN…" }));
  try {
    render(await api(`/api/vpn${fresh ? "?fresh=1" : ""}`));
  } catch (e) {
    homeActs();
    clear(box);
    box.append(h("p", { class: "empty", text: e.message || "Couldn't check the VPN." }));
    placeActs();
  } finally {
    checking = false;
  }
}

// One labelled value in the card's grid; nothing when there's no value
function cell(label, value, mono, tone) {
  if (!value) return null;
  return h("div", { class: "vpn-cell" }, h("div", { class: "vpn-label", text: label }),
    h("div", { class: "vpn-value" + (mono ? " mono" : "") + (tone ? " " + tone : ""), text: value }));
}

// gluetun's DNS: encrypted (DNS-over-TLS) and to whom, or plain, as the script's check
function dnsCell(d) {
  if (!d || d.state === "unknown") return null;
  if (d.state === "plain") return cell("DNS", "Not encrypted", false, "warn");
  return cell("DNS", `Encrypted, ${andList(d.via)}`, false, "ok");
}

// Which add-ons go through the VPN. AIOStreams always does; each add-on set up
// here has a switch, off until someone chooses it. Nothing to choose, no card.
function routesBox(v) {
  const rows = v.routes || [];
  const act = actFor("vpn.route");
  if (!rows.length || !act) return null;
  const off = v.mode === "off";
  const busy = !!(st && st.busy);
  const list = h("div", { class: "panel route-list" },
    h("div", { class: "wd-opt" },
      h("span", {}, h("span", { class: "wd-opt-title", text: "AIOStreams" }), h("span", { class: "dim wd-opt-text", text: "Always through the VPN" }))));
  for (const r of rows) {
    const input = h("input", { type: "checkbox", checked: r.on, disabled: busy });
    input.addEventListener("change", async () => {
      const on = input.checked;
      input.checked = !on;   // the job decides; the page redraws when it's done
      const yes = await ask(on
        ? { title: `Send ${r.name} through the VPN?`, confirmLabel: "Send it through",
            body: off ? "It moves when the VPN is next turned on." : "It and AIOStreams restart, so streams pause for a few seconds. If the VPN drops, it stops too, so nothing leaves from this server's own address." }
        : { title: `Take ${r.name} off the VPN?`, confirmLabel: "Take it off",
            body: off ? "It stays on this server's own address when the VPN is next turned on." : "It and AIOStreams restart, so streams pause for a few seconds. It then leaves from this server's own address." });
      if (yes) runAction(act, { service: r.key, on });
    });
    // Only the switch asks: a tap on the name or text does nothing
    list.append(h("div", { class: "wd-opt" },
      h("span", {}, h("span", { class: "wd-opt-title", text: r.name }),
        h("span", { class: "dim wd-opt-text", text: r.on ? (off ? "Through the VPN when it's on" : "Through the VPN") : "This server's own address" })),
      h("label", { class: "sw", "aria-label": `${r.name} through the VPN` }, input, h("i", { "aria-hidden": "true" }))));
  }
  return h("div", {}, h("h3", { class: "conf-title", text: "Through the VPN" }), list);
}

// While the page is open and the VPN on, the card checks the tunnel again every minute. Only the card is
// swapped, so the lists under it don't jump; a switch on or off since is a whole new page.
const EVERY = 60000;
setInterval(async () => {
  if ($("#view-vpn").hidden || document.hidden || checking || !last || last.mode !== "on") return;
  checking = true;
  try {
    const v = await api("/api/vpn?fresh=1");
    const old = $("#vpn-root .vpn-card");
    if (v.mode !== last.mode || !old) { render(v); return; }
    last = v;
    homeActs();   // Turn VPN off/on out of the old card first, or it'd go with it
    old.replaceWith(vpnCard(v));
    placeActs();
    toggle();
  } catch (_) {   // a missed minute: the next one tries again
  } finally { checking = false; }
}, EVERY);

function render(v) {
  const box = $("#vpn-root");
  last = v;
  toggle();
  homeActs();
  clear(box);
  const confBox = h("div");
  box.append(vpnCard(v));
  placeActs();
  const routes = routesBox(v);
  if (routes) box.append(routes);
  box.append(confBox);
  showConfigs(confBox);
}

// The state line, where traffic leaves, the server address and the boxed buttons
function vpnCard(v) {
  // Short, so it fits one line on a phone: the note under it says it's a direct connection (and when no config is saved)
  const [lamp, word] = v.mode !== "on" ? ["", "VPN off"]
    : v.connected ? ["ok", "Connected"] : ["down", "Disconnected"];
  const card = h("div", { class: "panel vpn-card" },
    h("div", { class: "vpn-head" },
      // No dot: the word carries the state, green when connected, red when it isn't, plain when the VPN is off
      h("div", { class: "vpn-state" }, h("span", { class: "vpn-state-word", dataset: { s: lamp }, text: word })),
      v.checked_at ? h("span", { class: "vpn-checked", text: `Checked ${ago(v.checked_at)}` }) : null));
  const up = v.mode === "on" && v.connected;
  const where = h("div", { class: "vpn-grid" },
    up ? cell("Exit IP", v.exit_ip, true) : null,
    up ? cell("Exit location", [v.city, countryName(v.country)].filter(Boolean).join(", ")) : null,
    up ? cell("Network", v.org) : null,
    up ? dnsCell(v.dns) : null);
  const server = h("div", { class: "vpn-grid" },
    cell("Endpoint", v.endpoint_host, true),
    cell("VPN server address", v.endpoint_ip ? `${v.endpoint_ip}${v.endpoint_port ? ":" + v.endpoint_port : ""}` : "", true));
  for (const g of [where, server]) if (g.childElementCount) card.append(g);
  if (v.mode === "on" && !v.connected && v.error) card.append(h("p", { class: "vpn-note", text: v.error }));
  if (v.mode === "off") {
    card.append(h("p", { class: "vpn-note dim", text: v.has_config === false
      ? "AIOStreams is using a direct connection, so its traffic leaves from this server's own IP. There's no VPN config saved: Turn VPN on asks for one."
      : "AIOStreams is using a direct connection, so its traffic leaves from this server's own IP. Turn VPN on switches it back." }));
  }
  const use = actFor("vpn.use"), upd = actFor("vpn.update"), conf = actFor("vpn.config");
  {   // always there: Turn VPN off/on joins it (placeActs)
    card.append(h("div", { class: "vpn-card-acts" },
      use ? h("button", { class: "btn small", type: "button", text: "Change server", disabled: !!(st && st.busy),
        title: "Pick another address for the same server name, timed from this server", onclick: changeServer }) : null,
      conf ? h("button", { class: "btn small", type: "button", text: "Change config", disabled: !!(st && st.busy),
        // Not onclick: changeConfig, which would pass the click as turnOn and word it as Turn VPN on
        title: "Use a different WireGuard config, pasted or from a file", onclick: () => changeConfig() }) : null,
      upd ? greyIfCurrent(h("button", { class: "btn small", type: "button", text: "Update VPN", disabled: !!(st && st.busy),
        title: "Pull the newest gluetun v3 release", onclick: () => updateOrSay(upd, v) }), v) : null));
  }
  return card;
}
