import { describe, expect, it } from "vitest";
import {
  MATRIX_COLUMNS,
  MATRIX_COLUMN_COUNT,
  MATRIX_COLUMN_MAX_CHARS,
  MATRIX_COLUMN_MIN_CHARS,
  MATRIX_GLYPHS,
  matrixColumnClass,
  randomMatrixColumns,
} from "./matrix-rain";

describe("matrix rain decoration", () => {
  it("列数明显多于原 6 列", () => {
    expect(MATRIX_COLUMN_COUNT).toBeGreaterThanOrEqual(12);
    expect(MATRIX_COLUMNS).toHaveLength(MATRIX_COLUMN_COUNT);
  });

  it("每列字符密度更高且长度在约定范围内", () => {
    for (const column of MATRIX_COLUMNS) {
      expect(column.length).toBeGreaterThanOrEqual(MATRIX_COLUMN_MIN_CHARS);
      expect(column.length).toBeLessThanOrEqual(MATRIX_COLUMN_MAX_CHARS);
    }
  });

  it("字符全部来自纯装饰字符集，不含任何 Worker 任务文本", () => {
    for (const column of MATRIX_COLUMNS) {
      for (const char of column) {
        expect(MATRIX_GLYPHS).toContain(char);
      }
    }
    const all = MATRIX_COLUMNS.join("");
    expect(all.toLowerCase()).not.toMatch(/worker|task|deepseek|api/);
  });

  it("列 class 稳定且带序号", () => {
    expect(matrixColumnClass(0)).toBe("matrix-column matrix-column-1");
    expect(matrixColumnClass(11)).toBe("matrix-column matrix-column-12");
  });

  it("列内容确定性生成（多次读取一致）", () => {
    expect(MATRIX_COLUMNS).toEqual([...MATRIX_COLUMNS]);
  });

  it("闪烁重采样保持每列长度不变且字符来自装饰字符集", () => {
    const next = randomMatrixColumns();
    expect(next).toHaveLength(MATRIX_COLUMNS.length);
    for (let index = 0; index < MATRIX_COLUMNS.length; index += 1) {
      expect(next[index].length).toBe(MATRIX_COLUMNS[index].length);
      for (const char of next[index]) {
        expect(MATRIX_GLYPHS).toContain(char);
      }
    }
  });
});
