# 可逐項交付的工作清單

先讀 [START-HERE.md](START-HERE.md)。每行描述一個可測的改動，依前置順序連續執行，整批回報。格式為任務編號、需求、前置、檔案入口、驗收及 [驗證組](verification.md)。無前置用「無」。以數字分段排序。UI 指 `apps/desktop-ui/src/`，PY 指 `src/segvision/`。每項同時允許對應測試和必要的 `apps/README.md` 操作說明。新增檔名以「新增」標記。所有勾選受根目錄驗收規則約束。

## 1. P0 保住已經完成的工作

- [ ] 1.1 [PE-R001] 前置 無。UI 的 App.tsx、canvas.tsx、App.test.tsx。移除 returnToSam 的連續 undo 路徑，保留有原因的停用提示和明確「復原上一步」。先按接手指引測試兩筆畫與無 SAM 兩個情境。驗證 U。
- [ ] 1.2 [PE-R002] 前置 無。PY 的 core/api.py、gui/controller.py。用 FakeBackend 逐像素驗證正負點交錯、無變化筆畫、擦除、重做及草稿重開，只修非衝突路徑的缺口。精確落點依 D1 隔離。驗證 P。
- [ ] 1.3 [PE-R003] 前置 1.2。PY 的 core/api.py 中 _extend_edit_edge。將原手修保護位圖與值依新原點平移至新 crop，保留全圖鎖區及黃框，不能復用舊模型狀態。測四邊與復原。驗證 P、S。
- [ ] 1.4 [PE-R003] 前置 1.1、1.3。UI 的 EditCropHandles.tsx、canvas.tsx、App.tsx。四邊拖動時顯示實際增量、取消、延伸後的手修提示；黃框重算按鈕旁預先標示效果，保留原快捷鍵。驗證 U、V。
- [ ] 1.5 [PE-R004] 前置 1.1。UI 的 canvas.tsx、App.tsx、region.ts。依現有遮罩預覽 8 連通前景，點背景提示，確認才鎖定。測斜角相接、取消、過期、解除。驗證 U、P。

## 2. P0 讓畫布和預覽適合精修

- [ ] 2.1 [LC-R001] 前置 1.1。UI 的 App.tsx、styles.css。分組右側工具與精簡儲存列，保留必要警告、資料夾、草稿、既有快捷鍵與鍵盤焦點。測兩種桌面尺寸和中文組字。驗證 U、V。
- [ ] 2.2 [LC-R002] 前置 無。UI 的 coordinates.ts、CutoutPreview.tsx 和測試。抽出共用原圖視角與反向座標映射。測非零原點、縮放、平移、留白和小於等於 1 px 誤差。驗證 U。
- [ ] 2.3 [LC-R002] 前置 2.2。UI 的 CutoutPreview.tsx、canvas-interaction.css、canvas.tsx。加入同步原圖與去背對照，保持預設聚焦和普通預覽 1–3 正式選取。測切換失敗與窄視窗。驗證 U、V。
- [ ] 2.4 [LC-R003] 前置 2.3。UI 的 CutoutPreview.tsx、App.tsx。用當版真實候選素材做唯讀局部比較，分別顯示增加與減少，取消零選取請求。驗證 U、V。
- [ ] 2.5 [LC-R004] 前置 1.2、2.3。UI 的 CutoutPreview.tsx、canvas.tsx、App.tsx。重用現有 onStroke 通路，支援預覽中畫筆與擦除。測限制範圍、高倍率、取消與單步復原。驗證 U、P、V。

## 3. P0／P1 定位問題，一次只修一處

- [ ] 3.0 [GR-R001] 前置 無。PY 的 application/service.py。先重現驗證手冊中的兩個既有重開失敗。無 LabelMe 時省略可選的假值欄位，有合法檔案時保留真值，測符號連結及未授權目錄。維持舊斷言。驗證 Q、T。
- [ ] 3.1 [GR-R001] 前置 3.0。PY 的 core/api.py、application/service.py。抽出無副作用的全圖合成，讓 QA 與提交共用，讀取已驗證的 saved_annotation。測框外鎖區、重開、無草稿和確實全零。驗證 Q、S。
- [ ] 3.2 [GR-R001、GR-R002] 前置 3.1。UI 的 App.tsx、store.ts、host.ts。綁定查詢身分與請求序號，區分載入、無遮罩、空遮罩、零問題及失敗。測 A 晚於 B 回傳。驗證 U。
- [ ] 3.3 [GR-R002] 前置 2.1、2.3、3.2。UI 的 App.tsx、CutoutPreview.tsx。開啟檢查面板時查詢，面板開啟期間在完成修改後合併重查。加入聚焦、保留、下一處、全圖確認。驗證 U、V。
- [ ] 3.4 [GR-R003] 前置 3.1。PY 的 application/qa.py、core/mask_ops.py。提取 4 連通精確成分，產生穩定識別碼和單一碎片、單孔、單方向候選差異的布林範圍。不得全域填洞。驗證 Q。
- [ ] 3.5 [GR-R003、GR-R004] 前置 1.2、1.3、3.4。PY 的 core/api.py、gui/controller.py。新增局部變更交易，套用前檢查可寫範圍，保護區相交時整筆拒絕。測撤銷、重做、草稿和零模型呼叫。驗證 P、Q。
- [ ] 3.6 [GR-R004] 前置 3.5。PY 的 application/service.py、assets.py。建立短期預覽與套用服務，綁定 session、候選、遮罩、參照和版本，驗證過期、重送、錯誤與回滾。驗證 Q、S。
- [ ] 3.7 [GR-R004] 前置 3.6。依驗證組 T 接通局部預覽與套用協定及 host.ts，先驗證有無能力兩條路徑，不修改舊指令語義。驗證 T、S。
- [ ] 3.8 [GR-R003、GR-R004、LC-R003] 前置 2.4、3.3、3.7。UI 的 App.tsx、CutoutPreview.tsx。顯示精確差異、像素數、取消和單次套用。重查後再選下一處，舊主機可定位和手修。驗證 U、V。

