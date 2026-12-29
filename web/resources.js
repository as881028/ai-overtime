import {
  el, box, btn, mute, mono, facts, field, input, check, select, modal, date, money, badge, card,
  heading, list, stack, actions, note, empty, sha,
} from "./ui.js";
import {state, api, path, done, preview, control, reload, stopList} from "./actions.js";
import {jobDetail} from "./tracking.js";

const deviceStates = {
  ready: "已就緒", busy: "執行中", idle: "待命", paused: "已暫停", revoked: "已撤銷", offline: "離線", error: "異常",
};
const tones = {ready: "ok", busy: "blue", paused: "warn", error: "bad", revoked: "bad"};
const reasons = {
  IDLE: "待命", PREPARING: "準備中", READY: "授權有效", RUNNING: "授權有效", ACTIVE: "使用者活動中",
  NO_DESKTOP: "沒有桌面環境", RESOURCES: "資源不足", PAUSED: "已暫停", OFFLINE: "離線", AUTH_REQUIRED: "需本人授權",
  SUBJECT_MISMATCH: "帳號不符", QUOTA_ERROR: "額度讀取失敗", NO_BALANCE: "無可用餘額", STOPPED: "已停止", ERROR: "異常",
};
const reason = w => w.pending_stop ? "等待原機確認停止" : reasons[w.reason] || w.auth_state || w.auth_status || w.reason || "未知";
const scenarios = {
  normal: "正常改善", repair: "修復後通過", broken: "修復耗盡", no_gain: "沒有改善",
  ambiguous: "需求不明", ci_fail: "CI 失敗", unsafe: "環境不安全", review_repair: "測試通過但自動審查要求修復",
};

export function register() {
  const view = modal("產生工作機註冊碼");
  const subject = input("", {required: true, maxlength: 80, placeholder: "例如 alice", autocomplete: "off"});
  view.body.append(note("員工需自願加入。一次性註冊碼僅在本次簽發時顯示。"),
    field("綁定帳號", subject, "模擬環境請使用測試帳號。要執行 AI 複審，請綁定管理員本人的帳號。"));
  view.submit("產生註冊碼", async () => {
    const account = subject.value.trim();
    if (!account) throw new Error("請輸入帳號。");
    const result = await api("/registration-codes", {subject: account});
    const origin = location.origin.replace("http://localhost", "http://127.0.0.1");
    const command = el("pre", {}, "python3 -B -m overtime.worker --state .local/worker-a --server " +
      origin + " register --subject '" + account.replaceAll("'", "'\\''") + "' --name laptop --consent");
    const run = el("pre", {}, "python3 -B -m overtime.worker --state .local/worker-a run --interval 2");
    const code = el("code", {class: "secret"}, result.code);
    const copy = btn("複製", async () => {
      try { await navigator.clipboard.writeText(result.code); copy.textContent = "已複製"; }
      catch { copy.textContent = "請手動選取"; }
    }, "small", "copy");
    view.body.replaceChildren(stack("一次性註冊碼 · " + account, "有效至 " + date(result.expires_at, "full")),
      box("code-row", code, copy), note("請妥善傳遞此碼。關閉視窗後無法再次查看。", "warn"),
      el("strong", {}, "1　由本人在專案根目錄執行註冊"), command,
      mute("接著在終端機輸入註冊碼。每台工作機請使用獨立的狀態目錄。"),
      el("strong", {}, "2　啟動工作機"), run);
    view.footer.replaceChildren(btn("完成", view.close, "primary"));
    reload();
  });
}

function workerDetail(w) {
  const view = modal(w.name);
  const stops = state.data.stops.filter(s => s.affected.includes(w.worker_id));
  const receipts = stops.map(s => `${s.stop_id} · ${s.acknowledged?.includes(w.worker_id) ? "已回應" : "等待回應"}`);
  if (w.pending_stop) receipts.push(w.pending_stop.stop_id + " · 已解除限制，等待原機確認停止");
  view.body.append(facts([
    ["裝置識別碼", mono(w.worker_id)], ["綁定帳號", w.subject], ["狀態", deviceStates[w.state] || w.state],
    ["最後心跳", date(w.last_seen_at, "full")], ["本機授權", reason(w)],
    ["目前版本", w.version], ["指定版本", state.data.settings.worker_version || "未指定"],
    ["更新狀態", ({CURRENT:"目前版本", VERIFIED:"已驗證", REJECTED:"已拒絕", FAILED:"更新失敗"})[w.update_status] || "無回報"], ["餘額", money(w.remaining_usd)],
    ["有效性", w.quota_valid ? "仍有效" : "僅供歷史查閱"], ["觀測時間", date(w.observed_at, "full")], ["目前工作", w.job_id ? btn(w.job_id, () => jobDetail(w.job_id), "link") : "無"],
    ["停止回執", receipts.join("、") || "無停止事件"],
    ["原因／錯誤", w.reason || w.last_error || "無"],
  ]));
  view.footer.append(btn("關閉", view.close));
}

