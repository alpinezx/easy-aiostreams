import { fit as fitViewport } from "./viewport.js";
import "./unstick.js";
import "./select.js";
import "./btnicons.js";
import { $, api, toast } from "./util.js";
import { render, record } from "./overview.js";
import * as logs from "./logs.js";
import { showActivity, showBackups } from "./activity.js";
import { ask, currentJobId, openJob } from "./actions.js";
import * as scripts from "./scripts.js";
import * as vpn from "./vpn.js";
import * as net from "./net.js";
import * as alerts from "./alerts.js";
import * as maint from "./maint.js";
import * as addons from "./addons.js";
import { openLayout } from "./layout.js";

let status = null;
let view = "overview";
let pendingLogs = null;
let lastBusy = null;
const quietJobs = new Set();   // jobs whose starter says its own toast when they finish
let jobStarted = false;   // a job started since the last look: it may be over already
let timer = null;
let quickTries = 0;       // checks made sooner than usual to fill in missing figures (see tick)

const VIEWS = ["overview", "logs", "net", "activity", "backups", "scripts", "vpn", "alerts", "addons", "maint"];
// The pages that show each container's CPU, memory or network speed. From any other page, and
// from a tab in the background, the status check says so (bg=1) and the server stops asking
// Docker for those figures, which costs Docker more than the rest of the panel put together
const FIGURES = new Set(["overview", "addons", "net"]);
function statusUrl() {
  const v = status ? view : location.hash.slice(1).split("/")[0] || "overview";   // before the first route()
  return document.hidden || (VIEWS.includes(v) && !FIGURES.has(v)) ? "/api/status?bg=1" : "/api/status";
}
let vpnSetUp = false;     // the VPN page shows once setup-vpn-gluetun.sh has set the VPN up
let alertsSetUp = false;  // and Phone alerts once setup-watchdog.sh has been set up
let addonsIn = false;     // and Add-ons once any optional add-on is (those two included)

function route() {
  const v = location.hash.slice(1).split("/")[0];
  const was = view;
  view = VIEWS.includes(v) && (v !== "vpn" || vpnSetUp) && (v !== "alerts" || alertsSetUp) && (v !== "addons" || addonsIn) ? v : "overview";
  for (const name of VIEWS) $(`#view-${name}`).hidden = name !== view;
  // Another page starts at its top, not wherever the last page was scrolled to (a link low on
  // the Overview, like This server's Network, would open the next page partway down)
  if (was && was !== view) window.scrollTo({ top: 0, behavior: "instant" });
  document.querySelectorAll(".tab").forEach((t) => t.toggleAttribute("aria-current", false));
  const active = document.querySelector(`.tab[data-view="${view}"]`);
  active.setAttribute("aria-current", "page");
  if (view !== "logs") logs.hide();
  if (status) enter();
}

function enter() {
  if (view === "logs") { logs.show(status, pendingLogs); pendingLogs = null; }
  if (view === "activity") showActivity(status).catch(() => {});
  if (view === "backups") showBackups(status).catch(() => {});
  if (view === "overview") render(status, goLogs);
  if (view === "scripts") scripts.show(status);
  if (view === "net") net.show(status);
  if (view === "vpn") vpn.show(false, status);
  if (view === "alerts") alerts.show(status);
  if (view === "addons") addons.show(status);
  if (view === "maint") maint.show(status).catch(() => {});
}

// Phones: the rail is a drawer, opened from the menu button and closed by its X, the
// backdrop, Escape, or picking a page.
function navOpen(open) {
  const nav = $("#nav");
  if (nav.classList.contains("open") === open) return;
  if (open) fitViewport();   // fresh numbers: a stale or zero height would open it 0px tall
  nav.classList.toggle("open", open);
  $("#nav-scrim").hidden = !open;
  $("#nav-open").setAttribute("aria-expanded", String(open));
  document.documentElement.style.overflow = open ? "hidden" : "";
  (open ? $("#nav-x") : $("#nav-open")).focus();
}

