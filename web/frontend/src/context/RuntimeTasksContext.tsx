import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { useStore } from "./StoreContext";
import type { ViewJob } from "../api/storeViews";

export type RuntimeTaskKind =
  | "import"
  | "ingest"
  | "organize_graph"
  | "rebuild_knowledge_base"
  | "rebuild_all"
  | "summarize"
  | "update";
export type RuntimeTaskStatus =
  | "queued"
  | "running"
  | "completed"
  | "failed"
  | "interrupted"
  | "unknown";

export type RuntimeTaskEvent = {
  id: string;
  timestamp: string;
  message: string;
};

export type RuntimeTask = {
  id: string;
  kind: RuntimeTaskKind;
  title: string;
  status: RuntimeTaskStatus;
  detail: string;
  createdAt: string;
  updatedAt: string;
  events: RuntimeTaskEvent[];
  serverJobId?: string;
  progress?: number;
};

type RuntimeTaskPatch = Partial<Pick<RuntimeTask, "status" | "detail">>;

type RuntimeTasksValue = {
  tasks: RuntimeTask[];
  activeTasks: RuntimeTask[];
  createTask: (kind: RuntimeTaskKind, title: string, detail: string) => string;
  updateTask: (taskId: string, patch: RuntimeTaskPatch, event?: string) => void;
  clearFinished: () => void;
  refreshServerTasks: (submitted?: ViewJob) => Promise<void>;
  sync: "pending" | "ok" | "offline";
};

const STORAGE_KEY = "kemo-graph.runtime-tasks.v1";
const DISMISSED_STORAGE_KEY = "kemo-graph.dismissed-server-tasks.v1";
const MAX_TASKS = 30;

const RuntimeTasksContext = createContext<RuntimeTasksValue | null>(null);

