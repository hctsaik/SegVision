# 測試與交接手冊

## 啟動檢查

從儲存庫根目錄執行。macOS／Linux 採以下方式。Windows 使用根目錄規定的 `.venv\Scripts`，相同 Python 模組與 npm 指令。先遵照 AGENTS 讀完指定檔案，執行時分別記錄每條命令結果，不以最後一條的 exit code 代替整組。

```sh
git status --short --branch
export PATH="$PWD/.venv/bin:$PATH"
python -c 'import platform,sys,struct,pathlib; print(sys.executable, sys.version, platform.machine()); assert pathlib.Path(sys.prefix).resolve()==pathlib.Path(".venv").resolve() and sys.implementation.name=="cpython" and sys.version_info[:2]==(3,11) and struct.calcsize("P")==8'
openspec validate build-segvision-v1 --strict --no-interactive
openspec status --change build-segvision-v1
python -m segvision.acceptance validate-contracts --change build-segvision-v1
python -m segvision.acceptance validate-state --state evidence/execution-state.json
openspec validate improve-segvision-workbench --strict --no-interactive
openspec status --change improve-segvision-workbench
python openspec/changes/improve-segvision-workbench/task.py --check
```

沒有全域 openspec 時，在上述及下方命令以 `npx --offline --yes @fission-ai/openspec@2.4.1` 替換 `openspec` 執行檔名稱。本機已有快取。不同機器若缺工具，明確記錄。此 Mac 為 CPython 3.11 arm64 開發環境，不能冒充指定的 Windows x64 參考機。

**撰寫規格時的基線**　以當下工作樹重新量測為準。

- OpenSpec 2.4.1 對舊 build-segvision-v1 的長條文提出警告，strict 非零。原有 validate-contracts 可通過。這份 checkout 沒有 evidence/execution-state.json，因此 validate-state 失敗。保留舊契約及失敗紀錄。
- `tests/unit/test_desktop_datasets.py::test_reopen_previews_the_saved_mask_only_from_the_granted_output` 的 accepted 和 needs_review 兩例原先即失敗。回應額外出現 `has_labelme_sidecar: false`。先驗證現況，再按 3.0 處理，禁止放寬原測試。
- 既有前端 canvas 測試有 React act 警告。保留原日誌，新增測試須正確 await。

## U 介面

先用單一測試檔及新案例名稱聚焦，再跑整套與型別建置。第一項在新增測試前可先確認既有兩例。

```sh
npm --prefix apps/desktop-ui test -- src/App.test.tsx -t 'keeps SAM point tools enabled'
npm --prefix apps/desktop-ui test
npm --prefix apps/desktop-ui run build
```

## P 手修與幾何

```sh
python -m pytest -q tests/gui/test_gui_points.py tests/unit/test_edit_undo_manual.py tests/unit/test_session_redo_prompt.py tests/unit/test_draft_checkpoint.py tests/unit/test_multi_region_core.py
python -m pytest -q tests/unit/test_point_refine_contract.py tests/unit/test_commit_review.py tests/e2e/test_refine_and_edit.py tests/integration/test_edit_undo_manual.py tests/unit/test_workbench_repair.py
```

沿用 FakeBackend、FakeDecode 和 ledger。測試真實分支，記下每步前後 encode、decode 次數。用手修前後的完整布林陣列比對，不能只判斷面積。

## Q 遮罩檢查與儲存

```sh
python -m pytest -q tests/unit/test_quality_assurance.py tests/unit/test_desktop_datasets.py tests/unit/test_labelme_export.py tests/unit/test_workbench_repair.py
```

局部測試用固定 12×10 空白布林圖，座標自零開始。建立互不干擾的案例，不能依賴使用者原圖。

- 碎片放在 (1,1)、(2,2)，另在 [6,4,8,6) 填四格前景。按 4 連通只前兩處是碎片。移除第一處只變動 (1,1)。用同組點測鎖定時，8 連通會選到兩點。
- 孔洞以 [1,1,11,9) 為前景，清掉 (3,3)、(7,4) 及 x=5 且 y=1..3 的開口。只補 (3,3)，其他背景逐位不變。再把 (3,3) 設為受保護手修背景，確認一鍵修補被拒絕。
- 兩個候選的共同前景為 [3,2,8,6)，參照多 [3,6,5,8) 和 (9,2)，少 (7,2)。只套用第一塊，XOR 應恰好四格，另一塊與少掉的一格不變。取消、過期、重複送出各自獨立測試。

## S 桌面服務

```sh
python -m pytest -q tests/integration/test_desktop_sidecar.py tests/integration/test_desktop_workflow_v11.py tests/integration/test_workbench_wire.py
```

使用測試臨時目錄與受控 grant。覆蓋授權失效、錯誤 base revision、重送、草稿重開、寫入失敗、跨 session 和失敗不污染前一結果。

## T 傳輸與相容性

有新增操作時先改 `packages/desktop-protocol/protocol.json`、`openapi.yaml`，同步 Python 允許清單、路由與 host.ts，確認桌面主機是否需補允許清單。維持既有版本協商和八個錯誤碼。先檢查產生檔與副本有無別人的修改。只在協定來源有改動時執行前兩行，無修改時直接跑驗證。

