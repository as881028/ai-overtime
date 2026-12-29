# 執行、驗證與接手

[首頁](../README.md)　/　[驗收案例](13-acceptance-tests.md)　/　[公司整合待查證清單](14-company-integration.md)

## 先看一次結果

依[本機試跑](../README.md)啟動後，從**工作**查看 `search-api` 的三張工作單。首次掃描涵蓋三個獨立變更，接著是唯讀複審和退回修改。到**成果**開啟搜尋 MR，核對提交歷史、測試證據與舊版本複審。點進模擬 GitLab 可手動改變 MR 狀態，合併只模擬外部狀態。程式不改寫主分支。

要手動派工，另開一份全新資料，不執行 demo。在**工作機**簽發一次性碼，依 [Worker 操作指南](worker-guide.md)登記並持續執行。從**專案**同步、勾選範圍並儲存。按下啟動後先核對計費人、期限及範圍，才確認派工。以 `admin` 身分登記一台測試裝置，才能接下管理員本人發起的立即複審或修改。設定與模板可在後台調整，已排定的工作保存自己的版本。

預設每週五 20:00 在 Asia/Taipei 啟動，最長 60 小時。模擬帳本在台北時間週一 00:00 換週，截止前預留 10 分鐘。排程時區可以修改，計費週期獨立。重置緩衝期間不能啟動付費步驟，包含 demo。這些數字僅供演練。

## 程式邊界

| 功能 | 目前執行方式 | 公司接手時要替換或確認 |
|---|---|---|
| 中央與後台 | [HTTP 入口](../overtime/server.py)、[API](../overtime/api.py)、[原生瀏覽器模組](../web/app.js)。單一中央實例，管理帳號和裝置授權分離 | 內網 HTTPS、身分核對、管理員授權與稽核。對外入口要設定可信主機名與安全 Cookie |
| 交易與派工 | [儲存層](../overtime/storage.py)、[領工與逐筆核可](../overtime/dispatch.py)、[排程及交付](../overtime/workflow.py)。SQLite 或 PostgreSQL 保存狀態及小型交接物件，檢查點核對摘要。獨立 CI 在交易外執行 | 單部門以資料庫鎖序列化決策。擴大前量測併發、產物大小、備份及回復時間 |
| 員工電腦 | [Python Worker](../overtime/worker.py)、[模擬授權與帳本](../overtime/local_mock.py)。待命不讀額度，授權、查詢與送出在主程序處理。每個階段使用新程序或新容器 | DPS、TSSO、額度 CLI、本人身分、Gateway 計費收據與期限、桌面閒置和公司簽署流程 |
| 模型與程式 | [合成執行器](../overtime/runner.py)按照工作項目與測試情境挑選[固定候選](../fixtures/README.md)。九項設定隨工作保存，驗證使用固定案例與實際量測 | 受控 OpenCode、模型和專案專屬測試。Mock 不會理解任意提示詞、掃描公司程式或承諾特定加速倍數 |
| GitLab | [目錄](../overtime/management.py)、[本機 Git 與 MR](../overtime/lab.py)。建立真實 Git 物件，比對候選 SHA，分開驗證與 CI。收據不明先核對 | 核准專案清單、Runner、Bot、受保護來源與事件隔離。Mock 角色在同一中央服務內，沒有公司寫入身分 |
| 維運 | [報表](../overtime/views.py)、[清理](../overtime/maintenance.py)、[備份](../deploy/backup.md)。還原後換世代、停用舊授權並隔離 | 核對外部進度、員工撤銷和待結算金額後才能解封 |

選用 Python 3.9 以上與原生 JavaScript，讓中央、Worker 和範例共用一套可在離線環境執行的測試。沒有前端建置步驟。公司端介面皆未連線，沒有切換成真實扣款的開關。

## 中斷與恢復

