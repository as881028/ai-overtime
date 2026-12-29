# 04　中央服務 API 契約

[AI 加班系統 V1.0](../README.md)　/　[上一章 · 資料模型與一致性](03-database.md)　/　[下一章 · Ubuntu Worker 與任務交接](05-worker.md)

## 適用範圍

本章定義平台自有的 HTTPS API，建議前綴為 `/api/v1`。路徑供公司內部實作採用。DPS、額度指令和公司 Gateway 均在此契約之外，不假設存在中央查詢個人額度的 API。

管理員使用後台授權，裝置使用註冊後的可撤銷身分。服務端從身分決定部門、允許的專案及可操作的 Worker。禁止僅憑請求中的 user_id 或 worker_id 代替授權。所有會建立工作或改變狀態的請求攜帶 `Idempotency-Key`。同一身分、操作與鍵重送相同內容，回傳原收據。內容不同回 409。先檢查目前身分與權限，再讀收據。收據只證明曾受理，不得重發註冊碼、憑證、付費許可或失效的租約。註冊回應遺失且無法證明裝置持有授權時，撤銷原綁定再重新註冊。Webhook 依 GitLab 事件識別碼去重。

Worker 領工後的操作帶入 `attempt_id`、`generation`、`epoch`、`run_id`。中央依[目前執行權](03-database.md)檢查並從資料庫解析工作與計費主體。續租和回報都不能指定下一個階段、增減修復次數或自行宣告允許發佈。

## Worker 介面

| 方法與路徑 | 輸入與處理 | 成功結果 |
|---|---|---|
| POST /workers/register | 一次性註冊碼、裝置識別、版本、能力。中央核對簽發世代、期限、綁定範圍與未使用狀態，原子消耗註冊碼 | 201，Worker ID、綁定與可撤銷裝置授權 |
| POST /workers/heartbeat | 版本、閒置、可用資源、授權狀態、目前 attempt_id 及已處理的停止事件 stop_acks | 200，停止旗標、待處理事件 stop_requests、政策版本、是否進入派工準備及本機仍持有的 active_attempt_id |
| POST /quota-snapshots | 本機查詢結果、時間、週期及狀態。Mock 另附單筆最低費用 minimum_usd，餘額不足者不列入配對或起始額度。失敗時餘額為 null | 200，snapshot_id、接收時間、有效期限、讀值是否有效（valid）與可否配對（eligible）。有效的零餘額可交付已結算成果，不再核可付費。不傳 CLI 原始輸出 |
| POST /leases/claim | Worker 狀態、有效快照 ID，長輪詢 | 200，唯一執行權與規格。無工作回 204 |
| POST /leases/{attempt_id}/renew | epoch、進度、快照 ID、階段 | 200，新期限或停止指示。失敗不得自行延長 |
| POST /attempts/{attempt_id}/calls | 代理提供 call_id、snapshot_id、模型及本次用量上界所需參數，不含 Prompt 和公司 Token | 201，首次核可並記入在途，含 send_before。重送只回 200 狀態，不再授權 |
| POST /calls/{call_id}/outcome | 原執行綁定、已結束或未送出證據、Gateway 收據參照與費用狀態 | 202，等待對帳。即使工作已結束也只能更新該操作，不可推進任務 |
| POST /calls/{call_id}/unsent | 原裝置提供執行綁定及 attempt_id，且可證明沒有送出。中央在同一交易建立未送出紀錄或結清原核可 | 202，之後即使核可請求才抵達也不能取得送出權。查無資料本身不足以證明沒有扣款 |
| GET /calls/{call_id} | 僅原授權範圍內查詢付費狀態 | 200，狀態和是否需要核對，不提供再次送出能力 |
| POST /attempts/{attempt_id}/release | 停止原因、最後完整 checkpoint_id、代理停止結果和未決操作 | 202，進入停止核對。中央確認安全後才可轉派 |
| POST /attempts/{attempt_id}/checkpoints | sequence、基準版本、階段、檔案清單與摘要 | 201，完整性檢查成功才回 checkpoint_id |
| POST /attempts/{attempt_id}/result | 結果類型、證據參照、必要時附檢查點與成果摘要。驗證綁定 revision_id 與全新 session_id | 202，已收件，等待後續檢查。不能直接視為驗收通過 |
| POST /workers/self/pause、POST /workers/self/resume、POST /workers/self/revoke | 僅自己的裝置。停用時關閉模型請求，撤銷後需重新註冊 | 200，生效狀態及原因 |

