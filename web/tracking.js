import {
  el, box, btn, mute, mono, facts, modal, date, money, badge, card, heading, list, stack, actions,
  note, empty, sha, more, pre, loading, h2, span,
} from "./ui.js";
import {state, api, path, preview, control, repo, worker, reasonDialog} from "./actions.js";

export const jobStates = {RUNNING: "執行中", QUEUED: "排隊中", WAITING: "等待中", COMPLETED: "已完成", FAILED: "失敗", CANCELLED: "已取消"};
const phases = {ANALYZE: "分析", OPTIMIZE: "優化", FREEZE: "固定版本", VERIFY: "獨立驗證", REPAIR: "修復", CI: "獨立 CI", PUBLISH: "發佈", REVIEW: "程式碼審查"};
const kinds = {review: "AI 複審", revise: "退回修改", scan: "分析專案", reopen: "重開修復", rerun: "重跑"};
const mrKinds = {optimization:"優化", bug:"既有 Bug 修復", tests:"補足測試"};
const mrStates = {opened: "開啟中", merged: "已合併", closed: "已關閉", stale: "待核對"};
const tones = {RUNNING: "blue", WAITING: "warn", FAILED: "bad", COMPLETED: "ok", merged: "purple", opened: "ok"};
const phase = name => phases[name] || name || "—";
export const jobBadge = j => badge(jobStates[j.state] || j.state, tones[j.state]);
const current = j => ["RUNNING", "WAITING", "QUEUED"].includes(j.state);
const repoOptions = () => Object.fromEntries(state.data.repos.map(r => [r.repo_id, r.name]));

function reviewEvidence(r) {
  if (!r) return null;
  return box("review",
    box("split", stack("自動程式碼審查", (r.files || []).join("、")),
      badge(r.verdict === "pass" ? "未發現阻擋問題" : "未通過", r.verdict === "pass" ? "ok" : "bad")),
    (r.findings || []).map(f => note(`${f.path} 第 ${f.line} 行 · ${f.detail}`, "bad")),
    more("查看審查範圍與限制", facts([
      ["審查版本", mono(r.candidate_sha)], ["審查時間", date(r.created_at, "full")],
      ...Object.entries(r.checks || {}).map(([name, ok]) => [name, ok ? "通過" : "未通過"]),
      ["審查限制", r.limitations], ["Session", mono(r.session_id)],
    ])));
}

function evidence(c) {
  const b = c.benchmark;
  const ci = c.ci?.validation || c.ci;
  const tests = c.validation?.checks || {};
  const testCount = Object.keys(tests).length;
  const unit = b?.unit ? " " + b.unit : "";
  return box("evidence",
    reviewEvidence(c.auto_review),
    c.rejected_reviews?.length > 0 && more("修復前的審查意見", c.rejected_reviews.map(reviewEvidence)),
    b?.before != null && b?.after != null ? box("comparison",
      stack(b.before + unit, "修改前"), span("arrow", "→"), stack(b.after + unit, "修改後"),
      b.speedup != null && badge(Number(b.speedup).toFixed(2) + "×", "ok")) : null,
    facts([["提交", mono(c.head_sha || c.candidate_sha)], ["結論", c.summary], ["指標", b?.metric],
      ["必要測試", testCount ? `通過 ${Object.values(tests).filter(Boolean).length} / ${testCount} 項` : "未提供"],
      ["獨立 CI", Array.isArray(ci?.jobs) ? ci.jobs.map(j => j.name + (j.status === "success" ? " ✓" : " 未通過")).join("、") : ci?.pipeline_id],
      ["限制", c.limitations || c.validation?.limitations || "未提供"]]),
    more("驗證、量測與 CI 證據", pre({validation: c.validation, benchmark: b, ci: c.ci})));
}

export function timeline(events) {
  return box("timeline", events.map(e => box("event " + (["error", "warn", "warning"].includes(e.level?.toLowerCase()) ? "warn" : ""),
    el("time", {title: date(e.created_at, "full")}, date(e.created_at, "time")), box("", e.message))));
}

