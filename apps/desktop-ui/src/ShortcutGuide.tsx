import { useEffect, useRef } from "react";

export function ShortcutGuide({ close, handoff }: { close: () => void; handoff?: boolean }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = ref.current!;
    node.showModal();
    return () => node.close();
  }, []);
  return (
    <dialog
      className="shortcut-guide"
      aria-label="快捷鍵說明"
      ref={ref}
      onCancel={(e) => {
        e.preventDefault();
        close();
      }}
    >
      <header>
        畫布快捷鍵{" "}
        <button type="button" className="btn viewer-fit" onClick={close}>
          關閉說明
        </button>
      </header>
      <dl>
        {[
          ["Shift + Z", "進出專注模式"],
          ["Shift + 9", "聚焦物件／回復視角"],
          ["按住 V", "暫看原圖"],
          ["0 ／ 9", "適合視窗／縮放至黃框"],
          ["O", "切換遮罩"],
          ["H ／ Alt + 拖曳", "平移"],
          ["1、2、3", "選擇遮罩候選"],
          ["B ／ E", "畫筆／擦除"],
          ["[ ／ ] ／ F", "收縮／擴張／補洞"],
          ["X", "擴大黃框並重算"],
          ["Z", "復原"],
          ["⌘ 或 Ctrl + K", "本機動作"],
          ...(handoff ? [] : [["空白 ／ Enter", "儲存／儲存並下一張"]]),
          ["Esc", "取消當前手勢或退出最上層"],
          ["?", "鍵盤說明"],
        ].map(([key, label]) => (
          <div key={key}>
            <dt>
              <kbd>{key}</kbd>
            </dt>
            <dd>{label}</dd>
          </div>
        ))}
      </dl>
    </dialog>
  );
}
