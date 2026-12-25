import { useCallback, useEffect, useState, type FocusEvent, type MouseEvent } from "react";
import { createPortal } from "react-dom";

// 侧栏折叠后悬停或键盘聚焦导航图标时，在右侧弹出胶囊文字提示。
export function useRailHint(collapsed: boolean) {
  const [hint, setHint] = useState<{ label: string; top: number; left: number } | null>(null);

  useEffect(() => {
    if (!collapsed) setHint(null);
  }, [collapsed]);

  const show = useCallback(
    (element: HTMLElement | null, label: string) => {
      if (!collapsed || !element) return;
      const rect = element.getBoundingClientRect();
      setHint({
        label,
        top: rect.top + rect.height / 2,
        left: rect.right + 12,
      });
    },
    [collapsed],
  );

  const hide = useCallback(() => setHint(null), []);

  const bind = useCallback(
    (label: string) => ({
      onMouseEnter: (event: MouseEvent<HTMLElement>) => show(event.currentTarget, label),
      onMouseLeave: hide,
      onFocus: (event: FocusEvent<HTMLElement>) => {
        if (event.currentTarget.matches(":focus-visible")) show(event.currentTarget, label);
      },
      onBlur: hide,
    }),
    [show, hide],
  );

  const hintPortal = typeof document !== "undefined" && collapsed && hint
    ? createPortal(
        <div
          className="rail-hint"
          role="tooltip"
          style={{ top: hint.top, left: hint.left }}
        >
          <span>{hint.label}</span>
        </div>,
        document.body,
      )
    : null;

  return { bind, hintPortal };
}
