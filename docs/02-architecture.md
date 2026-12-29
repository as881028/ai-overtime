# 02　架構與資料流

[AI 加班系統 V1.0](../README.md)　/　[上一章 · 產品範圍與決策](01-product-spec.md)　/　[下一章 · 資料模型與一致性](03-database.md)

## 部署邊界

中央服務統一決定誰做哪一張單，計算和模型呼叫由員工電腦執行。個人電腦只主動連線至公司服務。中央不開遠端 Shell，也不把員工電腦當作共用 CI Runner。

```mermaid
flowchart TB
    subgraph Hub["部門伺服器 · Docker Compose"]
        UI["管理後台"] --> API["中央 API"]
        API <--> DB[("PostgreSQL")]
        SCH["Scheduler"] <--> DB
        API <--> Store["交接檔及驗收證據"]
        API --> Bot["發佈 Bot"]
    end
    subgraph Host["已註冊的 Ubuntu 工作站"]
        Worker["Worker"] --> Quota["本機額度查詢"]
        Worker --> DPS["DPS CLI 與既有瀏覽器"]
        DPS -->|"主機記憶體"| Proxy["Local AI Proxy"]
        Worker -->|"執行權與限制"| Proxy
        Worker -->|"啟動與回收"| Box["受限容器 · OpenCode"]
        Box -->|"限受控的 OpenCode 程序"| Proxy
        Box -->|"透過受控工具執行"| Build["隔離建置與測試 · 不可呼叫代理"]
    end
    Worker <-->|"主動領工、回報與交接"| API
    Proxy <-->|"逐筆核可與費用狀態，不含模型內容"| API
    Proxy -->|"公司授權"| Gateway["公司 AI Gateway"]
    GitLab["GitLab 業務專案"] -->|"唯讀取碼"| Worker
    API --> CI["隔離的 GitLab CI 驗證專案"]
    CI -->|"回報並供中央核對"| API
    Bot -->|"建立或更新 MR"| GitLab
    UI -->|"跳轉審查"| GitLab
```

## 一份成果如何到達 GitLab

```mermaid
sequenceDiagram
    participant W as Ubuntu Worker
    participant S as 中央平台
    participant A as 本機 CLI 與代理
    participant C as OpenCode 容器
    participant V as 獨立 CI
    participant G as GitLab
    W->>A: 派工前確認授權，查詢本週額度
    W->>S: 回報餘額與能力，等待指派
    S-->>W: 任務、基準版本、模板、租約
    W->>C: 固定基準，建立優化 Session
    C->>A: 透過代理請求核准的模型
    A->>S: 逐筆核對當下的執行權及額度
    S-->>A: 本次可送出一次或拒絕
    C-->>W: 候選差異與本機證據
    W->>S: 保存可恢復的檢查點
    alt 本機仍有額度
        W->>C: 新 Session 驗證候選
        W->>S: 回報獨立驗證結果
    else 本機額度不足
        S->>S: 結束舊租約，轉派驗證或等待
    end
    opt 已收到有效的獨立驗證通過結果
        S-->>W: 另派唯讀 REVIEW，固定候選及驗收規則
        W->>C: 全新 Session 審查程式碼與測試差異
        W->>S: 回報發現、位置與審查範圍
    end
    opt 自動審查通過且版本一致
        S->>V: 在指定基準重建候選並重測
        V-->>S: 候選 SHA、驗收規則版本及結果
        alt 通過且版本、授權仍有效
            S->>G: Bot 推送相同提交，建立或更新 MR
            G-->>S: MR 編號與網址
        else 發現回歸或版本變動
            S->>S: 分類為修復、重驗或等待
        end
    end
```

轉派時第二台工作機從已保存階段恢復。它使用自己的身分、額度及新 Session。發佈不需要第一台電腦持續在線。

## 元件與責任

下表為內網試點的建議選型。可執行版採用 Python、原生瀏覽器模組和單一中央實例。部署方式與替換邊界見[實作及驗證指南](implementation.md)。

| 元件 | 建議實作 | 可信來源 |
|---|---|---|
| Web | React、TypeScript | 已授權的管理員操作，服務端再檢查權限 |
| API、Scheduler | Python、FastAPI、同一份服務映像分角色啟動 | 資料庫中的選取、排程、租約、停止與發佈紀錄 |
| PostgreSQL、Storage | 交易保存狀態，受控檔案儲存保存大型產物 | 檔案摘要、大小、版本與不可變參照 |
| Worker | Go 常駐程式、Ubuntu 使用者服務、一次性容器 | 本機已核准的執行設定與中央租約 |
| Local AI Proxy | Worker 內部元件 | 只接受當前工作容器授權，對外只轉送核准的模型請求 |
| GitLab CI 與 Bot | 受保護驗證專案、隔離 Runner、分離寫入身分 | GitLab 的提交、Pipeline 和 MR 狀態 |

## 哪個元件有權做決定

中央用同一個 PostgreSQL 保存決策。Scheduler 排出優先序，API 在領工交易才授予執行權。Worker 負責運算，本機代理是唯一能發出推論的程序。發佈程序只取資料庫中已核准的操作。首版不另設佇列服務或分散式鎖。

| 要保證的事 | 唯一判定點 | 失敗時 |
|---|---|---|
| 同一 Repo 沒有兩個有效寫入者 | [中央領工及階段提交交易](03-database.md) | 過期交付只能記錄，不推進階段 |
| 同一筆付費操作不會因重送再執行 | [中央逐筆核可與本機代理](06-authentication.md) | 未知先封存並核對，禁止取得第二張許可 |
| 被測的版本就是被發佈的版本 | [固定候選、獨立驗證、自動審查和 CI 證據](09-validation.md) | 任一項換版都重新驗證與審查 |
| 同一份成果只對應一個 MR | [Bot 的發佈紀錄](10-gitlab.md) | 外部結果未知時先查證，不重新建立 |

心跳只說明主機最近在線。租約只表示目前誰能交付。付費與推送是不可逆的外部操作，各自有獨立的核可與對帳。急停與核可在中央按交易順序生效。已核可但未確認結束的操作一律列為在途，不能對外承諾即時回收已送出的請求。

## 三個不能混淆的狀態

1. **Ubuntu 仍登入、TSSO 有效、Token 可用**各自獨立。CLI 開瀏覽器後仍可能要求重新驗證。
2. **本機餘額、中央派工估算、實際模型費用**來源不同。中央只用有效回報安排工作，不能承諾已在 Gateway 預留額度。
3. **Worker 說完成、新 Session 通過、獨立 CI 通過**各自留證。發佈只採用對應同一最終版本的證據。
