# AI 加班系統 · AI Overtime

**V1.0 正式規格**　｜　部門內使用　｜　文件基線，尚未實作或部署

每週五，中央平台把管理員選定的 GitLab 專案派給部門內閒置的 Ubuntu 電腦。Worker 利用員工本週剩餘的 AI 額度執行優化。另一個全新的 OpenCode Session 和獨立 CI 都驗證通過後，Bot 才建立合併請求（MR）。週一，管理員從同一個頁面查看成果、發起複審或退回修改。審查與合併在 GitLab 完成。

## 一筆任務怎麼走完

```mermaid
flowchart LR
    A["管理員選 Repo"] --> B["本機認證與查額度"]
    B --> C["中央派單"]
    C --> D["容器內優化"]
    D --> E["新 Session 驗證"]
    E --> F["獨立 CI"]
    F --> G["Bot 建立 MR"]
    G --> H["人工決定合併"]
```

例如一台電腦改好查詢程式後額度用完，中央可以讓另一台取得同一份變更檔，用自己的授權從驗證階段接手。若結果少回一筆資料，即使快了 100 倍也不發佈。若改善幅度小但可以重現，且行為一致，就可以送審。

## 閱讀順序

- **部門管理員**　先看 [產品決策](docs/01-product-spec.md)、[管理後台](docs/11-ui-spec.md) 和 [試點驗收](docs/13-acceptance-tests.md)。
- **開發與維運**　從 [架構圖](docs/02-architecture.md) 依序核對資料、API 和工作流程。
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

先看[架構與決策邊界](docs/02-architecture.md)，再看[驗收案例](docs/13-acceptance-tests.md)。在專案根目錄使用 Python 3.9 以上版本執行 `python3 -B -m unittest discover -s tests -v`，可離線重播一部分交接、扣款與發佈反例。測試只使用合成資料，不連公司服務，也不消耗額度。

## 文件邊界

本版取代訪談前的草案。**已決**代表 V1.0 產品行為，**建議**代表可替換的實作選擇，**未知**代表公司內部尚待查證。金額和測資範例皆為合成資料。驗收案例是待執行的計畫，沒有聲稱已通過內部環境驗收。

GitHub 管理平台本身的規格及未來實作。業務原始碼、工作進度、真實日誌、員工資料及憑證留在公司核准的環境。不得將它們提交至此儲存庫。
