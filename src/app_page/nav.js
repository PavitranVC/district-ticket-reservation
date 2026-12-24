"use strict";
// Shared top bar, token and API helper for every app screen. Text only goes in through textContent.

const Shell = (() => {
  const first = location.hash.slice(1).split("&")[0];
  if (first) {
    sessionStorage.setItem("pickerToken", first);
    history.replaceState(null, "", location.pathname + location.search);
  }
  const token = sessionStorage.getItem("pickerToken") || "";
  const STATES = {
    running: "Tracker is running", stopping: "Tracker is stopping\u2026",
    stopped: "Tracker is stopped", elsewhere: "Running in another window",
  };
  const PAGES = [["/", "Home"], ["/shows", "Choose shows"], ["/history", "Seat history"],
    ["/connections", "Connections"]];
  let state = "";
  let leaving = false;
  let background = false;

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(props)) {
      if (name === "text") node.textContent = value;
      else if (name === "cls") node.className = value;
      else if (name === "click") node.addEventListener("click", value);
      else node.setAttribute(name, value);
    }
    node.append(...children);
    return node;
  }

  async function api(path, body) {
    const options = { headers: { "X-Picker-Token": token } };
    if (body !== undefined) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    try {
      const response = await fetch(path, options);
      return { status: response.status, data: await response.json() };
    } catch {
      return { status: 0, data: { error: "The app is not answering. Close this window and open the app again." } };
    }
  }

  const pill = el("span", { id: "tracker-pill", role: "status" });
  const nav = el("nav", { id: "app-nav", "aria-label": "App" },
    ...PAGES.map(([href, text]) => {
      const link = el("a", { href, text });
      if (location.pathname === href) link.setAttribute("aria-current", "page");
      return link;
    }), pill);

  function setState(next) {
    state = next;
    pill.dataset.state = next;
    if (pill.textContent !== (STATES[next] || next)) pill.textContent = STATES[next] || next;
  }

  function lost(text) {
    pill.dataset.state = "lost";
    pill.textContent = text;
  }

  async function poll() {
    const r = await api("/api/tracker");
    if (r.status === 200) {
      background = r.data.background;
      setState(r.data.state);
    }
    else lost(r.status === 401 ? "No access. Open the app again." : "The app is not answering");
    setTimeout(poll, 3000);
  }

  function go(url) {
    leaving = true;
    location.assign(url);
    setTimeout(() => { leaving = false; }, 1000);
  }

  document.body.prepend(nav);
  document.addEventListener("click", (event) => {
    const link = event.target.closest && event.target.closest("a[href]");
    if (!link || event.ctrlKey || event.shiftKey || event.metaKey) return;
    event.preventDefault();
    go(link.getAttribute("href"));
  });
  window.addEventListener("beforeunload", (event) => {
    if (leaving || background || state !== "running") return;
    event.preventDefault(); // without a tray icon, closing the window stops the tracker
    event.returnValue = "";
  });
  const close = document.getElementById("close");
  if (close) close.hidden = true; // the picker's own Close would end the whole app
  poll();
  return { api, el, go, setState };
})();
