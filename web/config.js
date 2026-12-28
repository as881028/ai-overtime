import {
  el, box, btn, mute, mono, field, input, check, select, modal, date, badge, card, cardTop, heading,
  list, stack, actions, note, empty, facts, more, pre, h2,
} from "./ui.js";
import {state, api, path, done, stopList} from "./actions.js";

export const weekdays = ["一","二","三","四","五","六","日"];
const two = n => String(n).padStart(2, "0");
const time = config => two(config.hour) + ":" + two(config.minute);
export const schedule = config => config.enabled ? "每週" + weekdays[config.weekday] + " " + time(config) : "排程已停用";

function diff(before, after) {
  const a = before.split("\n");
  const b = after.split("\n");
  let i = 0;
  while (i < a.length && i < b.length && a[i] === b[i]) i++;
  let j = 0;
  while (j < Math.min(a.length, b.length) - i && a.at(-1 - j) === b.at(-1 - j)) j++;
  return box("diff", a.slice(i, a.length - j).map(text => el("div", {class: "minus"}, "− " + text)),
    b.slice(i, b.length - j).map(text => el("div", {class: "plus"}, "+ " + text)));
}

const templateLabels = {ANALYZE:"專案分析", OPTIMIZE:"程式優化", VERIFY:"獨立驗證", REPAIR:"驗證修復", REVIEW:"唯讀複審"};
const templateName = p => templateLabels[p.id] || p.name;
function editPrompt(p) {
  const view = modal(templateName(p), true);
  const endpoint = "/prompts/" + path(p.id);
  const editor = el("textarea", {rows: 8, maxlength: 12000, required: true}, p.body);
  const comparison = box("flow");
  const variables = box("actions");
  const render = () => {
    const keys = [...new Set(editor.value.match(/\{\{?\s*[\w.]+\s*\}\}?/g) || [])];
    variables.replaceChildren(...(keys.length ? keys.map(k => badge(k)) : [mute("無模板變數")]));
    comparison.replaceChildren(el("strong", {}, "內容預覽"), pre(editor.value),
      editor.value === p.body ? mute("內容與生效版本相同") : diff(p.body, editor.value));
  };
  editor.addEventListener("input", render);
  const affected = state.data.repos.filter(r => r.selected &&
    (!state.data.steps.some(step => step.id === p.id) || r.enabled_steps.includes(p.id)));
  const current = p.active_version ?? p.version;
  const history = [...p.versions].sort((a,b) => b.version - a.version);
  view.body.append(note("發佈、回復與啟停只影響新工作。執行中工作會保留已固定的版本。"),
    facts([["生效版本", "v" + current], ["影響的專案", affected.map(r => r.name).join("、") || "無"]]),
    field("模板內容", editor), variables, comparison,
    more("版本紀錄與回復", list("versions-" + p.id, history, ["版本", "發佈者", "建立時間", "操作"], v => [
      "v" + v.version, v.author, date(v.created_at, "full"),
      btn("檢視版本", () => {
        const version = modal("版本 v" + v.version);
        version.body.append(pre(v.body), h2("與現行版本的差異"), diff(p.body, v.body));
        if (v.version !== current) version.submit("回復至此版本", async () => {
          await api(endpoint, {version: p.version, enabled: p.enabled, active_version: v.version}, "PATCH");
          version.close();
          done(view, "已回復至 v" + v.version);
        });
      }, "small"),
    ], {search: v => String(v.version) + " " + v.author, placeholder: "搜尋版本或發佈者", size: 5})));
  render();
  view.submit("發佈新版本", async () => {
    if (!editor.value.trim() || editor.value === p.body) throw new Error("請先修改模板內容。");
    await api(endpoint + "/versions", {version: p.version, body: editor.value});
    done(view, "已發佈模板新版本");
  }, "primary", "check");
}

function togglePrompt(p) {
  const action = p.enabled ? "停用" : "啟用";
  const view = modal(action + "模板");
  view.body.append(note(`將${action}「${templateName(p)}」。新工作會使用此設定，必要驗證仍須執行。`, "warn"));
  view.submit("確認" + action, async () => {
    await api("/prompts/" + path(p.id), {version: p.version, enabled: !p.enabled, active_version: p.active_version ?? p.version}, "PATCH");
    done(view, "已" + action + "模板");
  });
}

export function prompts() {
  const data = state.data;
  return [
    heading("模板", "管理工作指令與驗證規則。版本變更僅套用於新工作。"),
    card(list("prompts", data.prompts, ["模板", "狀態", "生效版本", "版本數", "操作"], p => [
      stack(btn(templateName(p), () => editPrompt(p), "link"), mono(p.id)),
      p.enabled ? badge("已啟用", "ok") : badge("未啟用"), "v" + (p.active_version ?? p.version),
      p.versions.length,
      actions(btn("編輯", () => editPrompt(p), "small", "edit"), btn(p.enabled ? "停用" : "啟用", () => togglePrompt(p), "small")),
    ], {
      search: p => [p.id, templateName(p), p.body].join(" "), placeholder: "搜尋模板或內容",
      filters: [["所有狀態", {true: "已啟用", false: "未啟用"}, p => p.enabled]],
    })),
  ];
}

