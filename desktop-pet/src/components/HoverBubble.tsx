import { useEffect, useState } from "react";
import type { PetState } from "../features/worker-status/types";
import { describeState } from "../features/worker-status/display";

interface HoverBubbleProps {
  state: PetState;
}

/**
 * 悬停摘要：只展示真实状态、清洗后的任务名与真实运行时长。
 * 父组件仅在悬停且未锁定时渲染本组件，关闭时 DOM 中不保留隐藏文本。
 */
export function HoverBubble({ state }: HoverBubbleProps) {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  return (
    <div className="hover-bubble" role="status" aria-live="polite">
      {describeState(state, now)}
    </div>
  );
}
