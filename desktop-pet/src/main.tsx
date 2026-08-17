import React from "react";
import ReactDOM from "react-dom/client";
import { PetApp } from "./app/PetApp";
import { PreviewMenuWindow } from "./components/PreviewMenuWindow";
import "./styles.css";

// Rust 侧在创建视觉状态菜单窗口时注入该标记（initialization_script），
// 该窗口只渲染纯菜单，不加载宠物主界面。
declare global {
  interface Window {
    __PREVIEW_MENU_WINDOW__?: boolean;
  }
}

const isPreviewMenuWindow = window.__PREVIEW_MENU_WINDOW__ === true;

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    {isPreviewMenuWindow ? (
      <PreviewMenuWindow
        onSelect={(kind) => {
          // 通过 Tauri 事件把选中的视觉状态发给主宠物窗口，然后隐藏自己。
          void import("@tauri-apps/api/event").then(({ emit }) =>
            emit("preview-selected", kind),
          );
          void import("@tauri-apps/api/window").then(({ getCurrentWindow }) =>
            getCurrentWindow().hide(),
          );
        }}
      />
    ) : (
      <PetApp />
    )}
  </React.StrictMode>,
);
