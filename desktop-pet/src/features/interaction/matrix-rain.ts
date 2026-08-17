/**
 * 工作态矩阵雨：纯装饰字符，确定性生成，不读取、不展示任何 Worker 任务输出。
 */

export const MATRIX_GLYPHS = "01<>[]{}_+=*#$%&@";
export const MATRIX_COLUMN_COUNT = 12;
export const MATRIX_COLUMN_MIN_CHARS = 34;
export const MATRIX_COLUMN_MAX_CHARS = 42;

/** 固定种子伪随机数（mulberry32），保证每次构建内容一致。 */
function mulberry32(seed: number): () => number {
  let value = seed >>> 0;
  return () => {
    value = (value + 0x6d2b79f5) >>> 0;
    let t = value;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function randomColumn(seed: number): string {
  const random = mulberry32(seed);
  const length =
    MATRIX_COLUMN_MIN_CHARS +
    Math.floor(
      random() * (MATRIX_COLUMN_MAX_CHARS - MATRIX_COLUMN_MIN_CHARS + 1),
    );
  let text = "";
  for (let index = 0; index < length; index += 1) {
    text += MATRIX_GLYPHS[Math.floor(random() * MATRIX_GLYPHS.length)];
  }
  return text;
}

/** 固定列内容：与 Worker 状态、任务名完全无关。 */
export const MATRIX_COLUMNS: readonly string[] = Array.from(
  { length: MATRIX_COLUMN_COUNT },
  (_, index) => randomColumn(index + 1),
);

/** 矩阵雨字符跳动节奏（毫秒）：仅装饰，不影响任何状态逻辑。 */
export const MATRIX_FLICKER_MS = 160;

/**
 * 生成一版全新的随机列内容（时间种子），供矩阵雨持续闪烁使用。
 * 与 MATRIX_COLUMNS 的固定初始内容互不影响；字符集不变，
 * 且每列长度与初始列保持一致（只有字符在跳，列形状不动）。
 */
export function randomMatrixColumns(): string[] {
  const seed = (Date.now() ^ Math.floor(Math.random() * 0xffffffff)) >>> 0;
  const random = mulberry32(seed);
  return MATRIX_COLUMNS.map((column) => {
    let text = "";
    for (let index = 0; index < column.length; index += 1) {
      text += MATRIX_GLYPHS[Math.floor(random() * MATRIX_GLYPHS.length)];
    }
    return text;
  });
}

export function matrixColumnClass(index: number): string {
  return `matrix-column matrix-column-${index + 1}`;
}
