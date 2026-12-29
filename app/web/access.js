"use strict";
const $ = id => document.getElementById(id);
const form = $("login"), fields = form.elements, main = document.querySelector("main");
const dialog = document.querySelector("dialog");
let token = "", hiddenAt = null, requests = new AbortController();
let draft, url, lastAction = 0, saving = false, generation = 0;
let frameRequest = 0, loadingFrame = false;
const tab = Array.from(crypto.getRandomValues(new Uint8Array(32)), b => b.toString(16).padStart(2, "0")).join("");
let challenge = "", step = "";

async function api(path, data, signal = requests.signal) {
  const headers = {"X-Agent-Request": "1"};
  if (token) headers["X-Agent-Window"] = token;
  if (path.startsWith("login/")) {
    headers["X-Agent-Tab"] = tab;
    if (challenge) headers["X-Agent-Challenge"] = challenge;
  }
  if (data) headers["Content-Type"] = "application/json";
  const response = await fetch("/api/" + path, {
    headers, method: data ? "POST" : "GET", body: data && JSON.stringify(data),
    cache: "no-store", redirect: "error", signal
  });
  if (response.status === 401 && path.startsWith("login/")) return {...await response.json(), failed: true};
  if (!response.ok) throw Error(String(response.status));
  return path.startsWith("media/") ? response.blob() : response.json();
}

function clearMedia() {
  frameRequest++;
  loadingFrame = false;
  setFrameReady(false);
  const video = $("media").querySelector("video");
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
  if (url) URL.revokeObjectURL(url);
  url = null;
  $("media").replaceChildren();
}

function setFrameReady(ready) {
  for (const button of $("choices").children) {
    button.disabled = !ready && button.dataset.vote !== "0";
  }
}

function conceal() {
  main.hidden = true;
  dialog.close();
  $("list").replaceChildren();
  clearMedia();
  requests.abort();
  requests = new AbortController();
  generation++;
}

async function lock(action = "lock", message = "") {
  conceal();
  const pending = token && api(action, {});
  token = "";
  hiddenAt = null;
  draft = null;
  $("frames").replaceChildren();
  $("status").textContent = $("notice").textContent = "";
  $("gate").hidden = false;
  form.reset();
  form.hidden = true;
  $("message").textContent = "";
  try {
    await pending;
  } catch (error) {
    if (action === "logout") message = "Выход не подтверждён. Проверьте соединение и повторите выход.";
  }
  showLogin(message);
}

function failure(error) {
  if (error.name === "AbortError") return;
  lock("lock", error.message === "401" ? "Разблокируйте приложение" : "Проверьте соединение");
}

function showStep(result) {
  step = result.step;
  challenge = result.challenge;
  const visible = step === "password" ? [fields.login, fields.password] : [fields[step]];
  for (const field of [fields.login, fields.password, fields.code, fields.pin]) {
    field.disabled = !visible.includes(field);
    field.parentElement.hidden = field.disabled;
  }
  $("alternative").hidden = step !== "code";
  form.querySelector(".primary").textContent = step === "password" ? "Войти" :
    step === "code" ? "Продолжить" : "Разблокировать";
  form.hidden = false;
  visible[0].focus();
}

async function showLogin(message = "") {
  form.hidden = true;
  form.reset();
  if (fields.code.inputMode !== "numeric") setRecovery(false);
  challenge = step = "";
  $("retry").hidden = true;
  $("message").textContent = message;
  try {
    showStep(await api("login/start", {}));
  } catch (error) {
    if (error.name === "AbortError") return;
    $("message").textContent = error.message === "429" ? "Подождите перед повторной попыткой" : "Сервис недоступен";
    $("retry").hidden = false;
  }
}
$("retry").onclick = () => showLogin();
function setRecovery(recovery) {
  const field = fields.code;
  field.inputMode = recovery ? "text" : "numeric";
  field.pattern = recovery ? "[a-f0-9]{24}" : "[0-9]{6}";
  field.value = "";
  field.parentElement.firstChild.textContent = recovery ? "Резервный код" : "Google Authenticator";
  $("alternative").textContent = recovery ? "Ввести код Google Authenticator" : "Ввести резервный код";
}
$("alternative").onclick = () => {
  setRecovery(fields.code.inputMode === "numeric");
  fields.code.focus();
};
form.onsubmit = async event => {
  event.preventDefault();
  const button = form.querySelector(".primary");
  if (button.disabled || !challenge || !step) return;
  button.disabled = true;
  try {
    const data = Object.fromEntries(new FormData(form));
    form.reset();
    const result = await api("login/" + step, data);
    if (!result.window) {
      showStep(result);
      $("message").textContent = result.failed ? {
        password: "Проверьте логин и пароль", code: "Проверьте код", pin: "Проверьте PIN"
      }[step] : "";
      return;
    }
    token = result.window;
    challenge = step = "";
    $("message").textContent = "";
    form.hidden = true;
    $("gate").hidden = true;
    if (document.hidden) hide();
    else await refresh().catch(failure);
  } catch (error) {
    if (error.name === "AbortError") return;
    if (error.message === "429") {
      $("message").textContent = "Подождите перед повторной попыткой";
      return;
    }
    await showLogin(error.message === "410" ? "Время входа истекло. Начните заново." : "Проверьте соединение");
  } finally {
    button.disabled = false;
  }
};

