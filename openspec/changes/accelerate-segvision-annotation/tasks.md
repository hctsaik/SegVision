# Phase 1、2 執行表

先讀 [START-HERE.md](START-HERE.md)。UI 路徑相對 apps/desktop-ui/src，PY 路徑相對 src/segvision。每行只做指定切片，含新增或擴充同名測試、必要說明與真實日誌。未存在的模組名是建議新檔。末尾字母見 [verification.md](verification.md)。不同支線無隱含前置，先做可跑的小項；整合受阻仍須跑其他回歸。

## 1. Phase 1 畫布

- [ ] 1.1 [FA-R001] 前置 無。設計 A。UI coordinates.ts、store.ts 新增視角保存、前景外框與回復純函式。測空前景、單像素、非零偏移與視窗變更。驗證 U。
- [ ] 1.2 [FA-R001、FA-R002] 前置 1.1。UI App.tsx、canvas.tsx、styles.css 接專注、聚焦、逐層退出，測左右不同收合狀態、換圖與回復誤差。驗證 U。
- [ ] 1.3 [FA-R003] 前置 無。UI shortcuts.ts、App.tsx、canvas.tsx、CutoutPreview.tsx 統一鍵位優先序、暫看與說明。測 Shift+Z 不復原、組字、失焦和 Tab 導覽。驗證 U。
- [ ] 1.4 [FA-R002] 前置 無。UI Inspector.tsx、App.tsx 將既有 jump 導覽改為情境面板、釘選及展開全部。測未開圖、無 SAM、已手修、唯讀和警告。驗證 U。
- [ ] 1.5 [FA-R002] 前置 1.2。UI canvas.tsx、canvas-interaction.css 加浮動工具列拖動、鍵盤靠邊、收合重置及圖例。測縮窄、失焦、拖曳不落筆。驗證 U。
- [ ] 1.6 [FA-R004] 前置 1.1。UI canvas.tsx、CutoutPreview.tsx 共用放大鏡與筆刷指示。測像素對齊、留白、邊界和不寫入。驗證 U。
- [ ] 1.7 [FA-R004] 前置 無。UI previewPixels.ts、App.tsx、CandidateThumbnail.tsx 加原色與二值切換。測黑色前景、非零原點、只有兩個候選、亂序素材與釋放。驗證 U。

## 2. Phase 1 局部修補

- [ ] 2.1 [BR-R001] 前置 無。設計 B。PY core/local_selection.py 做頂點驗證、閉合及光柵化。精確比對矩形、凹多邊形、反向、自交、少點、超界輸入。驗證 P。
- [ ] 2.2 [BR-R001、BR-R002] 前置 無。PY core/mask_ops.py 增加套索布林補回、移除及局部多數平滑。測加減同時存在且圈外不變。驗證 P。
- [ ] 2.3 [BR-R003、BR-R005] 前置 無。PY core/api.py、core/local_selection.py 建純差異計畫及四邊最小外延，逐點查手修、鎖區、點位和限制區。測空、衝突及雙邊。驗證 P。
- [ ] 2.4 [BR-R003、BR-R005] 前置 2.3。PY core/api.py、core/draft_checkpoint.py、gui/controller.py 做單次提交與回復。測中途失敗、非零原點平移、重做、草稿回讀及零模型。驗證 P、S。
- [ ] 2.5 [BR-R001、BR-R002、BR-R005] 前置 2.1、2.2、2.4。PY application/service.py、application/local_edits.py、assets.py 擴充修補預覽、取消與確認。測雙色素材、過期、授權、同鍵重送和釋放。驗證 S。
- [ ] 2.6 [BR-R003、BR-R005] 前置 2.5。依設計 F 接修補協定與 UI host.ts，舊修補和舊主機路徑不變。測非法座標、跨 session、能力欠缺。驗證 T。
- [ ] 2.7 [BR-R001、BR-R002、BR-R003] 前置 2.6。UI LassoOverlay.tsx、canvas.tsx、CutoutPreview.tsx 共用手勢、方向、平滑、變更清單和一次確認。測褲腳跨框、取消與復原。驗證 U、P。
- [ ] 2.8 [BR-R002] 前置 無。UI edgeSnap.ts、canvas.tsx、CutoutPreview.tsx 共用吸附中心和筆刷送點。測固定色階、平手、停用、鎖區和原手勢等價。驗證 U。
- [ ] 2.9 [BR-R004] 前置 2.1、2.2。PY application/local_proposals.py、runtime/jobs.py 隔離局部候選及取消，先用 FakeBackend 核對模型次數與暫存釋放。驗證 P、S。
- [ ] 2.10 [BR-R004、BR-R005] 前置 2.5、2.9。服務端關聯暫存候選、套索與方向，再接局部建議協定。測無結果、取消、跨版次及原狀態隔離。驗證 S、T。
- [ ] 2.11 [BR-R004] 前置 2.7、2.10。UI 套索面板提供明示局部 SAM、切換、方向、取消和手修回退。測缺模型、無結果、未確認不寫。驗證 U、S。

