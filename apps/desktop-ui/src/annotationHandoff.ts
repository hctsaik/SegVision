import type { AnnotationHandoffTask } from "./host";

export function isNativeAppParent(event: MessageEvent): boolean {
  return event.source === window.parent && (event.origin === "null" || event.origin === "file://");
}

export function hasNativeAppParent(): boolean {
  const host = window as Window & { NATIVEAPP_LOCAL_API?: string; cimHost?: { chooseFile?: unknown } };
  return window.parent !== window && host.NATIVEAPP_LOCAL_API === "" && typeof host.cimHost?.chooseFile === "function";
}

export function annotationHandoffTask(message: Record<string, unknown>): AnnotationHandoffTask | null {
  const { taskId, name, image, annotation } = message;
  if (
    typeof taskId !== "string" || !/^[0-9a-f]{32}$/.test(taskId)
    || typeof name !== "string" || !/^[^\\/\u0000-\u001f]{1,255}$/.test(name)
    || !(image instanceof Blob) || !["image/png", "image/jpeg"].includes(image.type)
    || image.size === 0 || image.size > 32 * 1024 * 1024
    || !annotation || typeof annotation !== "object" || Array.isArray(annotation)
  ) return null;
  return { taskId, name, image, ...(message.originApp === "cv-image-viewer" ? { originApp: message.originApp } : {}), annotation: annotation as Record<string, unknown> };
}

// Only an explicit Viewer rectangle is a prompt. Never replace imported manual masks.
export function viewerPrompt(task: AnnotationHandoffTask): number[] | null {
  if (task.originApp !== "cv-image-viewer") return null;
  const { imageWidth, imageHeight, shapes } = task.annotation;
  if (typeof imageWidth !== "number" || typeof imageHeight !== "number" ||
      !Number.isSafeInteger(imageWidth) || !Number.isSafeInteger(imageHeight) ||
      !Array.isArray(shapes) || shapes.length !== 1 || shapes[0]?.shape_type !== "rectangle") return null;
  const pts = shapes[0].points;
  if (!Array.isArray(pts) || pts.length !== 2 ||
      !pts.every(p => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite))) return null;
  const [[x0,y0],[x1,y1]] = pts;
  return x0 >= 0 && y0 >= 0 && x1 <= imageWidth && y1 <= imageHeight && x1 > x0 && y1 > y0
    ? [x0,y0,x1,y1] : null;
}
