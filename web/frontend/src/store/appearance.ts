import { useSyncExternalStore } from "react";

export type Theme = "light" | "dark";
export type FontSize = "small" | "medium" | "large";
export type Density = "comfortable" | "compact" | "dense";

export type Appearance = {
  theme: Theme;
  fontSize: FontSize;
  density: Density;
};

const STORAGE_KEY = "kemo-graph:appearance";
const DEFAULT_APPEARANCE: Appearance = {
  theme: "light",
  fontSize: "medium",
  density: "comfortable",
};

export const fontSizeLabels: Record<FontSize, string> = {
  small: "小",
  medium: "中",
  large: "大",
};

export const densityLabels: Record<Density, string> = {
  comfortable: "舒适",
  compact: "紧凑",
  dense: "高密度",
};

function isTheme(value: unknown): value is Theme {
  return value === "light" || value === "dark";
}

function isFontSize(value: unknown): value is FontSize {
  return value === "small" || value === "medium" || value === "large";
}

function isDensity(value: unknown): value is Density {
  return value === "comfortable" || value === "compact" || value === "dense";
}

function loadAppearance(): Appearance {
  if (typeof window === "undefined") return DEFAULT_APPEARANCE;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return DEFAULT_APPEARANCE;
    const parsed = JSON.parse(raw) as Partial<Appearance>;
    return {
      theme: isTheme(parsed.theme) ? parsed.theme : DEFAULT_APPEARANCE.theme,
      fontSize: isFontSize(parsed.fontSize) ? parsed.fontSize : DEFAULT_APPEARANCE.fontSize,
      density: isDensity(parsed.density) ? parsed.density : DEFAULT_APPEARANCE.density,
    };
  } catch {
    return DEFAULT_APPEARANCE;
  }
}

let state: Appearance = loadAppearance();
const listeners = new Set<() => void>();

export function applyAppearance(next: Appearance) {
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  root.dataset.theme = next.theme;
  root.dataset.fontSize = next.fontSize;
  root.dataset.density = next.density;
  root.style.colorScheme = next.theme;
  const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  if (meta) meta.content = next.theme === "dark" ? "#191816" : "#ffffff";
}

applyAppearance(state);

function commit(next: Appearance) {
  state = next;
  applyAppearance(state);
  if (typeof window !== "undefined") {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch {
      // 忽略私密模式或存储受限
    }
  }
  listeners.forEach((listener) => listener());
}

export function setTheme(theme: Theme) {
  if (state.theme === theme) return;
  commit({ ...state, theme });
}

export function setFontSize(fontSize: FontSize) {
  if (state.fontSize === fontSize) return;
  commit({ ...state, fontSize });
}

export function setDensity(density: Density) {
  if (state.density === density) return;
  commit({ ...state, density });
}

export function useAppearance(): Appearance {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => state,
    () => DEFAULT_APPEARANCE,
  );
}
