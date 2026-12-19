# 接手 SegVision 工作台

把這一句貼給下一個 AI。工作可以分成小步，整批做完再回報。

> 請依 SegVision 的 openspec/changes/improve-segvision-workbench/START-HERE.md 核對現有實作與測試，按相依順序一次完成所有可執行的剩餘任務，遇到阻礙先記錄並繼續其他項目，跑完回歸、留下證據，最後用繁體中文回報結果與限制。

## 先確認範圍

目前 33 項均有對應程式與測試。先看[操作說明](../../../apps/README.md)和[驗證手冊](verification.md)，由實測找出尚缺的行為。正式核取方塊受 D4 限制，不能拿未勾選的數量當作待開發數。若所有行為均已滿足，只需重跑驗證、更新本機紀錄及回報未解除的限制。

這次只做 `improve-segvision-workbench`，從第一個尚未滿足的情境開始。遵守根目錄及 openspec 的 AGENTS、PRD 和 v1 的啟動與驗收規則。不要把舊 change 中尚未驗收的模型或發行工作誤當本次任務。保留工作樹現有變動，尤其是 LabelMe、Annotation 交接、原生主機和提示點相關修改。未受託時不安裝正式版、不推送、不改其他專案。

1. 在專案根目錄執行 [verification.md](verification.md) 的啟動檢查，記下已有失敗。先看 `git status --short` 與本項涉及檔案的 `git diff`。檢查 [decisions.md](decisions.md) 的四個邊界。
2. 查 [tasks.md](tasks.md) 和本機 `evidence/*/WB-*/workbench.json`。依數字順序選第一個尚未實作且前置可用的項目。已有本機紀錄時，核對檔案與實際測試，勿依 AI 上次的口頭摘要判定。跨電腦沒有紀錄時，先查現有程式與測試，已滿足的行為只補缺少的測試或證據。
3. 用下列指令擷取該項規格，將 1.1 換成實際編號。工具唯讀，會檢查引用和順序，不會勾選或判定通過。共用設計只需補讀 [design.md](design.md) 相關節。若無法執行工具，按任務行內的代號直接查閱 specs 和驗證手冊。

```sh
CHANGE=openspec/changes/improve-segvision-workbench
python "$CHANGE/task.py" 1.1
```

4. 對照該行的檔案與驗收條件，先加會揭露缺口的測試並確認失敗原因，再做最小修改。共享某個需求的多項任務只實作本行範圍。已有行為通過時不要刻意破壞它。跑指定驗證組、受影響回歸及正式檢查。不要略過失敗、降低門檻、改舊斷言或刪使用者檔案。
5. 每項完成就接續下一項，無須停下來等待確認。若遇到外部依賴或公開契約衝突，記錄重現方式與原因，繼續其他可執行項目。不要擅自採用待核准方案。一般測試失敗先定位修正。完成整批後重跑回歸，為各項保存對應檢查與日誌雜湊。

## 1.1 回歸範例

**目的**　選畫筆後，能繼續用有模型狀態的補選和排除。純手修時不能暗中撤銷多筆。

- 先查 `apps/desktop-ui/src/App.tsx` 的 `canStepHistory`、`stepHistory`，以及 `canvas.tsx` 的 `samToolReason`、`onUndoStep`。舊版 returnToSam 最多連續復原 32 次。核對時確認沒有恢復舊迴圈。
- 在 `apps/desktop-ui/src/App.test.tsx` 重用 `snap()`、`host()` 和現有的 `keeps SAM point tools enabled` 案例。新增「連續兩個 manual_edit，沒有 SAM，按一次復原後仍是 manual_edit」的 mock 鏈，驗證只送一次 sessionsUndo 並停在第一筆，未自動選點、重框或推論。
- 另驗證有 SAM 時，只切換畫筆、補選、排除，sessionsUndo 次數為 0。匯入交接、無可復原歷史與唯讀模式不得顯示誤導動作。這項無需修改 Python、下載模型或更動精確落點政策。

## 交接與正式完成要分開

每項在根目錄規定的 run 下，另存 `evidence/<run-id>/WB-1.1/workbench.json` 和實際命令日誌。替換任務編號，沿用有效 run 或依 v1 規則產生新 run ID。保留歷次紀錄，不能覆寫其他工作。紀錄至少包含以下欄位。

| 欄位 | 寫入內容 |
|---|---|
| change、task、target_release_class | 本 change 名、如 1.1 的字串、預設 engineering |
| source、files | Git HEAD、開始前髒檔、實際修改路徑與修改後 SHA-256 |
| checks | 逐條命令、exit code、測試計數、輸出日誌相對路徑和 SHA-256 |
| local_status | needs_work、blocked 或 tested_pending_evidence |
| blockers、next | 已重現的失敗或缺少的輸入、下一項編號與第一個動作 |

只有本項的行為、必要測試和文件均已完成且有真實日誌，才可記為 `tested_pending_evidence`。這可用來避免下一輪重做，並在確認本機前置行為通過後接續開發。若內容變動，重跑相關測試後再沿用。失敗項不當作已滿足的前置。紀錄用於開發交接，無法取代正式 evidence.json、checkpoint 或發布資格。

只有根目錄規定的三項驗證都成功且能綁定本 change、該項任務及相同來源時，才可由正式流程勾選。現有控制器綁定舊圖，詳見 D4。報告時列出「本輪編號、改變的行為、測試與既有失敗、證據位置、下一項」。
