# SegVision Native App (default GUI)

Default desktop shell: React + Vite UI, Tauri 2 host, Python sidecar.

PySide6 remains available as `segvision-pyside6` / `segvision pyside6`.

NativeApp uses the same React workspace through the managed `segvision-main` entry.
See the [NativeApp GUI comparison](../docs/nativeapp-gui-alignment.md) for the
tools and workflow available through each entry.

The development Native App requests the official CPU MobileSAM backend. It validates
`models/local-evaluation.json`, the referenced local-evaluation authorization and
provenance records, and the checkpoint SHA-256 before deserialization. This local
runtime permission is not release or redistribution approval. A failed gate is shown
as a fake-backend setup blocker rather than being reported as MobileSAM.

## Switching tools and undoing a stroke

When the selected mask retains its SAM state, you can alternate 畫筆, 擦除,
＋補選 and －排除. Switching tools leaves the mask and history unchanged.
After manually extending the work area, use 畫筆 or 擦除 to edit the extra
space. The original SAM state no longer applies to that crop.

If the canvas offers 復原上一步, it undoes one operation, just like 復原 in
the inspector or pressing Z with the canvas focused. An earlier stroke may
still be a manual edit. Use 重做 to restore one undone operation.

## Phase 1 畫布、套索與指令

在標註區按 Shift + Z 專注、Shift + 9 聚焦物件、按住 V 暫看原圖、按 ? 看說明。Esc 每次退出一層。右欄可釘選，浮動工具列可移到另一邊。候選縮圖能在原色去背和二值輪廓間切換。詳見[畫布操作與按鍵表](phase12-canvas.md)。

**只補一截褲腳**　選好候選後，從右欄上方或「去背預覽」開啟「套索修補」。在影像上按住拖曳，圈出要加的部分後放開。選「補回這一區」，檢查綠色新增像素、四邊增量，再按「確認套用」。超出工作框時會按實際變化延伸所需的邊。黃框保持原位。延伸與補畫可以一次復原。想只拉框，仍可用下方四邊工具。

- 多出來的褲管殘影可用「移除這一區」。橘紅表示移除。去除鋸齒可試「局部平滑」，它只在圈內做一次 3×3 多數決，也可能刪掉細線。看完兩色差異再確認。
- 想讓模型建議輪廓時，畫好套索再按「局部重新分割 · SAM」。選一個真實候選，再選補回或移除方向，只有圈內該方向的差異會進入預覽。最多三個建議。沒有結果時改用手修。取消計算、取消預覽或關閉都不會套用。
- 圈選須在圖內、至少三點，不可自交。工作框可增加，綠色編輯範圍仍是硬限制。若遇鎖區、提示點或受保護的手修像素，請依回報位置調整圈選。過期或已換候選要重新預覽。工作框改變時失去原 SAM 精修能力。手動筆刷仍可用，1 px 筆尖快速移動可能留下間隔。
- 只在支援新版服務且可編輯的工作台開放修補。已存遮罩需先建立修訂草稿。舊主機可繼續用原工具。

### 本機指令表

開啟「動作」或 ⌘／Ctrl + K，選「指令預覽」。也能展開「從工具與參數填入」。搜尋欄只找工具。輸入完整單句，Enter 只供預覽，按「確認套用」或「確認延伸」才改圖。改字會清除舊預覽。

| 可輸入的指令 | 實際效果 |
| --- | --- |
| 向上延伸 20px、向下延伸 20px、向左延伸 20px、向右延伸 20px | 每次一個方向，1 至 99999，按原圖邊界截斷，保留舊遮罩 |
| 移除小於 30px 的碎片 | 嚴格小於指定面積，保留所有並列最大前景 |
| 填補小於 50px 的孔洞 | 只填完整封閉的背景區，接到原圖邊的背景不填 |
| 邊界收縮 1px、邊界擴張 1px | 每次 1 至 32 步，一次預覽最後結果 |
| 只保留最大區塊 | 作用於全圖，並列時按位置選擇要留的一塊 |
| 找出所有可疑邊界 | 開啟檢查，逐處定位，不改圖 |

面積輸入為 1 至 99999999 個像素。碎片和洞以全圖四連通判定。預設只改工作框，可選全圖或套索。跨範圍成分、零差異、清空前景都會阻擋。支援全形數字和大寫 PX，每次限 64 字元。拒絕「只選紅衣」、「儲存全部」、「向下延伸 -2px」和同時下兩個指令。文字只在本機解析為工具參數，無法直接用語意產生物件遮罩。

## Phase 2 資料集與批次

