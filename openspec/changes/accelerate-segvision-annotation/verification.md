# Phase 1、2 驗證手冊

## 啟動與基線

先依根目錄 AGENTS 讀指定來源並逐條記錄結果。以下適用本機 macOS，Windows 改用 .venv\Scripts。無全域 openspec 時可用已快取的 `npx --offline --yes @fission-ai/openspec@2.4.1` 替換。每條獨立保存 exit code 與完整輸出。不要因一條非零就停掉無關檢查。

```sh
git status --short --branch
git rev-parse HEAD
export PATH="$PWD/.venv/bin:$PATH" OPENSPEC_TELEMETRY=0
D=openspec/changes/accelerate-segvision-annotation
python -c 'import platform,sys,struct,pathlib;print(sys.executable,sys.version,platform.machine());assert pathlib.Path(sys.prefix).resolve()==pathlib.Path(".venv").resolve() and sys.implementation.name=="cpython" and sys.version_info[:2]==(3,11) and struct.calcsize("P")==8'
openspec validate build-segvision-v1 --strict --no-interactive
openspec status --change build-segvision-v1
python -m segvision.acceptance validate-contracts --change build-segvision-v1
python -m segvision.acceptance validate-state --state evidence/execution-state.json
openspec validate accelerate-segvision-annotation --strict --no-interactive
openspec status --change accelerate-segvision-annotation
python "$D/task.py" --check
python "$D/task.py" --ready
```

撰寫時 Mac 為 arm64 CPython 3.11，不能宣稱是指定 Windows 參考機。舊 change strict 有 22 則長條文警告而非零，舊契約可驗，execution-state.json 不存在。先重測，不修舊規格來消除警告。增量測試先跑新檔或節點，確認有實際案例被收集，再跑下列相關回歸。每個新檔由負責該行的任務建立；若不存在，不能只跑舊測試當作已交付。每組最後補跑該組所有新增檔。共用驗證組不必提前實作後續任務。

## U 介面、可及性與互動

在 UI 目錄加對應 *.test.ts 或 *.test.tsx。使用 App.test.tsx 的 host、snap 與可控延遲回覆，不用截圖代替行為斷言。測有無 SAM、唯讀、組字、焦點、Esc、按鍵重複、晚到回覆及舊工具等價。避免只驗 DOM 有文字。

```sh
npm --prefix apps/desktop-ui test -- src/App.test.tsx src/previewInteractions.test.tsx src/canvas.test.ts src/coordinates.test.ts src/reviewNavigation.test.ts
npm --prefix apps/desktop-ui test
npm --prefix apps/desktop-ui run build
```

## P 幾何、手修與候選

新增 tests/unit/test_local_selection.py、test_local_transaction.py 和 tests/integration/test_local_proposals.py。用固定 RGB、布林遮罩及 FakeBackend ledger。先算獨立預期陣列，不能以被測函式產生期望值。

- 16×12 原圖，工作框 [3,2,12,9)，前景 [5,3,10,9)，套索矩形 [8,7,14,11)。補回應新增 24−4＝20 格，移除只刪 4 格。補回新框 [3,2,14,11)，上左不變。把 (13,10) 改成限制區外或讓 (10,8) 成為受保護背景，測整筆拒絕。四向各另測非零原點和貼原圖邊。
- 每步核對全圖 XOR、原黃框、工作框、鎖、手修保護、點、版本、歷史、計時與模型計數。平滑同時新增及刪除時不可分成兩筆。草稿重開比對可持久化內容，不要求跨程序保留 embedding。
- 灰階左 0 右 255 的直邊測吸附，均勻圖測原筆畫，距離平手驗證排序。局部 SAM 測 0、1、2、3 候選及延遲取消，舊候選和 session 不能被改寫。

```sh
python -m pytest -q tests/unit/test_workbench_repair.py tests/unit/test_edit_undo_manual.py tests/unit/test_multi_region_core.py tests/unit/test_draft_checkpoint.py tests/unit/test_point_refine_contract.py tests/gui/test_gui_points.py tests/integration/test_edit_undo_manual.py
```

## C 中文指令與安全

