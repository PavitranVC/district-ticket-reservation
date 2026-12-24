"use strict";

(() => {
  const { api, el } = Shell;
  const $ = (id) => document.getElementById(id);
  const LINK = { connected: "Phone control is on", reconnecting: "Connecting\u2026", not_paired: "Not paired", off: "Off" };
  const EXTENSION = { on: "Open, booking helper loaded", loading: "Opening\u2026", failed: "Open, but the booking helper did not load", off: "Closed" };
  let timer = null;
  let qrTimer = null;
  let built = false;

  function notice(text, bad) {
    $("notice").hidden = !text;
    $("notice").textContent = text || "";
    $("notice").className = bad ? "note warn" : "note";
    if (text) $("notice").scrollIntoView({ block: "nearest" });
  }

  async function act(button, path, body, done) {
    button.disabled = true;
    const r = await api(path, body);
    button.disabled = false;
    notice(r.status === 200 ? done : r.data.error, r.status !== 200);
    await load();
    return r.status === 200 ? r.data : null;
  }

  function channelCard(channel) {
    const on = el("input", { type: "checkbox", id: "on-" + channel.id });
    on.checked = channel.enabled;
    const inputs = channel.fields.map((f) => {
      const input = el("input", { type: f.secret ? "password" : "text", name: f.name, autocomplete: "off", spellcheck: "false" });
      input.placeholder = f.filled ? "Saved. Type to replace" : "Not set";
      return [f, input];
    });
    const save = el("button", { type: "submit", text: "Save" });
    const test = el("button", { type: "button", text: "Test", "aria-label": "Test " + channel.label });
    const form = el("form", { cls: "card channel", id: "ch-" + channel.id },
      el("label", { cls: "check" }, on, el("strong", { text: channel.label })),
      ...inputs.map(([f, input]) => el("label", {}, el("span", { text: f.label }), input)),
      el("div", { cls: "row" }, save, test));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const fields = Object.fromEntries(inputs.map(([f, input]) => [f.name, input.value]));
      const saved = await act(save, "/api/alerts", { channel: channel.id, enabled: on.checked, fields },
        channel.label + " saved. A running tracker uses it after its next start.");
      if (!saved) return;
      for (const [, input] of inputs) {
        if (input.value) input.placeholder = "Saved. Type to replace";
        input.value = "";
      }
    });
    test.addEventListener("click", () => act(test, "/api/alerts/test", { channel: channel.id }, "Test sent to " + channel.label + "."));
    return form;
  }

  function hideQr() {
    clearTimeout(qrTimer);
    DistrictQrCode.clearCanvas($("qr"));
    $("qr-box").hidden = true;
  }

  async function showQr() {
    hideQr();
    const paired = $("phone-state").dataset.paired === "yes";
    if (!paired && !window.confirm("Create a new pairing for this PC and phone?")) return;
    const data = await act($("qr-show"), "/api/pairing", { create: !paired }, "");
    if (!data) return;
    $("qr-box").hidden = false;
    DistrictQrCode.renderToCanvas($("qr"), data.qr, { moduleSize: 5 });
    qrTimer = setTimeout(hideQr, 30000);
  }

  async function load() {
    clearTimeout(timer);
    const r = await api("/api/connections");
    $("page").hidden = false;
    timer = setTimeout(load, 4000);
    if (r.status !== 200) return notice(r.data.error, true);
    const { phone, bridge, district, channels, options } = r.data;
    $("phone-state").dataset.paired = phone.paired ? "yes" : "no";
    $("phone-state").textContent = phone.paired ? (LINK[phone.link] || "Paired") + " \u00B7 " + phone.mark : "Not paired";
    $("qr-show").textContent = phone.paired ? "Show pairing code" : "Pair a phone";
    $("phone-test").disabled = !phone.paired;
    $("district-state").textContent = EXTENSION[district.open ? district.extension : "off"] || "";
    $("bridge-state").textContent = !bridge.installed ? "Not installed" : bridge.connected ? "Connected"
      : bridge.running ? "Waiting to be linked" : "Off";
    $("bridge-toggle").textContent = bridge.ours ? "Stop" : "Start";
    $("bridge-toggle").disabled = !bridge.installed || (bridge.running && !bridge.ours);
    $("bridge-qr").hidden = $("bridge-help").hidden = !bridge.qr;
    $("bridge-qr").textContent = bridge.qr;
    if (document.activeElement !== $("block-images")) $("block-images").checked = options.block_images;
    if (!built) {
      built = true; // built once, so typing is never interrupted
      $("channels").replaceChildren(...channels.map(channelCard));
    }
  }

  $("qr-show").addEventListener("click", showQr);
  $("phone-test").addEventListener("click", (e) => act(e.target, "/api/alerts/test", { channel: "phone" }, "Test sent to the phone."));
  $("district-open").addEventListener("click", (e) => act(e.target, "/api/district", {}, "District is opening in its own window."));
  $("ublock-open").addEventListener("click", (e) => act(e.target, "/api/district", { ublock: true },
    "Mozilla's uBlock Origin page is opening. Press Add to Firefox there. You only need to do this once."));
  $("bridge-toggle").addEventListener("click", (e) => act(e.target, "/api/bridge", { action: e.target.textContent === "Stop" ? "stop" : "start" }, ""));
  $("block-images").addEventListener("change", (e) => act(e.target, "/api/options", { block_images: e.target.checked },
    "Saved. It is used the next time tracking starts."));
  window.addEventListener("pagehide", hideQr);
  load();
})();
