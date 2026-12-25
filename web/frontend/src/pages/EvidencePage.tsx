import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import type { Evidence } from "../api/storeViews";
import { useStore } from "../context/StoreContext";

export default function EvidencePage() {
  const { client, link } = useStore();
  const [data, setData] = useState<Evidence | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const active = useRef<AbortController>();
  useEffect(() => () => active.current?.abort(), []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const iso = (key: string) => form.get(key) ? new Date(String(form.get(key))).toISOString() : undefined;
    active.current?.abort();
    const { signal } = active.current = new AbortController();
    setLoading(true); setData(null); setError("");
    try {
      const result = await client.evidence({
        query: String(form.get("query")).trim(), include_unknown: form.has("unknown"),
        since: iso("since"), until: iso("until"),
      }, signal);
      if (!signal.aborted) setData(result);
    } catch (e) {
      if (!signal.aborted) setError(e instanceof Error ? e.message : "检索失败");
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }

  return <section className="store-page card">
    <h2>本地证据检索</h2>
    <p>仅字面匹配已有切片，每个来源显示一条。来源时间≠事实有效期。</p>
    <form onSubmit={submit}>
      <input name="query" aria-label="检索内容" placeholder="输入关键词" required maxLength={128} />
      <label>从（本地时间）<input name="since" type="datetime-local" /></label>
      <label>至（不含）<input name="until" type="datetime-local" /></label>
      <label><input name="unknown" type="checkbox" defaultChecked />包含时间未知</label>
      <button className="button button--primary" disabled={loading}>{loading ? "检索中…" : "检索证据"}</button>
    </form>
    {error && <p role="alert">{error}</p>}
    {data && !data.items.length && <p>没有匹配的本地证据</p>}
    {data?.items.map(item => <article key={item.source_id}>
      <Link to={link("/documents", { source: item.source_id })}>{item.relative_path}</Link>
      <p>{item.source_time ? (item.time_basis === "source_updated_at" ? "来源更新时间" : "原文件修改时间") +
        " · " + new Date(item.source_time).toLocaleString() : "来源时间未知"}</p>
      <pre>{item.text}</pre>
    </article>)}
    {data?.has_more && <p>还有其他匹配来源，请缩小搜索范围。</p>}
  </section>;
}