## 3. Phase 1 本機指令

- [ ] 3.1 [CP-R001、CP-R002] 前置 無。設計 C。UI localCommand.ts 建完整匹配解析器和型別表。逐句測合法、歧義、範圍、全形及惡意輸入。驗證 C。
- [ ] 3.2 [CP-R002] 前置 無。PY core/mask_ops.py、application/qa.py 計算完整成分、門檻、最大區塊平手與 N 次形態差異。測開口、範圍相交、清空及純函式。驗證 C、P。
- [ ] 3.3 [CP-R002、BR-R005] 前置 2.5、3.2。PY application/local_edits.py 加白名單動作、範圍與重新查核，拒絕原文和錯誤型別。接協定並測原子復原。驗證 C、S、T。
- [ ] 3.4 [CP-R001] 前置 3.1。UI EditActionsDialog.tsx 分離搜尋與指令預覽、範例、參數表單、組字與 Enter 行為。先接 extensionPlan 及唯讀 QA，未支援項說明原因。驗證 C、U。
- [ ] 3.5 [CP-R001、CP-R002] 前置 2.6、3.3、3.4。UI editActions.ts、App.tsx 接完整差異預覽與確認。測同動作表單等價、平手、唯讀、待回覆改字及舊主機。驗證 C、U。

## 4. Phase 2 資料集

- [ ] 4.1 [DE-R001、DE-R003] 前置 無。設計 D。PY application/datasets.py、application/explorer.py 新增穩定 ID、查詢快照、全域篩選、分頁與計數。用 5000 筆索引測末頁及重名。驗證 D。
- [ ] 4.2 [DE-R002] 前置 無。PY application/explorer.py、qa.py、mask_comparison.py 實作重複分組、逐像素矛盾、品質欄位及未知排序。測同面積異位置、無參考。驗證 D。
- [ ] 4.3 [DE-R001、DE-R004] 前置 4.1。PY application/assets.py、application/explorer.py 做授權縮圖、並行上限、淘汰與取消。測壞圖、換資料集、撤權與快取壓力。驗證 D、S。
- [ ] 4.4 [DE-R001、DE-R002、DE-R004] 前置 4.1、4.2、4.3。PY application/service.py 與各主機接查詢、版本化游標、縮圖和計數。測越權、舊頁、不可用指標。驗證 D、T。
- [ ] 4.5 [DE-R001、DE-R004] 前置 4.4。UI DatasetExplorer.tsx、styles.css 加清單網格切換、狀態小計與有限載入。測 5000 筆、錯圖、快速翻頁、回收物件網址。驗證 U、D。
- [ ] 4.6 [DE-R002、DE-R003] 前置 4.5。UI DatasetExplorer.tsx、reviewNavigation.ts 加多條件、排序、本頁／全部符合／排除及範圍提示。測查詢變更不擴選。驗證 U、D。
- [ ] 4.7 [DE-R003、DE-R004] 前置 4.6。UI App.tsx、store.ts 接開圖、存檔等待、返回錨點與局部更新。測取消離開、清單減少和選取保存。驗證 U、S。

