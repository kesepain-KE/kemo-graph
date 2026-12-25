import type { ButtonHTMLAttributes, ReactNode } from "react";
import { useIconReplay } from "../hooks/useIconReplay";
import { KemoIcon } from "./KemoIcon";

type RefreshButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  busy?: boolean;
  iconSize?: number;
  children?: ReactNode;
};

/**
 * 生态统一刷新按钮：
 * - 悬停/聚焦播放单圈 360° 旋转（ki-refresh-once）
 * - 点击强制重播一圈完整旋转（data-icon-playing），即使本地接口 10ms 返回也有清晰反馈
 * - 请求耗时较长时自动衔接持续匀速旋转（aria-busy="true"）
 */
export function RefreshButton({
  busy = false,
  iconSize = 15,
  onClick,
  children,
  type = "button",
  ...rest
}: RefreshButtonProps) {
  const { iconKey, playing, replay } = useIconReplay(620);

  return (
    <button
      {...rest}
      type={type}
      aria-busy={busy || undefined}
      data-icon-playing={playing || undefined}
      onClick={(event) => {
        replay();
        onClick?.(event);
      }}
    >
      <KemoIcon key={iconKey} name="refresh" size={iconSize} />
      {children}
    </button>
  );
}