function initNav() {
  $("#nav-open").addEventListener("click", () => navOpen(true));
  $("#nav-x").addEventListener("click", () => navOpen(false));
  $("#nav-scrim").addEventListener("click", () => navOpen(false));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") navOpen(false); });
  $("#nav").addEventListener("click", (e) => { if (e.target.closest("a")) navOpen(false); });
  // Edit menu, at the rail's foot: the menu closes (on phones) and Edit's drawer opens on the rail's pages
  $("#rail-edit").addEventListener("click", () => { navOpen(false); openLayout("rail"); });
  window.matchMedia("(max-width: 720px)").addEventListener("change", () => navOpen(false));

  // Desktop: the rail shows icons only, so each one names itself beside the rail on hover or focus.
  // Drawn outside the rail, which scrolls on short windows and would clip it.
  const tip = $("#tip");
  const show = (e) => {
    const el = e.target.closest("[data-tip]");
    if (!el || window.innerWidth <= 720) return;
    const r = el.getBoundingClientRect();
    tip.textContent = el.dataset.tip;
    tip.style.left = `${$("#nav").getBoundingClientRect().right + 8}px`;
    tip.style.top = `${r.top + r.height / 2}px`;
    tip.hidden = false;
  };
  const hide = () => { tip.hidden = true; };
  const nav = $("#nav");
  nav.addEventListener("mouseover", show);
  // Focus shows it only from the keyboard: a clicked icon keeps focus, and coming back to the
  // page focuses it again, which left its name showing with the mouse elsewhere
  nav.addEventListener("focusin", (e) => { if (e.target.matches(":focus-visible")) show(e); });
  window.addEventListener("blur", hide);
  nav.addEventListener("mouseleave", hide);
  nav.addEventListener("focusout", hide);
  nav.addEventListener("scroll", hide);
  nav.addEventListener("click", hide);
}

function goLogs(container) { pendingLogs = container; location.hash = "#logs"; }

