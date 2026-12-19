# 接手 SegVision Phase 1、2

給下一個 AI 的一句話

> 請依 SegVision 專案的 `openspec/changes/accelerate-segvision-annotation/START-HERE.md`，核對現況後按相依順序一次完成 Phase 1、2 全部可執行的開發、測試與文件，遇阻記錄並繼續其他項目，最後跑完整回歸、留下可重驗證據，用繁體中文回報成果與限制。

## 這輪交付什麼

只處理本 change。Phase 1 是 [任務表](tasks.md) 第 1–3 組及 6.1、6.2，Phase 2 是第 4–5 組及 6.3、6.4。第 6 組按前置可提前驗證。共 46 項，上一份 improve-segvision-workbench 已有許多實作，未勾選不等於沒做。不要重寫 GUI 或重做舊任務。範圍見 [提案](proposal.md)，參照 [設計第 0 節](design.md) 的硬邊界。限開發與測試，不自行變更已安裝版本、推送、更新模型或動其他專案。

## 連續執行，不用每項等回覆

1. 先讀根目錄與 openspec 的 AGENTS、其指定來源、[現有操作](../../../apps/README.md)和[驗證手冊](verification.md)啟動段。依序執行並分開記錄已有錯誤、版本、Git HEAD、未提交檔案。保留其他人的修改。舊 strict 或缺正式狀態不阻擋本 change 的獨立開發。
2. 從根目錄執行下面的唯讀工具。先查既有實作與本機紀錄，取可做清單中最前面的一項。任務卡包含該項需求、相應設計段和測試指令。只實作卡片第一行指定範圍，共用需求其餘部分留給後續卡。若工具不可用，按任務表的前置、編號、設計段落及驗證組直接查閱。
3. 每項先用 rg 搜尋實作和測試。已滿足的行為直接複驗；缺口先加測試確認失敗原因，再做最小功能修改，跑新案例、指定組、受影響回歸，補文件並留下日誌。不可因測試失敗而刪測試、加 skip、降門檻或改舊斷言。無需先重跑全庫才可開始下一小項。
4. 每項結束更新本機進度，繼續下一個可做項目。不得只交計畫、只做第一項、完成 Phase 1 就停或因一個工具缺失中斷整批。確定性失敗依 v1 重試規則換假設修正。外部依賴或公開行為衝突只隔離相應範圍，先做可獨立測試的部分。受阻的相依項不能假報通過。每輪重查能否解除阻礙。
5. 清單跑完，依手冊 V、R 再做可跑的整合旅程與全量回歸。受阻的 6.x 也須跑不依賴阻礙的部分。核對所有新檔、舊行為與最終雜湊。回報可操作的入口、實測數字、未跑與失敗、證據位置、受阻編號和解除條件。只有沒有任何獨立可做項才結束。

```sh
export PATH="$PWD/.venv/bin:$PATH"
D=openspec/changes/accelerate-segvision-annotation
python "$D/task.py" --check
python "$D/task.py" --ready
python "$D/task.py" 1.1
```

範例：1.1 已經實測，1.3 受阻時，使用下列指令。請替換成當輪完整的編號集合。工具不會寫入進度，也不會驗證你宣告的通過狀態。

```sh
python "$D/task.py" --ready --done 1.1 --blocked 1.3
python "$D/task.py" 1.2
```

**第一個具體案例**　讀 UI coordinates.ts、coordinates.test.ts 和 CutoutPreview.tsx 現有聚焦算法。在 100×80 原圖、左上偏移 (20,10) 的裁切區放非空前景，切換非對稱面板前後驗證相同視野中心。先測原圖轉畫布再反算，誤差至多 1 px；另測單格、無前景與極端長寬比。只新增缺少的純函式與測試，1.2 才接按鈕。這項不需要 SAM。

## 可接續的紀錄

正式控制器有適用 run 時沿用該 ID；否則為本機開發在 evidence 下用獨立的 `sv-<UTC YYYYMMDDTHHMMSSZ>-<8 位小寫十六進位>` 目錄保存紀錄。不可冒用正式 SEG_RUN_ID、變更舊 state 或覆寫別人的證據。每項寫 `evidence/<run-id>/P12-1.1/workbench.json` 與相鄰日誌，將 1.1 換成任務編號。批次摘要存 P12-batch。重試保留各次日誌。

| 欄位 | 必要內容 |
|---|---|
| change、task、target_release_class | accelerate-segvision-annotation、編號字串、engineering |
| source、files | HEAD、起始髒檔、實際相關檔案和驗證時 SHA-256 |
| scenarios、checks | 關聯情境 ID、命令、exit code、通過／失敗／略過數、日誌相對路徑及 SHA-256 |
| local_status、blockers、next | needs_work、blocked 或 tested_pending_evidence，原因、重現方式、下一項和起手動作 |

只將已驗證行為、測試及說明齊備的項目列入 --done。查閱既有紀錄時先核對版本、檔案與測試；變更過的部分重跑後再算。缺正式驗收可記 tested_pending_evidence 並繼續本機開發。舊控制器與任務圖只綁 build-segvision-v1，詳見 [D4](../improve-segvision-workbench/decisions.md)。不得借用舊任務編號、勾選正式方塊或給發行結論，除非根目錄要求的三項驗證均真實涵蓋本 change、相同來源與證據。
