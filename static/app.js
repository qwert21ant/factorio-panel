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

function actionsFor(world, kind, file, active) {
  const actions = element("div", "", "file-actions");
  const download = element("a", "Скачать", "download");
  download.href = "/api/download?" + new URLSearchParams({world, kind, name: file.name});
  download.setAttribute("aria-label", "Скачать " + (kind === "world" ? world + ".zip" : file.name));
  actions.append(download);
  if (kind !== "world" || !active) {
    const button = element("button", kind === "world" ? "Загрузить мир" : "Восстановить", "outline");
    button.type = "button";
    button.addEventListener("click", () => openDialog(kind === "world" ? "switch" : "restore",
      {world, kind, name: file.name}));
    actions.append(button);
  }
  if (kind !== "world") {
    const remove = element("button", "Удалить", "outline danger");
    remove.type = "button";
    remove.setAttribute("aria-label", "Удалить " + file.name);
    remove.addEventListener("click", () => openDialog("delete",
      {world, kind, name: file.name, revision: file.revision}));
    actions.append(remove);
  }
  return actions;
}

function metadataFor(file) {
  const metadata = element("div", "", "file-meta");
  metadata.append(element("time", dates.format(file.modified * 1000)), element("span", size(file.bytes)));
  if (file.automatic) metadata.append(element("span", "Автобэкап"));
  return metadata;
}

function fileSection(title, world, kind, files) {
  const heading = element("h3", title);
  const list = element("ul", "", "files");
  list.setAttribute("aria-label", title + " мира " + world);
  if (!files.length) list.append(element("li", "Пока нет", "empty"));
  for (const file of files) {
    const row = document.createElement("li");
    const details = element("div", "", "file-info");
    details.append(element("span", file.name.replace(/^\.auto-/, "auto-"), "filename"), metadataFor(file));
    row.append(details, actionsFor(world, kind, file));
    list.append(row);
  }
  return [heading, list];
}

function renderWorlds(state) {
  const list = byId("worlds");
  const signature = JSON.stringify([state.worlds, state.active, state.online, state.apiUrl]);
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  const expanded = new Map([...list.children].map(group => [group.dataset.world, group.open]));
  const changedWorld = list.dataset.active !== state.active;
  list.dataset.active = state.active;
  list.replaceChildren();
  const ordered = [...state.worlds].sort((a, b) => Number(b.name === state.active) - Number(a.name === state.active));
  for (const world of ordered) {
    const active = world.name === state.active;
    const group = element("details", "", "world-group");
    group.dataset.world = world.name;
    group.dataset.active = active;
    group.open = (active && changedWorld) || (expanded.get(world.name) ?? active);
    const heading = document.createElement("summary");
    const count = world.checkpoints.length + world.autosaves.length;
    heading.append(element("strong", world.name),
      element("span", active ? "Активный мир" : "Сохранений: " + count));
    const body = element("div", "", "world-body");
    const main = element("div", "", "world-main");
    main.append(metadataFor(world.save), actionsFor(world.name, "world", world.save, active && state.online));
    const agent = element("div", "", "agent-row");
    const toggle = element("button", "Агент CLI", "outline agent-toggle");
    toggle.type = "button";
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-checked", String(world.agentEnabled));
    toggle.addEventListener("click", () => openDialog("agent", {
      world: world.name, enabled: !world.agentEnabled, active,
    }));
    const mode = element("span", world.agentEnabled ? "Включён" : "Выключен", "agent-mode");
    agent.append(toggle, mode);
    if (world.agentEnabled) {
      const mod = element("a", "Скачать мод для клиента", "download");
      mod.href = "/agent-mod.zip";
      agent.append(mod);
      if (active && state.apiUrl) {
        agent.append(element("code", state.apiUrl, "mcp-address"));
      }
    }
    body.append(main, agent,
      ...fileSection("Чекпоинты", world.name, "checkpoint", world.checkpoints),
      ...fileSection("Автосейвы Factorio", world.name, "autosave", world.autosaves));
    if (!active) {
      const remove = element("button", "Удалить мир", "outline");
      remove.type = "button";
      remove.addEventListener("click", () => openDialog("delete-world", {name: world.name}));
      body.append(remove);
    }
    group.append(heading, body);
    list.append(group);
  }
}

