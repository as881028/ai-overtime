import {el, box, btn, iconBtn, input, field, heading, badge, stack, mute, span, note, toast, resetLists, date, setZone} from "./ui.js";
import {icon, svg} from "./icons.js";
import {api, state} from "./actions.js";
import {dashboard} from "./dashboard.js";
import {workers, repos} from "./resources.js";
import {jobs, results} from "./tracking.js";
import {prompts, settings, schedule} from "./config.js";

const pages = {
  home: ["系統總覽", "home", dashboard], workers: ["工作機", "monitor", workers],
  repos: ["專案", "folder", repos], jobs: ["工作", "jobs", jobs], mrs: ["成果", "mr", results],
  prompts: ["模板", "script", prompts], settings: ["設定", "settings", settings],
};
const app = document.querySelector("#app");
const main = el("main", {id: "main", tabindex: -1});
const notice = box("app-error");
const sync = box("sync");
const nav = el("nav", {"aria-label": "主要頁面"});
const sidebar = el("aside", {id: "sidebar"});
const layout = box("layout");
let lastSnapshot = "";
let epoch = 0;
let fetching = false;
let queued = false;
let loggedOut = false;

function brand() {
  return el("a", {class: "brand", href: "#home"}, el("img", {src: "/bird.svg", width: 46, height: 46, alt: ""}),
    box("", el("strong", {}, "AI 加班系統"), el("small", {}, "AI OVERTIME")));
}

function landscape() {
  return svg("svg", {class: "landscape", viewBox: "0 0 280 120", "aria-hidden": true},
    svg("circle", {cx: 205, cy: 55, r: 30, fill: "#fae6ae"}),
    svg("path", {d: "M0 76 38 65 66 80 154 29 220 78 280 46V120H0Z", fill: "#e0efe9"}),
    svg("path", {d: "M0 63 77 78 123 61 174 92 229 64 280 77V120H0Z", fill: "#c3e0d6"}),
    svg("path", {d: "M0 83 48 74 128 99 165 89 214 101 280 75V120H0Z", fill: "#9fccbd"}),
    svg("path", {d: "M0 97q77-13 139 6t141-5v22H0Z", fill: "#72b39f"}),
    svg("path", {d: "M75 23q12-2 20 6 7-11 19-11-11 3-18 17-9-9-21-12M41 41q9-3 14 2 5-8 13-8-8 4-12 12-8-6-15-6", fill: "#397566"}));
}

function login(message) {
  epoch++;
  loggedOut = true;
  state.data = state.last = state.reportGroup = state.reviewCycle = null;
  lastSnapshot = "";
  resetLists();
  toast("");
  document.querySelectorAll("dialog").forEach(d => d.close());
  main.replaceChildren();
  const username = input("admin", {required: true, name: "username", autocomplete: "username"});
  const password = input("", {required: true, type: "password", name: "password", autocomplete: "current-password", autofocus: true});
  const submit = btn("登入管理後台", null, "primary", "lock", {type: "submit"});
  const error = box("error-slot");
  error.setAttribute("role", "alert");
  if (message) error.append(note(message, "bad"));
  const form = el("form", {class: "login-form"}, heading("管理員登入", "請使用啟動本機服務時設定的帳號與密碼。"),
    field("帳號", username), field("密碼", password), error, submit);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    submit.disabled = true;
    try {
      await api("/login", {username: username.value.trim(), password: password.value});
      password.value = "";
      loggedOut = false;
      await refresh();
    } catch (err) {
      error.replaceChildren(note(err.message, "bad"));
      password.focus();
    } finally { submit.disabled = false; }
  });
  app.replaceChildren(box("login", box("login-box", box("login-art", brand(), badge("本機模擬環境", "ok"), landscape()), form)));
  password.focus();
}

async function logout() {
  try {
    await api("/logout", {});
    login();
  } catch (err) {
    if (!loggedOut) notice.replaceChildren(note(err.message, "bad"));
  }
}

function openMenu(open) {
  layout.classList.toggle("menu-open", open);
  document.querySelector("#menu-button")?.setAttribute("aria-expanded", String(open));
}

