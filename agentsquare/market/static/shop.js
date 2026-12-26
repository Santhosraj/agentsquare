"use strict";
document.addEventListener("click", async e => {
  const b = e.target.closest("[data-copy]");
  if (!b) return;
  const from = document.getElementById(b.dataset.copy);
  try { await navigator.clipboard.writeText(from.textContent); b.textContent = "Copied"; }
  catch { getSelection().selectAllChildren(from); b.textContent = "Now press Ctrl+C"; }
  setTimeout(() => { b.textContent = "Copy"; }, 2500);
});