1. 開啟圖片資料夾，需要複核已存結果時先選好原本的遮罩輸出資料夾。按上方「資料集瀏覽器」。清單和縮圖使用同一查詢，每頁最多 64 張。搜尋、狀態、問題、比例與排序涵蓋整個資料集。相對檔名可區別不同目錄的同名圖。
2. 選「檢查來源」後勾選本頁，或全選符合項目再取消個別勾選。跨頁保留選取，改篩選前會提醒清除。已預檢清單不隨篩選變動。「已載入」只算當頁，「已檢查」依來源計算。「可供訓練」只計已驗證的接受配對，一張圖可以另有草稿或待複核記錄。
3. 在右側選操作，按「預檢批次」查來源、跳過或衝突的理由，再按「確認開始」。可切回標註，按資料集瀏覽器查看進度。暫停等當前工作交回，取消後未發布結果作廢。重試只處理失敗項，取消後須重新預檢。若換了來源或授權，先重新整理和預檢。
4. **預先計算候選**　先在標註區畫好黃框，再於批次主動勾選沿用黃框，固定配方 JSON 另行選擇。只套用在同尺寸同類別的合適影像。已有成果、正在編輯或有衝突時不覆蓋。每張最多三個候選，暫存上限 128 MiB。滿時先檢視、逐張採用或丟棄再繼續。採用只建立手修草稿。需要繼續 SAM 推論時需明確重新框選。關閉或換資料夾會失去未採用建議，無跨重啟續跑。
5. **品質檢查**　指定已接受、草稿、待複核或暫存建議。掃描本身不執行模型、不寫遮罩。未查、讀取錯誤、無遮罩、空遮罩與無問題分開。缺參考時 IoU 顯示「—」。展開問題並點選位置，切換時依提示處理草稿。工作台會重查目前影像，舊問題不能直接套用。修完再開瀏覽器回到原位置，重新掃描變動項目。重複組和矛盾標記供人工核對，不自動合併。
6. **匯出已接受遮罩**　另選與圖片來源、原輸出都不相同且互不包含的空白資料夾。確認後核對收據、唯一子目錄和 manifest.json 的逐檔雜湊與排除理由。每個項目保留 PNG 和 sidecar 原名。沒有合法配對不會產生輸出。非空目錄、連結、來源變動或授權錯誤請修正後重新預檢。寫入失敗先檢查空間與權限，恢復後重試。若撤權致暫存待清理，恢復權限後只檢查該批次的暫存目錄。匯出不改單張的儲存位置。

舊主機若缺少獨立資料夾授權，批次匯出會停用。受管理主機在請求時複驗外部授權，批次運算另查服務端授權和檔案身分。請在撤銷外部授權前先取消批次。操作與驗證步驟見[兩階段驗證手冊](../openspec/changes/accelerate-segvision-annotation/verification.md)。

## 單張影像的主流程

1. 框住物件，在右欄選一個遮罩。主畫布上方可切換「原圖」「遮罩」「去背」「對照」。在「對照」拖曳中間的圓形把手，左側看原圖，右側看去背。透明位置以棋盤格顯示。這些檢視沿用當前倍率和位置，按「聚焦物件」放大選取的前景。
2. 選取畫布後按 1、2、3 切換實際候選。按住 V 暫看原圖，放開回到原檢視。預覽時拖曳只會平移，按 Esc 或選擇編輯工具回到遮罩。需要雙窗同步修圖時仍可開啟右欄的「去背預覽」。
3. 留意「檢查」旁的數字。停止編輯後，瀏覽器在本機初查小於 4 像素的孤立前景、封閉孔洞及工作框貼邊。初查只顯示提示。點「檢查」後由主機取得完整報告，包含候選差異等項目，數量可能改變。主機不支援檢查或瀏覽器無法啟動背景掃描時，不會顯示初查數字。沒有數字不代表已通過檢查。
4. 「上一處」與「下一處」會循環定位尚未保留的問題，橘框標示位置。接觸邊界只代表可能截斷，請自行確認。修補前可預覽，必須明確套用才會改動遮罩。
5. 資料夾模式按空白鍵儲存，Enter 儲存並開啟下一張未完成影像。滑鼠移到「儲存並下一張」可預先查看已載入清單中的下一張檔名。從 Annotation 或 CV Image Viewer 進入時，請點上方「儲存並返回」。取消交接會保留原標註。

本機服務會嘗試在背景解碼順序中的下一張未開始影像或草稿原圖，最多暫存一張 24 MiB 以內的 RGB 影像。預載不建立工作階段、不執行模型，也不寫入標註。實際切換仍依照搜尋與篩選條件，並檢查授權、檔案身分與草稿。若篩選跳到別張影像、原檔已變更、過大或預載尚未完成，會走一般開圖流程。

## 修補褲腳或其他小範圍

