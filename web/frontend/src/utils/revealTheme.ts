import { flushSync } from "react-dom";

// 对齐 kemo-agent View Transitions 圆形主题切换揭示动画。
let themeChangeSeq = 0;

export function revealTheme(
  trigger: HTMLElement | null,
  apply: () => void,
  mode: "fan" | "card" = "fan",
) {
  const root = typeof document !== "undefined" ? document.documentElement : null;
  const doc = typeof document !== "undefined"
    ? (document as Document & { startViewTransition?: (cb: () => void) => { finished: Promise<void> } })
    : null;
  const reduced = typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  if (!root || !doc?.startViewTransition || reduced || !trigger) {
    apply();
    return;
  }

  const rect = trigger.getBoundingClientRect();
  const originX = rect.left + rect.width / 2;
  const originY = rect.top + rect.height / 2;
  const radius = Math.hypot(
    Math.max(originX, window.innerWidth - originX),
    Math.max(originY, window.innerHeight - originY),
  );

  root.style.setProperty("--theme-origin", `${originX}px ${originY}px`);
  root.style.setProperty("--theme-edge", mode === "fan" ? `${originX}px ${originY}px` : "50% 50%");
  root.style.setProperty("--theme-radius", `${Math.ceil(radius)}px`);
  root.dataset.themeReveal = mode;
  const seq = ++themeChangeSeq;

  const transition = doc.startViewTransition(() => {
    flushSync(apply);
  });

  void transition.finished.finally(() => {
    if (seq === themeChangeSeq) {
      delete root.dataset.themeReveal;
      root.style.removeProperty("--theme-origin");
      root.style.removeProperty("--theme-edge");
      root.style.removeProperty("--theme-radius");
    }
  });
}
