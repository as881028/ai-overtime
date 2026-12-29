import {el, btn, note, mute, mono, facts, field, select, modal, loading, date, toast, badge, card, cardTop, list, stack, actions} from "./ui.js";

export const state = {data: null, page: "home", last: null};
export const reload = () => window.dispatchEvent(new Event("reload-state"));
export const path = encodeURIComponent;
export const repo = id => state.data.repos.find(r => r.repo_id === id)?.name || id;
export const worker = id => state.data.workers.find(w => w.worker_id === id)?.name || id;
export const scopeName = {global: "全部", worker: "工作機", repo: "專案", job: "工作"};

export async function api(endpoint, body, method = body ? "POST" : "GET") {
  const headers = {Accept: "application/json"};
  if (body) {
    const nonce = crypto.getRandomValues(new Uint8Array(16));
    headers["Idempotency-Key"] = Array.from(nonce, byte => byte.toString(16).padStart(2, "0")).join("");
    headers["Content-Type"] = "application/json";
  }
  let response;
  try {
    response = await fetch("/api/v1" + endpoint, {
      method, headers, body: JSON.stringify(body), cache: "no-store", credentials: "same-origin",
      signal: AbortSignal.timeout(20000),
    });
  } catch {
    const err = new Error(body ? "連線中斷，送出結果未知。請先更新並核對紀錄。" : "中央服務連線中斷，請檢查網路。");
    err.uncertain = !!body;
    throw err;
  }
  if (response.status === 204) return {};
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    if ([401, 403].includes(response.status) && endpoint !== "/login") {
      window.dispatchEvent(new CustomEvent("unauthorized", {detail: response.status}));
    }
    const fallback = endpoint === "/login" ? "請確認管理員帳號及密碼。" : "服務回應異常";
    const suffix = response.status === 409 ? "。資料狀態已變更，請先重新載入並核對。" : "";
    throw Object.assign(new Error(`${data?.message || fallback}（${data?.code || response.status}）${suffix}`), {status: response.status});
  }
  return data;
}

export function done(view, message) {
  view.close();
  toast(message);
  reload();
}

const labels = {run: "啟動工作", rerun: "重跑工作", review: "AI 複審", revise: "退回 AI 修改", reopen: "重開修復"};
export function reasonDialog(title, message, send, timing = false) {
  const view = modal(title);
  const reason = el("textarea", {rows: 4, maxlength: 1000, required: true, placeholder: "請填寫理由，請勿包含憑證或機敏資料。"});
  const mode = select({now: "立即執行 · 使用本人額度", scheduled: "下次排程 · 由中央重新配對"}, "now");
  view.body.append(note(message), field("操作理由", reason));
  if (timing) view.body.append(field("執行時機", mode));
  view.submit("檢視執行預覽", () => {
    if (!reason.value.trim()) throw new Error("請填寫操作理由。");
    view.close();
    send({reason: reason.value.trim(), mode: mode.value});
  });
}

export async function preview(payload) {
  const data = state.data;
  const {action, mr_id, job_id, worker_id, repo_id} = payload;
  const job = data.jobs.concat(data.archived_repairs || []).find(j => j.job_id === job_id);
  const target = data.mrs.find(m => m.id === mr_id);
  const view = modal(labels[action] + "預覽");
  view.body.append(loading());
  const request = {
    generation: data.generation, expected_control_version: data.control_version, mode: "now", ...payload,
  };
  try {
    const p = await api("/action-previews", request);
    if (!view.dialog.open) return;
    const scope = p.new_repos.map(repo).join("、");
    const onlyExisting = !p.new_repos.length;
    const item = target ? `${repo(target.repo_id)} !${target.iid}` : job ? repo(job.repo_id) :
      worker_id ? worker(worker_id) : repo_id ? repo(repo_id) : "所有已選專案";
    const noWork = onlyExisting && !p.reused.length;
    const blocked = p.blocked_modules || {};
    const skipped = p.skipped_repos.filter(rid => !blocked[rid]).map(repo).join("、");
    const showResults = noWork && !Object.keys(blocked).length;
    view.body.replaceChildren(note(onlyExisting ? "這次不另開工作，原有指派與計費規則保持不變。" :
        (data.mock ? "模擬環境不會產生實際扣款。" : "") + "請確認本次授權的範圍和期限。"),
      ...(skipped ? [note(skipped + " 已有 MR 涵蓋全部範圍，這次略過。")] : []),
      ...Object.entries(blocked).map(([rid, modules]) =>
        note(repo(rid) + " 略過待重開修復的模組 " + modules.join("、") + "。請至工作頁核對原因。", "warn")),
      ...p.reused.map(j => facts([
        ["沿用既有工作", repo(j.repo_id)],
        ["原工作", btn(j.job_id, async () => {
          const {jobDetail} = await import("./tracking.js");
          view.close();
          jobDetail(j.job_id);
        }, "link")],
        ["原計費人／規則", j.payer], ["原輪次", mono(j.cycle_id)],
        ["目前狀態", j.deadline <= data.now ? "原期限已過，等待下次排程" :
          data.jobs.find(row => row.job_id === j.job_id)?.reason || "保留原派工安排"],
        ["原截止時間", date(j.deadline, "full")],
      ])),
      ...(onlyExisting ? [] : [facts([
        ["操作對象", item], ["新增派工範圍", scope],
        ["審查方式", action === "review" ? "額外唯讀複審，使用本人額度" : "每版驗證通過後自動另開唯讀審查，依同一派工規則計費"],
        ["扣款對象／規則", p.payer], ["執行方式", request.mode === "scheduled" ? "下次排程" : "立即執行"],
        ["輪次", mono(p.cycle_id)], ["計費週期", p.period_id], ["截止時間", date(p.deadline, "full")],
        ["預覽有效至", date(p.expires_at, "full")],
        ...(target || p.original_head ? [["來源版本", mono(target?.head_sha || p.original_head)]] : []),
        ...(request.reason ? [["理由", request.reason]] : []),
      ])]), mute(`時間以 ${data.settings.timezone} 顯示。逾期須重新預覽。`));
    const endpoint = mr_id ? `/merge-requests/${path(mr_id)}/${action}` :
      action === "reopen" ? `/repair-chains/${path(p.repair_chain_id)}/reopen` : "/jobs";
    view.submit(showResults ? "查看成果" : noWork ? "查看待重開修復" : onlyExisting ? "查看既有工作" : "確認" + labels[action], async () => {
      const receipt = await api(endpoint, {...request, preview_id: p.preview_id});
      const kept = receipt.reused_job_ids.length;
      done(view, `新增 ${receipt.job_ids.length - kept} 筆工作` + (kept ? `，沿用 ${kept} 筆` : ""));
      document.querySelectorAll("dialog").forEach(d => d.close());
      location.hash = showResults ? "mrs" : "jobs";
    }, "primary", "play");
  } catch (err) {
    view.body.replaceChildren();
    view.fail(err);
  }
}