export function workers() {
  const data = state.data;
  return [
    heading("工作機", `共 ${data.workers.length} 台裝置 · ${data.workers.filter(w => w.state === "ready").length} 台就緒`,
      btn("產生註冊碼", register, "primary", "plus")),
    stopList(),
    card(list("workers", data.workers, ["工作機／版本", "註冊帳號", "狀態／認證", "餘額／觀測時間", "最後心跳", "工作", "操作"], w => [
      stack(btn(w.name, () => workerDetail(w), "link"), w.version),
      w.subject, stack(badge(deviceStates[w.state] || w.state, tones[w.state]), reason(w)),
      stack(money(w.remaining_usd), (w.remaining_usd != null && w.quota_valid === false ? "歷史 · " : "") + date(w.observed_at)), date(w.last_seen_at),
      w.job_id ? btn(w.job_id, () => jobDetail(w.job_id), "link") : "—",
      actions(btn("指定執行", () => preview({action: "run", worker_id: w.worker_id}), "small", null,
        {disabled: ["paused", "revoked", "error"].includes(w.state)}),
        btn("停用", () => control("worker", w.worker_id), "small danger-line", null, {disabled: w.state === "revoked"})),
    ], {
      search: w => [w.name, w.worker_id, w.subject, w.version, w.reason].join(" "), placeholder: "搜尋工作機或帳號",
      filters: [["所有狀態", deviceStates, w => w.state]],
      blank: empty("尚未註冊工作機", "輸入測試帳號後，可取得一次性碼及啟動命令。", btn("新增第一台工作機", register, "", "plus")),
    })),
    mute("餘額取自最後一次有效的本機讀取。個人另行使用也會影響餘額，請從報表查看平台用量。"),
  ];
}

function saveRepo(r, updates) {
  return api("/repos/" + path(r.repo_id), {
    config_version: r.config_version, selected: r.selected, enabled_steps: r.enabled_steps, scenario: r.scenario, ...updates,
  }, "PATCH");
}

function editRepo(r) {
  const view = modal(r.name);
  const data = state.data;
  const selected = check("納入派工", r.selected);
  const scenario = select(scenarios, r.scenario);
  const steps = box("step-grid", data.steps.map(step =>
    check(step.name, r.enabled_steps.includes(step.id), null, {"data-id": step.id})));
  const toggle = value => steps.querySelectorAll("input").forEach(node => { node.checked = value; });
  const opened = data.mrs.filter(m => m.repo_id === r.repo_id && m.state === "opened");
  view.body.append(
    facts([["專案路徑", r.path], ["目標分支", mono(r.target_branch)], ["設定版本", "v" + r.config_version],
      ["上次分析", mono(r.last_analyzed_sha)], ["待審範圍", opened.map(m => m.module).join("、") || "無"]]),
    selected, box("split", el("strong", {}, "工作項目"), actions(btn("全部選取", () => toggle(true), "link"), btn("全部清除", () => toggle(false), "link"))),
    steps, mute("未選任何項目時不會新增優化工作。必要驗證一律保留。"),
    field("模擬情境", scenario), note("新設定套用於後續工作。取消派工將停止現有工作和未完成的發佈，保留既有 MR。", "warn"));
  view.submit("儲存設定", async () => {
    const enabled_steps = [...steps.querySelectorAll(":checked")].map(n => n.dataset.id);
    await saveRepo(r, {selected: selected.querySelector("input").checked, enabled_steps, scenario: scenario.value});
    done(view, enabled_steps.length ? "專案設定已儲存" : "已儲存，目前不會產生優化工作");
  });
}