function uniqueId(prefix: string): string {
  const suffix = globalThis.crypto?.randomUUID?.()
    ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}-${suffix}`;
}

function loadStoredTasks(): RuntimeTask[] {
  try {
    const raw = globalThis.localStorage?.getItem(STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter((task): task is RuntimeTask => (
        Boolean(task)
        && typeof task === "object"
        && typeof (task as RuntimeTask).id === "string"
        && typeof (task as RuntimeTask).title === "string"
        && Array.isArray((task as RuntimeTask).events)
      ))
      .slice(0, MAX_TASKS)
      .map((task) => {
        if (task.status !== "queued" && task.status !== "running" &&
          !(task.status === "interrupted" && task.detail?.startsWith("页面曾被刷新"))) return task;
        return { ...task, status: "unknown", detail: task.serverJobId
          ? "正在核对服务端任务记录。" : "页面已刷新，请核查文档状态，未自动重试。" };
      });
  } catch {
    return [];
  }
}

function loadDismissedServerTasks(): string[] {
  try {
    const parsed = JSON.parse(globalThis.localStorage?.getItem(DISMISSED_STORAGE_KEY) ?? "[]") as unknown;
    return Array.isArray(parsed) ? parsed.filter((value): value is string => typeof value === "string") : [];
  } catch {
    return [];
  }
}

function serverTaskTitle(job: ViewJob): string {
  return {
    ingest: "文档整理",
    organize_graph: "知识图谱整理",
    rebuild_knowledge_base: "变化文档知识库重建",
    rebuild_all: "全项目重建",
    summarize: "节点群总结",
    update: "kemo-graph 应用更新",
  }[job.kind];
}

function mapServerTask(job: ViewJob): RuntimeTask {
  return {
    id: `server-${job.job_id}`,
    serverJobId: job.job_id,
    kind: job.kind,
    title: serverTaskTitle(job),
    status: job.status,
    detail: job.error || job.detail,
    progress: job.kind === "update" ? job.progress : undefined,
    createdAt: job.created_at,
    updatedAt: job.updated_at,
    events: (job.events ?? []).map((event) => ({
      id: event.event_id,
      timestamp: event.created_at,
      message: event.message,
    })),
  };
}

export function RuntimeTasksProvider({ children }: { children: ReactNode }) {
  const { portable, client } = useStore();
  const [sync, setSync] = useState<RuntimeTasksValue["sync"]>("pending");
  const [tasks, setTasks] = useState<RuntimeTask[]>(() => portable ? [] : loadStoredTasks());
  const tracked = useRef(new Set(tasks.flatMap(t =>
    t.serverJobId && t.status === "unknown" ? [t.serverJobId] : [])));
  const sequence = useRef(0);
  const polling = useRef(false);
  const [dismissedServerTasks, setDismissedServerTasks] = useState<string[]>(() => portable ? [] : loadDismissedServerTasks());

  useEffect(() => {
    if (portable) return;
    try {
      globalThis.localStorage?.setItem(STORAGE_KEY, JSON.stringify(tasks));
    } catch {
      // 浏览器禁用存储时仍保留当前会话内的任务状态。
    }
  }, [tasks, portable]);

  useEffect(() => {
    if (portable) return;
    try {
      globalThis.localStorage?.setItem(DISMISSED_STORAGE_KEY, JSON.stringify(dismissedServerTasks));
    } catch {
      // 无本地存储时仅在当前会话隐藏记录。
    }
  }, [dismissedServerTasks, portable]);

  const refreshServerTasks = useCallback(async (submitted?: ViewJob) => {
    if (polling.current && !submitted) return;
    polling.current = true;
    if (submitted) {
      tracked.current.add(submitted.job_id);
      setTasks(current => [mapServerTask(submitted), ...current.filter(t => t.serverJobId !== submitted.job_id)]);
    }
    const ticket = ++sequence.current;
    try {
      const { jobs } = await client.getJobs(MAX_TASKS);
      if (ticket !== sequence.current) return;
      const missing = [...tracked.current].filter(id => !jobs.some(job => job.job_id === id));
      const checks = await Promise.allSettled(missing.map(id => client.getJob(id)));
      if (ticket !== sequence.current) return;
      for (const check of checks) if (check.status === "fulfilled") jobs.push(check.value);
      const pending = jobs.filter(job => job.status === "queued" || job.status === "running");
      const unknown = missing.filter((_, i) => checks[i].status === "rejected");
      tracked.current = new Set([...pending.map(job => job.job_id), ...unknown]);
      const serverTasks = jobs.filter(job => !dismissedServerTasks.includes(job.job_id)).map(mapServerTask);
      setTasks(current => {
        const retained = current.filter(t => !t.serverJobId || unknown.includes(t.serverJobId));
        return [...serverTasks, ...retained].sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))
          .filter((t, i) => i < MAX_TASKS || (t.serverJobId && (missing.includes(t.serverJobId) || tracked.current.has(t.serverJobId))));
      });
      setSync(unknown.length ? "offline" : "ok");
    } catch {
      if (ticket === sequence.current) setSync("offline");
    } finally {
      if (ticket === sequence.current) polling.current = false;
    }
  }, [client, dismissedServerTasks]);

  useEffect(() => {
    void refreshServerTasks();
    const timer = globalThis.setInterval(() => void refreshServerTasks(), 2_500);
    const refreshOnFocus = () => void refreshServerTasks();
    globalThis.addEventListener?.("focus", refreshOnFocus);
    return () => {
      sequence.current++;
      polling.current = false;
      globalThis.clearInterval(timer);
      globalThis.removeEventListener?.("focus", refreshOnFocus);
    };
  }, [refreshServerTasks]);

  const createTask = useCallback(
    (kind: RuntimeTaskKind, title: string, detail: string): string => {
      const now = new Date().toISOString();
      const taskId = uniqueId("task");
      const task: RuntimeTask = {
        id: taskId,
        kind,
        title,
        status: "queued",
        detail,
        createdAt: now,
        updatedAt: now,
        events: [
          {
            id: uniqueId("event"),
            timestamp: now,
            message: detail,
          },
        ],
      };
      setTasks((current) => [task, ...current].slice(0, MAX_TASKS));
      return taskId;
    },
    [],
  );

  const updateTask = useCallback(
    (taskId: string, patch: RuntimeTaskPatch, event?: string) => {
      const now = new Date().toISOString();
      setTasks((current) => current.map((task) => {
        if (task.id !== taskId) return task;
        return {
          ...task,
          ...patch,
          updatedAt: now,
          events: event
            ? [
                ...task.events,
                { id: uniqueId("event"), timestamp: now, message: event },
              ].slice(-20)
            : task.events,
        };
      }));
    },
    [],
  );

  const clearFinished = useCallback(() => {
    const finishedServerIds = tasks
      .filter((task) => task.serverJobId && task.status !== "queued" && task.status !== "running")
      .map((task) => task.serverJobId as string);
    if (finishedServerIds.length) {
      setDismissedServerTasks((dismissed) => [
        ...new Set([...dismissed, ...finishedServerIds]),
      ].slice(-200));
    }
    setTasks((current) => current.filter(
      (task) => task.status === "queued" || task.status === "running",
    ));
  }, [tasks]);

  const activeTasks = useMemo(
    () => tasks.filter((task) => task.status === "queued" || task.status === "running"),
    [tasks],
  );
  const value = useMemo(
    () => ({ sync, tasks, activeTasks, createTask, updateTask, clearFinished, refreshServerTasks }),
    [sync, activeTasks, clearFinished, createTask, refreshServerTasks, tasks, updateTask],
  );

  return (
    <RuntimeTasksContext.Provider value={value}>
      {children}
    </RuntimeTasksContext.Provider>
  );
}

export function useRuntimeTasks(): RuntimeTasksValue {
  const value = useContext(RuntimeTasksContext);
  if (!value) throw new Error("useRuntimeTasks 必须在 RuntimeTasksProvider 内使用");
  return value;
}
