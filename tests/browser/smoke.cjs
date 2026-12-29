/**
 * Standalone, local-only end-to-end test. Run from the project root with Node 20+,
 * Playwright and Chromium available (no npm dependency in the production console).
 *   node tests/browser/smoke.cjs
 * For an existing Chrome installation set BROWSER_CHANNEL=chrome.
 * The server binds an ephemeral loopback port. All test data is disposable.
 */
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const {randomUUID} = require("node:crypto");
const {once} = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");
const temp = fs.mkdtempSync(path.join(os.tmpdir(), "overtime-ui-"));
const password = randomUUID();
const children = [];
const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith("OVERTIME_")));

function python(module, args, extra = {}) {
  const child = spawn("python3", ["-B", "-m", "overtime." + module, ...args], {
    cwd: root, env: {...env, ...extra}, stdio: ["pipe", "pipe", "inherit"],
  });
  children.push(child);
  return child;
}

async function serverUrl() {
  const child = python("server", ["--port", "0", "--data", path.join(temp, "central")], {OVERTIME_ADMIN_PASSWORD: password});
  for await (const chunk of child.stdout) {
    const url = chunk.toString().match(/http:\/\/127\.0\.0\.1:\d+/);
    if (url) return url[0];
  }
  throw new Error("Local mock server failed to start");
}

async function shutdown() {
  for (const child of children.reverse()) {
    if (child.exitCode !== null || child.signalCode || !child.pid) continue;
    const exited = once(child, "exit");
    child.kill("SIGINT");
    await exited;
  }
  fs.rmSync(temp, {recursive:true, force:true});
}