- **扣款前後斷線**　Worker 在請求前保存呼叫編號及執行綁定。用原機的 `reconcile` 核對本機模擬帳本。中央在核對完成前不重派同專案或同帳號。已撤銷裝置只保留本人舊呼叫的查詢及結算權，無法領工、取得新核可或交付。這條模擬路徑不用員工的模型憑證。
- **員工開始使用電腦**　若已完整上傳同一次執行的結果，中央以相同的驗收條件處理。凍結前急停會保留已交付的候選。下一輪到來時若舊單仍在結算，完成後才接續同一張單。
- **修復失敗**　每個問題有自己的修復鏈。第三次仍失敗時，手動與定時掃描略過該模組，沒有其他項目就不建單。在「工作」的「待重開修復」選擇模組，填寫理由並確認新預覽。原工作明細到期後，仍可用去識別化的問題與版本索引重開。同一版 MR 的退回修改必須沿用原編號，立即重開仍由管理員本人負擔。
- **查閱舊版證據**　從「成果 → 詳情 → 歷次修改」展開版本，依提交、修訂編號及驗證批次核對原工作。工作結案七天後移除暫存差異，保留該版驗證結果、量測與獨立 CI 至結案後 180 天。逾期只顯示歷史索引，開啟中的 MR 另存現行版本。
- **核對停止原因**　前往「設定 → 稽核紀錄」，以停止事件編號、操作者或理由查找。停止與解除各有一筆紀錄，保留 30 天。系統會遮蔽部分常見的憑證格式與電子郵件，請只輸入可留存的操作說明。
- **無法確認驗證或發佈**　必要測試、驗收設定摘要、來源保護或隔離條件不符時不會開 MR。外部寫入結果不明時，待查回原本的 Git 與 MR 收據再處理。請勿重建同一成果。

## 重跑測試

```sh
python3 -B -m unittest discover -s tests -v
python3 -B -m overtime.worker self-test
```

瀏覽器測試另需 Node.js 20 以上、Playwright 與 Chromium。若已有 Chrome，可用 `BROWSER_CHANNEL=chrome node tests/browser/smoke.cjs`。測試會啟動獨立的暫存中央，不使用既有資料。

```sh
npm install --no-save --no-package-lock playwright
npx playwright install chromium
node tests/browser/smoke.cjs
```

測容器與 PostgreSQL 時，先依 [Compose 演練](../deploy/compose.md)建立全新環境。若使用該頁產生的本機設定，將其中的管理員密碼提供給 demo 即可。以下指令只讀取該設定檔的管理員欄位。

```sh
docker build -f deploy/worker/Dockerfile -t ai-overtime-session:1.0.0 .
OVERTIME_ADMIN_PASSWORD="$(sed -n 's/^OVERTIME_ADMIN_PASSWORD=//p' .env)" \
  python3 -B -m overtime.demo --container --data .local/compose-demo
```

此處兩個 Worker 共用測試主機，各自有狀態目錄、註冊憑證與計費人。實際員工機器仍需分別驗證。

## 驗收索引

下表依 [T01–T47](13-acceptance-tests.md) 指向相應的測試入口，包含部分條件與順序反例。不可將一列的測試成功視為該列所有試點條件皆已驗收。

| 案例 | 可重播入口 | 觀察重點 |
|---|---|---|
| T01–T05、T15、T41–T42 | [中央](../tests/test_central.py)、[瀏覽器](../tests/browser/smoke.cjs) | 同步、權限、重複領取、預覽與停止版本、模板 |
| T06–T14、T28、T30–T31、T37–T38 | [Worker](../tests/test_worker.py)、[更新](../tests/test_update.py)、[交接](../tests/test_handoff.py)、[中央](../tests/test_central.py) | 模擬認證、失聯、扣款、時鐘、交接、失效執行權、更新 |
| T16–T26、T32–T33、T36、T39–T40、T44–T45 | [Git 與 CI](../tests/test_lab.py)、[中央](../tests/test_central.py)、[順序模型](../tests/test_architecture.py) | 操作真實 Git、失敗候選、修復上限、同版證據、MR 更新與競爭 |
| T27、T29、T34–T35、T43 | [備份](../tests/test_backup.py)、[中央](../tests/test_central.py)、[瀏覽器](../tests/browser/smoke.cjs) | 對帳、還原、撤銷、清除及彙總隱私 |
| T46–T47 | [交接](../tests/test_handoff.py)、[中央](../tests/test_central.py)、[Git 與 CI](../tests/test_lab.py)、[瀏覽器](../tests/browser/smoke.cjs) | 重連補交、跨機接續審查、攔截無效斷言、修復後重新驗收與人工把關 |

公司驗收仍須另留證據，特別是鎖屏與瀏覽器互動、真實扣款延遲、不同實體主機的隔離、受保護 GitLab 來源和部署事件。請只在核准環境記錄，勿上傳公司資料到此公開儲存庫。
