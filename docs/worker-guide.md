# Worker 操作指南

[第 05 章](05-worker.md)描述產品行為。本頁說明目前可重跑的合成版本。只使用測試帳號、合成專案與本機假帳本，不呼叫 DPS、TSSO、真實額度指令、公司 Gateway 或 OpenCode。請勿輸入真實帳號、密碼或公司憑證。

## 本機試跑

在專案根目錄使用 Python 3.9 以上版本及 Git。先啟動[中央服務](../README.md)，再由管理員為測試身分簽發一次性碼。下例的測試身分為 `alice`。同一個使用者帳號可透過不同狀態目錄模擬多台裝置。

```sh
python3 -B -m overtime.worker self-test
work="$(mktemp -d)"
python3 -B -m overtime.worker --state "$work/a" --server http://127.0.0.1:8765 \
  register --subject alice --name pc-a --consent
python3 -B -m overtime.worker --state "$work/a" status
python3 -B -m overtime.worker --state "$work/a" once
python3 -B -m overtime.worker --state "$work/a" run
```

`self-test` 在獨立程序重現合成排序錯誤，再由另一個程序驗證。登記時請在提示出現後輸入一次性碼。無終端時從標準輸入讀取一行。`--consent` 表示同意裝置閒置時自動參加合成工作並回報模擬餘額。只有本機回環位址可用 HTTP。其他主機需使用 HTTPS，預設驗證伺服器憑證，不追蹤重新導向。

`once` 最多取得一次租約，輸出中央接收結果或停止原因。`run` 會在完成後繼續領單，待命時預設約每 30 秒心跳一次。示範時可用 `run --interval 2` 縮短待命時間。Ctrl-C 中止本程序，可稍後再執行。持續控制請用下表指令。

| 在另一個終端執行 `python3 -B -m overtime.worker --state "$work/a"` 後接 | 行為 |
|---|---|
| `status`、`history` | 查詢這台裝置的狀態、版本及最多 100 筆、30 天內的執行狀態紀錄。第二個終端須使用相同的實際目錄路徑。 |
| `pause` | 先寫入本機暫停意圖，讓執行中的子程序停止，再通知中央。離線時保留意圖，重連後重試。 |
| `resume` | 本人解除本機暫停。中央核對世代、停止編號和版本，衝突時重新確認再操作，不會清掉管理員急停。 |
| `authorize` | 清除失敗的合成認證狀態。再次派工時才驗證，不會反覆要求人工介入。 |
| `reconcile` | 核對一筆未決操作。即使已重啟或撤銷，也能用原帳本補報該筆收據。無法證明是否扣款時，維持待核對。 |
| `revoke` | 立即阻擋後續執行，中央確認後撤銷裝置派工權限。須取得新碼並由本人重新登記才可恢復。 |

每個裝置的狀態目錄須為本人所有、權限 0700。程式自行建立的目錄符合此條件。裝置憑證保存在本機 0600 的 `device.json`。撤銷時若仍有未決操作，只在 0600 的 `settle-*.json` 暫留原裝置的對帳資料及已受限的憑證。中央只允許以此核對原裝置的帳務，不能再領單、申請核可或恢復工作。請勿分享狀態檔、放入 Git 或交給子程序。模擬 DPS 授權只留在主程序記憶體。子程序只接收本階段需要的合成資料，無法指定上游、命令或工作目錄。獨立驗證只取得差異及驗收輸入。

## 重播接力與例外

預設假設已有可用的閒置桌面。每次派工前及執行期間都會讀取狀態目錄內選用的 `mock.json`。以下設定須在該帳號本週首次查額度前完成。

```sh
printf '%s\n' '{"remaining_usd":"2.00","cost_usd":"1.00"}' > "$work/a/mock.json"
```