1. 在右欄「候選」選取遮罩，開啟「去背預覽」。預設聚焦物件，原圖輪廓和去背結果會同步縮放及平移。一般模式按 1、2、3 會改選實際候選。只想看另一個候選多了或少了哪些像素時，先開「局部比較」，退出比較會保留原選擇。
2. 褲腳在藍框內時，直接在去背圖用畫筆補上，或用擦除去掉多餘像素。滾輪縮放，按住 Alt／Option 拖曳平移。只切換工具不會撤銷筆畫。有 SAM 狀態時可接著補選和排除，請避開已手修的精確落點，詳見 [D1](../openspec/changes/improve-segvision-workbench/decisions.md)。
3. 褲腳超出藍框時，在「遮罩」檢視選「框選」，直接往下拖藍框下緣的箭頭，看到要增加的像素數後放開。若箭頭超出視窗，按「延伸 · 保留」調整視角。四邊都能延伸，Esc 取消拖曳。也可以按 ⌘／Ctrl + K 搜尋「向下延伸」，輸入正整數並核對實際增量。延伸會保留舊遮罩，新增範圍用畫筆補。新工作區沒有對應的 SAM 狀態。要重新推論才用「擴大框 · 重算」。
4. 要固定一塊已完成的前景時，按「鎖定區塊」後點物件內部，確認高亮範圍才鎖定。斜角相接也算同一塊。若上一筆修改或候選切換在確認後才完成，請在更新後的遮罩上重新點選並確認。

已手修、用提示點細化或鎖定區塊後，按「擴大框 · 重算」或 X 會先詢問是否要重新產生遮罩。按 Esc 或「取消」可保留現在的結果。尚未修過的初始候選仍可直接重算。

## 檢查與複核

- 右欄「檢查」可逐處查看碎片、封閉孔洞與候選差異。先預覽位置和像素數，再決定套用、保留原樣或跳到下一處。檢查以四方向相鄰判斷連通。修補只改一次預覽的那一處，遇到保護區會拒絕整筆，可改用手修。舊主機沒有該操作時仍可定位。儲存前用「全圖確認」檢查其他部分。
- 「動作」可搜尋延伸、聚焦、預覽移除碎片、預覽填補孔洞及鎖定區塊。這是本機固定指令集，無法用自然語言辨識衣物或人物。工作台每張圖處理一個二值前景。
- 先篩選，再按「下一張待複核」跨頁找符合條件的圖。工作台會等前一筆修改完成，再檢查是否需要儲存草稿。選「取消」可留在原圖。已存遮罩以唯讀方式開啟。需要改動時選「建立修訂草稿」，確認後手修並選其他輸出資料夾另存。草稿和待複核資料都不計入可訓練數。
- 匯出 LabelMe 前，查看原遮罩、清理結果及差異圖。即使總面積不變，像素位置仍可能改變。面積變化超過 2% 時需要另行確認。若檢查發現其他阻擋輸出的問題，確認清理後仍需先處理那些問題。

## 使用本機預測與參考遮罩

在已授權的圖片資料夾放置 `mask-pairs.json`。建議用資料集的 `manifest.json` 只列原圖，避免把遮罩當成待標註影像。配對檔用 `schema_version` 整數 1 和 `items` 陣列。每筆格式如下。

| 欄位 | 值 |
|---|---|
| `image_id`、`class_id` | 原圖相對路徑去掉副檔名，以及資料集類別 ID。這組值必須唯一 |
| `width`、`height`、`source_sha256` | 原圖寬高與載入後的 RGB uint8 像素依列排列的 SHA-256 |
| `prediction`、可省略的 `reference` | 各含 `file`、`sha256`、`version`。使用各自的檔名、檔案位元組 SHA-256 和非空版本字串 |

遮罩限同資料夾、同尺寸、無透明度的單通道 8 位元 PNG，只接受 0 和 255，不接受連結。選「載入預測與參考」後可定位多選 FP 和漏選 FN。兩者都空時 IoU、Dice 和 Boundary F1 均為 1，僅一者空時均為 0。缺少參考時不計分。只有確認「從預測建立修訂草稿」才會導入預測。

比較工作效率時，用相同硬體交錯測試新舊版，至少涵蓋 100 張代表影像和 30 張獨立標準遮罩。記錄每人時合格張數、耗時、點擊、返工及錯誤接受。詳見[量測與重跑方式](../openspec/changes/improve-segvision-workbench/verification.md)。自動化測試無法證明真人操作速度。

## Launch

From the repository root, with `.venv` active:

```powershell
segvision-gui
# or
segvision gui
# or
npm --prefix apps/desktop-host run dev
```

## Tests

```powershell
python -m pytest tests/contract tests/integration/test_desktop_sidecar.py tests/desktop-e2e -q
Set-Location apps/desktop-ui; npm test
```

## Build version

The SegVision header shows the production build's Taipei timestamp as `YYMMDD_HHMM`.
To reproduce a specific build stamp, set `SEGVISION_BUILD_VERSION` when building.

```sh
SEGVISION_BUILD_VERSION=261212_1158 npm --prefix apps/desktop-ui run build
```
