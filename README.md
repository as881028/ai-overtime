# AI 加班系統 · AI Overtime

**V1.0**　｜　可本機執行　｜　公司整合使用 Mock　｜　未部署至公司

**第一次使用？** 先看 [圖文使用教學](docs/getting-started.md)。可以[直接跑示範](docs/getting-started.md#先看示範)查看三份 MR，也可以[自己派一張工作單](docs/getting-started.md#自己派一張工作單)，看系統如何攔下問題、修復再送審。

每週五，中央平台把管理員選定的 GitLab 專案派給部門內閒置的 Ubuntu 電腦。Worker 利用員工本週剩餘的 AI 額度執行優化。每一版都由不同的 Session 分別驗證功能、唯讀審查程式碼與測試差異。獨立 CI 再次確認同一提交通過後，Bot 才建立或更新合併請求（MR）。週一，管理員可直接查看「待人工把關」的版本，核對差異及業務需求，在 GitLab 作最後決定。

## 本機試跑

需要 Python 3.9 以上版本、系統時區資料和 Git。從專案根目錄開啟兩個終端。預設只使用回環網路和 SQLite。

**第一個終端**啟動中央服務與管理後台。

```sh
python3 -B -m overtime.server
```

**第二個終端**在全新資料上執行一次完整流程。

```sh
python3 -B -m overtime.demo
```

開啟 [管理後台](http://127.0.0.1:8765/)，帳號為 `admin`。首次啟動將隨機密碼寫入 `.local/central/admin-password`，請只在本機讀取。可先登入查看空白環境，示範前請勿自行登記裝置或勾選專案。

示範會登記兩台測試裝置。第一台用完 US$2，第二台接手驗證。打開 MR 清單可看到搜尋優化、報表優化、排序修正三份成果。搜尋 MR 經本人複審和退回修改後，仍保有相同編號與兩版紀錄。示範結束時 Worker 會停止，資料會保留。要重跑，先用 Ctrl-C 停止中央，在兩條指令都加上 `--data .local/another-run`，每次選一個全新目錄。

只使用[合成專案與預設候選](fixtures/README.md)。本機會建立 Git 提交、執行測試與量測，不呼叫公司 AI、讀取員工登入資料或推送業務專案。預設 Worker 用獨立程序，容器模式與 PostgreSQL 另見[實作及驗證指南](docs/implementation.md)。

## 一筆任務怎麼走完

```mermaid
flowchart LR
    A["管理員選 Repo"] --> B["本機認證與查額度"]
    B --> C["中央派單"]
    C --> D["容器內優化"]
    D --> E["新 Session 驗證"]
    E --> R["新 Session 自動審查 MR 差異"]
    R --> F["獨立 CI"]
    F --> G["Bot 建立 MR"]
    G --> H["人工決定合併"]
```

例如一台電腦改好查詢程式後額度用完，中央可以讓另一台取得同一份變更檔，用自己的授權從驗證階段接手。若結果少回一筆資料，即使快了 100 倍也不發佈。若改善幅度小但可以重現，且行為一致，就可以送審。

工作詳情顯示最近確認的斷點。完整結果上傳前斷線時，原機在租約有效期間可重啟補交，不重複請求模型。中央已確認的階段可由其他工作機接續。未存妥的階段可能需要重做。

本機版的自動審查使用合成程式與固定規則。可在全新專案勾選「既有 Bug 修復」和模擬情境「測試通過但自動審查要求修復」，查看無效斷言被攔截、修復再驗及最終送審。每次自動審查各使用一次模擬推論。管理員另按「AI 複審」才會額外使用本人額度。

## 閱讀順序

- **部門管理員**　先看 [產品決策](docs/01-product-spec.md)、[管理後台](docs/11-ui-spec.md) 和 [試點驗收](docs/13-acceptance-tests.md)。
- **開發與維運**　從[實作及驗證指南](docs/implementation.md)開始，再看 [Worker 安裝](docs/worker-guide.md)、[Compose](deploy/compose.md) 和[備份與還原](deploy/backup.md)。
- **公司內部 AI**　先讀 [接手指引](AGENTS.md) 及 [待查證事項](docs/14-company-integration.md)。可先用模擬介面開發，所有公司專屬未知項目都要保留證據再定案。

| 章節 | 主要內容 |
|---|---|
| [01 產品範圍與決策](docs/01-product-spec.md) | 已決事項、角色與首版範圍 |
| [02 架構與資料流](docs/02-architecture.md) | 誰領工、誰扣款、誰能發佈 |
| [03 資料模型與一致性](docs/03-database.md) | Repo 鎖、執行權、重複事件與保留期限 |
| [04 中央服務 API 契約](docs/04-api-spec.md) | 管理員與 Worker 的請求、回應、錯誤及重送 |
| [05 Ubuntu Worker 與任務交接](docs/05-worker.md) | 安裝、暫停、更新、斷線與跨機接力 |
| [06 裝置、DPS 與本機代理](docs/06-authentication.md) | 一次性註冊、瀏覽器授權和憑證邊界 |
| [07 額度與排程](docs/07-scheduler.md) | 查詢頻率、派單、跨週截止與試算 |
| [08 Prompt 模板與任務範圍](docs/08-prompt-library.md) | 九個工作項目、可編輯模板與版本 |
| [09 獨立驗證與修復](docs/09-validation.md) | 新 Session、行為比對及三次修復 |
| [10 GitLab 與 MR 生命週期](docs/10-gitlab.md) | 更新原 MR、去重、權限及人工合併 |
| [11 管理後台與成果報告](docs/11-ui-spec.md) | 七頁操作、即時日誌與週一報表 |
| [12 部署、維運與資料保存](docs/12-deployment.md) | 單機 Compose、備份、停機與還原 |
| [13 驗收案例與試點門檻](docs/13-acceptance-tests.md) | 如何證明系統能安全完成一輪派工 |
| [14 公司內部 AI 接手清單](docs/14-company-integration.md) | 未知項目、驗證方法和交付證據 |

## 如何核對關鍵決策

先看[架構與決策邊界](docs/02-architecture.md)，再看[驗收案例](docs/13-acceptance-tests.md)。在專案根目錄使用 Python 3.9 以上版本執行 `python3 -B -m unittest discover -s tests -v`，可離線重跑中央交易、交接、扣款、驗證、發佈與還原測試。測試只使用合成資料，不連公司服務，也不消耗額度。

## 文件邊界

本版取代訪談前的草案。**已決**代表 V1.0 產品行為，**建議**代表可替換的實作選擇，**未知**代表公司內部尚待查證。金額和測資範例皆為合成資料。第 13 章區分合成演練與公司驗收，後者尚未執行。

GitHub 管理平台本身的規格、程式與合成測試。業務原始碼、工作進度、真實日誌、員工資料及憑證留在公司核准的環境。不得將它們提交至此儲存庫。
