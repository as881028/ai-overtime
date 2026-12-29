import {svg, icon} from "./icons.js";
import {
  el, box, btn, mute, mono, facts, modal, date, money, badge, card, heading, list, stack, actions, link, pct,
  note, empty, table, loading, span, cardTop, segmented, more, pre,
} from "./ui.js";
import {state, api, stopList, dispatchControls} from "./actions.js";
import {jobStates, jobColumns, jobRow, timeline} from "./tracking.js";
import {schedule} from "./config.js";
import {register} from "./resources.js";

const palette = {COMPLETED: "#10856f", RUNNING: "#4a80db", QUEUED: "#a9bbc2", WAITING: "#e4a342", FAILED: "#df6860", CANCELLED: "#8a8d9b"};
const colors = ["#10856f", "#4a80db", "#de755d"];

function metric(title, value, sub, symbol, tone, href) {
  return el("a", {class: "metric card", href}, box("split", title, span("tile " + tone, icon(symbol, 19))),
    box("figure", value), mute(sub));
}

function distribution(jobs) {
  const ring = svg("svg", {viewBox: "0 0 160 160", "aria-hidden": true});
  const circle = {cx: 80, cy: 80, r: 68, fill: "none", "stroke-width": 15};
  ring.append(svg("circle", {...circle, stroke: "#edf2f1"}));
  const legend = box("legend");
  let offset = 0;
  const active = Object.keys(palette).map(key => [key, jobs.filter(j => j.state === key).length]);
  for (const [key, count] of active) {
    if (!count && ["QUEUED", "CANCELLED"].includes(key)) continue;
    if (count) {
      const length = count * 100 / jobs.length;
      const gap = length < 100 ? Math.min(length / 4, 1) : 0;
      ring.append(svg("circle", {...circle, stroke: palette[key], pathLength: 100, "stroke-dasharray": `${length - gap} 100`,
        "stroke-dashoffset": -offset, transform: "rotate(-90 80 80)"}));
      offset += length;
    }
    legend.append(box("legend-row", swatch(palette[key]), jobStates[key], el("strong", {}, count)));
  }
  return box("distribution", box("ring", ring, stack(jobs.length, "工作總數")), legend);
}

function swatch(color) {
  return svg("svg", {width: 10, height: 10, "aria-hidden": true}, svg("circle", {cx: 5, cy: 5, r: 4.5, fill: color}));
}

function trend(reports) {
  const points = [...reports].sort((a,b) => String(a.started_at).localeCompare(String(b.started_at))).slice(-8);
  if (!points.length) return empty("尚無輪次紀錄", "第一輪執行後即可追蹤工作數量和成果。");
  const keys = ["job_count", "mr_count", "failed"];
  const names = ["工作", "合併請求", "失敗"];
  const max = Math.max(4, ...points.flatMap(r => keys.map(k => Number(r[k] || 0))));
  const step = Math.ceil(max / 4);
  const chart = svg("svg", {viewBox: "0 0 540 188", role: "img", "aria-label": "最近八輪工作、合併請求和失敗數量"});
  const coordinate = (i, n) => points.length === 1 ? 282 : 32 + i * 488 / (n - 1);
  const y = v => 158 - v / step * 36;
  for (let i = 0; i <= 4; i++) {
    const axis = y(i * step);
    chart.append(svg("line", {x1: 32, x2: 520, y1: axis, y2: axis, stroke: "#e1e8e7", "stroke-dasharray": "3 4"}),
      svg("text", {x: 21, y: axis + 4, "text-anchor": "end"}, String(i * step)));
  }
  const legend = actions(names.map((name, i) => span("series", swatch(colors[i]), name)));
  keys.forEach((key, k) => {
    const coords = points.map((r,i) => [coordinate(i, points.length), y(r[key] || 0)]);
    if (points.length > 1) chart.append(svg("polyline", {
      points: coords.map(p => p.join(",")).join(" "), fill: "none", stroke: colors[k], "stroke-width": 2.5, "stroke-linejoin": "round",
    }));
    coords.forEach(([x, cy], i) => {
      const r = points[i];
      if (k === 0) chart.append(svg("text", {x, y: 182, "text-anchor": "middle"}, date(r.started_at, "day")));
      const title = svg("title", {}, date(r.started_at) + " · " + names[k] + " " + r[key]);
      if (points.length > 1) chart.append(svg("circle", {cx: x, cy, r: 4.2, fill: colors[k], stroke: "white", "stroke-width": 1.6}, title));
      else chart.append(svg("rect", {x: x + (k - 1) * 48 - 18, y: cy, width: 36, height: Math.max(2, 158 - cy), rx: 3, fill: colors[k]}, title));
    });
  });
  return box("trend", legend, chart);
}

