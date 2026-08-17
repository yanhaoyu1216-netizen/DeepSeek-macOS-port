import { useState } from "react";
import { PetCanvas } from "../components/PetCanvas";
import { HoverBubble } from "../components/HoverBubble";
import { LockButton } from "../components/LockButton";
import { usePetGestures } from "../features/interaction/use-pet-gestures";
import { usePreviewMenu } from "../features/interaction/use-preview-menu";
import {
  useVisualPreview,
  visualPreviewLabel,
} from "../features/interaction/use-visual-preview";
import { useAppSettings } from "../features/settings/use-app-settings";
import { useWorkerStatus } from "../features/worker-status/use-worker-status";
import { TaskTimerBar } from "../features/task-timer/TaskTimerBar";
import { useTaskTimer } from "../features/task-timer/use-task-timer";

/**
 * 桌面宠物主界面：
 * - 悬停气泡只显示真实状态/清洗后任务名/真实运行时长；
 * - 双击检查并按需打开 Monitor，长按/移动触发原生拖动，锁定时全部禁用；
 * - 锁定键悬停显示，锁定后是唯一可交互元素。
 */
export function PetApp() {
  const state = useWorkerStatus();
  const { slots, fetchedAtMs, nowMs } = useTaskTimer();
  const { locked, setLocked } = useAppSettings();
  const [hovered, setHovered] = useState(false);
  const { previewKind, showPreview, clearPreview } = useVisualPreview();
  const { handlers, monitorOpenError } = usePetGestures(!locked);
  const {
    previewMenu,
    previewMenuRef,
    menuStyle,
    openVisualMenuOnBody,
    selectPreview,
    dismissPreviewMenuOnOutsidePointerDown,
  } = usePreviewMenu({ locked, onSelect: showPreview });

  return (
    <main
      className="pet-root"
      data-locked={locked}
      onPointerEnter={() => setHovered(true)}
      onPointerLeave={() => setHovered(false)}
      onPointerDownCapture={dismissPreviewMenuOnOutsidePointerDown}
      {...handlers}
    >
      <PetCanvas
        state={state}
        visualKind={previewKind}
        onCharacterContextMenu={openVisualMenuOnBody}
      />
      {!previewKind && !monitorOpenError && (
        <TaskTimerBar slots={slots} nowMs={nowMs} fetchedAtMs={fetchedAtMs} />
      )}
      {!locked && hovered && <HoverBubble state={state} />}
      {previewKind && (
        <div className="preview-badge" role="status">
          视觉：{visualPreviewLabel(previewKind)} · 10 秒后恢复真实状态
          <button type="button" onClick={clearPreview} onPointerDown={(event) => event.stopPropagation()}>
            返回真实
          </button>
        </div>
      )}
      {previewMenu && (
        <div
          ref={previewMenuRef}
          className="preview-menu"
          role="menu"
          aria-label="切换视觉状态"
          style={menuStyle}
          onPointerDown={(event) => event.stopPropagation()}
        >
          <p>视觉状态（10 秒）</p>
          <button type="button" role="menuitem" onClick={() => selectPreview("working")}>
            工作中
          </button>
          <button type="button" role="menuitem" onClick={() => selectPreview("resting")}>
            休息
          </button>
          <button type="button" role="menuitem" onClick={() => selectPreview("disconnected")}>
            断线
          </button>
        </div>
      )}
      <LockButton locked={locked} onToggle={() => void setLocked(!locked)} />
      {monitorOpenError && (
        <p className="pet-hint" role="alert">
          无法打开 Monitor，请检查默认浏览器
        </p>
      )}
    </main>
  );
}
