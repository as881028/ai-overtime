import {icon} from "./icons.js";

// Strings always become text nodes, including template bodies, logs and GitLab data.
export function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (value == null || value === false) continue;
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.flat(Infinity).filter(value => value != null && value !== false));
  return node;
}

export const box = (cls, ...children) => el("div", {class: cls}, ...children);
export const span = (cls, ...children) => el("span", {class: cls}, ...children);
export const mute = (...content) => span("muted", ...content);
export const mono = value => span("mono", value || "—");
export const stack = (title, note) => box("stack", el("strong", {}, title), note && mute(note));
export const h2 = (...content) => el("h2", {}, ...content);
export const actions = (...children) => box("actions", ...children);
export const card = (...children) => el("section", {class: "card"}, ...children);
export const heading = (title, sub, buttons) => box("heading", box("", el("h1", {}, title), sub && box("sub", sub)), buttons);
export const cardTop = (title, right) => box("card-top", h2(title), right);
export const note = (message, tone = "info") => box("notice " + tone, icon(tone === "ok" ? "check" : tone === "info" ? "clock" : "alert"), box("", message));
export const pre = value => el("pre", {}, typeof value === "string" ? value : JSON.stringify(value, null, 2));
export const more = (title, ...body) => el("details", {}, el("summary", {}, title), ...body);

export function btn(label, action, cls = "", symbol, attrs = {}) {
  return el("button", {
    type: "button", class: "btn " + cls, onclick: action, ...attrs,
  }, symbol && icon(symbol), label);
}
export const iconBtn = (label, symbol, action) => btn("", action, "icon", symbol, {title: label, "aria-label": label});
export const link = (label, href, cls = "link") => el("a", {class: cls, href}, label);
export const field = (title, input, help) => el("label", {class: "field"}, span("label", title), input, help && mute(help));
export const input = (value = "", attrs = {}) => el("input", {value, ...attrs});
export const check = (label, checked, onchange, attrs = {}) => el("label", {class: "check"}, input("1", {type: "checkbox", checked, onchange, ...attrs}), label);
export function select(options, current, onchange, label) {
  return el("select", {onchange, "aria-label": label}, Object.entries(options).map(([value, text]) =>
    el("option", {value, selected: String(current) === value}, text)));
}

export function facts(pairs) {
  return el("dl", {class: "facts"}, pairs.map(([label, value]) => [
    el("dt", {}, label), el("dd", {}, value == null || value === "" ? "—" : value),
  ]));
}

export const badge = (label, tone = "") => span("badge " + tone, label);
export const empty = (text = "目前沒有資料", detail, action) =>
  box("empty", icon("folder", 27), el("strong", {}, text), detail && mute(detail), action);
export const loading = () => box("empty", span("spinner"), "資料載入中…");
export const money = value => value == null ? "未提供" : "US$" + Number(value).toLocaleString("en-US", {
  minimumFractionDigits: 2, maximumFractionDigits: 4,
});
export const short = id => id ? String(id).slice(0, 9) : "—";
export const sha = id => span("mono", el("abbr", {title: id || ""}, short(id)));
export const pct = value => value == null ? "—" : Number(value).toLocaleString("zh-TW", {maximumFractionDigits: 2}) + "%";

let zone;
export function setZone(value) {
  zone = value;
}
export function date(value, format = "short") {
  if (!value) return "—";
  const time = new Date(value);
  if (Number.isNaN(time.getTime())) return String(value);
  const opts = {timeZone: zone, hourCycle: "h23"};
  if (format === "full") opts.year = "numeric";
  if (format !== "time") Object.assign(opts, {month: "2-digit", day: "2-digit"});
  if (format !== "day") Object.assign(opts, {hour: "2-digit", minute: "2-digit"});
  if (format === "full" || format === "time") opts.second = "2-digit";
  return time.toLocaleString("zh-TW", opts);
}

export function table(columns, rows) {
  return box("table-scroll", el("table", {},
    el("thead", {}, el("tr", {}, columns.map(label => el("th", {scope: "col"}, label)))),
    el("tbody", {}, rows.map(row => el("tr", {}, row.map((cell, index) => el("td", {"data-label": columns[index]}, cell ?? "—")))))));
}

const queries = new Map();
export function resetLists() { queries.clear(); }