function shell() {
  const menu = iconBtn("選單", "menu", () => openMenu(true));
  menu.id = "menu-button";
  menu.setAttribute("aria-controls", "sidebar");
  menu.setAttribute("aria-expanded", "false");
  const top = el("header", {}, box("context", menu, icon("branch", 16), "管理後台", badge(state.data.mock ? "模擬環境" : "正式環境", "ok")),
    box("top-tools", sync, iconBtn("立即更新", "refresh", () => refresh(true))));
  layout.replaceChildren(sidebar, el("button", {class: "scrim", onclick: () => openMenu(false), "aria-label": "收起選單"}),
    box("workspace", top, notice, main));
  app.replaceChildren(layout);
}

function render() {
  if (!state.data) return;
  const data = state.data;
  const page = location.hash.slice(1);
  state.page = Object.hasOwn(pages, page) ? page : "home";
  const [title, , content] = pages[state.page];
  document.title = title + " · AI 加班系統";
  nav.replaceChildren();
  for (const [id, [label, symbol]] of Object.entries(pages)) {
    if (id === "home" || id === "prompts") nav.append(box("nav-title", id === "home" ? "工作空間" : "系統管理"));
    const count = id === "mrs" ? data.mrs.filter(m => m.state === "opened").length : 0;
    nav.append(el("a", {href: "#" + id, onclick: () => openMenu(false), "aria-label": label, "aria-current": state.page === id ? "page" : null},
      icon(symbol, 19), label, count > 0 && span("count", count)));
  }
  sidebar.replaceChildren(box("brand-row", brand(), iconBtn("收起選單", "close", () => openMenu(false))), nav,
    box("side-bottom", box("schedule", icon("clock"), stack(schedule(data.settings), data.settings.timezone)), landscape(),
      box("profile", span("avatar", data.admin.charAt(0).toUpperCase()), stack(data.admin, "部門管理員"), iconBtn("登出", "logout", logout))));
  const scrolls = Array.from(main.querySelectorAll(".table-scroll"), node => node.scrollLeft);
  main.replaceChildren(...content().filter(Boolean));
  main.querySelectorAll(".table-scroll").forEach((node, i) => { node.scrollLeft = scrolls[i] || 0; });
}

async function refresh(force = false) {
  if (loggedOut) return;
  if (fetching) { queued ||= force; return; }
  const token = epoch;
  fetching = true;
  try {
    const data = await api("/state");
    if (token !== epoch) return;
    const first = !state.data;
    setZone(data.settings.timezone);
    state.data = data;
    state.last = new Date();
    if (first) {
      // Monday opens the most recent scheduled review queue, unless a page was explicitly linked.
      const monday = new Date(data.now).toLocaleDateString("en-US", {timeZone:data.settings.timezone, weekday:"short"}) === "Mon";
      const previous = data.reports.find(r => r.cycle_id === data.last_scheduled_cycle_id) || data.reports.find(r => r.mode === "scheduled");
      if (!location.hash && monday && previous && data.mrs.some(m =>
        m.cycle_ids.includes(previous.cycle_id) && ["opened", "stale"].includes(m.state))) {
        state.reviewCycle = previous.cycle_id;
        history.replaceState(null, "", "#mrs");
      }
      shell();
    }
    notice.replaceChildren();
    sync.replaceChildren(span("live"), "更新於 " + date(state.last, "time"));
    const snapshot = JSON.stringify({...data, now: undefined});
    if (first || force || snapshot !== lastSnapshot && !(main.contains(document.activeElement) && document.activeElement.matches("input,select,textarea"))) {
      render();
      lastSnapshot = snapshot;
    }
  } catch (err) {
    if (token !== epoch || loggedOut) return;
    const error = note(`中央服務讀取失敗 · ${err.message}。上次成功更新 ${date(state.last, "full")}`, "bad");
    if (state.data) {
      notice.replaceChildren(error);
      sync.replaceChildren("連線中斷");
    } else {
      app.replaceChildren(box("splash", brand(), error, btn("重新連線", () => refresh(true), "", "refresh")));
    }
  } finally {
    fetching = false;
    if (queued) { queued = false; refresh(true); }
  }
}

window.addEventListener("reload-state", () => refresh(true));
window.addEventListener("unauthorized", event => login(event.detail === 403 ? "需要部門管理員權限。" : state.data ? "登入已到期，請重新登入。" : ""));
window.addEventListener("hashchange", () => {
  if (location.hash === "#main") { main.focus(); return; }
  window.scrollTo(0, 0);
  render();
});
document.querySelector(".skip").addEventListener("click", event => { event.preventDefault(); main.focus(); });
document.addEventListener("keydown", event => { if (event.key === "Escape") openMenu(false); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
setInterval(() => { if (!document.hidden) refresh(); }, 4500);
refresh();
