"use strict";
(() => {
const $ = id => document.getElementById(id);
const form = $("login"), fields = form.elements, main = $("shell");
const dialog = $("session").querySelector("dialog");
let token = "", hiddenAt = null, requests = new AbortController();
let lastAction = 0, mounted = false, locking = false;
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
    cache: "no-store", redirect: "error", signal, keepalive: path === "hide"
  });
  if (response.status === 401 && path.startsWith("login/")) return {...await response.json(), failed: true};
  if (!response.ok) throw Error(String(response.status));
  return path.startsWith("media/") ? response.blob() : response.json();
}

function conceal() {
  main.hidden = true;
  $("session").hidden = true;
  document.querySelectorAll("dialog").forEach(d => d.close());
  $("list").replaceChildren();
  const pending = {};
  document.dispatchEvent(new CustomEvent("panel-hide", {detail: pending}));
  requests.abort();
  requests = new AbortController();
  return pending;
}

async function lock(action = "lock", message = "") {
  if (locking) return;
  locking = true;
  conceal();
  const pending = token && api(action, {}, AbortSignal.timeout(5000));
  token = "";
  hiddenAt = null;
  if (mounted) {
    $("gateStyle").disabled = false;
    $("panelStyle").media = "not all";
    $("gate").hidden = false;
    $("message").textContent = message;
    $("alert").hidden = true;
    main.inert = true;
    try { await pending; } catch {
      if (action === "logout") {
        $("message").textContent = "Выход не подтверждён. Устройство может остаться доверенным.";
        $("retry").textContent = "Вернуться к входу";
        $("retry").onclick = () => location.reload();
        $("retry").hidden = false;
        return;
      }
    }
    location.reload();
    return;
  }
  $("gate").hidden = false;
  form.reset();
  form.hidden = true;
  try { await pending; } catch { message = "Проверьте соединение"; }
  locking = false;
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
function submitPin() {
  if (step === "pin" && challenge && !form.hidden && fields.pin.matches(":enabled") &&
      /^[0-9]{6}$/.test(fields.pin.value)) form.requestSubmit();
}
fields.pin.addEventListener("input", submitPin);
fields.pin.addEventListener("change", submitPin);
form.onsubmit = async event => {
  event.preventDefault();
  const button = form.querySelector(".primary");
  if (button.disabled || !challenge || !step) return;
  if (step === "pin" && !/^[0-9]{6}$/.test(fields.pin.value)) return;
  button.disabled = true;
  try {
    const data = Object.fromEntries(new FormData(form));
    if (step === "pin") fields.pin.disabled = true;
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
    else await openPanel().catch(failure);
  } catch (error) {
    if (error.name === "AbortError") return;
    if (error.message === "429") {
      $("message").textContent = "Подождите перед повторной попыткой";
      return;
    }
    await showLogin(error.message === "410" ? "Время входа истекло. Начните заново." : "Проверьте соединение");
  } finally {
    if (step === "pin" && !form.hidden) fields.pin.disabled = false;
    button.disabled = false;
  }
};

let hiding;
function hide() {
  if (!token || hiddenAt !== null) return;
  hiddenAt = Date.now();
  hiding = api("hide", conceal()).catch(failure);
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
    await openPanel();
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
  if (!token || hiddenAt !== null || document.hidden) return;
  try {
    await api("check", {});

  } catch (error) {
    failure(error);
  }
}, 15000);

const reads = {
  "state?scope=round": "panel/round", "state?scope=palette": "panel/palette",
  "state?scope=catalog": "panel/catalog", "publication-queue": "panel/queue", pipeline: "panel/pipeline"
};
const writes = new Set(["sources", "training", "telegram", "refresh", "settings",
  "inventory-reactions", "refresh-reactions", "choose-reaction", "release",
  "restore-offer", "cancel-send", "preview", "restore-preview"]);

async function openPanel() {
  if (!token || hiddenAt !== null || document.hidden) return;
  $("gateStyle").disabled = true;
  $("panelStyle").media = "all";
  $("session").hidden = false;
  if (!mounted) {
    mounted = true;
    const controls = document.createElement("div");
    for (const [id, label] of [["devices", "Устройства"], ["lock", "Заблокировать"]]) {
      const button = document.createElement("button");
      button.id = id;
      button.className = "plain";
      button.textContent = label;
      controls.append(button);
    }
    controls.id = "windowControls";
    main.querySelector("footer").before(controls);
    $("devices").onclick = () => api("devices").then(devices).catch(failure);
    $("lock").onclick = () => lock();
    window.AgentHub = Object.freeze({
      logout: () => lock("logout"),
      request(path, data, signal, version) {
        if (path === "publication-queue") data = undefined;
        if (path === "settings") data = {...data, version};
        if (path === "shrink") {
          path = "pipeline";
          data = {op: "shrink", round: data.round};
        }
        const route = path === "pipeline" && data ? "panel/control" :
          writes.has(path) ? "panel/" + path : reads[path] || path;
        return this.fetch(route, {method: data ? "POST" : "GET", body: data && JSON.stringify(data), signal});
      },
      async fetch(path, options = {}) {
        if (!token || hiddenAt !== null || document.hidden) throw new DOMException("Hidden", "AbortError");
        const headers = {"X-Agent-Request": "1", "X-Agent-Window": token};
        if (options.body) headers["Content-Type"] = "application/json";
        const signal = options.signal ? AbortSignal.any([requests.signal, options.signal]) : requests.signal;
        const result = await fetch("/api/" + path, {...options, headers, signal, cache: "no-store", redirect: "error"});
        if (result.status === 401) {
          failure(Error("401"));
          throw new DOMException("Locked", "AbortError");
        }
        return result;
      },
      visible: () => !!token && hiddenAt === null && !document.hidden,
      failure
    });
    await import("/app.js");
  }
  if (window.AgentHub.visible()) document.dispatchEvent(new Event("panel-open"));
}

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
$("others").onclick = () => api("revoke", {id: "others"}).then(devices).catch(failure);
$("deviceClose").onclick = () => dialog.close();
$("deviceLogout").onclick = () => lock("logout");
showLogin();
})();
