import { useLayoutEffect, useRef } from "react";
import {
  imageToCss,
  type Rect,
  type Viewport,
  type ViewSize,
} from "./coordinates";
import { lockedPixels } from "./edgeSnap";
import { useViewStore } from "./store";

export function BrushAids({ prefix }: { prefix: string }) {
  const edgeSnap = useViewStore((s) => s.edgeSnap);
  const magnifier = useViewStore((s) => s.magnifier);
  return (
    <>
      <button
        type="button"
        className="btn viewer-fit"
        data-testid={prefix + "-snap"}
        aria-pressed={edgeSnap}
        title="在半徑 4 個原圖像素內吸附可見邊緣"
        onClick={() => useViewStore.setState({ edgeSnap: !edgeSnap })}
      >
        邊緣吸附
      </button>
      <button
        type="button"
        className="btn viewer-fit"
        data-testid={prefix + "-loupe"}
        aria-pressed={magnifier}
        onClick={() => useViewStore.setState({ magnifier: !magnifier })}
      >
        放大鏡
      </button>
    </>
  );
}

export function BrushLoupe({
  image,
  x,
  y,
  view,
  size,
  radius,
  crop,
  region,
  lockedForeground,
  lockedBackground,
  erase,
}: {
  image: HTMLImageElement;
  x: number;
  y: number;
  view: Viewport;
  size: ViewSize;
  radius: number;
  crop: Rect | null;
  region?: Rect | null;
  lockedForeground: HTMLImageElement | null;
  lockedBackground: HTMLImageElement | null;
  erase: boolean;
}) {
  const ref = useRef<HTMLCanvasElement>(null);
  const enabled = useViewStore((s) => s.magnifier);
  const snapped = useViewStore((s) => s.edgeSnap);
  const diameter = 2 * radius + 1;
  const centre = imageToCss(x + 0.5, y + 0.5, view);
  useLayoutEffect(() => {
    const ctx = ref.current?.getContext("2d");
    if (!ctx || !enabled) return;
    // Keep the sampled pixel in the centre at the image edge, leaving missing pixels blank.
    ctx.clearRect(0, 0, 132, 132);
    ctx.imageSmoothingEnabled = false;
    const left = Math.max(0, x - 5),
      top = Math.max(0, y - 5);
    const w = Math.min(image.naturalWidth, x + 6) - left,
      h = Math.min(image.naturalHeight, y + 6) - top;
    ctx.drawImage(
      image,
      left,
      top,
      w,
      h,
      (5 + left - x) * 12,
      (5 + top - y) * 12,
      w * 12,
      h * 12,
    );
    const locks = lockedPixels([lockedForeground, lockedBackground]);
    ctx.strokeStyle = erase ? "#ff693d" : "#27d9ff";
    ctx.lineWidth = 2;
    for (let j = -radius; j <= radius; j++)
      for (let i = -radius; i <= radius; i++) {
        if (i * i + j * j > radius * radius) continue;
        const inside = [crop, region].every(
          (r) =>
            !r ||
            (x + i >= r[0] && x + i < r[2] && y + j >= r[1] && y + j < r[3]),
        );
        if (
          inside &&
          !locks.some((lock) => lock[(y + j) * image.naturalWidth + x + i]) &&
          x + i >= 0 &&
          y + j >= 0 &&
          x + i < image.naturalWidth &&
          y + j < image.naturalHeight
        )
          ctx.strokeRect(61 + 12 * i, 61 + 12 * j, 10, 10);
      }
  }, [
    enabled,
    image,
    x,
    y,
    radius,
    crop,
    region,
    erase,
    lockedForeground,
    lockedBackground,
  ]);
  return (
    <>
      <div
        className={erase ? "brush-cursor erase" : "brush-cursor"}
        data-testid="brush-cursor"
        data-x={x}
        data-y={y}
        style={{
          left: centre.x,
          top: centre.y,
          width: diameter * view.zoom,
          height: diameter * view.zoom,
          transform: "translate(-50%,-50%)",
        }}
      />
      {enabled && (
        <div
          className="brush-loupe"
          data-testid="brush-loupe"
          style={{
            left:
              centre.x > size.width / 2 ? 10 : Math.max(0, size.width - 146),
            top:
              centre.y > size.height / 2 ? 10 : Math.max(0, size.height - 166),
          }}
        >
          <canvas ref={ref} width={132} height={132} />
          <div>
            {snapped ? "吸附 " : ""}
            {x}, {y} · {diameter}px
          </div>
        </div>
      )}
    </>
  );
}
