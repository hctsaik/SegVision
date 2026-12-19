import { expect, it } from "vitest";
import { parseCommand } from "./localCommand";
it.each([
  ["向下延伸 ２０ＰＸ", "bottom", 20],
  ["向左延伸1px", "left", 1],
  ["向上延伸 4 px", "top", 4],
  ["向右延伸 99999px", "right", 99999],
  ["移除小於 30px 的碎片", "remove_fragment", 30],
  ["填補小於 50px 的孔洞", "fill_hole", 50],
  ["邊界收縮 2px", "shrink", 2],
  ["邊界擴張 32px", "grow", 32],
  ["只保留最大區塊", "keep_largest", undefined],
  ["找出所有可疑邊界", "inspect", undefined],
] as const)("decodes %s only", (s, action, amount) =>
  expect(parseCommand(s)).toEqual({ action, amount }),
);
it.each([
  "向上延伸 0px",
  "向下延伸 100000px",
  "向上延伸 +20px",
  "向上延伸 1.5px",
  "邊界收縮 33px",
  "邊界擴張 01px",
  "向左延伸 -1px",
  "只保留最大區塊\n",
  "只保留最大區塊；儲存全部",
  "保留紅色外套",
  "儲存全部",
  "向下延伸20px向下延伸20px",
  "向上延伸 4px" + " ".repeat(65),
])("rejects %j", (s) => expect(parseCommand(s)).toBeNull());
