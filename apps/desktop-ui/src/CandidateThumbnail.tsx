import { useEffect, useRef, useState } from "react";
import { extent, fullMask, paintPixels } from "./previewPixels";
import type { Rect } from "./coordinates";

async function decode(url: string) {
  const image = new Image();
  if (url.startsWith("http")) image.crossOrigin = "anonymous";
  image.src = url;
  if (!image.complete || !image.naturalWidth) await image.decode();
  return image;
}

export type CandidateView = {
  binary: boolean;
  source: string | null;
  crop: Rect | null;
  foreground: string | null;
  background: string | null;
};

/** The caller leases all URLs, so the thumbnail must neither revoke nor retain them. */
export function CandidateThumbnail({
  mask,
  view,
}: {
  mask: string;
  view: CandidateView;
}) {
  const ref = useRef<HTMLCanvasElement>(null);
  const [failed, setFailed] = useState(false);
  const { binary, source, crop, foreground, background } = view;
  const box = crop?.join(",");
  useEffect(() => {
    const canvas = ref.current;
    if (!canvas || !source || binary) return;
    let current = true;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    Promise.all([
      decode(source),
      decode(mask),
      foreground ? decode(foreground) : null,
      background ? decode(background) : null,
    ])
      .then(([image, selected, fg, bg]) => {
        if (!current) return;
        const w = image.naturalWidth,
          h = image.naturalHeight;
        const pixels = fullMask(selected, w, h, crop, fg, bg);
        const { bounds } = extent(pixels, w);
        if (!bounds) return;
        const [x, y, r, b] = bounds;
        const scale = Math.min(canvas.width / (r - x), canvas.height / (b - y));
        const width = (r - x) * scale,
          height = (b - y) * scale;
        const alpha = paintPixels(pixels, w, h, [[255, 255, 255, 255]]);
        ctx.save();
        ctx.imageSmoothingEnabled = false;
        for (const layer of [image, alpha]) {
          ctx.drawImage(
            layer,
            x,
            y,
            r - x,
            b - y,
            (canvas.width - width) / 2,
            (canvas.height - height) / 2,
            width,
            height,
          );
          ctx.globalCompositeOperation = "destination-in";
        }
        ctx.restore();
      })
      .catch(() => {
        if (current) setFailed(true);
      });
    return () => {
      current = false;
    };
  }, [source, mask, box, foreground, background, binary]);
  if (binary || !source || failed)
    return (
      <img
        className="candidate-thumb"
        src={mask}
        alt=""
        title={failed ? "原色預覽不可用，顯示二值圖" : "二值圖"}
      />
    );
  return (
    <canvas
      width={240}
      height={176}
      ref={ref}
      className="candidate-thumb original"
      aria-hidden="true"
    />
  );
}
