const byId = id => document.getElementById(id);
const dialog = byId("dialog");
const nameInput = byId("name");
const notice = byId("notice");
const scheduleForm = byId("schedule");
const dates = new Intl.DateTimeFormat("ru", {dateStyle: "medium", timeStyle: "short"});
const sizes = new Intl.NumberFormat("ru", {maximumFractionDigits: 1});

let busy = false;
let current;
let scheduleDirty = false;
let confirmation;

async function request(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Factorio-Panel": "1"},
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

function show(message, error = false) {
  notice.textContent = message;
  notice.dataset.error = error;
  notice.hidden = false;
}

function size(bytes) {
  if (bytes >= 1048576) return sizes.format(bytes / 1048576) + " МБ";
  return sizes.format(bytes / 1024) + " КБ";
}

function element(tag, text, className) {
  const result = document.createElement(tag);
  result.textContent = text;
  if (className) result.className = className;
  return result;
}

function renderFiles(id, files, kind, active) {
  const list = byId(id);
  const signature = JSON.stringify([files, active]);
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  list.replaceChildren();
  if (!files.length) {
    list.append(element("li", kind === "world" ? "Миров пока нет" : "Чекпоинтов пока нет", "empty"));
    return;
  }
  for (const file of files) {
    const row = document.createElement("li");
    const details = element("div", "", "file-info");
    const metadata = element("div", "", "file-meta");
    const isActive = kind === "world" && file.name === active;
    details.append(element("span", file.name.replace(/^\.auto-/, "auto-"), "filename"), metadata);
    metadata.append(element("time", dates.format(file.modified * 1000)), element("span", size(file.bytes)));
    if (isActive) metadata.append(element("span", "Активный", "active"));
    else if (file.automatic) metadata.append(element("span", "Автобэкап"));
    else if (kind === "world" && file.name.startsWith("_autosave")) metadata.append(element("span", "Автосейв игры"));
    const actions = element("div", "", "file-actions");
    const download = element("a", "Скачать", "download");
    download.href = "/api/download?" + new URLSearchParams({kind, name: file.name});
    download.setAttribute("aria-label", "Скачать " + file.name);
    actions.append(download);
    if (!isActive) {
      const button = element("button", kind === "world" ? "Загрузить" : "Восстановить", "outline");
      button.type = "button";
      button.addEventListener("click", () => openDialog("switch", {kind, name: file.name}));
      actions.append(button);
    }
    row.append(details, actions);
    list.append(row);
  }
}

function syncControls() {
  byId("checkpoint").disabled = busy || !current?.online;
  byId("create").disabled = busy || !current;
  byId("enabled").disabled = busy || !current;
  byId("interval").disabled = busy || !byId("enabled").checked;
  byId("keep").disabled = busy || !byId("enabled").checked;
  scheduleForm.querySelector("button").disabled = busy || !current;
  document.querySelectorAll(".file-actions button").forEach(button => { button.disabled = busy; });
}

function render(state) {
  current = state;
  byId("active").textContent = state.active || "—";
  byId("health").textContent = state.online ? "Сервер запущен" : "Сервер остановлен";
  byId("health").dataset.online = state.online;
  if (state.error) show(state.error, true);
  renderFiles("worlds", state.worlds, "world", state.online ? state.active : null);
  renderFiles("backups", state.backups, "backup");
  if (!scheduleDirty) {
    byId("enabled").checked = state.interval > 0;
    byId("interval").value = state.interval || 60;
    byId("keep").value = state.keep;
  }
  syncControls();
}

async function change(action, body) {
  if (busy) return;
  busy = true;
  syncControls();
  show(action === "switch" ? "Сохраняем текущий мир и запускаем выбранный…" : "Выполняется…");
  try {
    const result = await request("/api/" + action, body);
    if (action === "schedule") scheduleDirty = false;
    render(result.state);
    show(result.message);
  } catch (error) {
    show(error.message, true);
  } finally {
    busy = false;
    syncControls();
  }
}

function openDialog(action, target) {
  confirmation = {action, target};
  const switching = action === "switch";
  const labels = {
    checkpoint: "Сделать чекпоинт",
    create: "Создать мир",
    switch: target?.kind === "backup" ? "Восстановить чекпоинт" : "Загрузить мир",
  };
  byId("dialog-title").textContent = labels[action];
  byId("confirm").textContent = labels[action];
  byId("dialog-detail").textContent = switching
    ? target.name + " · Текущий мир сохранится. Подключённые игроки будут отключены."
    : "Используй латинские буквы, цифры, дефис или подчёркивание.";
  nameInput.hidden = switching;
  nameInput.required = !switching;
  byId("name-label").hidden = switching;
  nameInput.value = action === "checkpoint"
    ? "checkpoint-" + new Date().toISOString().slice(0, 19).replace("T", "-").replaceAll(":", "")
    : "";
  dialog.showModal();
  if (!switching) { nameInput.focus(); nameInput.select(); }
}

byId("checkpoint").addEventListener("click", () => openDialog("checkpoint"));
byId("create").addEventListener("click", () => openDialog("create"));
byId("dialog-form").addEventListener("submit", event => {
  if (event.submitter?.value === "cancel") return;
  event.preventDefault();
  dialog.close();
  change(confirmation.action, confirmation.target || {name: nameInput.value});
});
scheduleForm.addEventListener("input", () => {
  scheduleDirty = true;
  syncControls();
});
scheduleForm.addEventListener("submit", event => {
  event.preventDefault();
  change("schedule", {interval: byId("enabled").checked ? Number(byId("interval").value) : 0,
    keep: Number(byId("keep").value)});
});

async function refresh() {
  if (!busy) {
    try {
      const result = await request("/api/state");
      if (!busy) render(result);
    } catch (error) {
      if (!busy) show(error.message, true);
    }
  }
  setTimeout(refresh, 5000);
}
syncControls();
refresh();
