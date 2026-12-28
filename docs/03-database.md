# 03　資料模型與一致性

[AI 加班系統 V1.0](../README.md)　/　[上一章 · 架構與資料流](02-architecture.md)　/　[下一章 · 中央服務 API 契約](04-api-spec.md)

## 資料約定

以下是實作所需的邏輯資料模型。表名及實體索引可調整，唯一性與狀態限制必須維持。時間以 UTC 存放，另記排程時區與公司計費週期識別碼。金額以美元精確十進位保存，API 用十進位字串，保留來源精度。未知值存空值加原因，不能填零。

| 資料 | 必要欄位（節錄） | 關聯與限制 |
|---|---|---|
| 部門與身分 | department_id、user_id、role、billing_subject、revoked_at | 管理員及裝置皆歸屬部門。計費身分的核實方式見 [I03](14-company-integration.md) |
| 註冊碼、裝置 | code_digest、issued_generation、expires_at、used_at、worker_id、user_id、device_state、last_seen_at、version | 一次性碼只存摘要。不同電腦可對應同一個人，撤銷後憑證失效 |
| 額度快照 | snapshot_id、worker_id、billing_subject、pool_id、period_id、sequence、observed_at、received_at、remaining_usd、valid_until、status | 依裝置、計費主體、額度池、週期及來源序號去重。同一裝置依序號更新報表，避免重新校時後回退。同帳號跨裝置比較觀測時間，順序不明時重查 |
| Repo 與設定 | repo_id、gitlab_project_id、selected、target_branch、enabled_steps、config_version、last_analyzed_sha | 同一 GitLab 實例及專案 ID 唯一，名稱或路徑可變 |
| Prompt | template_id、version、body、enabled、updated_by | 模板版本不可覆寫，工作建立時固定版本組合 |
| 排程與控制 | schedule_id、timezone、starts_at、ends_at、enabled、scope、stop_id、stop_state、control_version、updated_by | 每個輪次記錄採用的時區與起訖。停止狀態跨重啟保留 |
| 任務 job | job_id、repo_id、kind、state、phase、base_sha、policy_version、requested_by、reason | 跨週保留同一工作。只有一張單能持有該 Repo 執行權 |
| 派工輪次 | cycle_id、mode、starts_at、ends_at、requested_by、required_subject | 排程按實際時段去重。人工立即請求使用獨立輪次，複審與立即修改指定本人 |
| 輪次工作 | cycle_id、repo_id、job_id、kind | 同一輪每個 Repo 最多一筆一般掃描。接續舊單也占本輪掃描名額。MR 後續請求另按 request_id 去重 |
| 執行 attempt | attempt_id、job_id、cycle_id、worker_id、billing_subject、generation、epoch、phase、run_id、lease_until、period_id、deadline、outcome | 每次交接或重新領取產生新編號。Repo 的 epoch 單調遞增，舊版本不可回寫 |
| 檢查點 | checkpoint_id、job_id、attempt_id、run_id、sequence、base_sha、artifact_ref、digest、resume_phase、created_at | 先傳完整檔案再驗摘要，驗證成功才能成為最新可恢復版本 |
| 成果與修復 | change_id、job_id、module、kind、affected_paths、current_revision_id、repair_chain_id | 一張單可有多份成果。同一修復鏈的計數為 0 到 3，跨機不歸零 |
| 修復紀錄 | issue_key、repair_chain_id、round_id、attempt_no、status、previous_chain_id | 同一問題最多一條未結束的鏈。每鏈每輪唯一，次數以已授予的輪次計算。禁止依 job_id 重設 |
| 付費操作 | call_id、attempt_id、run_id、billing_subject、pool_id、period_id、snapshot_id、model、send_before、state、receipt_ref | 同一人最多一筆尚未確認結束的推論。每次核可只對該次操作有效，收據按來源及交易號去重 |
| 候選版本 | revision_id、change_id、base_sha、candidate_sha、candidate_digest、rules_version、profile_digest、expected_head_sha | 候選及其驗收輸入不可變。同一成果可產生多個版本，僅目前版本可發佈 |
| 人工操作預覽 | preview_id、actor_id、generation、control_versions、action、scope、mode、expected_head_sha、required_subject、period_id、cycle_id、deadline、expires_at、accepted_request_id | 由中央保存，綁定操作者與原點選條件。一次受理，預覽本身無權派工 |
| MR 後續請求 | request_id、publication_id、job_id、requested_by、expected_head_sha、mode、billing_subject、deadline | 複審及退回關聯原發佈紀錄。立即請求綁定操作者，排程修改在派工時決定計費人 |
| Session 與驗證 | run_id、change_id、revision_id、validation_id、session_id、purpose、candidate_digest、rules_version、pipeline_id、verdict、evidence_ref | 保存識別碼與證據參照，不存對話。驗證 Session 不得等於任何產生該候選的 Session |
| MR 發佈 | publication_id、change_id、project_id、source_branch、target_branch、mr_iid、head_sha、state、url | 同一發佈鍵僅一筆，GitLab 專案與 MR IID 唯一。退回修改沿用同筆 |
| 外部操作 | operation_id、publication_id、revision_id、validation_id、action、expected_head_sha、state、receipt_ref | 發佈紀錄固定，操作鍵按候選與動作去重。另綁定當前驗證批次，重驗不能重送已生效的動作 |
| 用量與稽核 | event_id、attempt_id、call_id、actor_id、operation、source、amount_usd、outcome、occurred_at | 以事件識別碼去重。用量區分實際、估計與未知，排除認證原文 |

