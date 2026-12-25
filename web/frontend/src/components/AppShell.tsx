import {
  CheckCircle2,
  CircleAlert,
  History,
  LoaderCircle,
  Network,
  XCircle,
} from "lucide-react";
import { Fragment, Suspense, useEffect, useRef, useState } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";

import { version } from "../../package.json";
import { StoreSelector, useStore } from "../context/StoreContext";
import { useRuntimeTasks, type RuntimeTask } from "../context/RuntimeTasksContext";
import { useSearchSession } from "../context/SearchSessionContext";
import { useIconReplay } from "../hooks/useIconReplay";
import { usePopoverMotion } from "../hooks/useTransitionPresence";
import { setTheme, useAppearance } from "../store/appearance";
import { installModalOriginTracker } from "../utils/modalMotion";
import { revealTheme } from "../utils/revealTheme";
import { LoadingState, ToastStack } from "./Feedback";
import { type KemoIconName } from "./icons";
import { KemoIcon } from "./KemoIcon";
import { ScaleControl } from "./ScaleControl";
import { SelectionPill } from "./SelectionPill";
import { useRailHint } from "./useRailHint";

installModalOriginTracker();

const navItems: { to: string; label: string; icon: KemoIconName }[] = [
  { to: "/documents", label: "知识库", icon: "documents" },
  { to: "/build-status", label: "构建状态", icon: "build" },
  { to: "/graph", label: "知识图谱", icon: "graph" },
  { to: "/search", label: "知识检索", icon: "search" },
  { to: "/settings", label: "系统配置", icon: "settings" },
  { to: "/status", label: "运行状态", icon: "status" },
  { to: "/about", label: "关于", icon: "about" },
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

function SidebarNavLink({
  to,
  label,
  icon,
  sidebarCollapsed,
  bindProps,
}: {
  to: string;
  label: string;
  icon: KemoIconName;
  sidebarCollapsed: boolean;
  bindProps: Record<string, unknown>;
}) {
  const { iconKey, playing, replay } = useIconReplay(620);

  return (
    <NavLink
      to={to}
      className={({ isActive }) => `nav-link ${isActive ? "is-active" : ""}`}
      aria-label={label}
      title={sidebarCollapsed ? undefined : label}
      data-icon-playing={playing || undefined}
      onClick={(event) => {
        if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        replay();
      }}
      {...bindProps}
    >
      <KemoIcon key={iconKey} name={icon} size={20} />
      <span>{label}</span>
    </NavLink>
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
  if (task.status === "interrupted") return "服务中断";
  if (task.status === "unknown") return "待核查";
  return "失败";
}

function TaskStatusIcon({ task }: { task: RuntimeTask }) {
  if (task.status === "queued" || task.status === "running") {
    return <LoaderCircle className="spin" size={16} />;
  }
  if (task.status === "completed") return <CheckCircle2 size={16} />;
  if (task.status === "interrupted" || task.status === "unknown") return <CircleAlert size={16} />;
  return <XCircle size={16} />;
}

export function AppShell() {
  const { client, id, portable, link, catalog } = useStore();
  const location = useLocation();
  const meta = pageMeta[location.pathname] ?? pageMeta["/graph"];
  const [serviceState, setServiceState] = useState<"online" | "offline" | "checking">(
    "checking",
  );
  const [taskPanelOpen, setTaskPanelOpen] = useState(false);
  const [scaleOpen, setScaleOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const taskCenterRef = useRef<HTMLDivElement>(null);
  const scaleAnchorRef = useRef<HTMLDivElement>(null);
  const taskPopoverProps = usePopoverMotion<HTMLElement>(taskPanelOpen, "top-right");
  const scalePopoverProps = usePopoverMotion<HTMLDivElement>(scaleOpen, "top-right");
  const { theme } = useAppearance();
  const nextTheme = theme === "dark" ? "light" : "dark";
  const { bind, hintPortal } = useRailHint(sidebarCollapsed);
  const { tasks, sync, activeTasks, clearFinished } = useRuntimeTasks();
  const { loading: searchLoading, query: searchQuery, error: searchError } = useSearchSession();
  const activeWorkCount = activeTasks.length + (searchLoading ? 1 : 0);
  const hasAttentionTask = tasks.some(
    (task) => task.status === "failed" || task.status === "interrupted" || task.status === "unknown",
  ) || Boolean(searchError);

  useEffect(() => {
    let active = true;
    client.status()
      .then(() => active && setServiceState("online"))
      .catch(() => active && setServiceState("offline"));
    return () => {
      active = false;
    };
  }, [client, location.pathname]);

  useEffect(() => {
    if (!taskPanelOpen && !scaleOpen) return undefined;
    const closeOnPointerDown = (event: PointerEvent) => {
      const target = event.target as Node;
      if (taskPanelOpen && !taskCenterRef.current?.contains(target)) {
        setTaskPanelOpen(false);
      }
      if (scaleOpen && !scaleAnchorRef.current?.contains(target)) {
        setScaleOpen(false);
      }
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setTaskPanelOpen(false);
        setScaleOpen(false);
      }
    };
    document.addEventListener("pointerdown", closeOnPointerDown);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeOnPointerDown);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [taskPanelOpen, scaleOpen]);

  return (
    <div className={`app-shell ${sidebarCollapsed ? "is-sidebar-collapsed" : ""}`}>
      <aside className="nav-rail">
        <div className="sidebar-header">
          {sidebarCollapsed ? <button className="brand brand--expand" type="button"
            aria-label="展开侧边栏" aria-expanded={false} title="展开侧边栏"
            onClick={() => setSidebarCollapsed(false)}><BrandMark /></button> :
          <NavLink className="brand" to={link("/graph")} aria-label="kemo-graph 首页">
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
            <KemoIcon name="panelLeft" size={17} />
          </button>}
        </div>

        <nav className="nav-links pill-host" aria-label="主导航">
          <SelectionPill value={`${location.pathname}:${sidebarCollapsed}`} selector=".nav-link.is-active" />
          {navItems.filter(item => !portable || item.to !== "/settings").map(({ to, label, icon }) => (
            <Fragment key={to}>
              {to === "/settings" ? <div className="nav-divider" aria-hidden="true" /> : null}
              <SidebarNavLink
                to={link(to)}
                label={label}
                icon={icon}
                sidebarCollapsed={sidebarCollapsed}
                bindProps={bind(label)}
              />
            </Fragment>
          ))}
        </nav>
        {hintPortal}
        <div className="sidebar-footer"><Network size={15} /><span>本地知识工作台</span></div>
      </aside>

      <div className={`app-workspace ${location.pathname === "/settings" ? "is-settings" : ""} ${location.pathname === "/documents" ? "is-documents" : ""} ${location.pathname === "/graph" ? "is-graph" : ""} ${location.pathname === "/build-status" ? "is-build-status" : ""}`}>
        <header className="topbar">
          <nav className="breadcrumb" aria-label="当前位置">
            <span>Kemo Graph</span><span aria-hidden="true">/</span><strong>{meta.title}</strong>
          </nav>
          <div className="topbar-actions">
            <StoreSelector catalog={catalog} id={id} />
            <div className="runtime-task-center" ref={taskCenterRef}>
              <button
                type="button"
                className={`runtime-task-pill ${activeWorkCount ? "is-running" : hasAttentionTask ? "is-attention" : "is-idle"}`}
                aria-expanded={taskPanelOpen}
                aria-haspopup="dialog"
                onClick={() => setTaskPanelOpen((open) => !open)}
                title={searchLoading ? `知识检索进行中：${searchQuery || "未命名查询"}` : "查看后台任务与知识检索状态"}
              >
                {activeWorkCount ? <LoaderCircle className="spin" size={15} /> : <KemoIcon name="history" size={15} />}
                <span>
                  {searchLoading && !activeTasks.length
                    ? "知识检索中"
                    : activeWorkCount
                      ? `${activeWorkCount} 项未完成`
                      : "运行记录"}
                </span>
              </button>

              {taskPopoverProps ? (
                <section {...taskPopoverProps} className="runtime-task-popover" role="dialog" aria-label="运行任务与日志">
                  <header>
                    <span>
                      <strong>运行任务</strong>
                      <small>{sync === "offline" ? "任务同步失败，仅显示上次记录" : "服务端任务不会因浏览器刷新而中断"}</small>
                    </span>
                    {!portable && <button
                      type="button"
                      disabled={!tasks.some((task) => task.status !== "queued" && task.status !== "running")}
                      onClick={clearFinished}
                    >
                      清除记录
                    </button>}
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
                    {sync === "ok" && !tasks.length && !searchLoading && !searchError ? (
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
                          {task.kind === "update" && typeof task.progress === "number" ? (
                            <div className="runtime-task-progress" aria-label={`任务进度 ${Math.round(task.progress * 100)}%`}>
                              <span style={{ width: `${Math.max(2, task.progress * 100)}%` }} />
                              <b>{Math.round(task.progress * 100)}%</b>
                            </div>
                          ) : null}
                          {task.events.length > 0 ? <details>
                            <summary>{formatTaskTime(task.updatedAt)} · 查看过程</summary>
                            <ol>
                              {task.events.map((event) => (
                                <li key={event.id}>
                                  <time>{formatTaskTime(event.timestamp)}</time>
                                  <span>{event.message}</span>
                                </li>
                              ))}
                            </ol>
                          </details> : <small>{formatTaskTime(task.updatedAt)}</small>}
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
            <span className="topbar-divider" aria-hidden="true" />
            <div className="topbar-popover-anchor" ref={scaleAnchorRef}>
              <button
                type="button"
                className="icon-btn round"
                aria-label="调整界面比例"
                title="调整界面比例"
                aria-expanded={scaleOpen}
                aria-haspopup="dialog"
                onClick={() => setScaleOpen((open) => !open)}
              >
                <KemoIcon name="scale" size={14} />
              </button>
              {scalePopoverProps ? (
                <div {...scalePopoverProps} className="topbar-popover" role="dialog" aria-label="界面比例">
                  <ScaleControl />
                </div>
              ) : null}
            </div>
            <button
              type="button"
              className="icon-btn round"
              aria-label={theme === "dark" ? "切换为高级白主题" : "切换为高级黑主题"}
              title={theme === "dark" ? "切换为高级白主题" : "切换为高级黑主题"}
              onClick={(event) => revealTheme(event.currentTarget, () => setTheme(nextTheme), "fan")}
            >
              <span className="theme-orbit" aria-hidden="true">
                <span><KemoIcon name="sun" size={14} /></span>
                <span><KemoIcon name="moon" size={14} /></span>
              </span>
            </button>
          </div>
        </header>

        <main className="page-stage">
          <div className="route-stage" key={location.pathname}>
            <Suspense
              fallback={
                <div className="card" style={{ padding: 24, borderRadius: "var(--radius-lg)" }}>
                  <LoadingState label="正在加载页面…" />
                </div>
              }
            >
              <Outlet />
            </Suspense>
          </div>
        </main>
        <ToastStack />
      </div>
    </div>
  );
}
