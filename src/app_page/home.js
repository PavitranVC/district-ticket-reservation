"use strict";

(() => {
  const { api, el, go, setState } = Shell;
  const $ = (id) => document.getElementById(id);
  const HEALTH = { SCANNING: "Scanning", INTERRUPTED: "Waiting for the next check", BLOCKED: "Paused after a District block" };
  let data = null;
  let busy = false;
  let timer = null;
  let seq = 0;
  const sigs = {};

  const clock = (ms) => new Date(ms).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  function ago(ms) {
    if (!ms) return "not checked yet";
    const min = Math.max(0, Math.round((Date.now() - ms) / 60000));
    if (min < 90) return "last checked " + min + " min ago";
    return "last checked " + (min < 2880 ? Math.round(min / 60) + " h ago" : clock(ms));
  }

  function notice(text) {
    $("notice").hidden = !text;
    $("notice").textContent = text || "";
  }

  /** Rebuild only when something changed, and keep keyboard focus on the same button. */
  function rebuild(id, value, build) {
    const sig = JSON.stringify(value);
    if (sigs[id] === sig) return;
    sigs[id] = sig;
    const active = document.activeElement;
    const key = active && $(id).contains(active) ? active.dataset.fk : null;
    $(id).replaceChildren(...build());
    const again = key && [...$(id).querySelectorAll("[data-fk]")].find((n) => n.dataset.fk === key);
    if (again) again.focus({ preventScroll: true });
  }

  function button(run, name, text, click, cls = "") {
    const node = el("button", { type: "button", cls, "data-fk": name + run.run_id, text, "aria-label": text + ": " + run.title, click });
    node.disabled = busy;
    return node;
  }

  async function act(path, body, failed) {
    if (busy) return false;
    busy = true;
    notice("");
    render();
    const r = await api(path, body);
    busy = false;
    if (r.status !== 200) notice(failed + " " + r.data.error);
    await load();
    return r.status === 200;
  }

  const runAction = (run, action, failed) => act("/api/run", { run_id: run.run_id, action }, failed);

  function archive(run) {
    if (!window.confirm("Stop tracking \"" + run.title + "\" and move it to the archive? Its seat history is kept, and you can continue it later.")) return;
    runAction(run, "archive", "Not archived.");
  }

  function liveCard(run, running) {
    const paused = run.choice === "PAUSED";
    const status = paused ? "Paused" : running ? HEALTH[run.health] || run.health : "Ready";
    return el("div", { cls: "movie card" },
      el("div", {},
        el("h3", { text: run.title }),
        el("p", { cls: "muted", text: [run.city, status, ago(run.last_scan_ms)].join(" \u00B7 ") })),
      el("div", { cls: "row" },
        button(run, "shows", "Choose shows", () => go("/shows?run_id=" + encodeURIComponent(run.run_id))),
        button(run, "history", "Seat history", () => go("/history?run_id=" + encodeURIComponent(run.run_id))),
        paused
          ? button(run, "resume", "Resume", () => runAction(run, "resume", "Not resumed."))
          : button(run, "pause", "Pause", () => runAction(run, "pause", "Not paused.")),
        button(run, "archive", "Archive", () => archive(run), "danger")));
  }

  function archivedCard(run) {
    return el("div", { cls: "movie card" },
      el("div", {},
        el("h3", { text: run.title }),
        el("p", { cls: "muted", text: [run.city, "last show " + (run.last_show_date || "unknown"),
          run.archived_at_ms ? "archived " + clock(run.archived_at_ms) : ""].filter(Boolean).join(" \u00B7 ") })),
      el("div", { cls: "row" },
        button(run, "history", "Seat history", () => go("/history?run_id=" + encodeURIComponent(run.run_id))),
        button(run, "continue", "Continue", () => runAction(run, "continue", "Not continued."))));
  }

  function stateText(state, exitCode) {
    if (state === "running") return ["Tracking", "Seats are being checked in the background."];
    if (state === "stopping") return ["Stopping\u2026", "Closing Firefox and saving. This can take up to a minute."];
    if (state === "elsewhere") return ["Running in another window", "Stop that tracker window first to control it from here."];
    if (exitCode !== null && ![0, 130].includes(exitCode)) return ["Stopped", "It stopped by itself. The reason is under Activity."];
    return ["Stopped", "No seats are being recorded."];
  }

  function render() {
    if (!data) return;
    const { tracker, plan, loads } = data;
    const running = tracker.state === "running" || tracker.state === "elsewhere";
    const [title, detail] = stateText(tracker.state, tracker.exit_code);
    $("state").textContent = title;
    $("state-detail").textContent = detail + " Plan: " + plan.status + ", " + plan.show_count +
      (plan.show_count === 1 ? " show" : " shows") + ". " + plan.reasons.join(" ");
    $("closing").textContent = tracker.background
      ? "You can close this window. Tracking goes on, and the icon near the clock opens it again."
      : "Closing this window stops the tracker. Minimise it to keep tracking. Your movies stay live either way.";
    const until = data.blocked_until_ms || data.paused_until_ms;
    $("pause-note").hidden = !until;
    $("pause-note").textContent = !until ? "" :
      (data.blocked_until_ms ? "District blocked the tracker. Nothing is loaded until " : "Several pages failed to load. Trying again after ") + clock(until) + ".";
    const toggle = $("toggle");
    toggle.textContent = tracker.state === "running" ? "Stop" : tracker.state === "stopping" ? "Stopping\u2026" : "Start";
    toggle.disabled = busy || ["stopping", "elsewhere"].includes(tracker.state);
    rebuild("mode", data.modes, () => data.modes.map((m) =>
      el("option", { value: m.slug, text: m.name + " (up to " + m.shows + " shows)" })));
    if (document.activeElement !== $("mode") || !busy) $("mode").value = data.mode;
    $("mode").disabled = busy;
    for (const [id, used, cap] of [["seat", loads.seat_reads, loads.seat_cap], ["total", loads.total, loads.total_cap]]) {
      $(id + "-text").textContent = used + " of " + cap + (loads.half_speed ? " (half speed after a block)" : "");
      $(id + "-bar").max = cap;
      $(id + "-bar").value = used;
    }
    $("no-live").hidden = data.live.length > 0;
    const minute = Math.floor(Date.now() / 60000);
    rebuild("live", [data.live, running, busy, minute], () => data.live.map((run) => liveCard(run, running)));
    $("archive-summary").textContent = "Archive (" + data.archived.length + ")";
    rebuild("archived", [data.archived, busy], () => data.archived.map(archivedCard));
    const log = $("log");
    const text = data.log.join("\n") || "Nothing yet.";
    if (log.textContent !== text) {
      const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 8;
      log.textContent = text;
      if (atEnd) log.scrollTop = log.scrollHeight;
    }
  }

  async function load() {
    clearTimeout(timer);
    const mine = ++seq;
    const r = await api("/api/home");
    if (mine !== seq) return;
    $("home").hidden = false;
    if (r.status === 200) {
      data = r.data;
      setState(data.tracker.state);
      render();
    } else {
      notice(r.status === 401 ? "This window no longer has access. Close it and open the app again." : r.data.error);
    }
    timer = setTimeout(load, 3000);
  }

  $("toggle").addEventListener("click", () => {
    const action = data.tracker.state === "running" ? "stop" : "start";
    act("/api/tracker", { action }, action === "start" ? "Not started." : "Not stopped.");
  });
  $("mode").addEventListener("change", async (event) => {
    const running = data.tracker.state === "running";
    if (await act("/api/mode", { mode: event.target.value }, "Mode not changed.") && running) {
      notice("The new mode is used after you stop and start the tracker.");
    }
  });
  load();
})();