中央依停止事件保存受影響的裝置，包含已釋放執行權的原機。Worker 處理完停止要求後，透過後續未執行工作的心跳帶回同一個 `stop_id`。只在中央收到相符的回執時列入已確認，重送不重複計數。回覆遺失或裝置離線時維持未回應。管理員提早解除限制時，其他合格裝置可恢復工作。仍未回覆的原機保留最後一筆急停通知，直到原機明確回執才可再領工。暫停新派工不會中止執行中的工作。

完整階段結果若在上傳或確認時斷線，重連先比對心跳的 `active_attempt_id`、世代、裝置、週期與原期限。仍有效時，分別使用原本的兩個請求鍵補送檢查點及交付確認，中央仍會檢查執行權。此路徑不重送付費請求。

### 合成範例

電腦查得 83.40 美元。範例只示範平台接收的正規化格式。實際 CLI 欄位、重置時間和有效期限仍未知。

```json
{
  "worker_id": "w-07",
  "pool_id": "sample-pool",
  "period_id": "sample-week-01",
  "observed_at": "2026-12-25T12:00:00Z",
  "sequence": 18,
  "status": "OK",
  "remaining_usd": "83.40"
}
```

同一張單從驗證階段恢復時的領工回應。範例使用合成識別碼。雜湊、受控檔案參照和模板版本須能由 Worker 依授權取得，不能接受任意遠端執行命令。

```json
{
  "job_id": "job-52",
  "cycle_id": "cycle-2",
  "worker_id": "w-07",
  "pool_id": "sample-pool",
  "attempt_id": "attempt-02",
  "repo_id": "repo-12",
  "generation": "restore-01",
  "epoch": 7,
  "run_id": "run-verify-9",
  "snapshot_id": "snapshot-18",
  "phase": "VERIFY",
  "change_id": "change-3",
  "base_sha": "0123456789abcdef0123456789abcdef01234567",
  "checkpoint_id": "cp-19",
  "revision_id": "rev-3",
  "candidate_sha": "9876543210abcdef9876543210abcdef98765432",
  "candidate_digest": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "profile_digest": "sha256:abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
  "rules_version": 5,
  "template_versions": {"VERIFY": 2},
  "policy_version": 4,
  "repair_count": 1,
  "period_id": "sample-week-01",
  "lease_until": "2026-12-25T12:02:00Z",
  "deadline": "2026-12-25T13:00:00Z"
}
```

受控產物的上傳和下載由中央依階段限制。修改者只能新增本次暫存檔。驗證者只取得候選、基準及驗收所需資料，無法讀取交接結論。複審者只有指定 MR 版本的讀取權。每個檔案均需檢查所屬工作、大小和摘要，驗證完成才能登記引用。

## 管理與成果介面

