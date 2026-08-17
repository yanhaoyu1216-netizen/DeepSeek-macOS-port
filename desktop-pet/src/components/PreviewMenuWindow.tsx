import {
  type VisualPreviewKind,
  visualPreviewLabel,
} from "../features/interaction/use-visual-preview";

interface PreviewMenuWindowProps {
  onSelect: (kind: VisualPreviewKind) => void;
}

/**
 * 系统级视觉状态菜单窗口视图（独立置顶小窗口，由 Rust 侧创建）。
 * 窗口失焦时由 Rust 自动关闭；点击菜单项后回调选中值并关闭。
 */
export function PreviewMenuWindow({ onSelect }: PreviewMenuWindowProps) {
  return (
    <div className="preview-menu preview-menu-window" role="menu" aria-label="切换视觉状态">
      <p>视觉状态（10 秒）</p>
      <button type="button" role="menuitem" onClick={() => onSelect("working")}>
        {visualPreviewLabel("working")}
      </button>
      <button type="button" role="menuitem" onClick={() => onSelect("resting")}>
        {visualPreviewLabel("resting")}
      </button>
      <button type="button" role="menuitem" onClick={() => onSelect("disconnected")}>
        {visualPreviewLabel("disconnected")}
      </button>
    </div>
  );
}
