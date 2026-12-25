import { memo, type ReactNode } from "react";

// 退场期间冻结内容快照，防止关闭瞬间状态清空引发闪烁。
export const ExitFrame = memo(
  ({ children }: { children: ReactNode; exiting: boolean }) => <>{children}</>,
  (_, next) => next.exiting,
);
