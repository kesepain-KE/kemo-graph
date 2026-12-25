import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { FileText, Folder } from "lucide-react";
import type { Entry, LibraryView } from "../api/storeViews";
import { useStore } from "../context/StoreContext";
import type { ProcessedDocument } from "../types/api";

export default function StoreLibraryPage() {
  const { client, link } = useStore();
  const [params, setParams] = useSearchParams();
  const source = params.get("source");
  const view: LibraryView = !source && params.get("view") === "originals" ? "originals" : "processed";
  const directory = params.get("directory") ?? "";
  const search = params.get("search") ?? "";
  const [entries, setEntries] = useState<Entry[] | null>(null);
  const [doc, setDoc] = useState<ProcessedDocument | null>(null);
  const [error, setError] = useState("");
  const url = (values: Record<string, string>) => link("/documents", { view, ...values });

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setEntries(null); setDoc(null); setError("");
    const load = async () => {
      try {
        if (source) {
          const result = await client.getProcessedDocument(source, signal);
          if (!signal.aborted) setDoc(result);
        } else {
          const result = await client.library(view, directory, search, signal);
          if (!signal.aborted) setEntries(result.entries);
        }
      } catch (e) {
        if (!signal.aborted) setError(e instanceof Error ? e.message : "读取失败");
      }
    };
    void load();
    return () => controller.abort();
  }, [client, source, view, directory, search]);

  const parts = directory.split("/").filter(Boolean);
  return <section className="store-page card">
    <header>
      <Link className="button" aria-current={view === "processed"} to={url({ view: "processed" })}>处理稿</Link>
      <Link className="button" aria-current={view === "originals"} to={url({ view: "originals" })}>原文件</Link>
      <small>{view === "processed" ? "按来源路径浏览 · 只读" : "只列出目录和文件名，不提供原件预览或下载"}</small>
    </header>
    <nav aria-label="库内路径">
      <Link to={url({})}>根目录</Link>
      {parts.map((part, i) => <span key={i}> / <Link to={url({ directory: parts.slice(0, i + 1).join("/") })}>{part}</Link></span>)}
      {source && <Link to={url({ directory, search })}>返回列表</Link>}
    </nav>
    {!source && <form key={search} onSubmit={event => {
      event.preventDefault();
      const value = String(new FormData(event.currentTarget).get("search") ?? "").trim();
      setParams(current => { current.set("search", value); return current; });
    }}>
      <input name="search" aria-label="按路径搜索" placeholder="按路径搜索整个视图" defaultValue={search} />
      <button className="button button--secondary">搜索</button>
      {search && <Link to={url({ directory })}>清除过滤</Link>}
    </form>}
    {error ? <p role="alert">{source ? "无法读取处理稿，文件可能缺失。" : ""}{error}</p> :
      source ? doc && doc.source_id === source ? <>
        <h3>{doc.relative_path}</h3><pre>{doc.content || "处理稿内容为空"}</pre>
      </> : <p>正在读取处理稿…</p> :
      !entries ? <p>正在读取目录…</p> :
      !entries.length ? <p>{search ? "未找到匹配路径" : view === "originals" ? "暂无原文件，可切换至处理稿查看已登记来源。" : "暂无处理稿"}</p> :
      entries.map(item => {
        const name = search ? item.path : item.name;
        const to = item.kind === "directory" ? url({ directory: item.path }) :
          view === "processed" && item.source_id ? url({ directory, search, source: item.source_id }) : null;
        return <div className="store-row" key={item.path}>
          {item.kind === "directory" ? <Folder size={17} /> : <FileText size={17} />}
          {to ? <Link to={to}>{name}</Link> : name}
        </div>;
      })}
  </section>;
}
