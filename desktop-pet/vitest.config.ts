import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  test: {
    environment: "node",
    include: ["src/**/*.test.{ts,tsx}"],
    restoreMocks: true,
    // 让 `?raw` 导入返回真实 CSS 源码，供样式回归测试读取。
    css: true,
  },
});
