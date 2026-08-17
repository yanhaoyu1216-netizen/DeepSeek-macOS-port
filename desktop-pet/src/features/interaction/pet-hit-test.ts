/**
 * 角色主体命中检测：只有右键落在鲸鱼娘不透明像素上才允许打开视觉切换菜单。
 * 透明画布空白、悬停气泡、锁定态以及解码失败一律不触发（fail-closed）。
 */

export const HIT_ALPHA_THRESHOLD = 8;

export interface Size {
  width: number;
  height: number;
}

export interface AlphaMask {
  /** RGBA 像素数据（alpha 位于每像素第 4 字节）。 */
  mask: Uint8ClampedArray;
  width: number;
  height: number;
}

/** 元素坐标 -> 源图像素坐标；越界或非法输入返回 null。 */
export function imageOffsetToSource(
  offsetX: number,
  offsetY: number,
  element: Size,
  source: Size,
): { x: number; y: number } | null {
  if (
    !Number.isFinite(offsetX) ||
    !Number.isFinite(offsetY) ||
    element.width <= 0 ||
    element.height <= 0 ||
    source.width <= 0 ||
    source.height <= 0
  ) {
    return null;
  }
  const x = Math.floor((offsetX / element.width) * source.width);
  const y = Math.floor((offsetY / element.height) * source.height);
  if (x < 0 || y < 0 || x >= source.width || y >= source.height) {
    return null;
  }
  return { x, y };
}

/** 取掩码中某像素的 alpha；越界按透明处理。 */
export function alphaAt(
  mask: Uint8ClampedArray,
  width: number,
  x: number,
  y: number,
): number {
  const index = (y * width + x) * 4 + 3;
  if (index < 0 || index >= mask.length) {
    return 0;
  }
  return mask[index];
}

export function isCharacterBodyPixel(
  mask: AlphaMask,
  element: Size,
  offsetX: number,
  offsetY: number,
  threshold = HIT_ALPHA_THRESHOLD,
): boolean {
  const point = imageOffsetToSource(offsetX, offsetY, element, mask);
  if (point === null) {
    return false;
  }
  return alphaAt(mask.mask, mask.width, point.x, point.y) > threshold;
}

export interface OpenMenuDecision {
  locked: boolean;
  mask: AlphaMask | null;
  element: Size;
  offsetX: number;
  offsetY: number;
}

/** 锁定、掩码缺失或透明像素 -> false，绝不整窗误开菜单。 */
export function shouldOpenVisualMenu(decision: OpenMenuDecision): boolean {
  if (decision.locked || decision.mask === null) {
    return false;
  }
  return isCharacterBodyPixel(
    decision.mask,
    decision.element,
    decision.offsetX,
    decision.offsetY,
  );
}

const alphaCache = new Map<string, Promise<AlphaMask | null>>();

function decodeImage(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () =>
      reject(new Error(`failed to decode character image: ${src}`));
    image.src = src;
  });
}

/**
 * 把当前角色图片解码成半分辨率 alpha 掩码并缓存。
 * 非 DOM 环境或解码失败返回 null，调用方按“不开菜单”处理。
 */
export function loadCharacterAlpha(src: string): Promise<AlphaMask | null> {
  if (typeof document === "undefined") {
    return Promise.resolve(null);
  }
  let pending = alphaCache.get(src);
  if (!pending) {
    pending = decodeImage(src)
      .then((image) => {
        const maskWidth = Math.max(1, Math.round(image.naturalWidth / 2));
        const maskHeight = Math.max(1, Math.round(image.naturalHeight / 2));
        const canvas = document.createElement("canvas");
        canvas.width = maskWidth;
        canvas.height = maskHeight;
        const context = canvas.getContext("2d", {
          willReadFrequently: true,
        });
        if (!context) {
          return null;
        }
        context.drawImage(image, 0, 0, maskWidth, maskHeight);
        return {
          mask: context.getImageData(0, 0, maskWidth, maskHeight).data,
          width: maskWidth,
          height: maskHeight,
        };
      })
      .catch(() => null);
    alphaCache.set(src, pending);
  }
  return pending;
}