function scopeText(scope, id) {
  if (scope === "global") return "全部工作機與專案";
  const name = scope === "worker" ? worker(id) : scope === "repo" ? repo(id) : id;
  return scopeName[scope] + " · " + name;
}

export function control(scope, target_id, action = "stop", stop) {
  const data = state.data;
  const title = {stop: scope === "global" ? "全域急停" : "停止" + scopeName[scope], pause: "暫停新派工", cancel: "取消工作", resume: "解除限制"}[action];
  const view = modal(title);
  const reason = el("textarea", {rows: 3, maxlength: 500, required: true, placeholder: "理由會列入稽核紀錄，請勿填寫憑證或個資。"});
  const message = {stop: "中止此範圍內的工作與發佈，等待工作機回報。",
    pause: "保留目前工作，暫停派發新工作。", cancel: "取消後無法復原，已送出的費用仍會對帳。",
    resume: "只解除本次指定的限制。其他停止事件和本機暫停仍會生效。"}[action];
  const others = data.stops.filter(s => s.stop_id !== stop?.stop_id);
  view.body.append(note(message, action === "resume" ? "info" : "warn"),
    facts([["影響範圍", scopeText(scope, target_id)], ["控制版本", data.control_version],
      ...(stop ? [["停止事件", mono(stop.stop_id)], ["停止原因", stop.reason],
        ["其他限制", others.map(s => `${scopeText(s.scope, s.target_id)} · ${s.reason}`).join("、") || "無其他中央限制"],
        ["未決操作", (data.operations || []).map(o => o.id).join("、") || "無"]] : [])]),
    field("操作理由", reason));
  view.submit("確認" + title, async () => {
    if (!reason.value.trim()) throw new Error("請填寫操作理由。");
    await api("/controls", {scope, target_id, action, reason: reason.value.trim(), generation: data.generation,
      expected_control_version: data.control_version, expected_stop_id: stop?.stop_id});
    done(view, title + "已送出");
    document.querySelectorAll("dialog").forEach(d => d.close());
  }, action === "resume" ? "primary" : "danger");
}

export function stopList() {
  const {stops} = state.data;
  if (!stops.length) return null;
  return card(cardTop("生效中的限制", badge(stops.length + " 件", "warn")),
    list("stops", stops, ["停止範圍", "原因", "裝置回報", "操作"], s => [
      stack(scopeText(s.scope, s.target_id), mono(s.stop_id)),
      stack(s.action === "pause" ? "暫停新派工" : "已要求停止", s.reason),
      `已要求 ${s.total} · 已確認 ${s.confirmed} · 未回應 ${s.total - s.confirmed}`,
      btn("解除限制", () => control(s.scope, s.target_id, "resume", s), "small"),
    ], {filters: [["所有範圍", scopeName, s => s.scope]]}));
}

export function dispatchControls() {
  const {stops, repos} = state.data;
  const global = stops.filter(s => s.scope === "global");
  return actions(
    btn("啟動全部", () => preview({action: "run"}), "primary", "play", {
      disabled: !!global.length || !repos.some(r => r.selected), title: "只執行已選專案",
    }),
    btn("暫停派工", () => control("global", "*", "pause"), "", "pause", {disabled: !!global.length}),
    btn("全域急停", () => control("global", "*"), "danger-line", "stop", {disabled: global.some(s => s.action === "stop")}));
}