function jobActions(job) {
  if (current(job)) return btn("取消工作", () => control("job", job.job_id, "cancel"), "danger-line", "stop");
  if (job.blocked_repairs?.length) {
    return actions(job.blocked_repairs.map(entry => btn("重開修復 · " + entry.module,
      () => reasonDialog("重開修復",
        `${entry.module} 無法繼續自動修復。原因為${entry.reason}。新請求會保留原始紀錄。`,
        fields => preview({action: "reopen", job_id: job.job_id, repair_chain_id: entry.repair_chain_id, ...fields})),
      "primary", "undo")));
  }
  if (job.kind !== "scan" || job.state !== "FAILED" || job.repair_chain_id) return mute("此工作已結案");
  return btn("重跑失敗工作", () => preview({action: "rerun", job_id: job.job_id}), "primary", "undo");
}

function jobSummary(result) {
  const {job: j, attempts = [], changes = []} = result;
  const linked = new Set(changes.map(c => c.change_id));
  const mrs = state.data.mrs.filter(m => m.job_id === j.job_id || linked.has(m.id));
  return box("flow",
    box("split", stack(repo(j.repo_id), mono(j.job_id)), jobBadge(j)),
    j.reason && note(j.reason, j.state === "FAILED" ? "bad" : "info"),
    facts([["輪次", j.cycle_id], ["基準版本", mono(j.base_sha)], ["工作類型", kinds[j.kind] || j.kind],
      ["最近斷點", j.last_checkpoint ? [j.last_checkpoint.module, phase(j.last_checkpoint.phase),
        date(j.last_checkpoint.created_at, "full")].join(" · ") : "尚無已確認的階段"],
      ["核准模型", j.model], ["截止時間", date(j.deadline, "full")], ["目前階段", phase(j.phase)], ["工作機", worker(j.worker_id)], ["修復次數", `${j.repair_count || 0} / 3`],
      ["已結算費用", j.amount_usd == null ? "無可用明細" : money(j.amount_usd)], ["更新時間", date(j.updated_at, "full")]]),
    mrs.length > 0 && actions(mrs.map(m => btn("查看成果 !" + m.iid, () => mrDetail(m.id), "small", "mr"))),
    more(`執行與交接（${attempts.length}）`, attempts.map(a => box("entry",
      stack(worker(a.worker_id), date(a.started_at, "full")), phase(a.phase), a.outcome || "進行中"))),
    changes.map(c => more(`${c.module || "候選"} · ${c.state} · 修復 ${c.repair_count || 0} 次`, evidence(c))));
}

export function jobDetail(id) {
  const view = modal("工作詳情", true);
  const endpoint = "/jobs/" + path(id);
  const summary = box("flow", loading());
  const log = box("logs");
  const status = box("status");
  view.body.append(summary, box("split", h2("即時日誌"), status), log);
  let last;
  const history = new Map();
  let lastEvent;
  let previous;
  let timer;

  async function refresh() {
    if (!view.dialog.open) return;
    try {
      const result = await api(endpoint);
      if (!view.dialog.open) return;
      const signature = JSON.stringify([result.job, result.attempts, result.changes]);
      if (signature !== previous) {
        const expanded = [...summary.querySelectorAll("details")].map(d => d.open);
        summary.replaceChildren(jobSummary(result));
        summary.querySelectorAll("details").forEach((d, i) => { d.open = !!expanded[i]; });
        view.footer.replaceChildren(btn("關閉", view.close), jobActions(result.job));
        previous = signature;
      }
      const events = lastEvent == null ? result.events || [] :
        (await api(endpoint + "/events?after=" + path(lastEvent))).events;
      if (!view.dialog.open) return;
      events.sort((a,b) => String(a.id).localeCompare(String(b.id)));
      if (events.length && lastEvent !== events.at(-1).id) {
        const stick = !last || log.scrollTop + log.clientHeight >= log.scrollHeight - 16;
        for (const event of events) history.set(event.id, event);
        log.replaceChildren(timeline([...history.values()]));
        if (stick) log.scrollTop = log.scrollHeight;
        lastEvent = events.at(-1).id;
      } else if (!lastEvent) log.replaceChildren(mute("尚無工作事件"));
      last = new Date();
      status.replaceChildren(mute("更新於 " + date(last, "time")));
      if (!current(result.job)) return;
    } catch (err) {
      if (!view.dialog.open) return;
      status.replaceChildren(note(`工作紀錄讀取失敗，${err.message}。上次成功 ${date(last, "time")}`, "bad"));
    }
    timer = setTimeout(refresh, 3000);
  }
  view.dialog.addEventListener("close", () => clearTimeout(timer));
  refresh();
}

