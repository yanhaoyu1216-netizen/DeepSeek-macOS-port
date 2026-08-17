/**
 * 前端设置视图（真源在 Rust 壳层；此处只做防御性解析与纯几何计算）。
 */

export const SETTINGS_VERSION = 1;
export const WINDOW_WIDTH = 240;
export const WINDOW_HEIGHT = 240;
export const DEFAULT_MARGIN = 24;

export interface SavedPosition {
  x: number;
  y: number;
  monitor?: string;
  scaleFactor: number;
}

export interface AppSettings {
  version: number;
  locked: boolean;
  visible: boolean;
  position?: SavedPosition;
}

export const DEFAULT_SETTINGS: AppSettings = {
  version: SETTINGS_VERSION,
  locked: false,
  visible: true,
};

export interface LogicalRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** 防御性解析：任何非法字段都回退默认值，不让坏数据进入 UI。 */
export function sanitizeSettings(raw: unknown): AppSettings {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    return { ...DEFAULT_SETTINGS };
  }
  const value = raw as Record<string, unknown>;
  if (value.version !== SETTINGS_VERSION) {
    return { ...DEFAULT_SETTINGS };
  }
  const locked = value.locked === true;
  const visible = value.visible !== false;
  const position = sanitizePosition(value.position);
  return {
    version: SETTINGS_VERSION,
    locked,
    visible,
    ...(position === null ? {} : { position }),
  };
}

function sanitizePosition(raw: unknown): SavedPosition | null {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    return null;
  }
  const value = raw as Record<string, unknown>;
  if (
    typeof value.x !== "number" ||
    !Number.isFinite(value.x) ||
    typeof value.y !== "number" ||
    !Number.isFinite(value.y)
  ) {
    return null;
  }
  const scaleFactor =
    typeof value.scaleFactor === "number" &&
    Number.isFinite(value.scaleFactor) &&
    value.scaleFactor > 0
      ? value.scaleFactor
      : 1;
  const position: SavedPosition = { x: value.x, y: value.y, scaleFactor };
  if (typeof value.monitor === "string") {
    position.monitor = value.monitor;
  }
  return position;
}

/** 主屏右下方默认位置，任务栏上方留出边距。 */
export function defaultPosition(
  area: LogicalRect,
  margin = DEFAULT_MARGIN,
): { x: number; y: number } {
  return {
    x: Math.max(area.x, area.x + area.width - WINDOW_WIDTH - margin),
    y: Math.max(area.y, area.y + area.height - WINDOW_HEIGHT - margin),
  };
}

export interface ClampPosition {
  x: number;
  y: number;
  adjusted: boolean;
}

/** 与 core/settings.rs 一致的夹取规则。 */
export function clampPosition(
  x: number,
  y: number,
  area: LogicalRect,
  margin = DEFAULT_MARGIN,
): ClampPosition {
  const maxX = Math.max(
    area.x,
    area.x + area.width - WINDOW_WIDTH - margin,
  );
  const maxY = Math.max(
    area.y,
    area.y + area.height - WINDOW_HEIGHT - margin,
  );
  const clampedX = Math.min(Math.max(x, area.x), maxX);
  const clampedY = Math.min(Math.max(y, area.y), maxY);
  return {
    x: clampedX,
    y: clampedY,
    adjusted: Math.abs(clampedX - x) > 0.5 || Math.abs(clampedY - y) > 0.5,
  };
}
