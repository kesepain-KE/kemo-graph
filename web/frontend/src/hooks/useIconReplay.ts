import { useEffect, useRef, useState } from "react";

/**
 * 复用 kemo-agent 的图标点击重播机制：
 * 即使本地接口 10ms 内返回，点击刷新/导航按钮也能播放完整一圈的微动效，不被瞬时状态切换截断。
 */
export function useIconReplay(duration = 620) {
  const [iconKey, setIconKey] = useState(0);
  const [playing, setPlaying] = useState(false);
  const timer = useRef<number | undefined>(undefined);

  useEffect(() => {
    return () => {
      if (typeof window !== "undefined") {
        window.clearTimeout(timer.current);
      }
    };
  }, []);

  const replay = () => {
    setIconKey((key) => key + 1);
    setPlaying(true);
    if (typeof window !== "undefined") {
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setPlaying(false), duration);
    }
  };

  return { iconKey, playing, replay };
}
