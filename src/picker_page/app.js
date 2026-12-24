"use strict";
const token = location.hash.slice(1);
document.getElementById("close").addEventListener("click", async () => {
  const response = await fetch("/api/close", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Picker-Token": token },
    body: "{}",
  });
  document.getElementById("message").textContent = response.ok
    ? "Picker closed. You can close this tab."
    : "Could not close the picker.";
});