export function jobRow(j) {
  return [
    stack(btn(repo(j.repo_id), () => jobDetail(j.job_id), "link"), kinds[j.kind] || j.kind),
    jobBadge(j), phase(j.phase), worker(j.worker_id), date(j.updated_at),
    btn("詳情", () => jobDetail(j.job_id), "small"),
  ];
}
export const jobColumns = ["專案", "狀態", "階段", "工作機", "最後更新", "紀錄"];
export function jobs() {
  const data = state.data;
  const blocked = data.jobs.filter(j => !current(j) && j.blocked_repairs?.length);
  const archived = data.archived_repairs || [];
  return [
    heading("工作", `共 ${data.jobs.length} 筆 · 查看任務階段、交接紀錄和驗證證據`, btn("啟動全部", () => preview({action: "run"}), "primary", "play")),
    ...(blocked.length || archived.length ? [card(h2("待重開修復"),
      [...blocked, ...archived].map(j => box("entry",
        stack(repo(j.repo_id), archived.includes(j) ? "原工作明細已到期" :
          btn("原工作紀錄", () => jobDetail(j.job_id), "link")),
        j.blocked_repairs.map(b => b.module + " · " + b.reason).join("、"), jobActions(j))))] : []),
    card(list("jobs", data.jobs, [...jobColumns.slice(0, 4), "基準", "修復", ...jobColumns.slice(4)], j => {
      const cells = jobRow(j);
      cells.splice(4, 0, sha(j.base_sha), `${j.repair_count || 0} / 3`);
      return cells;
    }, {
      search: j => [j.job_id, repo(j.repo_id), j.module, j.base_sha, j.worker_id, j.reason, j.cycle_id].join(" "),
      placeholder: "搜尋專案、工作或版本", filters: [["所有狀態", jobStates, j => j.state], ["所有階段", phases, j => j.phase]],
      blank: empty("尚無工作", "勾選專案後，等待排程或手動啟動工作。"),
    })),
  ];
}

export function risk(m) {
  if (m.conflict || m.has_conflicts) return "conflict";
  if (m.state === "stale" || m.stale || m.evidence_valid === false || m.validation?.candidate_sha && m.validation.candidate_sha !== m.head_sha || m.ci?.candidate_sha && m.ci.candidate_sha !== m.head_sha) return "expired";
  if (m.ci?.passed === false || m.ci?.status === "failed" || m.validation?.passed === false || m.validation?.failed > 0 || m.ci?.failed > 0) return "regression";
  if (!m.auto_review || !m.validation || !m.ci || !Object.keys(m.validation).length || !Object.keys(m.ci).length) return "missing";
  if (m.state === "opened") return m.ready_for_final === true ? "ready" : "blocked";
  return "normal";
}
const riskNames = {ready: "待人工把關", blocked: "暫緩合併", normal: "已結案", conflict: "衝突", expired: "證據過期", regression: "測試退化", missing: "待驗證"};

function gitlab(m) {
  try {
    const url = new URL(m.url, location.origin);
    if (url.origin === location.origin && url.pathname.startsWith("/mock-gitlab/") ||
        !state.data.mock && url.protocol === "https:") {
      return el("a", {class: "btn", target: "_blank", href: url.href, rel: "noopener noreferrer"}, "前往 GitLab ↗");
    }
  } catch { /* Do not create a link for malformed URLs. */ }
  return mute("連結無法使用");
}

