# Mock 中央服務的離線備份與還原

這套工具僅處理本機合成環境。先暫停派工、完成所有推論與發佈對帳，再停止 Worker 和中央服務。備份和復原期間保持舊服務隔離。SQL 交易涵蓋中央資料，模擬 GitLab 另存於磁碟，兩者必須在同一個靜止時點複製。

## 建立快照

在專案根目錄執行。以下使用 SQLite 範例，`--data` 指向既有中央資料目錄，`--backup` 須是全新的獨立目錄。自行替換目錄名稱。僅使用本機權限受限的儲存位置。

```sh
python3 -B -m overtime.backup create --data .local/central --backup .local/snapshot-01
```

- `records.json` 包含可追溯的工作、輪次、額度紀錄與執行狀態。略過登入工作階段、註冊碼、裝置認證、請求快取及操作預覽。主機的管理密碼和 Worker 私有檔案不參與複製。
- `gitlab/` 僅包含內建 bare Git 合成專案的物件、分支及模擬 MR 收據。Git 設定、hooks、鎖檔不會複製。外部 Repo 及另行打包的 Git 物件不受支援。
- `manifest.json` 記錄時間、檔案清單及 SHA-256 摘要，供還原前核對。備份未加密或簽署。檔案和清單同時被改寫時，摘要無法證明來源。請只還原自有、受控且可信的快照，不上傳到 Git 或對外分享。

## 還原及核對

1. 使用全新或完全空白的目錄。新中央必須與舊服務、舊 Worker 及舊授權隔離。

   ```sh
   python3 -B -m overtime.backup restore --data .local/recovered --backup .local/snapshot-01
   ```

2. 保存輸出的新 `generation`。還原會撤銷所有裝置、作廢舊租約、取消未完成工作與待送操作、保留修復次數、清除到期明細並新增全域停止。舊碼無法使用。排程停用，中央處於復原鎖定狀態。
3. 用備份以外可信的演練紀錄確認舊服務已隔離，並核對快照之後的撤銷、急停、專案選取、扣款、修復輪次及 MR 分支變動。資料不符時停止復原。只有核對完成才能執行下列指令，將代號替換為此次還原輸出的值。

   ```sh
   python3 -B -m overtime.backup acknowledge --data .local/recovered --generation gen-REPLACE --confirmed
   ```

4. 工具會比對模擬 GitLab 與中央 MR，並拒絕未結推論或不明發佈。遇到 `UNRESOLVED_OPERATIONS`、`MR_MISMATCH` 或其他未決情況，維持隔離，改用已核對的靜止快照。不可直接刪除未決記錄。
5. 核對成功後仍保留全域停止及停用排程。使用新的管理密碼啟動還原後的中央，再由管理員核對停止事件、重新發碼註冊、選擇是否解除停止及啟用排程。舊裝置憑證和舊請求都不會復活。

## PostgreSQL 與 Compose

當 `OVERTIME_DATABASE_URL` 已設定時，工具會使用該連線。備份時指定原資料庫，還原及核對時改指向**全新空白資料庫**。還原前確認當前 schema 無既有資料表，並為 `--data` 指定新的空白位置。連線資訊只由環境注入。SQLite 演練請確認未設定該變數。

Compose 演練應先停止中央，保留原 PostgreSQL 供讀取。以同一版中央映像執行工具，分別掛載原中央資料卷和新備份目錄，並確保執行者可讀寫。復原時使用獨立的空白資料卷和新資料庫。工具不啟動容器、不更換線上組態，也不代管已初始化的 PostgreSQL 帳戶密碼。

## 重跑離線演練

```sh
python3 -B -m unittest discover -s tests -p test_backup.py -v
```

測試使用臨時 SQLite 和本機 Git，涵蓋授權撤銷、未決操作、遺失收據、檔案損壞及禁止覆蓋現有資料。正式復原規範見[第 12 章](../docs/12-deployment.md)。