// Each table keeps independent filters and pagination across live data refreshes.
export function list(key, items, columns, row, options = {}) {
  const {filters = [], search, blank, size = 10, toolbar} = options;
  if (!queries.has(key)) queries.set(key, {page: 0, text: "", picks: {}});
  const query = queries.get(key);
  const controls = box("tools");
  const content = box("list-body");
  const redraw = () => { query.page = 0; render(); };
  if (search) {
    controls.append(box("search", icon("search"), input(query.text, {
      type: "search", placeholder: options.placeholder || "搜尋", "aria-label": options.placeholder || "搜尋",
      oninput: event => { query.text = event.target.value; redraw(); },
    })));
  }
  for (const [label, choices, read, initial = ""] of filters) {
    if (!Object.hasOwn(query.picks, label)) query.picks[label] = initial;
    if (query.picks[label] && !Object.hasOwn(choices, query.picks[label])) query.picks[label] = "";
    controls.append(select({"": label, ...choices}, query.picks[label], event => {
      query.picks[label] = event.target.value;
      redraw();
    }, label));
  }
  const extra = box("actions");
  if (toolbar) controls.append(extra);

  function render() {
    const needle = query.text.trim().toLocaleLowerCase();
    const matches = items.filter(item =>
      (!needle || search(item).toLocaleLowerCase().includes(needle)) &&
      filters.every(([label, , read]) => {
        const selected = query.picks[label];
        if (!selected) return true;
        const value = read(item);
        return Array.isArray(value) ? value.includes(selected) : String(value) === selected;
      }));
    const pages = Math.max(1, Math.ceil(matches.length / size));
    query.page = Math.min(pages - 1, Math.max(0, query.page));
    const start = query.page * size;
    const visible = matches.slice(start, start + size);
    if (toolbar) extra.replaceChildren(toolbar(visible));
    if (!matches.length) {
      content.replaceChildren(items.length ? empty("沒有符合條件的資料", "請嘗試其他關鍵字或篩選條件。") : blank || empty());
      return;
    }
    const previous = iconBtn("上一頁", "left", () => { query.page--; render(); });
    const next = iconBtn("下一頁", "right", () => { query.page++; render(); });
    previous.disabled = query.page === 0;
    next.disabled = query.page === pages - 1;
    content.replaceChildren(table(columns, visible.map(row)),
      box("pager", mute(`${start + 1}–${start + visible.length} 筆，共 ${matches.length} 筆`),
        actions(previous, `${query.page + 1} / ${pages}`, next)));
  }

  render();
  return box("list", controls, content);
}

export function segmented(labels, current, update) {
  return box("segments", Object.entries(labels).map(([value, label]) =>
    btn(label, () => update(value), "", null, {"aria-pressed": String(current === value)})));
}

let timeout;
export function toast(text) {
  const host = document.querySelector("#toast");
  clearTimeout(timeout);
  host.replaceChildren();
  if (text) {
    host.append(box("toast", icon("check"), text));
    timeout = setTimeout(() => host.replaceChildren(), 4000);
  }
}

// Native dialogs provide focus trapping, Escape and focus restoration.
export function modal(title, wide = false) {
  const body = box("dialog-body");
  const error = box("error-slot");
  error.setAttribute("role", "alert");
  const footer = box("dialog-footer");
  const dialog = el("dialog", {"aria-label": title, class: wide ? "wide" : ""},
    box("dialog-top", h2(title), iconBtn("關閉", "close", () => dialog.close())),
    body, error, footer);
  dialog.addEventListener("close", () => dialog.remove(), {once: true});
  document.body.append(dialog);
  dialog.showModal();
  function fail(err) {
    error.replaceChildren(note(err.message || String(err), "bad"));
    if (err.status === 409 || err.uncertain) {
      footer.replaceChildren(btn("重新載入並核對", () => {
        document.querySelectorAll("dialog").forEach(node => node.close());
        window.dispatchEvent(new Event("reload-state"));
      }, "primary", "refresh"));
    }
  }
  function submit(label, handler, cls = "primary", symbol) {
    const button = btn(label, async () => {
      const invalid = body.querySelector(":invalid");
      if (invalid) { invalid.reportValidity(); return; }
      error.replaceChildren();
      button.disabled = true;
      try {
        await handler();
      } catch (err) {
        if (dialog.open) fail(err);
      } finally {
        button.disabled = false;
      }
    }, cls, symbol);
    footer.replaceChildren(btn("取消", () => dialog.close()), button);
    return button;
  }
  return {dialog, body, footer, error, close: () => dialog.close(), fail, submit};
}
