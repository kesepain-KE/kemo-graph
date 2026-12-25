export type ToastKind = "success" | "error" | "info";
export type ToastOptions = {
  kind?: ToastKind;
  slot?: string;
  ttl?: number;
};

export type ToastRecord = {
  id: number;
  text: string;
  kind: ToastKind;
  slot?: string;
  leaving?: boolean;
};

type Listener = (items: ToastRecord[]) => void;

let nextId = 1;
let items: ToastRecord[] = [];
const timers = new Map<number, number[]>();
const listeners = new Set<Listener>();

function notify() {
  const snapshot = [...items];
  listeners.forEach((listener) => listener(snapshot));
}

function clearTimers(id: number) {
  const active = timers.get(id);
  if (!active) return;
  active.forEach((timer) => window.clearTimeout(timer));
  timers.delete(id);
}

export function dismissToast(id: number) {
  clearTimers(id);
  items = items.filter((item) => item.id !== id);
  notify();
}

export function showToast(text: string, options: ToastOptions = {}) {
  if (typeof window === "undefined") return;
  const id = nextId++;
  const kind = options.kind ?? "success";
  const ttl = options.ttl ?? 2600;
  if (options.slot) {
    items.filter((item) => item.slot === options.slot).forEach((item) => clearTimers(item.id));
    items = items.filter((item) => item.slot !== options.slot);
  }
  items = [...items, { id, text, kind, slot: options.slot }];
  notify();

  const fadeAt = Math.max(200, ttl - 220);
  const leaveTimer = window.setTimeout(() => {
    items = items.map((item) => (item.id === id ? { ...item, leaving: true } : item));
    notify();
  }, fadeAt);
  const removeTimer = window.setTimeout(() => {
    dismissToast(id);
  }, ttl);
  timers.set(id, [leaveTimer, removeTimer]);
}

export function subscribeToasts(listener: Listener) {
  listeners.add(listener);
  listener([...items]);
  return () => {
    listeners.delete(listener);
  };
}

// 仅手动刷新入口计数；自动轮询与保存后重拉不触发。
let lastRefresh = 0;
let refreshCount = 0;
let latestRefresh = 0;

export function countRefresh() {
  if (typeof performance === "undefined") return;
  const now = performance.now();
  if (now - lastRefresh > 2000) refreshCount = 0;
  lastRefresh = now;
  if (++refreshCount === 5) {
    refreshCount = 0;
    showToast("我已经很努力在刷新了Σ(ﾟДﾟ)！！！", { kind: "info", slot: "refresh-egg", ttl: 3200 });
  }
}

export async function manualRefresh(
  work: () => Promise<unknown>,
  mode: "refresh" | "read" = "refresh",
) {
  countRefresh();
  const id = ++latestRefresh;
  items.filter((item) => item.slot === "refresh-result").forEach((item) => dismissToast(item.id));
  const read = mode === "read";
  let ok = true;
  try {
    const result = await work();
    ok = result !== false;
  } catch {
    ok = false;
  }
  if (id !== latestRefresh) return;
  const text = read ? (ok ? "重新读取成功" : "读取失败") : ok ? "刷新成功" : "刷新失败";
  showToast(text, {
    kind: ok ? "success" : "error",
    slot: "refresh-result",
    ttl: ok ? 2100 : 3200,
  });
}
