import {
  Activity,
  ListChecks,
  CheckCircle2,
  CircleAlert,
  FileText,
  History,
  Info,
  LoaderCircle,
  Network,
  PanelLeftClose,
  Search,
  Settings2,
  XCircle,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";

import { version } from "../../package.json";
import { api } from "../api/api";
import { useRuntimeTasks, type RuntimeTask } from "../context/RuntimeTasksContext";
import { useSearchSession } from "../context/SearchSessionContext";

const navItems = [
  { to: "/documents", label: "知识库", icon: FileText },
  { to: "/build-status", label: "构建状态", icon: ListChecks },
  { to: "/graph", label: "知识图谱", icon: Network },
  { to: "/search", label: "知识检索", icon: Search },
  { to: "/settings", label: "系统配置", icon: Settings2 },
  { to: "/status", label: "运行状态", icon: Activity },
  { to: "/about", label: "关于", icon: Info },
];

const pageMeta: Record<string, { title: string }> = {
  "/documents": { title: "知识库" },
  "/build-status": { title: "构建状态" },
  "/graph": { title: "知识图谱" },
  "/search": { title: "知识检索" },
  "/settings": { title: "系统配置" },
  "/status": { title: "运行状态" },
  "/about": { title: "关于" },
};

function BrandMark() {
  return (
    <div className="brand-mark">
      <img src="/kemo-graph-logo.png" alt="kemo-graph" />
    </div>
  );
}

function formatTaskTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "时间未知";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function taskStatusLabel(task: RuntimeTask): string {
  if (task.status === "queued") return "等待中";
  if (task.status === "running") return "处理中";
  if (task.status === "completed") return "已完成";
  if (task.status === "interrupted") return "待核查";
  return "失败";
}

function TaskStatusIcon({ task }: { task: RuntimeTask }) {
  if (task.status === "queued" || task.status === "running") {
    return <LoaderCircle className="spin" size={16} />;
  }
  if (task.status === "completed") return <CheckCircle2 size={16} />;
  if (task.status === "interrupted") return <CircleAlert size={16} />;
  return <XCircle size={16} />;
}

export function AppShell() {
  const location = useLocation();
  const meta = pageMeta[location.pathname] ?? pageMeta["/graph"];
  const [serviceState, setServiceState] = useState<"online" | "offline" | "checking">(
    "checking",
  );
  const [taskPanelOpen, setTaskPanelOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const taskCenterRef = useRef<HTMLDivElement>(null);
  const { tasks, activeTasks, clearFinished } = useRuntimeTasks();
  const { loading: searchLoading, query: searchQuery, error: searchError } = useSearchSession();
  const activeWorkCount = activeTasks.length + (searchLoading ? 1 : 0);
  const hasAttentionTask = tasks.some(
    (task) => task.status === "failed" || task.status === "interrupted",
  ) || Boolean(searchError);

  useEffect(() => {
    let active = true;
    api
      .status()
      .then(() => active && setServiceState("online"))
      .catch(() => active && setServiceState("offline"));
    return () => {
      active = false;
    };
  }, [location.pathname]);

  useEffect(() => {
    if (!taskPanelOpen) return;
    const closeOnPointerDown = (event: PointerEvent) => {
      if (!taskCenterRef.current?.contains(event.target as Node)) {
        setTaskPanelOpen(false);
      }
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setTaskPanelOpen(false);
    };
    document.addEventListener("pointerdown", closeOnPointerDown);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeOnPointerDown);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [taskPanelOpen]);

  return (
    <div className={`app-shell ${sidebarCollapsed ? "is-sidebar-collapsed" : ""}`}>
      <aside className="nav-rail">
        <div className="sidebar-header">
          {sidebarCollapsed ? <button className="brand brand--expand" type="button"
            aria-label="展开侧边栏" aria-expanded={false} title="展开侧边栏"
            onClick={() => setSidebarCollapsed(false)}><BrandMark /></button> :
          <NavLink className="brand" to="/graph" aria-label="kemo-graph 首页">
            <BrandMark />
            <span className="brand-name">
              <strong>Kemo Graph</strong>
              <small>v{version} · Kemo 2.0</small>
            </span>
          </NavLink>}
          {!sidebarCollapsed && <button
            className="sidebar-toggle"
            type="button"
            aria-label="收起侧边栏"
            aria-expanded={true}
            onClick={() => setSidebarCollapsed(true)}
          >
            <PanelLeftClose size={17} />
          </button>}
        </div>

        <nav className="nav-links" aria-label="主导航">
          {navItems.map(({ to, label, icon: Icon }) => (
            <NavLink
              key={to}
              to={to}
              className={({ isActive }) => `nav-link ${isActive ? "is-active" : ""} ${to === "/settings" ? "nav-link--separated" : ""}`}
              aria-label={label}
              title={label}
            >
              <Icon size={20} strokeWidth={1.8} />
              <span>{label}</span>
            </NavLink>
          ))}
        </nav>
        <div className="sidebar-footer"><Network size={15} /><span>本地知识工作台</span></div>
      </aside>

      <div className={`app-workspace ${location.pathname === "/settings" ? "is-settings" : ""} ${location.pathname === "/documents" ? "is-documents" : ""} ${location.pathname === "/graph" ? "is-graph" : ""} ${location.pathname === "/build-status" ? "is-build-status" : ""}`}>
        <header className="topbar">
          <nav className="breadcrumb" aria-label="当前位置">
            <span>Kemo Graph</span><span aria-hidden="true">/</span><strong>{meta.title}</strong>
          </nav>
          <div className="topbar-actions">
            <div className="runtime-task-center" ref={taskCenterRef}>
              <button
                type="button"
                className={`runtime-task-pill ${activeWorkCount ? "is-running" : hasAttentionTask ? "is-attention" : "is-idle"}`}
                aria-expanded={taskPanelOpen}
                aria-haspopup="dialog"
                onClick={() => setTaskPanelOpen((open) => !open)}
                title={searchLoading ? `知识检索进行中：${searchQuery || "未命名查询"}` : "查看后台任务与知识检索状态"}
              >
                {activeWorkCount ? <LoaderCircle className="spin" size={15} /> : <History size={15} />}
                <span>
                  {searchLoading && !activeTasks.length
                    ? "知识检索中"
                    : activeWorkCount
                      ? `${activeWorkCount} 项处理中`
                      : "运行记录"}
                </span>
              </button>

              {taskPanelOpen ? (
                <section className="runtime-task-popover" role="dialog" aria-label="运行任务与日志">
                  <header>
                    <span>
                      <strong>运行任务</strong>
                      <small>服务端任务与知识检索均不会因切换页面而中断</small>
                    </span>
                    <button
                      type="button"
                      disabled={!tasks.some((task) => task.status !== "queued" && task.status !== "running")}
                      onClick={clearFinished}
                    >
                      清除记录
                    </button>
                  </header>

                  <div className="runtime-task-list">
                    {searchLoading ? (
                      <article className="runtime-task-item is-running" key="search-session">
                        <span className="runtime-task-item__icon"><LoaderCircle className="spin" size={16} /></span>
                        <div>
                          <div className="runtime-task-item__title">
                            <strong>知识检索</strong>
                            <b>处理中</b>
                          </div>
                          <p>{searchQuery ? `正在处理：${searchQuery}` : "正在执行召回、重排与回答。"}</p>
                        </div>
                      </article>
                    ) : null}
                    {searchError && !searchLoading ? (
                      <article className="runtime-task-item is-failed" key="search-session-error">
                        <span className="runtime-task-item__icon"><XCircle size={16} /></span>
                        <div>
                          <div className="runtime-task-item__title">
                            <strong>知识检索</strong>
                            <b>失败</b>
                          </div>
                          <p>{searchError}</p>
                        </div>
                      </article>
                    ) : null}
                    {!tasks.length && !searchLoading && !searchError ? (
                      <div className="runtime-task-empty">
                        <History size={22} />
                        <span>当前没有文档处理记录</span>
                      </div>
                    ) : null}
                    {tasks.map((task) => (
                      <article className={`runtime-task-item is-${task.status}`} key={task.id}>
                        <span className="runtime-task-item__icon"><TaskStatusIcon task={task} /></span>
                        <div>
                          <div className="runtime-task-item__title">
                            <strong>{task.title}</strong>
                            <b>{taskStatusLabel(task)}</b>
                          </div>
                          <p>{task.detail}</p>
                          {typeof task.progress === "number" ? (
                            <div className="runtime-task-progress" aria-label={`任务进度 ${Math.round(task.progress * 100)}%`}>
                              <span style={{ width: `${Math.max(2, task.progress * 100)}%` }} />
                              <b>{Math.round(task.progress * 100)}%</b>
                            </div>
                          ) : null}
                          <details>
                            <summary>{formatTaskTime(task.updatedAt)} · 查看过程</summary>
                            <ol>
                              {task.events.map((event) => (
                                <li key={event.id}>
                                  <time>{formatTaskTime(event.timestamp)}</time>
                                  <span>{event.message}</span>
                                </li>
                              ))}
                            </ol>
                          </details>
                        </div>
                      </article>
                    ))}
                  </div>
                </section>
              ) : null}
            </div>
            <div className={`service-pill is-${serviceState}`}>
              <span />
              {serviceState === "online"
                ? "本地服务在线"
                : serviceState === "offline"
                  ? "服务未连接"
                  : "正在检查"}
            </div>
          </div>
        </header>

        <main className="page-stage">
          <Outlet />
        </main>
      </div>
    </div>
  );
}