## 4. P1 連續標註與待複核工作

- [ ] 4.1 [FN-R001] 前置 無。UI 的 App.tsx，新增 reviewNavigation.ts 與同名測試。共用篩選與下一張查找規則，移除無命中時退回所有影像的路徑，連同沿用 ROI 目標一起測。驗證 U。
- [ ] 4.2 [FN-R001、FN-R002] 前置 4.1。UI 的 App.tsx、store.ts。加入「下一張待複核」及跨頁搜尋，重用 dirty guard。測游標不前進、取消、失敗、連點、末尾、切換搜尋與零 ROI 請求。驗證 U、V。
- [ ] 4.3 [FN-R003] 前置 無。UI 的 App.tsx、host.ts 與 PY 的 application/service.py。分開進度分母、可供訓練數與複核數。原因沿用 review.reason，保留既有快速送出。驗證 U、S。
- [ ] 4.4 [FN-R002] 前置 3.1。PY 的 application/service.py、adapters/drafts.py。從已驗證且獲授權的已存遮罩建立獨立修訂草稿，先測來源追溯、衝突與舊檔雜湊不變。驗證 Q、S。
- [ ] 4.5 [FN-R002] 前置 4.4。沿用可用的匯入途徑或依 T 新增可選能力，UI 的 App.tsx 提供明確「建立修訂草稿」。測唯讀、取消、無遮罩、已有草稿與另存。驗證 T、U、S。

## 5. P1 可搜尋的本機動作

- [ ] 5.1 [LA-R001、LA-R002] 前置 無。UI 新增 editActions.ts 與同名測試。只列出規格動作，以動作 ID 和獨立數值參數查核方向、正整數、實際增量與禁用原因。驗證 U。
- [ ] 5.2 [LA-R001、LA-R002、LC-R001] 前置 1.4、1.5、2.1、3.8、5.1。UI 的 App.tsx 及新增 EditActionsDialog.tsx。接入鍵盤選單與既有預覽／確認路徑，測中文組字、取消及相同動作同結果。不得開啟語意 Prompt。驗證 U、V。

## 6. P1 訓練資料的差異檢視

- [ ] 6.1 [MC-R001] 前置 3.2。UI 的 App.tsx、host.ts。經 useAssetUrl 呈現現有兩個預覽素材，綁定清理確認。測零面積差仍有像素變化、0.02 邊界和過期回應。驗證 U、Q。
- [ ] 6.2 [MC-R003] 前置 無。PY 新增 application/mask_comparison.py 及 tests/unit/test_mask_comparison.py。以小陣列測 FP、FN、IoU、Dice、Boundary F1 和空集合，與既有品質函式比對。驗證 M。
- [ ] 6.3 [MC-R002] 前置 無。PY 新增 adapters/mask_comparison.py 及 tests/unit/test_mask_pairing.py。依驗證手冊的本機配對格式驗證身分、授權、像素與尺寸，錯誤時零寫入。驗證 M。
- [ ] 6.4 [MC-R002、MC-R003] 前置 6.2、6.3。PY 的 application/service.py、assets.py 及 T 相關檔。接入唯讀配對查詢、結果身分、差異素材與取消，測錯圖與授權撤回。驗證 T、M、S。
- [ ] 6.5 [MC-R002、MC-R003] 前置 2.3、4.5、6.4。UI 的 App.tsx、CutoutPreview.tsx、host.ts。顯示來源、指標、FP／FN 定位，明確選擇後才將預測另建草稿。驗證 U、M、V。

## 7. 整合及交付檢查

- [ ] 7.1 [PE-R001、PE-R003、PE-R004、LC-R002、LC-R004、GR-R004] 前置 1.4、1.5、2.5、3.8。擴充 tests/desktop-e2e/test_desktop_annotation_loop.py 和 test_nativeapp_workspace_parity.py。執行驗證手冊的「局部修補」旅程，逐像素比較預覽與落盤結果。驗證 V、R。
- [ ] 7.2 [FN-R001、FN-R002、FN-R003、LA-R002、MC-R001、MC-R003] 前置 4.2、4.3、5.2、6.1、6.5、7.1。執行「資料複核」旅程並補 apps/README.md 的操作說明、限制與量測方式。無實測資料只交可重跑方法。驗證 V、R。