function reportView(r) {
  const view = modal("報表詳情", true);
  const display = r.details_expired || r.expired ? "明細已到期" : "無可用明細或群組受保護";
  view.body.append(facts([
    ["輪次", mono(r.cycle_id)], ["起始時間", date(r.started_at, "full")], ["截止時間", date(r.deadline, "full")],
    ["產生時間", date(r.generated_at, "full")], ["更新時間", date(r.updated_at, "full")],
    ["資料完整度", r.complete == null ? "未提供" : r.complete ? "完整" : "不完整"],
    ["總工作", r.job_count], ["已完成／失敗", `${r.completed} / ${r.failed}`], ["等待中", r.waiting],
    ["取消工作", r.cancelled], ["轉下輪接續", r.carried_forward], ["跨機交接次數", r.handoffs],
    ["無改善項目", r.no_gain], ["無法判定項目", r.inconclusive], ["失敗項目", r.failed_changes],
    ["首次驗證通過", r.first_pass],
    ["修復後通過", r.repaired], ["已用盡修復", r.exhausted], ["既有 Bug 修復", r.bugs],
    ["開啟／已關閉", `${r.opened} / ${r.closed}`], ["更新既有 MR", r.updated_mrs],
    ["MR／已合併", `${r.mr_count} / ${r.merged}`], ["新建 MR 合併率", pct(r.merge_percent)],
    ["已完成複審", r.reviews], ["退回修改工作", r.revisions], ["未決用量", r.unknown_count],
    ["額度讀取失敗人數", r.unreadable_accounts],
    ["起始額度", r.starting_usd == null ? display : money(r.starting_usd)],
    ["已結算用量", r.spent_usd == null ? display : money(r.spent_usd)],
    ["使用率", pct(r.usage_percent)],
    ["最後觀測餘額", r.remaining_usd == null ? display : money(r.remaining_usd)],
    ["最近觀測時間", r.last_balance_at ? date(r.last_balance_at, "full") : "—"],
  ]), mute("無改善、無法判定和失敗以變更項目計數。跨機接手計入新工作機取得執行權的輪次。餘額依各帳號最後有效讀值彙整，包含個人另行使用的影響。"),
  more("完整工程統計", pre(r)));
}

function reports() {
  const holder = box("report-content");
  const groups = {week: "週報", month: "月報", cycle: "各輪次"};
  const tabs = box("");
  let active = "cycle";
  function show(rows) {
    holder.replaceChildren(list("reports-" + active, rows,
      ["期間", "工作數", "已完成", "失敗", "MR／已合併", "已結算用量", "使用率", "操作"], r => [
        stack(r.cycle_id, date(r.started_at)), r.job_count, r.completed, r.failed, `${r.mr_count} / ${r.merged}`,
        r.expired || r.details_expired ? "明細已到期" : r.spent_usd == null ? "已隱藏" : money(r.spent_usd),
        pct(r.usage_percent), btn("詳情", () => reportView(r), "small"),
      ], {
        search: r => [r.cycle_id, r.mode, date(r.started_at, "full")].join(" "), placeholder: "搜尋期間或輪次",
        blank: empty("尚未產生報表"), size: 5,
      }));
  }
  async function load(group) {
    active = state.reportGroup = group;
    tabs.replaceChildren(segmented(groups, active, load));
    if (group === "cycle") { show(state.data.reports); return; }
    holder.replaceChildren(loading());
    try {
      const data = await api("/reports?group=" + group);
      if (active === group) show(data.reports);
    } catch (err) {
      if (active === group) holder.replaceChildren(note(`${groups[group]}讀取失敗，${err.message}`, "bad"));
    }
  }
  load(state.reportGroup || "cycle");
  const weekly = [...(state.data.weekly || [])].sort((a,b) => String(b.started_at).localeCompare(String(a.started_at)));
  const summary = weekly[0];
  return card(cardTop("成果報表", tabs),
    summary && box("padded", note(`週一彙整 · ${date(summary.started_at)} 排程共 ${summary.job_count} 筆工作、${summary.mr_count} 筆 MR。無改善 ${summary.no_gain} 項、無法判定 ${summary.inconclusive} 項、交接 ${summary.handoffs} 次。${summary.unknown_count ? "尚有 " + summary.unknown_count + " 筆待對帳。" : ""}產生於 ${date(summary.generated_at)}，資料更新於 ${date(summary.updated_at)}。`)),
    holder, box("footnote", "金額依已結算收據歸屬。明細到期或群組可能識別個人時，金額與使用率會隱藏。"));
}

