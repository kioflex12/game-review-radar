"use strict";

const form = document.querySelector("#catalog-filters");
const results = document.querySelector("#catalog-results");
const status = document.querySelector("#catalog-status");
const search = form.elements.namedItem("q");
let activeRequest;
let debounce;

function scheduleUpdate(delay = 0) {
  clearTimeout(debounce);
  activeRequest?.abort();
  debounce = setTimeout(updateCatalog, delay);
}

async function updateCatalog() {
  const request = new AbortController();
  activeRequest = request;
  const query = new URLSearchParams(new FormData(form));
  query.set("q", query.get("q").trim());
  if (!query.get("q")) query.delete("q");
  if (!query.get("platform")) query.delete("platform");
  if (query.get("sort") === "metascore_desc") query.delete("sort");
  const suffix = query.size ? "?" + query.toString() : "";
  results.setAttribute("aria-busy", "true");
  status.textContent = "Обновление результатов…";
  status.hidden = false;
  try {
    const response = await fetch("/catalog/results" + suffix, { signal: request.signal });
    if (!response.ok) throw new Error("Catalog request failed");
    const html = await response.text();
    if (request.signal.aborted) return;
    results.innerHTML = html;
    history.replaceState(null, "", "/" + suffix);
    status.hidden = true;
  } catch (error) {
    if (request.signal.aborted) return;
    status.textContent = "Не удалось обновить результаты. Повторите поиск.";
  } finally {
    if (activeRequest === request) results.removeAttribute("aria-busy");
  }
}

search.addEventListener("input", (event) => {
  if (!event.isComposing) scheduleUpdate(250);
});
search.addEventListener("compositionend", () => scheduleUpdate(250));
form.querySelectorAll("select").forEach((select) => {
  select.addEventListener("change", () => scheduleUpdate());
});
form.addEventListener("submit", (event) => {
  event.preventDefault();
  scheduleUpdate();
});
document.querySelector("#catalog-reset").addEventListener("click", (event) => {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  search.value = "";
  form.elements.namedItem("platform").value = "";
  form.elements.namedItem("sort").value = "metascore_desc";
  search.focus();
  scheduleUpdate();
});
