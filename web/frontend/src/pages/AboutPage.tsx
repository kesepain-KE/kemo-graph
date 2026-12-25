import { BookOpen, Download, ExternalLink, Info, Network, Scale, Search, UserRound } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { version } from "../../package.json";
import { PageIntro } from "../components/PageIntro";
import { ErrorNotice, LoadingState } from "../components/Feedback";
import { SelectionPill } from "../components/SelectionPill";
import type { LicenseEntry, LicenseInventory } from "../types/licenses";

const repository = "https://github.com/kesepain-KE/kemo-graph";
const sections = [
  { id: "about", label: "关于", description: "项目定位与版本", icon: Info },
  { id: "licenses", label: "开源许可", description: "项目与第三方声明", icon: Scale },
  { id: "developer", label: "开发者介绍", description: "维护者与公开链接", icon: UserRound },
] as const;

function InfoCard({ title, children }: { title: string; children: ReactNode }) {
  return <section className="about-card card">
    <h3>{title}</h3>
    <div className="about-card__body">{children}</div>
  </section>;
}

function ProjectLink({ href, children }: { href: string; children: ReactNode }) {
  return <a className="about-link" href={href} target="_blank" rel="noopener noreferrer">
    {children}<ExternalLink size={14} aria-hidden="true" />
  </a>;
}

export function AboutDetails() {
  return <>
    <InfoCard title="关于 Kemo Graph">
      <img className="about-portrait" src="/kemo-graph-logo.png" alt="Kemo Graph 标志" width={126} height={126} />
      <div className="about-identity"><h2>Kemo Graph</h2><p>面向 Kemo 生态的本地图谱与检索基础设施</p>
        <span className="about-version">v{version}<span aria-hidden="true">·</span>Apache-2.0</span>
      </div>
      <p>将多格式资料沉淀为可追溯的知识图谱与向量索引，让智能体能够找到原文、理解概念关系，并带着来源与上下文回答问题。</p>
      <p>原始文件、预处理 Markdown、图谱节点与检索片段通过来源映射连接。它可以独立运行，也可以通过 HTTP API 为 Kemo Agent 提供知识服务；模型能力统一接入 Kemo 综合协议。</p>
    </InfoCard>
    <InfoCard title="知识与检索能力">
      <div className="about-capabilities">
        <div><Network size={20} /><strong>知识图谱</strong><p>概念与关系、多跳路径、节点群，以及可回溯的来源证据。</p></div>
        <div><Search size={20} /><strong>混合检索</strong><p>全文与向量召回、图谱检索、重排序和基于资料的回答。</p></div>
        <div><BookOpen size={20} /><strong>文档管理</strong><p>原文预览、独立预处理、增量构建与关联索引维护。</p></div>
      </div>
    </InfoCard>
    <InfoCard title="项目入口">
      <dl className="about-links">
        <div><dt>项目仓库</dt><dd><ProjectLink href={repository}>kesepain-KE / kemo-graph</ProjectLink></dd></div>
        <div><dt>使用文档</dt><dd><ProjectLink href={`${repository}#readme`}>项目说明</ProjectLink><ProjectLink href={`${repository}/tree/kemo-preview/agent`}>智能体操作手册</ProjectLink></dd></div>
        <div><dt>接口与反馈</dt><dd><ProjectLink href={`${repository}/blob/kemo-preview/api.md`}>HTTP API</ProjectLink><ProjectLink href={`${repository}/issues`}>问题反馈</ProjectLink><ProjectLink href={`${repository}/releases`}>发布记录</ProjectLink></dd></div>
      </dl>
    </InfoCard>
  </>;
}

export function DeveloperDetails() {
  return <>
    <InfoCard title="开发者与维护者">
      <img className="about-portrait about-portrait--avatar" src="/kesepain-avatar.jpg" alt="kesepain 头像" width={126} height={126} />
      <div className="about-identity"><h2>kesepain</h2><p>开发者，技术极客与理想爱好者</p></div>
      <p>关注个人智能体、嵌入式软硬件与本地优先的基础设施，持续建设 Kemo 生态。</p>
      <p>做真正减负的工具，保持克制、可预期和透明，让知识与上下文始终由用户掌握。</p>
    </InfoCard>
    <InfoCard title="公开链接">
      <dl className="about-links">
        <div><dt>GitHub</dt><dd><ProjectLink href="https://github.com/kesepain-KE">github.com/kesepain-KE</ProjectLink></dd></div>
        <div><dt>个人网站</dt><dd><ProjectLink href="https://kesepain.com/">kesepain.com</ProjectLink></dd></div>
        <div><dt>联系邮箱</dt><dd><a className="about-link" href="mailto:kesepain@kesepain.com">kesepain@kesepain.com</a></dd></div>
      </dl>
    </InfoCard>
    <InfoCard title="参与贡献">
      <p>欢迎提交问题、体验建议、文档改进与代码贡献。请说明改变什么、为什么改变，以及如何验证。</p>
      <div className="about-actions"><ProjectLink href={`${repository}/issues`}>提交问题</ProjectLink><ProjectLink href={repository}>查看源码</ProjectLink></div>
    </InfoCard>
  </>;
}

function LicenseText({ file }: { file: LicenseEntry["files"][number] }) {
  const [text, setText] = useState<string>();
  const [error, setError] = useState<string>();
  useEffect(() => {
    const controller = new AbortController();
    fetch(file.url, { signal: controller.signal }).then((response) => {
      if (!response.ok) throw new Error(`许可正文读取失败（${response.status}）`);
      return response.text();
    }).then(setText).catch((caught) => {
      if (!controller.signal.aborted) setError(String(caught));
    });
    return () => controller.abort();
  }, [file.url]);
  return <div className="about-license-text">
    <a className="about-link" href={file.url} download={file.name}><Download size={14} />下载 {file.name}</a>
    {error ? <ErrorNotice message={error} /> : text === undefined ? <LoadingState label="读取许可正文" /> : <pre tabIndex={0} aria-label={file.name}>{text}</pre>}
  </div>;
}

