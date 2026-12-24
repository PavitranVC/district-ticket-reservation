"use strict";

(async () => {
  const runId = new URLSearchParams(location.search).get("run_id");
  const r = await Shell.api("/api/history", runId ? { run_id: runId } : {});
  const notice = document.getElementById("notice");
  if (r.status !== 200) {
    notice.textContent = r.data.error;
    return;
  }
  notice.hidden = true;
  const frame = document.getElementById("report");
  frame.hidden = false;
  frame.src = r.data.url;
})();
