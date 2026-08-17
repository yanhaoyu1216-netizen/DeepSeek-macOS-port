import type { MouseEvent, PointerEvent } from "react";

interface LockButtonProps {
  locked: boolean;
  onToggle: () => void;
}

/**
 * 锁定/解锁键。平时隐藏，悬停角色时显示；
 * 锁定后它是角色窗口内唯一可交互元素。
 * 所有指针/点击事件都阻止冒泡，避免顺带触发角色短按。
 */
export function LockButton({ locked, onToggle }: LockButtonProps) {
  const stopPointer = (event: PointerEvent<HTMLButtonElement>) => {
    event.stopPropagation();
  };
  const handleClick = (event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    onToggle();
  };

  return (
    <button
      type="button"
      className="lock-button"
      data-locked={locked}
      aria-label={locked ? "当前位置已锁定，点击解锁" : "当前位置可移动，点击锁定"}
      title={locked ? "当前位置已锁定，点击解锁" : "当前位置可移动，点击锁定"}
      onPointerDown={stopPointer}
      onPointerUp={stopPointer}
      onClick={handleClick}
    >
      {locked ? "🔒" : "🔓"}
    </button>
  );
}