## 狀態與轉移

任務狀態說明「現在能否執行」，階段說明「下次從哪裡做起」。工作機狀態另行保存，不應將一台電腦斷線等同於整張單失敗。

| 狀態 | 何時進入 | 合法後續 |
|---|---|---|
| QUEUED | 排程或人工建立，或等待重新配對 | RUNNING、WAITING、CANCELLED |
| RUNNING | 持有有效執行權，正在工作或由中央處理發佈 | WAITING、COMPLETED、FAILED、CANCELLED |
| WAITING | 等待交接、額度、驗證、CI、重新授權、下週時段或人工核對 | QUEUED、RUNNING、COMPLETED、FAILED、CANCELLED |
| COMPLETED | 所有成果都有結論，可包含無改善或部分未通過 | 終態。退回與複審另建關聯請求 |
| FAILED | 無法繼續，或所有候選均失敗 | 終態。人工重跑需新請求並保留前次原因 |
| CANCELLED | 管理員取消且停止發佈 | 終態。已送出的費用仍要對帳 |

階段為 `ANALYZE`、`OPTIMIZE`、`VERIFY`、`CI`、`REPAIR`、`PUBLISH` 或 `REVIEW`。等待時必須記下原因和恢復階段。等待 CI 釋放工作機但保留 Repo 工作所有權。停在下一週的任務優先恢復，同輪不另起相同 Repo 掃描。已發佈的 MR 本身不佔用整個 Repo 鎖。

時間限制跟著每次執行。以工作找回進度，以輪次統計本次派工，以計費週期限制個人支出。跨週接續時為原 job 建立新的輪次關聯與 attempt，重新取得本人的有效快照，保留舊紀錄及修復次數。未獲新的排程授權不得執行。立即複審與立即修改不會自動轉入下一個輪次。

## 誰持有執行權