let hiding;
function hide() {
  if (!token || hiddenAt !== null) return;
  hiddenAt = Date.now();
  conceal();
  hiding = api("hide", {}).catch(failure);
}
async function resume() {
  if (!token || hiddenAt === null || document.hidden) return;
  if (Date.now() - hiddenAt >= 300000) return lock();
  try {
    await hiding;
    if (!token || document.hidden || hiddenAt === null) return;
    await api("resume", {});
    if (document.hidden || !token) return;
    hiddenAt = null;
    await refresh();
  } catch (error) {
    failure(error);
  }
}
document.addEventListener("visibilitychange", () => document.hidden ? hide() : resume());
window.addEventListener("pagehide", hide);
window.addEventListener("pageshow", resume);
for (const type of ["pointerdown", "wheel", "keydown", "touchmove"]) {
  document.addEventListener(type, event => {
    if (!event.isTrusted || !token || hiddenAt !== null || Date.now() - lastAction < 12000) return;
    lastAction = Date.now();
    api("active", {}).catch(failure);
  }, {passive: true, capture: true});
}
setInterval(async () => {
  if (!token || hiddenAt !== null || document.hidden || saving) return;
  try {
    await api("check", {});
    if (!saving) await refresh();
  } catch (error) {
    failure(error);
  }
}, 15000);

async function refresh() {
  const version = ++generation;
  const state = await api("state").catch(error => {
    if (version === generation) throw error;
  });
  if (version !== generation || !token || hiddenAt !== null || document.hidden) return;
  render(state);
  main.hidden = false;
}

function render(state) {
  const {current, waiting, progress} = state;
  const lines = [
    "Раунд " + state.round + " · " + state.reviewed + " из " + state.round_limit,
    state.online ? "ПК на связи" : "ПК недоступен",
    state.telegram_ready ? "Telegram подключён" : "Telegram недоступен"
  ];
  if (progress) lines.push("Прогнозы " + progress.done + " из " + progress.total);
  if (waiting.models) lines.push("Модели " + waiting.trained + " из " + waiting.models);
  if (waiting.queued) lines.push("Посты с прогнозами " + waiting.scored + " из " + waiting.queued);
  if (!current) lines.push("Пока нет карточек для сверки");
  $("status").textContent = lines.join("\n");
  $("card").hidden = !current;
  if (!current) {
    draft = null;
    clearMedia();
    return;
  }
  if (draft?.id !== current.id || draft.revision !== current.revision || draft.round !== state.round) {
    draft = {...current, round: state.round, index: 0, votes: current.items.map(() => null)};
    $("notice").textContent = "";
  } else {
    draft.items = current.items;
    if (url || loadingFrame) return;
  }
  showFrame();
}

function duration(seconds) {
  return Math.floor(seconds / 60) + ":" + String(Math.floor(seconds % 60)).padStart(2, "0");
}

