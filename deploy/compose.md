# 本機 Compose 演練

在專案根目錄使用 Docker Compose v2 以上版本。啟動後，中央服務以 Python 3.12 執行 API、管理頁、排程器及模擬發佈 Bot。PostgreSQL 16 保留工作狀態，Git 僅寫入本機合成專案。Worker 另外在主機安裝和啟動。這個組合只供離線情境演練，首次建置需取得基礎映像、Git、時區資料及 psycopg 套件。

## 建立本機設定

若已有管理方式，直接注入 `OVERTIME_ADMIN_PASSWORD` 與 `OVERTIME_POSTGRES_PASSWORD`。資料庫密碼請用 URL 安全字元，例如十六進制字串。Compose 會組合中央需要的 `OVERTIME_DATABASE_URL`。管理員密碼至少 12 個字元。兩個變數都沒有預設值。

需要新建設定時，可執行以下一次性指令。若已存在 `.env` 就會停止，不會覆蓋舊設定。

```sh
python3 - <<'PY'
import os
import secrets

with os.fdopen(os.open(".env", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as config:
    for key in ("OVERTIME_ADMIN_PASSWORD", "OVERTIME_POSTGRES_PASSWORD"):
        config.write(f"{key}={secrets.token_hex(24)}\n")
PY
docker compose config --quiet
docker compose up --build -d --wait
docker compose ps
curl --fail http://127.0.0.1:8765/healthz
```

在本機讀取管理員密碼，使用帳號 `admin` 開啟 [管理頁](http://127.0.0.1:8765/)。完整的 Compose 設定輸出和容器環境都可能包含密碼，請勿分享。既有 PostgreSQL 資料卷會沿用初始化時的密碼，修改環境變數時必須同步更新資料庫角色。

## 範圍與維護

- 僅主機的 `127.0.0.1:8765` 開放 HTTP。資料庫位於獨立內部網路，沒有對外映射。跨機試點需另外配置核准的 HTTPS 入口。
- 中央以 UID/GID 10001 執行。新建 `central-data` 資料卷會繼承映像中 `/data` 的擁有者和寫入權。根檔案系統唯讀，暫存資料位於 `/tmp`。資料庫以 postgres 帳戶執行，使用 `postgres-data` 資料卷。若改用既有資料卷或主機目錄，先核對對應帳戶的寫入權。
- 只啟動一個中央實例。維護前先暫停派工，等待工作交接完成，再執行 `docker compose stop`。使用 `docker compose start` 恢復。若執行 `docker compose down`，請保留資料卷。
- 依照[離線備份流程](backup.md)保存資料庫與合成 Git 專案。回復後先隔離舊中央、撤銷舊授權，並核對在途操作。詳見[維運章節](../docs/12-deployment.md)。此演練未連公司服務，沒有真實模型計費、業務推送或部署。
