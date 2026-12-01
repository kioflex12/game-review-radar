"use strict";

const statusNames = {
  queued: "В очереди", running: "Обработка", completed: "Завершён",
  partial: "Завершён с замечаниями", failed: "Ошибка", deferred: "Отложено",
  empty: "Нет данных", awaiting_transcript: "Ожидает расшифровку",
};
const streamState = document.querySelector("#stream-state");
const stream = new EventSource("/api/events");
const setText = (selector, value) => { document.querySelector(selector).textContent = value; };

stream.onopen = () => { streamState.textContent = "Обновления подключены"; };
stream.onerror = () => { streamState.textContent = "Связь прервалась. Переподключение…"; };
stream.onmessage = ({ data }) => {
  const snapshot = JSON.parse(data);
  const workers = snapshot.workers;
  setText("#worker-state", workers.length ? workers.map((worker) =>
    worker.name + ": " + (worker.online ? "на связи" : "нет сигнала")).join(" · ") : "Нет сигнала");
  setText("#worker-activity", workers.length ? workers.map((worker) => worker.activity).join(" · ")
    : "Воркеры ещё не отправили статус.");
  const enrichment = document.querySelector("#enrichment");
  enrichment.replaceChildren();
  for (const [status, count] of Object.entries(snapshot.enrichment)) {
    const item = document.createElement("li");
    item.textContent = (statusNames[status] ?? status) + ": " + count;
    enrichment.append(item);
  }
  const body = document.querySelector("#runs");
  body.replaceChildren();
  if (!snapshot.runs.length) {
    const cell = body.insertRow().insertCell();
    cell.colSpan = 7;
    cell.textContent = "Пока нет запусков.";
  }
  for (const run of snapshot.runs) {
    const row = body.insertRow();
    const counts = run.counts;
    const values = [
      "#" + run.id,
      new Date(run.time).toLocaleString("ru-RU"),
      statusNames[run.status] ?? run.status,
      counts.queued ?? 0,
      counts.saved ?? 0,
      counts.failed ?? 0,
      run.error ?? "—",
    ];
    for (const value of values) row.insertCell().textContent = value;
  }
};

const form = document.querySelector("#run-form");
if (form) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector("button");
    button.disabled = true;
    try {
      const response = await fetch("/api/runs", {
        method: "POST",
        headers: {"X-Operator-Token": new FormData(form).get("token")},
        credentials: "same-origin",
      });
      const result = await response.json();
      setText("#run-result", response.ok
        ? (result.created ? "Обход #" + result.run_id + " поставлен в очередь."
          : "Обход #" + result.run_id + " уже в очереди или выполняется.")
        : result.detail ?? "Запуск не удался.");
    } catch {
      setText("#run-result", "Запуск не удался. Проверьте соединение.");
    } finally {
      button.disabled = false;
    }
  });
}