async function showFrame() {
  clearMedia();
  const item = draft.items[draft.index];
  const request = frameRequest;
  updateChoices();
  if (item.stream && (!Number.isFinite(item.seconds) || item.seconds <= 0 ||
      !Number.isFinite(item.source_seconds) || item.source_seconds <= 0 ||
      item.seconds > item.source_seconds + 0.15)) {
    $("media").textContent = "Готовим видео…";
    return;
  }
  loadingFrame = true;
  try {
    const blob = await api("media/" + item.key);
    if (request !== frameRequest) return;
    url = URL.createObjectURL(blob);
    const element = document.createElement(blob.type === "video/mp4" ? "video" : "img");
    element.controls = true;
    element.playsInline = true;
    element.alt = "Вложение " + (draft.index + 1);
    const ready = () => {
      if (request === frameRequest) setFrameReady(true);
    };
    const failed = () => {
      if (request !== frameRequest) return;
      clearMedia();
      $("media").textContent = "Не удалось открыть вложение";
    };
    element.addEventListener("error", failed, {once: true});
    if (element.tagName === "VIDEO") element.addEventListener("loadeddata", ready, {once: true});
    element.src = url;
    $("media").append(element);
    if (item.stream && item.source_seconds - item.seconds > 0.15) {
      const note = document.createElement("small");
      note.textContent = "Первые " + duration(item.seconds) + " из " + duration(item.source_seconds);
      $("media").append(note);
    }
    if (element.tagName === "IMG") element.decode().then(ready, failed);
  } catch (error) {
    if (request !== frameRequest) return;
    if (error.message === "404") {
      $("media").textContent = item.stream ? "Готовим видео. Проверим снова автоматически." : "Вложение пока недоступно";
    }
    else failure(error);
  } finally {
    if (request === frameRequest) loadingFrame = false;
  }
}

function updateChoices() {
  const {index, votes, groups} = draft;
  $("frames").replaceChildren();
  votes.forEach((vote, i) => {
    const button = document.createElement("button");
    button.textContent = (i + 1) + (vote === null ? "" : " · " + ["Нет", "Пропуск", "Да"][vote + 1]);
    button.setAttribute("aria-pressed", String(i === index));
    button.onclick = () => { draft.index = i; showFrame(); };
    $("frames").append(button);
  });
  $("series").hidden = votes.length === 1;
  $("group").value = groups[index];
  for (const button of $("choices").children) {
    button.setAttribute("aria-pressed", String(Number(button.dataset.vote) === votes[index]));
  }
  $("save").disabled = saving || votes.includes(null);
}

for (const group of "?-ABCDEFGHIJ") $("group").add(new Option(group, group));
$("group").onchange = () => { draft.groups[draft.index] = $("group").value; };
for (const button of $("choices").children) {
  button.onclick = () => {
    if (button.disabled || !draft || saving) return;
    draft.votes[draft.index] = Number(button.dataset.vote);
    const next = draft.votes.indexOf(null);
    if (next < 0) return updateChoices();
    draft.index = next;
    showFrame();
  };
}
$("save").onclick = async () => {
  if (!draft || saving) return;
  const {id, revision, round, votes, groups} = draft;
  const version = ++generation;
  saving = $("card").inert = true;
  try {
    const state = await api("review", {id, revision, round, votes, groups});
    if (version === generation && token && hiddenAt === null) render(state);
  } catch (error) {
    if (version !== generation) return;
    if (error.message !== "409") return failure(error);
    $("card").hidden = true;
    $("save").disabled = true;
    clearMedia();
    $("frames").replaceChildren();
    draft = null;
    $("notice").textContent = "Карточка изменилась. Обновляем сверку.";
    await refresh().catch(failure);
  } finally {
    saving = $("card").inert = false;
  }
};
function devices(rows) {
  $("list").replaceChildren();
  for (const row of rows) {
    const panel = document.createElement("div");
    panel.textContent = (row.current ? "Это устройство · " : "") +
      new Date(row.used * 1000).toLocaleString("ru") + " · " + row.name;
    if (!row.current) {
      const button = document.createElement("button");
      button.textContent = "Завершить";
      button.onclick = () => api("revoke", {id: row.id}).then(devices).catch(failure);
      panel.append(button);
    }
    $("list").append(panel);
  }
  $("others").disabled = rows.length < 2;
  if (!dialog.open) dialog.showModal();
}
$("devices").onclick = () => api("devices").then(devices).catch(failure);
$("others").onclick = () => api("revoke", {id: "others"}).then(devices).catch(failure);
$("close").onclick = () => dialog.close();
$("logout").onclick = () => lock("logout");
$("lock").onclick = () => lock();
showLogin();