export function dashboard() {
  const d = state.data;
  const ready = d.ready_count ?? d.workers.filter(w => w.state === "ready").length;
  const active = d.jobs.filter(j => j.state === "RUNNING");
  const waiting = d.jobs.filter(j => ["WAITING", "QUEUED"].includes(j.state));
  const pending = d.mrs.filter(m => m.ready_for_final);
  const blockedMRs = d.mrs.filter(m => ["opened", "stale"].includes(m.state) && !m.ready_for_final);
  const selected = d.repos.filter(r => r.selected);
  const latest = d.reports[0];
  const recent = d.reports.find(r => r.cycle_id === d.last_scheduled_cycle_id);
  const period = recent?.deadline ? "最近排程 " + date(recent.started_at) + " – " + date(recent.deadline) : schedule(d.settings);
  const events = d.events.slice(0, 5);
  const blocked = [...new Set(waiting.map(j => j.reason).filter(Boolean))];
  return [
    heading("系統總覽", actions(icon("calendar", 15), [period, d.settings.timezone, d.period_id].join(" · ")), dispatchControls()),
    stopList(),
    !d.workers.length && box("onboarding", stack("加入第一台工作機", "以一次性碼註冊模擬裝置，即可開始派工。"), btn("建立工作機", register, "", "plus")),
    !selected.length && d.workers.length > 0 && box("onboarding", stack("選擇工作範圍", "請先選取專案，再設定工作項目。"), link("選擇專案", "#repos", "btn")),
    box("metrics",
      metric("就緒工作機", [ready, span("denom", " / " + d.workers.length)], "已註冊 " + d.workers.length + " 台", "monitor", "ok", "#workers"),
      metric("可用餘額", d.remaining_usd == null ? span("hidden-total", "已隱藏") : money(d.remaining_usd), d.remaining_usd == null ? "明細不足或群組受保護" : "同帳號多機只計算一次", "wallet", "blue", "#workers"),
      metric("執行中工作", active.length, `${waiting.length} 筆等待中 · ${selected.length} 個已選專案`, "pulse", "purple", "#jobs"),
      metric("待人工把關", pending.length, `${blockedMRs.length} 筆需核對 · ${d.mrs.filter(m => m.state === "merged").length} 筆已合併`, "mr", "warn", "#mrs")),
    box("dash-grid",
      card(cardTop("工作趨勢", mute(latest ? "最近 " + Math.min(d.reports.length, 8) + " 輪" : "")), trend(d.reports)),
      card(cardTop("工作分布", link("全部工作 →", "#jobs")), distribution(d.jobs))),
    blocked.length > 0 && note("工作等待原因 · " + blocked.join("、"), "warn"),
    box("dash-grid",
      card(cardTop("最近工作", link("查看全部 →", "#jobs")),
        d.jobs.length ? table(jobColumns, d.jobs.slice(0, 5).map(jobRow)) : empty("尚無工作", "選取專案後即可開始派工。")),
      card(cardTop("最近動態", link("稽核紀錄 →", "#settings")),
        events.length ? timeline(events) : empty("目前沒有動態"))),
    reports(),
  ];
}