每個階段各核可一次模擬呼叫。只選一個改善項目，甲先完成 ANALYZE 和 OPTIMIZE，餘額為零後停下。再用新登記的另一人乙領單，會從 VERIFY 繼續。以相同帳號測試兩台裝置時，每次執行兩個 Worker 都在子命令前加 `--ledger "$work/shared.sqlite"`，包含補帳操作。跨裝置共享同一檔案只適合單機模擬，請勿將 SQLite 放在網路磁碟。帳本預設檔為裝置目錄的 `mock.sqlite`。

| `mock.json` 的選項 | 合成行為 |
|---|---|
| `remaining_usd`、`cost_usd` | 每週初始餘額預設 500.00，單筆上界和模擬實收預設 1.00，金額最多兩位小數。初始值只在該人、該週首次建帳時使用。修改設定不會重置本週帳本。 |
| `idle`、`desktop`、`power`、`resources`、`tools`、`network`、`container` | 任一設為 JSON 布林值 false 就不接新單。將 `idle` 改為 false 可模擬員工活動，恢復 true 時自動重新檢查。 |
| `auth`、`auth_subject`、`auth_seconds` | 認證預設 ok。可改為 mfa、timeout、invalid，或給不同測試身分與已到期秒數。修正後執行 `authorize`。鎖屏可否授權仍取決於此模擬結果。 |
| `quota`、`quota_subject`、`quota_period` | 將 quota 改為 timeout，或指定不符的帳號、週期。中央收到失敗及空餘額，無法領工。 |
| `gateway` | 預設 ok。timeout 模擬扣款後回覆遺失，改回 ok 並執行 `reconcile` 才能繼續。其他值表示停用。 |

控制時間依中央 UTC 心跳與本機單調時鐘推進。待命不查額度。領單前、可正常交還時立即查，工作中每 60 秒一次，接近耗盡時每 15 秒一次。中央決定近耗盡門檻、有效期限與週期。租約、截止、週期或停止狀態不符就停止。中央只有首次 201 核可能觸發模擬扣款。補送收據沿用原操作鍵，永不重送付費呼叫。若中途「狀態未知」與最終結算回覆都遺失，使用 `reconcile` 查中央與原機帳本。已失效的未知狀態不覆寫最終結果，撤銷後使用相同規則。

### 斷線或當機後核對帳務

若 `status` 顯示 `reconciliation_pending`，請使用原狀態目錄和原帳本執行 `reconcile`。看到 RECONCILED 後再查一次 `status`。若仍有未決操作，繼續逐筆核對。此動作不啟用 DPS、不執行模型，也不會恢復已撤銷的裝置。

- Worker 在申請核可前先保存呼叫編號、週期及執行識別。若核可請求或回覆遺失，且本機確定未呼叫 Gateway，中央會登記「未送出」，拒絕之後才抵達的同筆核可請求。
- 模擬 Gateway 扣款前會先登記待扣款紀錄。扣款、寫收據、更新該紀錄在同一筆資料庫交易內完成。若中途當機，重啟後可用原帳本證明已扣款或尚未扣款。僅憑缺少收據無法判斷是否扣款。
- 若顯示 OUTCOME_UNKNOWN，保留原檔案並確認是否使用了正確的 `--ledger`。找不到可信證據時，中央持續封鎖受影響的帳號與專案。收到中央確認後才清除該筆本機待核對紀錄。

### 斷點續作

每個階段完成後，Worker 先在私人狀態目錄寫入 `pending-checkpoint.json`，內含成果、摘要及交付識別，無模型呼叫許可。若 `status` 顯示 `checkpoint_pending`，讓原機以原目錄重連即可。在租約、週期、世代及工作仍有效時，Worker 用原鍵補交並核對摘要，不會重新要求模型扣款。交付完成即移除暫存檔。停止、撤銷、損壞或過期的本機檔案不會交付。

其他工作機從中央最近確認的階段接續。若 VERIFY 通過後額度耗盡，下台工作機另開 REVIEW 審查同一份差異。未傳至中央且原租約已過期的成果與未完成的階段可能須重做。未結呼叫會阻止換機。合成程式使用固定白名單，無法執行任意專案或模型輸入的程式。

## Ubuntu 使用者服務與容器

