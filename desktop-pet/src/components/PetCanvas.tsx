import { useEffect, useState } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import type { PetState } from "../features/worker-status/types";
import { describeState } from "../features/worker-status/display";
import {
  MATRIX_COLUMNS,
  MATRIX_FLICKER_MS,
  matrixColumnClass,
  randomMatrixColumns,
} from "../features/interaction/matrix-rain";
import petDisconnected from "../assets/pet/pet-disconnected.png";
import petResting from "../assets/pet/pet-resting.png";
import petWorking from "../assets/pet/pet-working.png";
import sleepZ from "../assets/pet/sleep-z.png";

interface PetCanvasProps {
  state: PetState;
  /** 仅影响画面预览，不会写回或伪造 Worker 状态。 */
  visualKind?: "working" | "resting" | "disconnected";
  /** 右键角色主体（不透明像素）时打开视觉切换菜单。 */
  onCharacterContextMenu?: (
    event: ReactMouseEvent<HTMLImageElement>,
  ) => void;
}

/**
 * 三态资产槽位。收尾期沿用工作图（任务结束后不立即切图）。
 * 动画由 data-state 类控制（打字微光/呼吸/轻晃），支持 prefers-reduced-motion。
 */
export function PetCanvas({
  state,
  visualKind,
  onCharacterContextMenu,
}: PetCanvasProps) {
  const renderedKind = visualKind ?? state.kind;
  const isWorking = renderedKind === "working" || renderedKind === "finishing";
  const [columns, setColumns] = useState<string[]>(() => [...MATRIX_COLUMNS]);
  // 工作态下周期性重采样矩阵雨字符（纯装饰）；休息/断线时停止计时器。
  useEffect(() => {
    if (!isWorking) return;
    const timer = window.setInterval(
      () => setColumns(randomMatrixColumns()),
      MATRIX_FLICKER_MS,
    );
    return () => window.clearInterval(timer);
  }, [isWorking]);
  const source =
    isWorking
      ? petWorking
      : renderedKind === "resting"
        ? petResting
        : petDisconnected;
  return (
    <div className="pet-canvas" data-state={renderedKind}>
      {isWorking && (
        <div className="work-atmosphere" aria-hidden="true">
          <div className="matrix-rain">
            {columns.map((content, index) => (
              <span
                key={index}
                className={matrixColumnClass(index)}
                aria-hidden="true"
              >
                {content}
              </span>
            ))}
          </div>
          <span className="work-screen-light" />
          <span className="work-screen-scan" />
          <span className="work-face-light" />
          <span className="work-keyboard-pulse work-keyboard-pulse-left" />
          <span className="work-keyboard-pulse work-keyboard-pulse-right" />
        </div>
      )}
      <img
        className="pet-character"
        src={source}
        alt={visualKind ? `预览：${visualKind}` : describeState(state)}
        draggable={false}
        onContextMenu={onCharacterContextMenu}
      />
      {renderedKind === "resting" && (
        <div className="sleep-zs" aria-hidden="true">
          <img className="sleep-z sleep-z-near" src={sleepZ} alt="" draggable={false} />
          <img className="sleep-z sleep-z-middle" src={sleepZ} alt="" draggable={false} />
          <img className="sleep-z sleep-z-far" src={sleepZ} alt="" draggable={false} />
        </div>
      )}
    </div>
  );
}
