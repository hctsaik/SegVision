import { useEffect, useRef, useState } from "react";
import type { Rect, ViewSize } from "./coordinates";
import type { HostClient } from "./host";
import { fullMask, paintPixels } from "./previewPixels";

type Point = [number, number];
export function polygonPoint(
  x: number,
  y: number,
  frame: Rect,
  size: ViewSize,
): Point | null {
  if (
    x < 0 ||
    y < 0 ||
    x > size.width ||
    y > size.height ||
    !size.width ||
    !size.height
  )
    return null;
  return [
    Math.round(frame[0] + (x / size.width) * (frame[2] - frame[0])),
    Math.round(frame[1] + (y / size.height) * (frame[3] - frame[1])),
  ];
}

export function useToken(client: HostClient, token?: string | null) {
  const [asset, setAsset] = useState<{ token: string; url: string } | null>(
    null,
  );
  useEffect(() => {
    if (!token) return;
    let live = true,
      release = () => {};
    client
      .loadAsset(token)
      .then(({ url, revoke }) => {
        release = () => {
          if (revoke) URL.revokeObjectURL(url);
        };
        if (!live) release();
        else setAsset({ token, url });
      })
      .catch(() => {
        if (live) setAsset({ token, url: "" });
      });
    return () => {
      live = false;
      release();
    };
  }, [client, token]);
  return asset && asset.token === token ? asset.url : null;
}

type CanvasProps = {
  initialFull?: boolean;
  foreground?: string | null;
  background?: string | null;
  client: HostClient;
  imageUrl: string | null;
  maskUrl: string | null;
  size: ViewSize;
  crop: Rect;
  clip: Rect | null;
  add?: string;
  remove?: string;
  points: Point[];
  draw: boolean;
  onDraw: (p: Point[]) => void;
  onReady: (ready: boolean) => void;
  onError: (s: string) => void;
};