async function tick(first) {
  clearTimeout(timer);
  try {
    // boot() passes the first reading, asked for alongside /api/me; event listeners pass an Event
    // A tab in the background still checks in, but says so: the server then stops asking
    // Docker for every container's figures, which nobody can see from there
    status = await (first instanceof Promise ? first : api(statusUrl()));
    // Back after the panel restarted (a maintenance job restarts Docker): reload the page shown
    if (!$("#offline").hidden) { $("#offline").hidden = true; enter(); }
    document.title = `${status.headline} - Easy AIOStreams`;
    record(status);
    scripts.checkScripts(status);     // the "Script updates" pill at the top
    if (view === "overview") render(status, goLogs);
    // The VPN page appears once the VPN has been set up (on or off), never before
    const vpnNow = status.vpn === "on" || status.vpn === "off";
    if (vpnNow !== vpnSetUp) {
      vpnSetUp = vpnNow;
      $("#tab-vpn").hidden = !vpnSetUp;
      if (location.hash.slice(1) === "vpn" || view === "vpn") route();   // opened at #vpn, or the VPN was removed
    }
    const addonsNow = status.services.some((s) => s.addon) || status.vpn === "on" || status.vpn === "off"
      || !!(status.watchdog && status.watchdog.configured);
    if (addonsNow !== addonsIn) {
      addonsIn = addonsNow;
      $("#tab-addons").hidden = !addonsIn;
      if (location.hash.slice(1) === "addons" || view === "addons") route();
    }
    const alertsNow = !!(status.watchdog && status.watchdog.configured);
    if (alertsNow !== alertsSetUp) {
      alertsSetUp = alertsNow;
      $("#tab-alerts").hidden = !alertsSetUp;
      if (location.hash.slice(1) === "alerts" || view === "alerts") route();
    }

    // an action just finished while the output panel was closed: say so
    if (lastBusy && !status.busy) {
      if (currentJobId() !== lastBusy && !quietJobs.has(lastBusy)) {
        try {
          const j = await api(`/api/jobs/${lastBusy}`);
          toast(j.code === 0 ? j.done : `${j.label} failed. Open Activity to see why.`, j.code !== 0);
        } catch (_) {}
      }
    }
    // Also when a quick job was over before any look saw it running
    if ((lastBusy || jobStarted) && !status.busy) {
      if (view === "activity") showActivity(status).catch(() => {});
      if (view === "backups") showBackups(status).catch(() => {});
      if (view === "vpn") vpn.show(true, status);     // a VPN switch just finished: check again
      if (view === "alerts") alerts.show(status);
      // These two watch for a job ending by themselves, so only a quick one needs this
      if (!lastBusy && view === "addons") addons.show(status);
      if (!lastBusy && view === "maint") maint.show(status, true).catch(() => {});
    }
    jobStarted = false;
    if (view === "alerts") alerts.setStatus(status);
    if (view === "net") net.setStatus(status);
    if (view === "vpn") vpn.setStatus(status);
    if (view === "maint") maint.setStatus(status);
    if (view === "addons") addons.setStatus(status);
    lastBusy = status.busy;
  } catch (e) {
    if (e.message !== "signed out" && !leaving) $("#offline").hidden = false;
  }
  // Back on a page with the containers' figures and their CPU isn't in yet (the server takes its
  // second reading a second after the first): ask again sooner rather than wait 3s
  const waiting = !document.hidden && FIGURES.has(view) && !!status
    && status.services.some((s) => s.state === "running" && s.cpu == null);
  // Twice at most, so a container that never gives one can't keep it asking every 1.5s. Not a
  // toggle: coming back to a page can bring two checks at once, which would switch it off again.
  if (!waiting) quickTries = 0;
  const quick = waiting && quickTries++ < 2;
  timer = setTimeout(tick, document.hidden ? 15000 : (status && status.busy) || quick ? 1500 : 3000);
}

// Reloading or leaving cancels the status request in flight, which reads as the server being out of
// reach for a split second before the page goes. Hold the badge back only from then, and for 3s at
// most, in case the page stays after all; a real outage shows on the next check as before.
let leaving = false;
window.addEventListener("beforeunload", () => {
  leaving = true;
  setTimeout(() => { leaving = false; }, 3000);
});
window.addEventListener("pageshow", () => { leaving = false; });

async function boot() {
  const firstStatus = api(statusUrl());
  firstStatus.catch(() => {});     // tick() reports a failure; this only stops an unhandled rejection
  const me = await api("/api/me");
  // One login, so the name isn't shown; it's on Sign out's tooltip.
  $("#logout").dataset.tip = `Sign out (${me.user})`;
  scripts.versionChip(me.version);
  scripts.loadPanelVersion(false);      // the header chip turns amber when there's an update
  $("#demo").hidden = !me.demo;
  logs.init();
  initNav();
  // Asked first: it sits at the rail's foot, easy to hit by mistake
  $("#logout").addEventListener("click", async () => {
    if (!await ask({ title: "Sign out?", body: "You'll need your password to sign back in.", confirmLabel: "Sign out" })) return;
    await api("/api/logout", { method: "POST" }).catch(() => {});
    location.href = "/login";
  });
  window.addEventListener("hashchange", () => {
    const was = view;
    route();
    // Onto a page with the containers' figures: ask now, so they start coming without waiting a turn
    if (!FIGURES.has(was) && FIGURES.has(view)) tick();
  });
  window.addEventListener("job-started", (e) => { if (e.detail && e.detail.quiet) quietJobs.add(e.detail.quiet); jobStarted = true; tick(); });
  window.addEventListener("job-finished", tick);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(); });
  window.addEventListener("resize", () => { if (status && view === "overview") { /* trunk position */ render(status, goLogs); } });
  route();
  await tick(firstStatus);
  enter();
}
boot();