| 情境 | Repo | Worker 和計費人 |
|---|---|---|
| 排隊、待下週、資料不足 | 無執行權。保留工作、受影響範圍與進度 | 無租約 |
| 執行模型階段 | 同一個 job 持有，只有一個作用中的 attempt | 鎖定至交付或安全停止 |
| 等待 CI、Bot 發佈 | 仍由同一個 job 持有。CI 和 Bot 不使用員工租約 | 已交付且推論已停止就釋放 |
| 舊代理未停止或外部寫入結果不明 | 封鎖衝突工作直至核對。晚到事件只能補登收據 | 推論未確認結束時仍占用原計費人。純 GitLab 對帳不占用 Worker |
| 已保存並可安全讓出 | 釋放。可處理其他已授權請求，同輪不重建掃描 | 下次領工使用新 attempt，重新驗證基準和授權 |

每次取得 Repo 執行權遞增 `epoch`。每次啟動一個階段產生新的 `run_id`，即使同一階段重跑也不可沿用。服務復原世代 `generation` 用來區分還原前後的執行權。Worker 的租約綁定三者及裝置身分，每次接續下一階段重新領取。修復輪次和已用次數保存在中央，不能由檢查點或 Worker 回報覆蓋。每次換手後讀取該鏈已授予的輪次及其執行狀態，詳見[第 09 章](09-validation.md)。

- 接收進度、檢查點、續租、付費核可及結果時，在同一交易比較目前持有人、世代、epoch、run_id、階段、授權及伺服器時間。時間到期即失效。終止、過期或已結束的執行不能靠續租復活。
- 大型檔案先暫存。完成檢查後再比一次執行權，僅讓比最新序號大的完整檢查點成為恢復來源。結果的接收與關閉該階段必須原子完成，即使改用另一個請求鍵，也只能接納一次。非同步處理再核對工作、當前版本和停止狀態。
- CI、發佈與認列帳單各有自己的核對鍵。舊 Worker 補報費用不能重開工作。恢復工作時若基準或開啟中的 MR 已變，先重新比對範圍、產生新候選及重驗，不得直接套用舊通過結論。

## 停止與恢復的順序

每一項獨立限制均綁定世代、範圍、控制來源、類別與不可重用的 stop_id。全域、Repo、工作、裝置及員工本人限制可同時存在。只要有一項適用的限制仍有效，就拒絕其禁止的操作。每次新增或解除限制遞增對應 control_version。相同請求鍵重送只回收據，不會再建立一次停止。

- 恢復時必須指向明確的停止事件，重新檢查操作者、範圍、控制類別、當前世代及版本。在交易內只解除相符的那一項。已被取代或失效時拒絕。解除全域停止不能覆蓋本機暫停，員工本人也不能解除管理員停用。
- 領工、續租、核可推論與取得發佈操作均與適用的停止控制序列化。停止時使受影響的執行權失效。解除不會讓已失效的租約、付費許可、操作意圖或延遲抵達的舊執行請求復活。暫停新派工僅影響新指派。
- 還原備份後，重新核對仍需維持的限制並在新世代重新登記。所有先前的恢復請求均不得生效。

## 交易邊界

1. 領工交易按固定順序鎖住 Repo、工作、計費主體及裝置，重新核對目前狀態。以唯一索引或鎖表保證同一 Repo、同一個人和同一 Worker 最多一個有效執行者。等待中的請求可排隊，不能另取並行執行權。
2. 主機失聯後中央停止續約。撤銷舊執行權、關閉該階段的請求接納，確認舊授權已失效才推進 epoch。舊結果只能補登稽核及既有費用，不能推進狀態。詳見 [交接契約](05-worker.md)。
3. 同一成果的 CI 重跑、驗收判定、版本替換及取得發佈操作共用一個交易鎖。鎖只涵蓋中央狀態轉移，外部呼叫期間以持久化的在途狀態排他。CI、GitLab 發佈及大型檔案寫入均先記操作意圖，再執行外部呼叫並回填收據。網路逾時先查對方狀態。重複事件回傳原收據，不可再建 MR、再扣費或再加一次修復次數。
4. 狀態、原因、操作者與時間同一交易寫入。檢查點和日誌只在核准位置保存，期限與刪除規則見 [第 12 章](12-deployment.md)。