```sh
python packages/desktop-protocol/generate.py
python -c 'from shutil import copyfile; copyfile("packages/desktop-protocol/generated/protocol.rs", "apps/desktop-host/src-tauri/src/protocol.rs")'
python -m pytest -q tests/contract
npm --prefix apps/desktop-ui test -- src/host.cim.test.ts src/host.workbench.test.ts
```

不得單改生成檔、跳過權限或讓 WebView 傳入檔案系統路徑。測舊主機缺少能力、憑證失效與跨 session 存取。

## M 預測和參考比較

本機授權資料夾使用一份 `mask-pairs.json`。根物件含 `schema_version=1` 和 `items` 陣列。每筆需要 `image_id, source_sha256, class_id, width, height, prediction`，另可附 `reference`。兩個遮罩欄位都用 `{file, sha256, version}`。file 只允許授權目錄內的單一普通 PNG 檔名，禁止分隔符、絕對路徑、連結與重複配對。來源雜湊定義沿用原圖載入器，檔案雜湊以原始位元組計。只能將驗證結果和素材 token 傳回 UI。

依任務建立對應測試檔後再執行該行。6.4 與 6.5 兩行都要執行。

```sh
python -m pytest -q tests/unit/test_mask_comparison.py tests/unit/test_domain_validation.py
python -m pytest -q tests/unit/test_mask_pairing.py tests/unit/test_desktop_datasets.py
```

令 P 為預測，G 為參考，TP 為交集面積。FP = P 減 G，FN = G 減 P。IoU = TP / 聯集面積，Dice = 2TP / (P 面積 + G 面積)。空集合依 MC-R003。邊界容差依 acceptance-profile.json，採 max(2 px, 0.002 × 原圖對角長度)，以既有對稱邊界算法比對。缺少參考、空遮罩和無效檔案必須分開。

## V 桌面操作

在本機已安裝 Chrome 且有相鄰 NativeApp 工作樹時，先設定下列環境，沿用至 R。其他環境填入實際來源根目錄及已安裝的瀏覽器通道。

```sh
export SEGVISION_CHROMIUM_CHANNEL=chrome
export NATIVEAPP_V2_ROOT="$PWD/../NativeApp-SegVision-Alignment"
```

```sh
npm --prefix apps/desktop-ui run build
python -m pytest -q tests/desktop-e2e/test_desktop_annotation_loop.py::test_chromium_open_overlay_roi_and_persisted_outcome
python -m pytest -q tests/desktop-e2e
```

最後一項需已設定 NATIVEAPP_V2_ROOT 並可讀取其 integrations/segvision/http_server.py。缺少時記錄未驗證，不設跳過旗標或宣稱 NativeApp 通過。先執行其他可跑項目。新增互動請使用既有測試框架，斷言畫面狀態、請求次數與像素，截圖只作輔助。

## R 整合與正式關卡

- 局部修補旅程。在測試圖框選，依序 2、3、1 切換候選，畫筆與補選交替，保留已鎖區。延伸下緣，在預覽補一段並復原、重做，重開草稿。使用者確認警告並明確儲存後，對比完整預覽 alpha、PNG 前景與來源檔雜湊。輸出限測試目錄，測試 actor 為 scripted_test。
- 資料複核旅程。跨頁找指定待複核項目，定位碎片、保留一個真實缺陷，另建修訂草稿，經動作選單預覽並取消，檢查清理差異，載入本機預測與參考並核對數值。模擬錯誤後仍能重試。舊 Accepted、原圖及待複核記錄無變動。
- 重新執行受影響的 U、P、Q、S、T、M、V，再執行下列檢查。缺依賴或必要測試略過必須列明。

```sh
python -m ruff check .
python -m mypy src/segvision
python -m pytest -q
git diff --check
```

每次 OpenSpec 異動後執行啟動檢查中的兩個 strict 命令。根目錄要求在勾選前執行下列正式驗證，先將 RUN_ID 和 TASK_ID 設成正式控制器所屬的實際值。舊 change 的合約檢查只驗證舊契約。缺少正式對應時按 D4 處理，不建立假檔。

```sh
python -m segvision.acceptance validate-contracts --change build-segvision-v1
python -m segvision.acceptance validate-evidence --evidence "evidence/$RUN_ID/$TASK_ID/evidence.json"
python -m segvision.acceptance validate-state --state evidence/execution-state.json
```

### 效率量測

比較新舊版時固定硬體與資料分層、交錯安排操作順序，至少 100 張代表影像及 30 張獨立 gold。各自報告開圖至下一張可操作的時間、人時完成且複核合格的張數、每張點擊和筆畫、重框率、返工率、錯誤接受與 Boundary F1。列出分母、失敗、超時和待複核，不將合成測試當成人類成績。

v1 正式計時仍由第一次有效鎖框到接受驗證成功，重框不重置。正式驗收依既有 profile，例如筆刷及疊圖 p95 < 100 ms、全樣本至少 90% 在嚴格小於 30 秒內有效接受、錯誤接受率 0、獨立 gold 的 Boundary F1 中位數至少 0.95 且每張至少 0.90。這些是原有門檻，未量測時不可宣稱達標。