## 5. Phase 2 批次

- [ ] 5.1 [BA-R001] 前置 4.1。設計 E。PY application/batch.py 建凍結選取與逐項預檢。測排除、尺寸、來源改變、既有成果、錯誤配方和授權。驗證 B。
- [ ] 5.2 [BA-R002] 前置 無。PY runtime/jobs.py、application/batch_queue.py 建有限佇列、前景優先、狀態機、取消屏障及逐項重試。用可控事件測計數，不靠 sleep。驗證 B。
- [ ] 5.3 [BA-R001、BA-R003] 前置 5.1、5.2。PY application/batch.py、cv/fixed_recipe.py、application/backend.py 接逐圖新 session、固定配方與候選快取上限。測無配方、CV 通過、回退、無模型和跨圖隔離。驗證 B、P。
- [ ] 5.4 [BA-R003] 前置 5.3。PY application/workbench.py、service.py 接建議重驗、另建草稿、釋放與衝突。測未採用零寫入、採用非訓練、晚到和過期。驗證 B、S。
- [ ] 5.5 [BA-R004、DE-R002] 前置 4.2、5.1、5.2。PY application/explorer.py、qa.py 接批次掃描、問題定位及重查。測無遮罩、空遮罩、損壞、缺候選和零模型。驗證 B、D。
- [ ] 5.6 [BA-R005] 前置 無。PY adapters/batch_export.py、png_sidecar.py 做授權目錄內的配對複驗、獨立暫存、清單與安全發布。故障注入測不覆寫與逐對重讀。驗證 X。
- [ ] 5.7 [BA-R005、BA-R002] 前置 5.1、5.2、5.6。PY application/batch.py 接匯出計畫、另選輸出 grant、取消、重試和收據。測撤權、零有效項與中途錯誤。驗證 X、B。
- [ ] 5.8 [BA-R001、BA-R002] 前置 5.1、5.2。服務與主機接批次預檢、啟停、進度、重試、分頁明細和關閉清理。按可用能力開放操作，未接通不得假成功。驗證 T、B。
- [ ] 5.9 [BA-R001、BA-R002] 前置 4.6、5.8。UI BatchPanel.tsx、nativeAppClose.ts 接選取範圍、預檢、確認、暫停、繼續、取消與重試。測狀態守恆、換圖和舊回覆。驗證 U、B。
- [ ] 5.10 [BA-R003] 前置 5.4、5.9。接候選結果及草稿協定和 UI，加入配方與黃框確認、釋放和逐圖採用。測暫存滿、重算、衝突、未自動接受。驗證 T、U、B。
- [ ] 5.11 [BA-R004、DE-R003] 前置 4.7、5.5、5.9。接掃描與問題協定及 UI QualityReview.tsx。驗證跳轉、返回、修正後重查與過期問題。驗證 T、U、D。
- [ ] 5.12 [BA-R005] 前置 5.7、5.9。接獨立目的地授權與匯出收據協定及 UI，測成功、取消、排除理由、不改單張輸出位置。驗證 T、U、X。

## 6. 分段驗收

- [ ] 6.1 [FA-R001、FA-R002、FA-R003、FA-R004、BR-R001、BR-R002、BR-R003、BR-R004、BR-R005] 前置 1.2、1.3、1.4、1.5、1.6、1.7、2.8、2.11。做旅程 A，補 apps/README.md 畫布、局部修補、限制與按鍵。驗證 V、R。
- [ ] 6.2 [CP-R001、CP-R002] 前置 3.5。做旅程 B，補 apps/README.md 指令表及拒絕案例。驗證 V、R。
- [ ] 6.3 [DE-R001、DE-R002、DE-R003、DE-R004、BA-R001、BA-R002、BA-R003、BA-R004] 前置 4.7、5.10、5.11。做旅程 C，補 apps/README.md 導覽、暫存、計數及人工責任。驗證 V、R。
- [ ] 6.4 [BA-R005] 前置 5.12。做旅程 D，補 apps/README.md 匯出、錯誤和重試，核對原始及輸出檔。驗證 V、R。