export async function mrDetail(id) {
  const view = modal("成果詳情", true);
  view.body.append(loading());
  try {
    const m = await api("/merge-requests/" + path(id));
    if (!view.dialog.open) return;
    const rating = risk(m);
    const head = {mr_id: id, expected_head_sha: m.head_sha};
    const revise = () => reasonDialog("退回 AI 修改", "修改將在原分支追加提交，重新驗證並更新原 MR。",
      fields => preview({action: "revise", ...head, ...fields}), true);
    const history = m.history || [];
    view.body.replaceChildren(
      box("split", stack(`${repo(m.repo_id)} !${m.iid}`, `${m.module} · ${mrKinds[m.kind] || m.kind}`), badge(mrStates[m.state], tones[m.state])),
      rating === "ready" ? note("本版已通過自動審查、必要測試與獨立 CI。請核對差異與業務需求，再到 GitLab 決定是否合併。", "ok") :
        rating !== "normal" && note(m.final_blocker || riskNames[rating] + "，請重新核對版本。", "warn"),
      facts([["基準", mono(m.base_sha)], ["來源版本", mono(m.head_sha)], ["更新時間", date(m.updated_at, "full")]]),
      h2("本版實測與驗收"),
      rating === "expired" ? mute("找不到與目前版本相符的有效證據。") : evidence(m),
      more("查看差異", pre(m.patch || "此版本沒有可檢視的差異。")),
      more(`歷次修改（${history.length}）`, history.map((h, i) =>
        more(`第 ${i + 1} 版 · ${h.head_sha.slice(0, 9)} · ${date(h.created_at, "full")}`,
          facts([["來源版本", mono(h.head_sha)], ["版本編號", mono(h.revision_id)],
            ["驗證批次", mono(h.validation_id)], ["輪次", mono(h.cycle_id)]]),
          h.ci ? [evidence(h), btn("檢視原工作", () => jobDetail(h.job_id), "small")] :
            [mute(h.summary), note("本版明細已到期或缺少對應的驗證紀錄。", "warn")]))),
      h2("額外複審紀錄"),
      ...(m.reviews?.length ? m.reviews.map(r => box("review",
        box("split", badge(rating !== "expired" && r.head_sha === m.head_sha ? "目前版本" : "已過期", rating !== "expired" && r.head_sha === m.head_sha ? "ok" : "warn"),
          sha(r.head_sha), mute(date(r.created_at, "full"))), el("p", {}, r.summary))) : [mute("尚無複審意見。")]));
    view.footer.append(btn("退回 AI 修改", revise, "", "undo", {disabled: m.state !== "opened"}),
      btn("AI 複審", () => preview({action: "review", ...head}), "", "spark", {disabled: m.state !== "opened"}), gitlab(m));
  } catch (err) {
    view.body.replaceChildren();
    view.fail(err);
  }
}

export function results() {
  const data = state.data;
  const cycles = Object.fromEntries(data.reports.filter(r => r.mode === "scheduled").map(r =>
    [r.cycle_id, "排程 " + date(r.started_at)]));
  const rows = [...data.mrs].sort((a,b) => Number(risk(b) === "ready") - Number(risk(a) === "ready"));
  const kinds = Object.fromEntries(rows.map(m => [m.kind, mrKinds[m.kind] || m.kind]));
  return [
    heading("成果", "優先顯示通過自動審查、必要測試與獨立 CI 的版本。核准與合併在 GitLab 完成。"),
    card(list("mrs", rows, ["專案／合併請求", "模組／類別", "實測結果", "審查與驗證", "來源版本", "GitLab", "額外複審", "操作"], m => {
      const rating = risk(m);
      const reviewed = rating !== "expired" && m.reviews?.some(r => r.head_sha === m.head_sha);
      return [
        btn(`${repo(m.repo_id)} !${m.iid}`, () => mrDetail(m.id), "link"),
        stack(m.module, mrKinds[m.kind] || m.kind), ["normal", "ready"].includes(rating) ? (m.benchmark?.speedup != null ? Number(m.benchmark.speedup).toFixed(2) + "×" : m.summary) : "—",
        badge(riskNames[rating], rating === "ready" ? "ok" : rating === "normal" ? "" : "warn"), sha(m.head_sha),
        badge(mrStates[m.state], tones[m.state]), reviewed ? "已複審" : m.reviews?.length ? "已過期" : "—",
        btn("詳情", () => mrDetail(m.id), "small"),
      ];
    }, {
      search: m => [m.module, m.iid, repo(m.repo_id), m.head_sha].join(" "), placeholder: "搜尋模組、IID 或版本",
      filters: [["所有專案", repoOptions(), m => m.repo_id], ["所有類別", kinds, m => m.kind],
        ["所有風險", riskNames, risk],
        ...(Object.keys(cycles).length ? [["所有輪次", cycles, m => m.cycle_ids, state.reviewCycle || ""]] : []),
        ["所有狀態", {pending:"待審及待核對", merged:mrStates.merged, closed:mrStates.closed},
          m => ["opened", "stale"].includes(m.state) ? "pending" : m.state, "pending"]],
      blank: empty("尚無合併請求", "通過獨立驗證、自動審查與 CI 的成果會顯示在這裡。"),
    })),
  ];
}
