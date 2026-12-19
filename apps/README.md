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

## 修補褲腳或其他小範圍

1. 在右欄「候選」選取遮罩，開啟「去背預覽」。預設聚焦物件，原圖輪廓和去背結果會同步縮放及平移。一般模式按 1、2、3 會改選實際候選。只想看另一個候選多了或少了哪些像素時，先開「局部比較」，退出比較會保留原選擇。
2. 褲腳在藍框內時，直接在去背圖用畫筆補上，或用擦除去掉多餘像素。滾輪縮放，按住 Alt／Option 拖曳平移。只切換工具不會撤銷筆畫。有 SAM 狀態時可接著補選和排除，請避開已手修的精確落點，詳見 [D1](../openspec/changes/improve-segvision-workbench/decisions.md)。
3. 褲腳超出藍框時，回到畫布按「延伸工作框 · 保留」，把下邊往外拖，看到要增加的像素數後放開。四邊都能延伸，Esc 取消拖曳。也可以按 ⌘／Ctrl + K 搜尋「向下延伸」，輸入正整數並核對實際增量。延伸會保留舊遮罩，新增範圍用畫筆補。新工作區沒有對應的 SAM 狀態。要重新推論才用「擴大框 · 重算」。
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