新增 UI localCommand.test.ts 和 PY tests/unit/test_command_preview.py。解析測試先獨立跑，隨後整合。驗證四向、全形、20px 截成 7、負值、過大、分號、換行、兩句、只選紅衣、儲存全部、未知欄位、組字與 Enter。確認 UI 傳的是動作 ID 與數字，原文不送出。獨立建立面積 29、30、31 及較大主體，門檻 30 只提議 29。洞面積 49、50 及邊緣開口，門檻 50 只填 49。另測並列最大、整張清空、取消、跨保護區、同一動作表單與文字的結果逐像素相同。

```sh
npm --prefix apps/desktop-ui test -- src/editActions.test.ts src/App.test.tsx
python -m pytest -q tests/unit/test_quality_assurance.py tests/unit/test_workbench_repair.py
```

## S 服務、授權及持久化

新增 tests/integration/test_phase12_service.py。沿用臨時目錄、合法測試 grant 和可控制的時鐘。預覽後換圖、換候選、手修、TTL 到期、撤權及跨 session 各測一次。相同 ID 重送只生效一次，ID 相同內容不同拒絕。交易提交前故障不得留下新框或半筆歷史。另測實際草稿落盤失敗時原檔可回讀、保留未存狀態與重試，不能將草稿錯報成 Accepted。

```sh
python -m pytest -q tests/integration/test_desktop_sidecar.py tests/integration/test_desktop_workflow_v11.py tests/integration/test_workbench_wire.py tests/unit/test_draft_store.py
```

## T 桌面協定

按設計 F 同步 packages/desktop-protocol 的 protocol.json、openapi.yaml、PY application/protocol.py、transport/desktop_api/app.py、UI host.ts 與 protocol.ts、apps/desktop-host/src-tauri/src/lib.rs，沿用既有版本協商。先檢查工作樹，來源變動時才執行產生器並同步 Rust 副本。若副本有他人修改，先比對合併，勿直接覆蓋。測有效回應、變造欄位、取消、舊主機缺能力、舊客戶端、跨授權、原生及 CIM 路徑。新增 tests/contract/test_phase12_protocol.py 及 UI host.phase12.test.ts。

```sh
python packages/desktop-protocol/generate.py
diff -u apps/desktop-host/src-tauri/src/protocol.rs packages/desktop-protocol/generated/protocol.rs
python -m pytest -q tests/contract
npm --prefix apps/desktop-ui test -- src/host.cim.test.ts src/host.workbench.test.ts
cargo test --manifest-path apps/desktop-host/src-tauri/Cargo.toml
```

首次 diff 有變動時審閱後同步再重跑，最後應一致。Cargo 缺失記錄未驗，繼續做 Python、React 和瀏覽器旅程。

## D 全量資料集

新增 tests/unit/test_explorer.py 和 UI DatasetExplorer.test.tsx。準備 5000 筆穩定 ID 的合成索引及少量真正 PNG，禁止為單測大量解碼。測 64 筆一頁、最後一頁 8 筆，搜尋末張、全選後排除兩張得 4998、改查詢、跨頁返回、壞圖、撤權、空值與排序平手。比較不同檔案但同 RGB、同面積不同位置、同圖不同類。對 300 張縮圖模擬快速切換，斷言節點／解碼／快取上限及網址回收。用真檔另跑讀取與權限檢查。

```sh
python -m pytest -q tests/unit/test_desktop_datasets.py tests/unit/test_quality_assurance.py tests/unit/test_mask_pairing.py tests/unit/test_mask_comparison.py
npm --prefix apps/desktop-ui test -- src/reviewNavigation.test.ts
```

## B 批次排程與候選

新增 tests/unit/test_batch_queue.py、tests/integration/test_batch_review.py 和 UI BatchPanel.test.tsx。用事件屏障模擬 A 運算、B 待命、前景 F 插隊，期望 A、F、B。另測暫停中完成、取消後晚到、重試只跑失敗項、關閉、過期、暫存滿、同一圖新增草稿。縮小測試容量透過注入，不改生產上限。核對每張的模型、CV 和檔案呼叫次數。批次檢查不調模型，不寫成果，預算不自動接受。