function LicenseItem({ entry }: { entry: LicenseEntry }) {
  const [open, setOpen] = useState(false);
  return <details className="about-license" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary><span><strong>{entry.name}</strong><small>{entry.version}</small></span><span className="about-license__type">{entry.license}</span></summary>
    <div className="about-license__body"><p className="about-source">{entry.source}</p>
      {entry.review && <p className="about-review">待复核：{entry.review}</p>}
      {open && entry.files.map((file) => <LicenseText key={file.url} file={file} />)}
    </div>
  </details>;
}

export function LicenseDetails() {
  const [inventory, setInventory] = useState<LicenseInventory>();
  const [error, setError] = useState<string>();
  const [query, setQuery] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    fetch("/licenses/index.json", { signal: controller.signal }).then((response) => {
      if (!response.ok) throw new Error(`许可清单读取失败（${response.status}）`);
      return response.json() as Promise<LicenseInventory>;
    }).then(setInventory).catch((caught) => {
      if (!controller.signal.aborted) setError(String(caught));
    });
    return () => controller.abort();
  }, []);
  if (error) return <ErrorNotice message={error} />;
  if (!inventory) return <LoadingState label="读取许可清单" />;
  const match = (entry: LicenseEntry) => `${entry.name} ${entry.license}`.toLowerCase().includes(query.trim().toLowerCase());
  const bundled = inventory.components.filter((entry) => !entry.review && entry.group === "bundled" && match(entry));
  const frontend = inventory.components.filter((entry) => !entry.review && entry.group === "frontend" && match(entry));
  const review = inventory.components.filter((entry) => entry.review && match(entry));
  return <>
    <InfoCard title="项目许可"><p>Kemo Graph 使用 Apache License 2.0。第三方组件保留各自许可，不由项目许可替代。</p><LicenseItem entry={inventory.project} /></InfoCard>
    <InfoCard title="第三方组件">
      <p>依据本项目随包源码与资源、前端锁文件及已安装包中的许可正文整理。前端清单含运行时传递依赖，不包含纯构建与测试依赖；不代表每个依赖都进入同一份 JavaScript 文件。</p>
      <p className="about-license-counts">随包 {bundled.length} 项 · 前端已附许可 {frontend.length} 项 · 待复核 {review.length} 项</p>
      <label className="about-filter"><Search size={16} aria-hidden="true" /><input aria-label="筛选第三方组件" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索组件或许可证" /></label>
      <div className="about-license-group"><h4>随包源码与资源 <span>{bundled.length}</span></h4>{bundled.map((entry) => <LicenseItem key={entry.id} entry={entry} />)}</div>
      <div className="about-license-group"><h4>前端运行依赖 <span>{frontend.length}</span></h4>{frontend.map((entry) => <LicenseItem key={entry.id} entry={entry} />)}</div>
      {!bundled.length && !frontend.length && !review.length && <p role="status">没有匹配的组件。</p>}
    </InfoCard>
    <InfoCard title="待复核">
      <p>未核实的内容单独列出，不作许可已齐备的结论。后端 requirements 仅声明版本范围，发布时还需核对实际安装版本、许可正文及传递依赖。</p>
      <div className="about-license-group">{review.map((entry) => <LicenseItem key={entry.id} entry={entry} />)}{!review.length && <p>当前筛选下没有待复核项。</p>}</div>
    </InfoCard>
  </>;
}

export function AboutPage() {
  const [active, setActive] = useState<(typeof sections)[number]["id"]>("about");
  return <section className="about-page status-page page-stack">
    <PageIntro title="关于" />
    <div className="status-layout">
      <aside className="status-nav card" aria-label="关于分类">
        <header><strong>项目信息</strong></header>
        <div className="status-nav__list pill-host" role="tablist" aria-label="关于分类" aria-orientation="vertical">
          <SelectionPill value={active} selector='[role="tab"][aria-selected="true"]' />
          {sections.map(({ id, label, description, icon: Icon }, i) => <button type="button" role="tab" key={id} id={`about-tab-${id}`}
            className="status-nav__item" aria-label={label} aria-selected={active === id} aria-controls={`about-panel-${id}`} tabIndex={active === id ? 0 : -1}
            onClick={() => setActive(id)} onKeyDown={(event) => {
              if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
              event.preventDefault();
              const next = event.key === "Home" ? 0 : event.key === "End" ? sections.length - 1
                : (i + (["ArrowUp", "ArrowLeft"].includes(event.key) ? -1 : 1) + sections.length) % sections.length;
              setActive(sections[next].id);
              document.getElementById(`about-tab-${sections[next].id}`)?.focus();
            }}><Icon size={18} aria-hidden="true" /><span><strong>{label}</strong><small>{description}</small></span></button>)}
        </div>
      </aside>
      <div className="status-content" key={active}>
        {sections.map(({ id }) => <section key={id} className="status-panel" role="tabpanel" id={`about-panel-${id}`} aria-labelledby={`about-tab-${id}`} hidden={active !== id} tabIndex={0}>
          {active === id && (id === "about" ? <AboutDetails /> : id === "licenses" ? <LicenseDetails /> : <DeveloperDetails />)}
        </section>)}
      </div>
    </div>
  </section>;
}
