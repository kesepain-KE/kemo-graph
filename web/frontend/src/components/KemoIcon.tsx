import { useMemo } from "react";
import { KEMO_ICONS, type KemoIconName } from "./icons";

export function KemoIcon({
  name,
  size = 18,
  className,
  label,
}: {
  name: KemoIconName;
  size?: number;
  className?: string;
  label?: string;
}) {
  const entry = KEMO_ICONS[name];
  // 保持内部 SVG DOM 稳定，避免父组件状态更新时中断正在播放的图标子路径动效。
  const markup = useMemo(() => ({ __html: entry.body }), [entry.body]);
  return (
    <svg
      className={["ki-icon", entry.motion, className].filter(Boolean).join(" ")}
      width={size}
      height={size}
      viewBox={entry.viewBox ?? "0 0 24 24"}
      fill="none"
      stroke="currentColor"
      strokeWidth="var(--icon-stroke, 1.78)"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden={label ? undefined : true}
      role={label ? "img" : undefined}
      aria-label={label}
      dangerouslySetInnerHTML={markup}
    />
  );
}
