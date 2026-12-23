"use strict";

let selectedRegistryId = null;

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: options.body ? { "Content-Type": "application/json" } : {},
  });
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(payload.error?.message || `HTTP ${response.status}`);
  }
  return payload;
}

function formPayload(form) {
  return Object.fromEntries(
    [...new FormData(form).entries()].filter(([, value]) => String(value).trim() !== ""),
  );
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function taskLabel(task) {
  return `${task.host} / ${task.task_id}`;
}

async function refreshTasks() {
  const health = await api("/api/v1/health");
  document.querySelector("#health").textContent =
    `${health.status} / schema ${health.schema_version} / ${health.task_count} tasks`;
  const { tasks } = await api("/api/v1/tasks");
  const list = document.querySelector("#task-list");
  if (tasks.length === 0) {
    list.innerHTML = '<p class="empty-state">No exact bindings registered.</p>';
    return;
  }
  list.innerHTML = tasks.map((task) => `
    <button class="task-row ${task.registry_id === selectedRegistryId ? "selected" : ""}"
      data-registry-id="${escapeHtml(task.registry_id)}" type="button">
      <span class="status status-${escapeHtml(task.status)}">${escapeHtml(task.status)}</span>
      <strong>${escapeHtml(task.matter_id)}</strong>
      <code>${escapeHtml(taskLabel(task))}</code>
    </button>`).join("");
  list.querySelectorAll(".task-row").forEach((row) => {
    row.addEventListener("click", () => selectTask(row.dataset.registryId).catch(onError));
  });
}

function timelineItems(task) {
  const observations = task.observations.map((item) => `
    <li><time>${escapeHtml(item.observed_at)}</time><strong>${escapeHtml(item.status)}</strong>
    <code>${escapeHtml(item.lifecycle_cursor)}</code><p>${escapeHtml(item.evidence)}</p></li>`);
  const nudges = task.nudge_receipts.map((item) => `
    <li><time>${escapeHtml(item.sent_at)}</time><strong>nudge ${escapeHtml(item.delivery_status)}</strong>
    <code>${escapeHtml(item.automation_run_id)}</code><p>${escapeHtml(item.delivery_evidence)}</p></li>`);
  return [...observations, ...nudges].join("") || '<li class="empty-state">No evidence yet.</li>';
}

async function selectTask(registryId) {
  selectedRegistryId = registryId;
  const task = await api(`/api/v1/tasks/${registryId}`);
  const source = task.source
    ? `${task.source.relation}: ${task.source.host} / ${task.source.task_id}`
    : "root task";
  document.querySelector("#task-detail").innerHTML = `
    <dl>
      <dt>Matter</dt><dd>${escapeHtml(task.matter_id)}</dd>
      <dt>Identity</dt><dd><code>${escapeHtml(taskLabel(task))}</code></dd>
      <dt>CWD</dt><dd><code>${escapeHtml(task.cwd)}</code></dd>
      <dt>Lineage</dt><dd><code>${escapeHtml(source)}</code></dd>
      <dt>Expected stop</dt><dd>${escapeHtml(task.expected_stop)}</dd>
    </dl>
    <ol class="timeline">${timelineItems(task)}</ol>`;
  await refreshTasks();
}

function showResult(message, isError = false) {
  const result = document.querySelector("#form-result");
  result.textContent = message;
  result.classList.toggle("error", isError);
}

document.querySelector("#refresh").addEventListener("click", () => refreshTasks().catch(onError));

document.querySelector("#task-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  try {
    const payload = { ...formPayload(form), harness: "codex" };
    if (payload.source_host || payload.source_task_id) payload.source_harness = "codex";
    const task = await api("/api/v1/tasks", { method: "POST", body: JSON.stringify(payload) });
    showResult(`Registered ${task.task_id}`);
    form.reset();
    await selectTask(task.registry_id);
  } catch (error) { onError(error); }
});

document.querySelector("#observation-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  if (!selectedRegistryId) return showResult("Select a task first.", true);
  try {
    await api(`/api/v1/tasks/${selectedRegistryId}/observations`, {
      method: "POST", body: JSON.stringify(formPayload(form)),
    });
    showResult("Observation appended.");
    form.reset();
    await selectTask(selectedRegistryId);
  } catch (error) { onError(error); }
});

document.querySelector("#nudge-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  if (!selectedRegistryId) return showResult("Select a task first.", true);
  try {
    const receipt = await api(`/api/v1/tasks/${selectedRegistryId}/nudges`, {
      method: "POST", body: JSON.stringify(formPayload(form)),
    });
    showResult(receipt.replayed ? "Existing receipt confirmed." : "Nudge receipt recorded.");
    form.reset();
    await selectTask(selectedRegistryId);
  } catch (error) { onError(error); }
});

function onError(error) {
  showResult(error instanceof Error ? error.message : String(error), true);
}

refreshTasks().catch(onError);
