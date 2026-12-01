"use strict";

const runStatuses = {
  queued: "В очереди", running: "Выполняется", completed: "Завершён",
  partial: "Завершён частично", failed: "Ошибка",
};
const sources = { new_releases: "Metacritic / New Releases", see_all: "Metacritic / See All" };
const processes = { critics: "Анализ отзывов критиков", players: "Анализ отзывов игроков", video: "Поиск и обработка видео" };
const queueStatuses = ["queued", "completed", "empty", "deferred", "awaiting_transcript", "failed"];
const setText = (selector, value) => { document.querySelector(selector).textContent = value; };
const timestamp = (value) => new Date(value).toLocaleString("ru-RU", { timeZoneName: "short" });

function insertRow(body, values) {
  const row = body.insertRow();
  for (const value of values) row.insertCell().textContent = value;
  return row;
}

function activityText(activity) {
  const [kind, slug] = activity.split(": ", 2);
  if (processes[kind] && slug) return processes[kind] + " · " + slug;
  if (activity.startsWith("Обход #")) return activity.replace("Обход", "Импорт");
  return activity;
}

const stream = new EventSource("/api/events");
stream.onopen = () => setText("#stream-state", "Обновления подключены");
stream.onerror = () => setText("#stream-state", "Соединение прервано. Выполняется переподключение.");
stream.onmessage = ({ data }) => {
  const snapshot = JSON.parse(data);
  const workers = document.querySelector("#workers");
  workers.replaceChildren();
  if (!snapshot.workers.length) {
    workers.append(Object.assign(document.createElement("li"), { textContent: "Данных о состоянии компонентов пока нет." }));
  }
  for (const worker of snapshot.workers) {
    const item = document.createElement("li");
    const header = document.createElement("strong");
    header.textContent = worker.name + (worker.online ? " — работает" : " — нет свежего сигнала");
    const details = document.createElement("span");
    details.textContent = activityText(worker.activity) + " · Последний сигнал " + timestamp(worker.heartbeat);
    item.append(header, details);
    workers.append(item);
  }

  const enrichment = document.querySelector("#enrichment");
  enrichment.replaceChildren();
  for (const [kind, name] of Object.entries(processes)) {
    const counts = snapshot.enrichment_by_kind[kind] ?? {};
    insertRow(enrichment, [name, ...queueStatuses.map((status) => counts[status] ?? 0)]);
  }
  const holds = document.querySelector("#holds");
  holds.replaceChildren();
  document.querySelector("#holds-wrap").hidden = !snapshot.enrichment_holds.length;
  for (const hold of snapshot.enrichment_holds) {
    const reason = hold.reason || (hold.status === "awaiting_transcript" ? "Ожидается результат распознавания речи" : "Временная задержка обработки");
    insertRow(holds, [processes[hold.kind] ?? hold.kind, reason, hold.count, timestamp(hold.retry_at)]);
  }
  const runs = document.querySelector("#runs");
  runs.replaceChildren();
  if (!snapshot.runs.length) insertRow(runs, ["Пока нет запусков."]).cells[0].colSpan = 8;
  for (const run of snapshot.runs) {
    const error = run.error === "Metacritic connection failed"
      ? "Сетевая ошибка при соединении с Metacritic." : run.error;
    const comment = [
      error,
      run.attempts ? "Неудачных попыток: " + run.attempts : null,
      run.retry_at ? "Следующая попытка " + timestamp(run.retry_at) : null,
    ].filter(Boolean).join(" ");
    insertRow(runs, [
      "#" + run.id + (run.trigger === "manual" ? " · по команде оператора" : " · по расписанию"),
      timestamp(run.time), sources[run.source] ?? "—", runStatuses[run.status] ?? run.status,
      run.counts.queued ?? 0, run.counts.saved ?? 0, run.counts.failed ?? 0, comment || "—",
    ]);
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
        headers: { "X-Operator-Token": new FormData(form).get("token") },
        credentials: "same-origin",
      });
      const result = await response.json();
      setText("#run-result", response.ok
        ? (result.created ? "Импорт #" + result.run_id + " поставлен в очередь."
          : "Импорт #" + result.run_id + " уже в очереди или выполняется.")
        : result.detail ?? "Не удалось запустить импорт.");
    } catch {
      setText("#run-result", "Не удалось запустить импорт. Проверьте соединение.");
    } finally {
      button.disabled = false;
    }
  });
}
