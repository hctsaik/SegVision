import { actionNames, isEdge } from "./editActions";
import type { EditCropEdge } from "./coordinates";

export type PixelAction =
  | "remove_fragment"
  | "fill_hole"
  | "grow"
  | "shrink"
  | "keep_largest";
export type Command = {
  action: EditCropEdge | PixelAction | "inspect";
  amount?: number;
};
export const templates: Record<Command["action"], string> = {
  top: actionNames.top + " Npx",
  bottom: actionNames.bottom + " Npx",
  left: actionNames.left + " Npx",
  right: actionNames.right + " Npx",
  remove_fragment: "移除小於 Npx 的碎片",
  fill_hole: "填補小於 Npx 的孔洞",
  grow: "邊界擴張 Npx",
  shrink: "邊界收縮 Npx",
  keep_largest: "只保留最大區塊",
  inspect: "找出所有可疑邊界",
};
export function parseCommand(raw: string): Command | null {
  if (raw.length > 64 || /[\n\r;\u2028\u2029]/.test(raw)) return null;
  const s = raw.normalize("NFKC").trim();
  for (const action of Object.keys(templates) as Command["action"][]) {
    const pattern = templates[action]
      .replace(/ /g, " *")
      .replace("Npx", "([1-9][0-9]{0,7}) *px");
    const match = new RegExp("^" + pattern + "$", "i").exec(s);
    if (!match) continue;
    if (!match[1]) return { action };
    const amount = Number(match[1]);
    const max =
      action === "grow" || action === "shrink"
        ? 32
        : isEdge(action as Parameters<typeof isEdge>[0])
          ? 99999
          : 99999999;
    return amount <= max ? { action, amount } : null;
  }
  return null;
}