function changeSelection(items, selected) {
  const view = modal(selected ? "加入派工" : "取消派工");
  const pending = items.filter(item => item.selected !== selected && (!selected || item.available));
  view.body.append(note(selected ? "儲存後會納入後續派工，工作項目可從專案設定調整。" :
    "停止現有工作和未完成的發佈，並排除後續派工。既有 MR 將保留。", selected ? "info" : "warn"),
    el("strong", {}, `將變更 ${pending.length} 個專案`), el("ul", {}, pending.map(r => el("li", {}, r.path || r.name))));
  view.submit("確認儲存", async () => {
    let changed = 0;
    for (const item of pending) {
      try { await saveRepo(item, {selected}); changed++; }
      catch (err) {
        reload();
        err.message = `已儲存 ${changed} 個。從 ${item.name} 起尚未確認，請重新核對。` + err.message;
        err.status = 409;
        throw err;
      }
    }
    done(view, `已更新 ${changed} 個專案`);
  }, selected ? "primary" : "danger");
}

function sync() {
  const view = modal("同步 GitLab 專案");
  view.body.append(note("讀取部門可見的專案。已儲存的選擇會保留，新專案預設不勾選。"));
  view.submit("開始同步", async () => {
    const result = await api("/repos/sync", {});
    if (result.complete === false) {
      reload();
      throw new Error("同步不完整，請稍後再試。原有選擇會保留。");
    }
    done(view, "已同步專案清單");
  });
}

export function repos() {
  const data = state.data;
  return [
    heading("專案", `已選取 ${data.repos.filter(r => r.selected).length} / ${data.repos.length} 個專案 · 變更選擇後需確認儲存`,
      btn("同步 GitLab", sync, "primary", "refresh")),
    (data.sync_error || data.sync_complete === false) && note("清單同步不完整，先前設定仍保留。", "warn"),
    card(list("repos", data.repos, ["派工", "專案／分支", "工作項目", "上次分析", "待審範圍", "狀態", "操作"], r => {
      const opened = data.mrs.filter(m => m.repo_id === r.repo_id && m.state === "opened");
      const active = data.jobs.find(j => j.repo_id === r.repo_id && ["RUNNING", "QUEUED", "WAITING"].includes(j.state));
      const stopped = data.stops.some(s => s.scope === "global" || s.scope === "repo" && s.target_id === r.repo_id);
      const reason = !r.available ? "無權限" : stopped ? "已停止" : active ? "已有工作" : !r.selected ? "未選取" : !r.enabled_steps.length ? "未選項目" : r.reason;
      return [
        input("1", {type: "checkbox", checked: r.selected, disabled: !r.available && !r.selected, "aria-label": "派工 " + r.name,
          onclick: event => { event.preventDefault(); changeSelection([r], !r.selected); }}),
        stack(btn(r.name, () => editRepo(r), "link"), mono(r.target_branch)),
        btn(`${r.enabled_steps.length} / ${data.steps.length} 項`, () => editRepo(r), "small", "edit"),
        sha(r.last_analyzed_sha), opened.map(m => m.module).join("、") || "—",
        active ? btn("查看工作", () => jobDetail(active.job_id), "link") : badge(reason || "可派工", reason ? "" : "ok"),
        actions(btn("執行", () => preview({action: "run", repo_id: r.repo_id}), "small", null, {disabled: !!reason}),
          btn("停止", () => control("repo", r.repo_id), "small danger-line", null, {disabled: !r.selected || stopped})),
      ];
    }, {
      search: r => [r.path, r.repo_id, r.name, r.target_branch].join(" "), placeholder: "搜尋專案、路徑或分支",
      filters: [["所有專案", {true: "已選取", false: "未選取"}, r => r.selected]],
      blank: empty("尚無專案", "同步 GitLab 後即可設定工作項目。", btn("同步清單", sync, "", "refresh")),
      toolbar: items => actions(btn("選取本頁", () => changeSelection(items, true), "small", null, {disabled: !items.some(i => i.available && !i.selected)}),
        btn("取消本頁", () => changeSelection(items, false), "small", null, {disabled: !items.some(i => i.selected)})),
    })),
    mute("已有開放 MR 的範圍會略過。取消派工將停止現有工作與尚未完成的發佈。"),
  ];
}