function syncControls() {
  byId("checkpoint").disabled = busy || !current?.online;
  byId("create").disabled = busy || !current;
  byId("enabled").disabled = busy || !current;
  byId("interval").disabled = busy || !byId("enabled").checked;
  byId("keep").disabled = busy || !byId("enabled").checked;
  scheduleForm.querySelector("button").disabled = busy || !current;
  byId("clear-password").disabled = busy || !current?.passwordSet;
  byId("game-password").disabled = busy || !current || byId("clear-password").checked;
  byId("password-form").querySelector("button").disabled = busy || !current;
  document.querySelectorAll(".file-actions button, .agent-toggle").forEach(button => { button.disabled = busy; });
}

function render(state) {
  current = state;
  byId("active").textContent = state.active || "—";
  byId("health").textContent = state.online ? "Сервер запущен" : "Сервер остановлен";
  byId("health").dataset.online = state.online;
  if (state.error) show(state.error, true);
  renderWorlds(state);
  byId("password-status").textContent = state.passwordSet ? "Пароль установлен" : "Подключение без пароля";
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
  show((["switch", "restore", "password"].includes(action) || (action === "agent" && body.active))
    ? "Сохраняем игру и перезапускаем сервер…" : "Выполняется…");
  try {
    const result = await request("/api/" + action, body);
    if (action === "schedule") scheduleDirty = false;
    if (action === "password") byId("password-form").reset();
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
  confirmation = {action, target, world: current.active};
  const switching = action === "switch" || action === "restore";
  const deleting = action === "delete" || action === "delete-world";
  const needsName = !switching && !deleting && action !== "agent";
  const labels = {
    checkpoint: "Сделать чекпоинт",
    create: "Создать мир",
    "delete-world": "Удалить мир полностью",
    agent: target?.enabled ? "Включить агента CLI" : "Выключить агента CLI",
    delete: target?.kind === "autosave" ? "Удалить автосейв" : "Удалить чекпоинт",
    switch: "Загрузить мир",
    restore: target?.kind === "autosave" ? "Восстановить автосейв" : "Восстановить чекпоинт",
  };
  byId("dialog-title").textContent = labels[action];
  byId("confirm").textContent = labels[action];
  byId("confirm").classList.toggle("danger-fill", deleting);
  byId("dialog-detail").textContent = switching
    ? (action === "restore"
      ? target.name + " → " + target.world + ". Панель сохранит чекпоинт перед восстановлением."
      : target.world + ". Текущий мир сохранится перед переключением.") + " Игрокам нужно будет подключиться заново."
    : deleting ? target.name + " будет окончательно удалён из мира " + target.world + "."
      : "Используй латинские буквы, цифры, дефис или подчёркивание.";
  if (action === "agent") {
    const details = target.enabled
      ? "При первом включении панель сохранит чекпоинт. Для входа в этот мир понадобится мод agentic-companion."
      : "Персонаж агента и данные мода могут пропасть после сохранения мира без мода.";
    byId("dialog-detail").textContent = target.world + ". " + details +
      (target.active ? " Игра сохранится и перезапустится." : " Настройка применится при загрузке мира.");
  }
  if (action === "delete-world") {
    byId("dialog-detail").textContent = "Мир " + target.name + ", его чекпоинты и автосейвы будут удалены.";
  }
  byId("generation").hidden = action !== "create";
  byId("seed").value = "";
  byId("no-enemies").checked = false;
  nameInput.hidden = !needsName;
  nameInput.required = needsName;
  byId("name-label").hidden = !needsName;
  nameInput.value = action === "checkpoint"
    ? "checkpoint-" + new Date().toISOString().slice(0, 19).replace("T", "-").replaceAll(":", "")
    : "";
  dialog.showModal();
  if (needsName) { nameInput.focus(); nameInput.select(); }
}

byId("checkpoint").addEventListener("click", () => openDialog("checkpoint"));
byId("create").addEventListener("click", () => openDialog("create"));
byId("dialog-form").addEventListener("submit", event => {
  if (event.submitter?.value === "cancel") return;
  event.preventDefault();
  dialog.close();
  if (confirmation.action === "create") {
    const seed = byId("seed").value;
    change("create", {name: nameInput.value, seed: seed ? Number(seed) : null,
      noEnemies: byId("no-enemies").checked});
    return;
  }
  change(confirmation.action, confirmation.target || {name: nameInput.value, world: confirmation.world});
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

byId("clear-password").addEventListener("change", syncControls);
byId("password-form").addEventListener("submit", event => {
  event.preventDefault();
  const password = byId("clear-password").checked ? "" : byId("game-password").value;
  change("password", {password});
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
