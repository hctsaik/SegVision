import { EDIT_CROP_EDGES, type EditCropEdge, type Rect, type ViewSize } from "./coordinates";

export const actionNames = {
  left: "向左延伸",
  top: "向上延伸",
  right: "向右延伸",
  bottom: "向下延伸",
  focus: "聚焦目前問題",
  remove_fragment: "預覽移除碎片",
  fill_hole: "預覽填補孔洞",
  lock: "鎖定區塊",
} as const;
export type Action = keyof typeof actionNames;
export function findActions(search: string) {
  return (Object.keys(actionNames) as Action[]).filter((id) => actionNames[id].includes(search.trim()));
}
export function isEdge(id: Action): id is EditCropEdge {
  return EDIT_CROP_EDGES.some((edge) => edge === id);
}
export function extensionPlan(
  edge: EditCropEdge,
  raw: string,
  crop: readonly number[] | null | undefined,
  size: ViewSize | null,
) {
  const index = EDIT_CROP_EDGES.indexOf(edge);
  if (index < 0 || !crop || crop.length !== 4 || !size) return { reason: "請先選取可延伸的遮罩。" };
  if (!/^[0-9]+$/.test(raw) || !Number.isSafeInteger(Number(raw)) || Number(raw) < 1)
    return { reason: "請輸入正整數像素。" };
  const available = Math.abs([0, 0, size.width, size.height][index] - crop[index]);
  if (!available) return { reason: "這一邊已到達影像邊界。" };
  const delta = Math.min(available, Number(raw));
  const coordinate = crop[index] + (index < 2 ? -delta : delta);
  const rect = [...crop] as Rect;
  rect[index] = coordinate;
  return { delta, coordinate, rect };
}