在獲准的 Ubuntu 測試機上先備好 Docker、已核對的本機 Python 基底映像及可信任的原始碼。以下操作只安裝當前使用者的檔案，不會啟用開機自動登入。容器使用非特權使用者、唯讀根目錄、空白的暫存區、停用網路及限制資源。主機不掛入家目錄、控制 socket 或工作資料。請先確定 Docker 權限及隔離方式符合本機政策。

```sh
docker build --network=none --pull=false -f deploy/worker/Dockerfile -t ai-overtime-session:1.0.0 .
python3 -B deploy/worker/install.py
"$HOME/.local/bin/ai-overtime-worker" register --subject alice --name pc-a --consent
systemctl --user daemon-reload
systemctl --user enable --now ai-overtime-worker.service
```

服務使用 `--system-session --container run`。只有 logind 指出目前使用者的 X11 或 Wayland 桌面有效且閒置，並且電池未放電時才繼續。無法確認時等待。取得預載的 `ai-overtime-session:1.0.0` 映像 ID 後才領工。缺少映像或 Docker 時回報 RESOURCES，不自動拉取或切換到主機執行。未加 `--container` 的開發模式使用清空繼承環境的本機程序，不能用於執行不受信任的程式。硬體限制、登入、閒置訊號、容器與正式簽署流程需依 [I06](14-company-integration.md) 另行驗收。

## 離線更新、停用與移除

在已核對的新版來源根目錄執行 `python3 -B deploy/worker/install.py --stage 1.0.1`。安裝工具只複製固定清單，建立含版本和逐檔摘要的本機 HMAC 驗證碼，並執行自檢。這是合成信任機制，持有本機測試金鑰者也能簽署，不能證明公司供應鏈來源。請勿用於正式發佈。

中央指定相同版本後，Worker 在無租約時驗證清單、相容版本及完整性，另開新版程序自檢。UPDATED 表示已準備重啟，`current` 此時仍指向舊版。systemd 會重新啟動服務。手動模式請再次執行 `run` 或 `once`。新版程序啟動並成功送出第一次心跳、確認中央仍同意更新後，才切換 `current` 並記錄 VERIFIED。可用 `"$HOME/.local/bin/ai-overtime-worker" status` 檢查版本與結果。

驗證檔案失敗時回報 REJECTED。若啟動失敗、中央撤回版本或超過 12 秒未收到啟動確認，舊版會繼續執行並回報 FAILED，5 分鐘內不再嘗試啟動同一版本。停止推廣時由管理員清除中央指定版本。子程序映像獨立管理，變更 runner 或 fixtures 時需同步重建核准映像。

停用可用 `systemctl --user disable --now ai-overtime-worker.service`。永久移除前執行 `"$HOME/.local/bin/ai-overtime-worker" revoke`，確認結果為 REVOKED，再停用服務。若仍有未決操作，先執行 `reconcile` 並確認帳務已結清。移除 `~/.local/bin/ai-overtime-worker` 及 `~/.config/systemd/user/ai-overtime-worker.service` 並執行 `systemctl --user daemon-reload`。依保存要求處理 `~/.local/state/ai-overtime` 和另行指定的共享假帳本。確認其他測試裝置未使用再清理。

## 可重跑驗證

在專案根目錄執行 `python3 -B -m unittest discover -s tests -p test_worker.py -v`。測試在暫存目錄操作假帳本、模擬中央、獨立程序與暫存 HOME 的安裝檔，涵蓋 [T04 至 T14、T28、T30、T38](13-acceptance-tests.md) 的部分 Worker 端情境。

再執行 `python3 -B -m unittest discover -s tests -p test_handoff.py -v`。此組測試使用中央服務、固定時鐘、獨立子程序和暫存 Git 專案，直接從程式呼叫 API。可重播兩人先後派工、原裝置查證逾時收據後才換機，以及由管理員本人付費的唯讀複審。公司身分、實際計費、容器逃脫防護和真實 Ubuntu 服務均需在核准的環境重新驗證。