export function LassoOverlay({
  initialFull,
  foreground,
  background,
  client,
  imageUrl,
  maskUrl,
  size,
  crop,
  clip,
  add,
  remove,
  points,
  draw,
  onDraw,
  onReady,
  onError,
}: CanvasProps) {
  const addUrl = useToken(client, add),
    removeUrl = useToken(client, remove);
  const base = useRef<HTMLCanvasElement>(null);
  const gesture = useRef<Point[] | null>(null);
  const [track, setTrack] = useState<Point[] | null>(null);
  const [full, setFull] = useState(!!initialFull);
  useEffect(() => {
    if (initialFull) setFull(true);
  }, [initialFull]);
  const { width: w, height: h } = size;
  const pad = Math.ceil(Math.max(crop[2] - crop[0], crop[3] - crop[1]) * 0.3);
  const frame: Rect = full
    ? [0, 0, w, h]
    : [
        Math.max(0, crop[0] - pad),
        Math.max(0, crop[1] - pad),
        Math.min(w, crop[2] + pad),
        Math.min(h, crop[3] + pad),
      ];
  const [x, y, r, b] = frame;
  useEffect(() => {
    let stop = false;
    onReady(false);
    const canvas = base.current;
    if (!canvas || !imageUrl) return;
    if (addUrl === "" || removeUrl === "") {
      onError("載入差異失敗，請重新預覽。");
      return;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0, 0, w, h);
    const urls = [imageUrl, maskUrl, addUrl, removeUrl, foreground, background];
    Promise.all(
      urls.map(async (url) => {
        if (!url) return null;
        const img = new Image();
        img.src = url;
        await img.decode();
        return img;
      }),
    )
      .then((images) => {
        if (stop) return;
        ctx.drawImage(images[0]!, 0, 0, w, h);
        const colors = [
          [241, 35, 143, 83],
          [0, 215, 126, 228],
          [255, 69, 32, 240],
        ];
        images.slice(1, 4).forEach((img, i) => {
          if (img)
            ctx.drawImage(
              paintPixels(
                fullMask(
                  img,
                  w,
                  h,
                  crop,
                  i === 0 ? images[4] : null,
                  i === 0 ? images[5] : null,
                ),
                w,
                h,
                [colors[i]],
              ),
              0,
              0,
            );
        });
        onReady((!add || !!addUrl) && (!remove || !!removeUrl));
      })
      .catch(() => {
        if (!stop) onError("素材讀取失敗，請重新開啟。");
      });
    return () => {
      stop = true;
    };
  }, [
    imageUrl,
    maskUrl,
    foreground,
    background,
    w,
    h,
    crop,
    add,
    remove,
    addUrl,
    removeUrl,
    onReady,
    onError,
  ]);
  function stop() {
    gesture.current = null;
    setTrack(null);
  }
  function point(e: React.PointerEvent<SVGSVGElement>) {
    const box = e.currentTarget.getBoundingClientRect();
    return polygonPoint(e.clientX - box.left, e.clientY - box.top, frame, box);
  }
  useEffect(() => {
    function cancel(e: KeyboardEvent) {
      if (e.key === "Escape" && gesture.current) {
        e.preventDefault();
        e.stopImmediatePropagation();
        stop();
      }
    }
    window.addEventListener("keydown", cancel, true);
    window.addEventListener("blur", stop);
    return () => {
      window.removeEventListener("keydown", cancel, true);
      window.removeEventListener("blur", stop);
    };
  }, []);
  const outline = (a: Rect, color: string) => (
    <rect
      x={a[0]}
      y={a[1]}
      width={a[2] - a[0]}
      height={a[3] - a[1]}
      stroke={color}
      strokeDasharray="5 4"
      strokeWidth="1.5"
      vectorEffect="non-scaling-stroke"
      fill="none"
    />
  );
  return (
    <div className="lasso-stage">
      <div className="lasso-viewport">
        <div
          style={{
            width: "min(100%, calc((75vh - 96px) * " + (r - x) / (b - y) + "))",
            aspectRatio: (r - x) / (b - y),
            overflow: "hidden",
            position: "relative",
          }}
        >
          <canvas
            ref={base}
            width={w}
            height={h}
            style={{
              position: "absolute",
              width: (w / (r - x)) * 100 + "%",
              left: (-x / (r - x)) * 100 + "%",
              top: (-y / (b - y)) * 100 + "%",
              imageRendering: "pixelated",
            }}
          />
          <svg
            data-testid="lasso-surface"
            aria-label="原圖套索範圍"
            style={{
              position: "absolute",
              inset: 0,
              touchAction: "none",
              cursor: draw ? "crosshair" : "default",
            }}
            width="100%"
            height="100%"
            viewBox={frame
              .slice(0, 2)
              .concat([r - x, b - y])
              .join(" ")}
            preserveAspectRatio="none"
            onPointerDown={(e) => {
              if (!draw || e.button !== 0 || gesture.current) return;
              const p = point(e);
              if (!p) return;
              e.currentTarget.setPointerCapture(e.pointerId);
              gesture.current = [p];
              setTrack([p]);
              onDraw([]);
            }}
            onPointerMove={(e) => {
              const g = gesture.current;
              if (!g) return;
              const p = point(e),
                last = g[g.length - 1];
              if (!p || g.length >= 2048) {
                stop();
                onError("超出可圈選範圍，請重新圈選。");
                return;
              }
              if (p[0] !== last[0] || p[1] !== last[1]) {
                g.push(p);
                setTrack([...g]);
              }
            }}
            onPointerUp={(e) => {
              const g = gesture.current;
              if (!g) return;
              stop();
              if (!point(e) || g.length < 3) {
                onError("請拖曳圈選至少三個不同的點。");
                return;
              }
              onDraw(g);
            }}
            onPointerCancel={stop}
            onLostPointerCapture={stop}
          >
            {outline(crop, "#3caaff")}
            {clip && outline(clip, "#19c875")}
            <polygon
              points={(track ?? points).map((p) => p.join(",")).join(" ")}
              fill="rgba(51,133,252,.12)"
              vectorEffect="non-scaling-stroke"
              strokeWidth="2"
              stroke="#0acaff"
            />
          </svg>
        </div>
      </div>
      <footer>
        <button className="btn" onClick={() => setFull(!full)}>
          {full ? "聚焦工作框" : "查看全圖"}
        </button>
        　粉紅 現有遮罩　<b style={{ color: "#05764c" }}>綠色 補回</b>　
        <b style={{ color: "#c6351b" }}>橘紅 移除</b>
      </footer>
    </div>
  );
}
