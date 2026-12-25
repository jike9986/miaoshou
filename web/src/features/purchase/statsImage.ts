// features/purchase —— 把统计文本画成白底图片，点「复制」直接进剪贴板（2026-12-26）
//
// 负责人：给厂家发的是图片，不是文字。所以「复制」= 生成图片并写进剪贴板，
// 版式照他给的样例：白底黑字、款号一行、颜色尺码逐行、最后合计+货代id。

export interface ImageLine {
  text: string;
  /** 字号（px），默认 20 */
  size?: number;
  bold?: boolean;
  muted?: boolean;
  /** 这一行前面额外留白（px） */
  gapBefore?: number;
}

const FONT_FAMILY =
  '"Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI", sans-serif';

let measureCtx: CanvasRenderingContext2D | null = null;

/** 量文字宽度（px）——输入框自适应宽度也用它 */
export function measureTextWidth(text: string, size: number, bold = false): number {
  if (typeof document === "undefined") return text.length * size * 0.7;
  if (!measureCtx) measureCtx = document.createElement("canvas").getContext("2d");
  if (!measureCtx) return text.length * size * 0.7;
  measureCtx.font = `${bold ? "600 " : ""}${size}px ${FONT_FAMILY}`;
  return measureCtx.measureText(text).width;
}

export async function renderTextImage(lines: ImageLine[]): Promise<Blob> {
  const padding = 32;
  const dpr = 2;
  const prepared = lines.map((line) => {
    const size = line.size ?? 20;
    return {
      ...line,
      size,
      width: measureTextWidth(line.text, size, Boolean(line.bold)),
      lineHeight: Math.round(size * 1.7),
    };
  });
  const contentWidth = Math.max(120, ...prepared.map((line) => line.width));
  const contentHeight = prepared.reduce(
    (sum, line) => sum + line.lineHeight + (line.gapBefore ?? 0), 0);
  const width = Math.ceil(contentWidth + padding * 2);
  const height = Math.ceil(contentHeight + padding * 2);

  const canvas = document.createElement("canvas");
  canvas.width = width * dpr;
  canvas.height = height * dpr;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("canvas not available");
  ctx.scale(dpr, dpr);
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, width, height);
  ctx.textBaseline = "top";

  let y = padding;
  for (const line of prepared) {
    y += line.gapBefore ?? 0;
    ctx.font = `${line.bold ? "600 " : ""}${line.size}px ${FONT_FAMILY}`;
    ctx.fillStyle = line.muted ? "#6b7280" : "#111827";
    ctx.fillText(line.text, padding, y);
    y += line.lineHeight;
  }

  return await new Promise<Blob>((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) resolve(blob);
      else reject(new Error("toBlob failed"));
    }, "image/png");
  });
}

export async function copyImageToClipboard(blob: Blob): Promise<void> {
  await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
}