async function smoke() {
  const url = await serverUrl();
  const browser = await chromium.launch({channel: process.env.BROWSER_CHANNEL, headless:true,
    args:["--disable-background-networking"]});
  try {
    const context = await browser.newContext({viewport:{width:1440,height:940}, locale:"zh-TW"});
    const page = await context.newPage();
    page.setDefaultTimeout(6500);
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    await page.context().route("**/*", route => {
      if (new URL(route.request().url()).origin !== url) {
        errors.push("unexpected non-local URL");
        return route.abort();
      }
      return route.continue();
    });
    const button = name => page.getByRole("button", {name, exact:true});
    const click = name => button(name).last().click();
    const text = label => page.getByText(label, {exact:true});
    const visible = async label => text(label).first().waitFor({state:"visible"});
    const nav = async name => {
      await page.getByRole("navigation").getByRole("link", {name, exact:true}).click();
      await page.getByRole("heading", {name, exact:true}).first().waitFor();
    };
    const signIn = async () => {
      await page.getByLabel("密碼", {exact:true}).fill(password);
      await click("登入管理後台");
      await page.getByRole("navigation").waitFor();
    };
    const dialog = page.locator("dialog[open]").last();
    const close = () => page.keyboard.press("Escape");
    const submit = async name => {
      await click(name);
      await page.locator("dialog[open]").last().waitFor({state:"hidden"});
    };

    await page.goto(url);
    await page.getByLabel("密碼", {exact:true}).fill("incorrect");
    await click("登入管理後台");
    await page.getByText(/登入資料不符/).waitFor();
    await signIn();
    await visible("加入第一台工作機");
    await click("建立工作機");
    await page.getByPlaceholder("例如 alice").fill("admin");
    await click("產生註冊碼");
    const code = await dialog.locator("code").textContent();
    assert.ok(code.length >= 12);
    await submit("完成");
    await page.locator("code.secret").waitFor({state:"detached"});
    const workspace = path.join(temp, "worker");
    const registration = python("worker", ["--state", workspace, "--server", url, "register",
      "--subject", "admin", "--name", "browser-worker", "--consent"]);
    const registrationDone = once(registration, "exit");
    registration.stdin.end(code + "\n");
    assert.equal((await registrationDone)[0], 0);
    await click("立即更新");
    await nav("工作機");
    await visible("browser-worker");
    await click("browser-worker");
    await visible("綁定帳號");
    await close();
    console.log("PASS sign-in, one-time registration and worker details");

    await nav("專案");
    await click("同步 GitLab");
    await submit("開始同步");
    await page.getByPlaceholder("搜尋專案、路徑或分支").fill("search-api");
    await click("search-api");
    assert.equal(await dialog.locator(".step-grid input:checked").count(), 9);
    await dialog.getByText("納入派工").click();
    await click("全部清除");
    await dialog.getByText("效能挑戰").click();
    await submit("儲存設定");
    await visible("1 / 9 項");
    await click("登出");
    await signIn();
    await nav("專案");
    assert.equal(await page.getByLabel("派工 search-api").isChecked(), true);
    await visible("1 / 9 項");
    console.log("PASS sync, nine initial steps, selection persisted after sign-in");

    await nav("模板");
    await button("編輯").first().click();
    const original = await dialog.locator("textarea").inputValue();
    await dialog.locator("textarea").fill(original + "\n<img src=invalid> {repo}");
    assert.equal(await dialog.locator("img").count(), 0);
    await submit("發佈新版本");
    await visible("v2");
    await button("編輯").first().click();
    await dialog.getByText("版本紀錄與回復").click();
    await button("檢視版本").last().click();
    await submit("回復至此版本");
    await page.locator("main").getByText("v2", {exact:true}).waitFor({state:"hidden"});
    await nav("設定");
    await click("編輯設定");
    // Two tabs edit the same version. The older one cannot silently override it.
    const second = await page.context().newPage();
    await second.goto(url + "/#settings");
    await second.getByRole("button", {name:"編輯設定"}).click();
    await second.getByLabel("工作時段（小時）").fill("54");
    await dialog.getByLabel("工作時段（小時）").fill("52");
    await submit("儲存設定");
    await visible("52 小時");
    await second.getByRole("button", {name:"儲存設定"}).click();
    await second.getByRole("button", {name:"重新載入並核對"}).click();
    await second.getByText("52 小時", {exact:true}).waitFor();
    await second.close();
    console.log("PASS escaped template preview, publish, restore and stale settings rejection");

    await nav("系統總覽");
    await click("暫停派工");
    await dialog.locator("textarea").fill("測試暫停");
    await submit("確認暫停新派工");
    await visible("測試暫停");
    await visible("已要求 1 · 已確認 0 · 未回應 1");
    assert.equal(await button("啟動全部").isDisabled(), true);
    await click("解除限制");
    await dialog.locator("textarea").fill("恢復測試");
    await submit("確認解除限制");
    await nav("設定");
    const audit = page.getByPlaceholder("搜尋紀錄");
    await audit.fill("恢復測試");
    await visible("恢復測試");
    const stopId = await page.getByText(/^stop-/).first().textContent();
    await audit.fill(stopId);
    await visible("測試暫停");
    await visible("恢復測試");
    await audit.fill("");
    await nav("系統總覽");
    await click("啟動全部");
    await visible("新增派工範圍");
    await button("確認啟動工作").click();
    await page.getByRole("heading", {name:"工作", exact:true}).waitFor();
    await click("啟動全部");
    await visible("沿用既有工作");
    await visible("原計費人／規則");
    assert.equal(await button("確認啟動工作").count(), 0);
    await dialog.getByRole("button", {name: /^job-/}).click();
    await visible("即時日誌");
    python("worker", ["--state", workspace, "run", "--interval", "0.4"]);
    console.log("PASS repeated start shows original payer, cycle and job link");
    await dialog.getByText("已完成", {exact:true}).waitFor({timeout:55000});
    await dialog.getByText("最近斷點", {exact:true}).waitFor();
    assert.ok(await dialog.locator(".event").count() >= 2);
    await close();
    await click("立即更新");
    await nav("成果");
    await page.locator("table").getByText("待人工把關", {exact:true}).waitFor();
    await button("詳情").first().click();
    await visible("本版實測與驗收");
    await dialog.getByText("自動程式碼審查", {exact:true}).first().waitFor();
    await dialog.getByText("查看審查範圍與限制", {exact:true}).first().click();
    await dialog.getByText("既有測試未修改", {exact:true}).first().waitFor();
    await dialog.getByText(/本版已通過自動審查/).waitFor();
    await click("AI 複審");
    await visible("扣款對象／規則");
    await click("確認AI 複審");
    await page.getByRole("heading", {name:"工作", exact:true}).waitFor();
    await text("AI 複審").first().waitFor();
    await page.getByText("已完成", {exact:true}).nth(1).waitFor({timeout:30000});
    await nav("成果");
    await visible("已複審");
    console.log("PASS pause/resume, preview, live events, CI, MR and read-only review");

    await button("詳情").first().click();
    const originalLink = await dialog.getByRole("link", {name:/前往 GitLab/}).getAttribute("href");
    await click("退回 AI 修改");
    await dialog.locator("textarea").fill("請重新量測效能並補上測試依據");
    await click("檢視執行預覽");
    await visible("扣款對象／規則");
    await click("確認退回 AI 修改");
    await page.getByRole("heading", {name:"工作", exact:true}).waitFor();
    await page.getByText("已完成", {exact:true}).nth(2).waitFor({timeout:55000});
    await nav("成果");
    await visible("已過期");
    await page.locator("table").getByText("待人工把關", {exact:true}).waitFor();
    assert.equal(await button("詳情").count(), 1);
    await button("詳情").click();
    const updatedLink = await dialog.getByRole("link", {name:/前往 GitLab/}).getAttribute("href");
    assert.equal(updatedLink, originalLink);
    await dialog.getByText("歷次修改（2）", {exact:true}).click();
    for (const version of [1, 2]) {
      const header = dialog.getByText(new RegExp("^第 " + version + " 版 ·"));
      await header.click();
      const revision = header.locator("..");
      await revision.getByText("獨立 CI", {exact:true}).waitFor();
      await revision.getByRole("button", {name:"檢視原工作"}).waitFor();
      await header.click();
    }
    await close();
    await nav("工作");
    await button("詳情").last().click();
    await dialog.getByRole("button", {name:/查看成果 !/}).first().waitFor();
    await close();
    console.log("PASS revise in place, head change invalidated earlier review, original job links to MR");

    await nav("系統總覽");
    await click("啟動全部");
    await dialog.getByText(/已有 MR 涵蓋全部範圍/).waitFor();
    await click("查看成果");
    await page.getByRole("heading", {name:"成果", exact:true}).waitFor();
    assert.equal(await button("詳情").count(), 1);
    console.log("PASS covered scope offers existing results without new work");

    await nav("專案");
    await click("search-api");
    await dialog.getByText("既有 Bug 修復").click();
    await dialog.getByLabel("模擬情境").selectOption("broken");
    await submit("儲存設定");
    await visible("2 / 9 項");
    await nav("工作");
    await click("啟動全部");
    await click("確認啟動工作");
    await page.getByRole("heading", {name:"待重開修復"}).waitFor({timeout:55000});
    await click("啟動全部");
    await dialog.getByText(/略過待重開修復的模組 sort/).waitFor();
    await click("查看待重開修復");
    await dialog.waitFor({state:"hidden"});
    assert.equal(await button("詳情").count(), 4);
    await click("重開修復 · sort");
    await dialog.locator("textarea").fill("確認僅重開失敗的問題");
    await click("檢視執行預覽");
    await button("確認重開修復").waitFor();
    await close();
    console.log("PASS exhausted modules skip new jobs and retain explicit repair controls");

    const gitlab = await context.newPage();
    await gitlab.goto(updatedLink);
    await gitlab.getByText(/本版已通過自動審查/).waitFor();
    await gitlab.getByRole("heading", {name:/opened/}).waitFor();
    gitlab.once("dialog", prompt => prompt.accept());
    await gitlab.getByRole("button", {name:"模擬人工合併"}).click();
    await gitlab.getByRole("heading", {name:/merged/}).waitFor();
    await gitlab.close();
    console.log("PASS automatic review and checks on updated MR, explicit human merge");

    await nav("系統總覽");
    await click("全域急停");
    await dialog.locator("textarea").fill("確認原裝置已回應");
    await submit("確認全域急停");
    await text("已要求 1 · 已確認 1 · 未回應 0").first().waitFor({timeout:15000});
    await nav("工作機");
    await click("browser-worker");
    await dialog.getByText(/stop-.*已回應/).waitFor();
    await close();
    console.log("PASS worker stop acknowledged on a subsequent heartbeat");

    await nav("系統總覽");
    await click("月報");
    await page.locator(".report-content").getByText("已隱藏", {exact:true}).waitFor();
    await click("週報");
    await page.getByPlaceholder("搜尋期間或輪次").waitFor();
    await page.locator(".report-content").getByRole("button", {name:"詳情"}).first().click();
    for (const label of ["無改善項目", "無法判定項目", "跨機交接次數", "最後觀測餘額", "新建 MR 合併率"]) {
      await dialog.getByText(label, {exact:true}).waitFor();
    }
    await close();
    await page.setViewportSize({width:390, height:844});
    assert.ok((await button("search-api").first().boundingBox()).height < 32);
    for (const name of ["工作機", "專案", "工作", "成果", "模板", "設定", "系統總覽"]) {
      await click("選單");
      await nav(name);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), name);
    }
    assert.deepEqual(errors, []);
    console.log("PASS weekly and monthly reports, single-account suppression and all seven mobile layouts");
  } finally {
    await browser.close();
  }
}

smoke().finally(shutdown).catch(err => { console.error(err); process.exitCode = 1; });