| 操作 | 契約 |
|---|---|
| GET /workers、POST /registration-codes | 查詢註冊、在線、額度及錯誤狀態。產生有期限的一次性碼，僅簽發時顯示原值 |
| POST /repos/sync、GET /repos、PATCH /repos/{id} | 同步可見清單、分頁搜尋、儲存勾選和模板。更新需核對設定版本 |
| POST /action-previews | 回傳一次性 preview_id、動作、範圍、版本、計費對象或配對規則、時段、截止和預覽有效期限。分列新增專案、已由 MR 涵蓋而略過的範圍、等待管理員重開的模組、沿用的原工作、原計費規則及期限。確認前若範圍改變須重新預覽。只讀中央有效資訊，不觸發模型或開啟瀏覽器 |
| POST /jobs、GET /jobs/{id}、GET /jobs/{id}/events | 全部、指定 Repo、指定 Worker、重跑。POST 需 preview_id。查狀態與去識別化事件，可依事件 ID 接續讀取 |
| GET /operations、POST /operations/{id}/reconcile | 管理員列出未決操作，要求依可信來源重新對帳。無證據時仍為未知，不能按鈕強制成功 |
| POST /repair-chains/{id}/reopen | 管理員核對失敗原因並提交理由和原鏈版本。原子以相符的 preview_id 建立關聯請求與新鏈，舊鏈保留。同一原鏈不能開出兩條新鏈，仍須正常取得派工授權 |
| POST /controls、GET /controls/{id} | 全域、Repo、Worker 或工作的暫停、急停、取消與恢復。回報 stop_id、control_version、範圍及已要求、已生效或未確認狀態。取消為終態 |
| GET /prompts、POST /prompts/{id}/versions、PATCH /prompts/{id} | 查閱、建立版本、啟停及切換生效版本 |
| GET /merge-requests、GET /merge-requests/{id} | 含當版 auto_review 自動審查、ready_for_final 人工把關資格及 final_blocker 原因。reviews 是另外發起的唯讀複審。歷史證據依版本與批次查閱 |
| POST /merge-requests/{id}/review | 以操作者本人額度建立唯讀複審。帶 preview_id、expected_head_sha，回 202 及追蹤 ID |
| POST /merge-requests/{id}/revise | 建立附意見的原 MR 修改請求。帶 preview_id、expected_head_sha、執行時機與理由，回 202 及追蹤 ID |
| GET /reports、GET /settings、PATCH /settings | 彙總週／月／趨勢、排程和部門參數。寫入時核對版本並稽核 |
| POST /gitlab/events | 驗證來源與事件 ID，去重後向 GitLab 核對最新狀態。實際接法待 [I07](14-company-integration.md) 確認 |

### 延遲首次送達與重送

原機補送 `outcome` 或 `unsent` 時，若原始明細已到期，僅接受與[裝置核對摘要](12-deployment.md)一致的證據，回 200、`retired=true` 及 `authorized=false`。不重建工作、許可或費用。無法證明則保留本機待核對狀態，404 不能當作未送出證明。

人工發起可能消費額度的操作時，畫面先讀中央預覽。伺服器保存已展示的操作者、動作、範圍、世代、控制版本、MR 版本與執行條件。立即模式綁定當前 period_id、原截止與允許的計費人範圍。立即複審、立即修改與重開原 MR 修改只允許本人。預覽及首次提交均檢查本人仍有未撤銷且心跳有效的裝置。已受理請求的重送只讀取收據。預約模式綁定唯一的未來 cycle_id 及派工規則，在該輪開始前即須受理。無法從可信資料確定時段時拒絕預覽，不根據送達時間補猜。

提交時傳回 preview_id。中央在同一交易驗證授權、條件、版本、預覽期限及尚未受理，並建立唯一請求。重送已受理的相同操作只回原收據，即使用不同請求鍵也不能再派工。首次送達時跨週、超時、錯過指定輪次或版本不符回 409，需重新顯示預覽並由操作者明確發起。即使已受理，領工和每次付費仍須複查時段，不得順延。預覽無法取代本機額度快照。

所有解除限制的操作，包括本機恢復，均需帶入 `generation`、`expected_stop_id`、`expected_control_version`。版本不合回 409，必須重新查閱目前原因及未決操作，不能自動用新版本重送。手動啟動、複審、退回及維運變更同樣帶入當前世代及適用控制版本，延遲請求不得跨過一次停用再自動執行。

## 失敗契約

錯誤回應包含 `code`、`request_id`、`retryable` 和不含機密的說明。401 表示需重新驗證，403 表示授權不足或已撤銷，409 表示版本、執行權或狀態衝突，422 表示資料不完整，429 或 503 表示稍後重試。只有未生效且可安全重送的操作可以退避重試。遇到逾期、撤銷或急停，Worker 立即禁止新推論。網路結果不明時先以原鍵查證，禁止盲目重送付費請求。