function editSettings(s) {
  const view = modal("編輯設定", true);
  const enabled = check("啟用每週派工", s.enabled);
  const day = select(weekdays.map(d => "星期" + d), s.weekday);
  const start = input(time(s), {type: "time", required: true});
  const zone = input(s.timezone, {required: true, maxlength: 64});
  const number = (value, min, max) => input(value, {type: "number", min, max, required: true});
  const duration = number(s.duration_hours, 1, 168);
  const buffer = number(s.buffer_minutes, 1, 180);
  const near = number(s.near_usd, 1, 500);
  const model = select({"mock-fast": "mock-fast", "mock-deep": "mock-deep"}, s.model);
  const version = input(s.worker_version || "", {placeholder: "不指定", maxlength: 32});
  view.body.append(note("儲存後新排程與新工作使用更新設定。更改開始時間會取消不再適用的預約，請重新預約。已啟動的工作不會延長原本的授權。"),
    enabled, box("form-grid",
      field("每週執行日", day), field("開始時間", start), field("時區（IANA）", zone),
      field("工作時段（小時）", duration), field("重置前緩衝（分鐘）", buffer),
      field("低餘額門檻（US$）", near), field("核准模型", model), field("指定工作機版本", version)));
  view.submit("儲存設定", async () => {
    try { new Intl.DateTimeFormat("zh-TW", {timeZone: zone.value}); }
    catch { throw new Error("請輸入有效的 IANA 時區。"); }
    const [hour, minute] = start.value.split(":").map(Number);
    await api("/settings", {version: s.version, enabled: enabled.querySelector("input").checked, weekday: Number(day.value),
      hour, minute, timezone: zone.value.trim(), duration_hours: duration.valueAsNumber, buffer_minutes: buffer.valueAsNumber,
      near_usd: near.valueAsNumber, model: model.value, worker_version: version.value.trim()}, "PATCH");
    done(view, "設定已儲存");
  }, "primary", "check");
}

function reconcile(o) {
  const view = modal("重新對帳");
  view.body.append(note("將重新查詢可信來源。缺少完成證據時，操作仍會保留為未知。"),
    facts([["操作", mono(o.id)], ["工作", o.job_id], ["目前狀態", o.state]]));
  view.submit("開始對帳", async () => {
    await api("/operations/" + path(o.id) + "/reconcile", {});
    done(view, "已要求重新對帳，請核對最新狀態");
  });
}

export function settings() {
  const data = state.data;
  const s = data.settings;
  const events = data.audit || data.events || [];
  const levels = Object.fromEntries(events.map(e => [e.level || e.action, e.level || e.action]));
  return [
    heading("設定", "排程與資源政策 · v" + s.version, btn("編輯設定", () => editSettings(s), "primary", "edit")),
    stopList(),
    box("two-cards",
      card(cardTop("執行排程", badge(s.enabled ? "已啟用" : "未啟用", s.enabled ? "ok" : "")),
        box("padded", facts([["每週排程", schedule(s)], ["工作時段", s.duration_hours + " 小時"], ["時區", s.timezone],
          ["重置前緩衝", s.buffer_minutes + " 分鐘"], ["低餘額門檻", "US$" + s.near_usd], ["個人額度", "每週 US$500 · 保留 US$0"]]))),
      card(cardTop("資源與整合", badge(data.mock ? "模擬環境" : "正式環境", "blue")),
        box("padded", facts([["核准模型", mono(s.model)], ["工作機版本", s.worker_version || "未指定"],
          ["控制版本", data.control_version], ["中央服務", "已連線"], ["DPS／Gateway", data.mock ? "模擬授權，未連線公司服務" : "未知"],
          ["GitLab／CI", data.mock ? "本機模擬" : "未知"], ["資源限制", s.limits ? JSON.stringify(s.limits) : "每台工作機與每個帳號各限 1 筆工作"]])))),
    card(cardTop("未決操作"), list("operations", data.operations || [], ["建單時間", "操作", "工作", "狀態", "處理"], o => [
      date(o.created_at), stack(o.action, mono(o.id)), o.job_id, badge(o.state, "warn"), btn("重新對帳", () => reconcile(o), "small"),
    ], {search: o => [o.id, o.job_id, o.action, o.state].join(" "), placeholder: "搜尋操作或工作", blank: empty("目前沒有未決操作")})),
    card(cardTop("稽核紀錄"), list("audit", events, ["時間", "類別", "操作者", "工作／停止事件", "紀錄"], e => [
      date(e.created_at, "full"), badge(e.level || e.action), e.actor || "—",
      mono(e.stop_id || e.job_id || (e.scope === "job" && e.target_id)),
      e.reason ? stack(e.message + " · v" + e.control_version, e.reason) : e.message,
    ], {
      search: e => [e.id, e.message, e.job_id, e.stop_id, e.actor, e.reason].join(" "), placeholder: "搜尋紀錄",
      filters: [["所有類別", levels, e => e.level || e.action]],
    })),
  ];
}