```sh
python -m pytest -q tests/unit/test_runtime_jobs.py tests/integration/test_runtime_stale.py tests/unit/test_cv_executor.py tests/integration/test_cv_bridge.py tests/unit/test_recipe_schema.py tests/unit/test_desktop_application.py
```

## X 匯出

新增 tests/integration/test_batch_export.py。臨時來源包含兩個同名不同目錄的合法配對、草稿、待複核、預算、雜湊錯、孤兒 PNG 與連結。只有兩對可匯出，每對以既有 loader 回讀，PNG 及 sidecar 各自 SHA-256 與來源一致。另測沒有合法配對、來源目的互含、路徑穿越、同名衝突、寫入失敗、驗證失敗、發布前取消與撤權、重複請求。對整棵原目錄作前後雜湊比較，失敗目的地不能出現可載入的半份輸出。

```sh
python -m pytest -q tests/integration/test_commit_review.py tests/unit/test_commit_review.py tests/unit/test_desktop_datasets.py
```

## V 桌面驗收旅程

新增 tests/desktop-e2e/test_phase12_journeys.py，重用 test_desktop_annotation_loop.py、nativeapp_grant_fixture.py 和實際 production build。使用 scripted_test、臨時資料與假模型跑確定性情境。另有合規模型才加真實 CPU 冒煙；缺少權重只阻擋該驗證。設定已存在的瀏覽器和 NativeApp 路徑，缺少時列為未驗，仍執行獨立瀏覽器測試。不把 skipped 當通過。

```sh
export SEGVISION_CHROMIUM_CHANNEL=chrome
export NATIVEAPP_V2_ROOT="$PWD/../NativeApp-SegVision-Alignment"
test -f "$NATIVEAPP_V2_ROOT/integrations/segvision/http_server.py"
npm --prefix apps/desktop-ui run build
python -m pytest -q -rs tests/desktop-e2e
```

- A　框選、比較候選、聚焦、暫看、畫筆與正負點交替，圈選跨框褲腳，先取消再確認，局部 SAM、撤銷重做、重開草稿、手動儲存。核對 alpha、PNG、保護像素及實際工作框。覆蓋設計 A 的三種視窗和高倍率，截圖要含警告狀態。
- B　中文組字後輸入延伸、取消，再改用門檻指令，改選候選令預覽失效，重試正常確認。比較表單結果，驗證拒絕語意指令與重送。
- C　跨頁選取、提交受控預算、前景操作、取消及失敗重試、採用一個草稿、掃描品質、定位、返回、計數更新。確認其他成果位元不變，接受數未增加。
- D　從另一個輸出授權匯出混合資料，先故障再成功。驗證清單、原檔、匯出檔可重讀和原本單張輸出授權未被取代。

## R 最後回歸與證據

四條旅程能做的都做完後，依受影響面補跑各組及新增測試，重跑 U 的完整測試與 build、V 的完整桌面測試、啟動檢查及以下命令。某項受阻不能省略其餘回歸。

```sh
python -m pytest -q -rs
python -m mypy src/segvision
python -m ruff check .
git diff --check
git status --short
```

每項附需求／情境 ID、實際命令、環境、結果、日誌雜湊、未驗證理由。全批重新核對每項受影響檔案的最終雜湊。正式勾選與發行仍依 AGENTS 三項驗證，不改舊驗收圖。若有正式對應，使用控制器核發的 RUN_ID 和 TASK_ID 執行下列檢查，發行前另按根規則驗整批。

```sh
python -m segvision.acceptance validate-contracts --change build-segvision-v1
python -m segvision.acceptance validate-evidence --evidence "evidence/$RUN_ID/$TASK_ID/evidence.json"
python -m segvision.acceptance validate-state --state evidence/execution-state.json
```

效率量測沿用 [原驗證手冊](../improve-segvision-workbench/verification.md) 的真人交錯設計、至少 100 張代表圖和 30 張獨立 gold。記錄合格張／人時、點擊、重框、返工、錯誤接受、邊界品質與 p95。一般圖小於 15 秒、簡單修補至多 3 個主要動作、預載換圖小於 500 ms 為探索目標，另列分母和測量起迄。不得取代 v1 正式門檻或以假模型結果聲稱效率提升。
