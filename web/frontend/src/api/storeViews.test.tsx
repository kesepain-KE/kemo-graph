import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiClientError, submissionError } from "./api";
import { createStoreClient, type Store } from "./storeViews";
import * as stores from "../context/StoreContext";
import { RuntimeTasksProvider, useRuntimeTasks } from "../context/RuntimeTasksContext";
import { loadGlobalEdges, loadGraphCatalog, loadGraphSourceLabels } from "../features/graph/data/GraphDataLoader";
import { GraphDetails } from "../features/graph/GraphDetails";
import { BuildDocumentCard, BuildStatusPage } from "../pages/BuildStatusPage";
import EvidencePage from "../pages/EvidencePage";
import StoreLibraryPage from "../pages/StoreLibraryPage";

const id = "12345678-1234-4234-8234-123456789012";
const archive: Store = { store_id: id, kind: "portable", available: true, read_only: true, scope: "memory.user", display_name: "归档" };
const prefix = "/api/v1/views/" + id;
const reply = (result: unknown, store_id = id) => Response.json({ ok: true, data: { store_id, result } });

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("knowledge store boundary", () => {
  it("defaults only on absence and drops previous page state on switch", () => {
    const resolve = (search: string) => stores.selectedStore(search, [archive]);
    expect(resolve("?node=n")?.store_id).toBe("default");
    expect(resolve("?store=" + id)).toEqual(archive);
    for (const query of ["?store=", "?store=default", "?store=../", "?store=" + id + "&store=" + id]) {
      expect(resolve(query)).toBeNull();
    }
    expect(stores.selectedStore("?store=" + id, [])).toBeNull();
    expect(stores.selectedStore("?store=" + id, [{ ...archive, available: false }])).toBeNull();
    expect(stores.storeUrl("/graph", id)).toBe("/graph?store=" + id);
    expect(stores.storeUrl("/graph", "default")).toBe("/graph");
    expect(stores.storeUrl("/documents", id, { source: "a&b" })).toBe("/documents?source=a%26b&store=" + id);
    const html = renderToStaticMarkup(<MemoryRouter initialEntries={["/documents?store=bad"]}>
      <stores.StoreProvider>禁止先挂载默认页面</stores.StoreProvider></MemoryRouter>);
    expect(html).not.toContain("禁止先挂载默认页面");
  });

  it("keeps default job events while projecting only confirmed interruptions", async () => {
    const job = { job_id: "old", status: "failed", events: [{ message: "原有记录" }] };
    const fetch = vi.fn().mockResolvedValueOnce(Response.json({ ok: true, data: { jobs: [job] } }))
      .mockResolvedValueOnce(reply({ jobs: [{ job_id: "old", status: "interrupted" }] }, "default"));
    vi.stubGlobal("fetch", fetch);
    const data = await createStoreClient("default").getJobs(30);
    expect(data.jobs[0]).toEqual({ ...job, status: "interrupted" });
    expect(fetch.mock.calls.map(([path]) => path)).toEqual(["/api/v1/jobs?limit=30", "/api/v1/views/default/jobs?limit=30"]);
  });

  it("rejects mismatched stores and never retries via a default method", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(reply({}, "default")).mockRejectedValueOnce(new Error());
    vi.stubGlobal("fetch", fetch);
    const scoped = createStoreClient(id);
    expect(() => createStoreClient("../")).toThrow();
    expect(scoped).not.toHaveProperty("queryRag");
    expect(scoped).not.toHaveProperty("deleteNode");
    await expect(scoped.status()).rejects.toThrow("不匹配");
    await expect(scoped.getNode("x")).rejects.toThrow();
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([prefix + "/status", prefix + "/nodes/x"]);
  });

  it("routes metadata, pages, labels, neighborhood, jobs, documents and evidence through one ID", async () => {
    const fetch = vi.fn(async (path: string, _init: RequestInit) => {
      const rev = { revision: "v1", pagination: { total: 1, total_pages: 1 } };
      if (path.endsWith("/meta")) return reply({ ...rev, node_count: 1, edge_count: 1, groups: [] });
      if (path.includes("/visualization/nodes?")) return reply({ ...rev, nodes: [{ node_id: "n", group_ids: [] }] });
      if (path.includes("/visualization/edges?")) return reply({ ...rev, edges: [{ edge_id: "e" }] });
      if (path.includes("/documents?")) return reply({ ...rev, documents: [{ source_id: "s", relative_path: "_managed/a.md" }] });
      return reply({});
    });
    vi.stubGlobal("fetch", fetch);
    const client = createStoreClient(id);
    const graph = await loadGraphCatalog(client);
    await loadGlobalEdges(graph.meta, client);
    expect((await loadGraphSourceLabels(client)).get("s")).toBe("_managed/a.md");
    const signal = new AbortController().signal;
    await client.getNode("n");
    await client.searchGraphNodes("SO101");
    await client.graphNeighborhood("n", { expectedRevision: "v1" });
    await client.getJobs(30);
    await client.getJob("j");
    await client.library("processed", "_managed", "", signal);
    await client.getProcessedDocument("s");
    await client.evidence({ query: "SO101", include_unknown: false }, signal);
    expect(fetch.mock.calls).toHaveLength(12);
    expect(fetch.mock.calls.every(([p]) => p.startsWith(prefix + "/"))).toBe(true);
    const [url, init] = fetch.mock.calls.at(-1)!;
    expect(url).toBe(prefix + "/evidence");
    expect(JSON.parse(String(init.body))).toEqual({ query: "SO101", include_unknown: false, mode: "literal" });
  });

  it("cancels an old scope without poisoning the next setup", async () => {
    const fetch = vi.fn().mockImplementationOnce((_url, init) => new Promise((_, reject) => {
      init.signal.addEventListener("abort", () => reject(new Error("cancelled")));
    })).mockResolvedValueOnce(reply({ initialized: true }));
    vi.stubGlobal("fetch", fetch);
    const client = createStoreClient(id);
    const first = client.status();
    client.abortAll();
    await expect(first).rejects.toMatchObject({ name: "AbortError" });
    await expect(client.status()).resolves.toEqual({ initialized: true });
  });

  it("does not mount portable editing, original links, rebuild actions or answer controls", () => {
    vi.spyOn(stores, "useStore").mockReturnValue({
      id, portable: true, catalog: { stores: [archive], warnings: [] }, client: createStoreClient(id),
      link: (path, params) => stores.storeUrl(path, id, params),
    });
    const html = renderToStaticMarkup(<MemoryRouter initialEntries={["/documents?store=" + id]}>
      <RuntimeTasksProvider>
        <StoreLibraryPage /><EvidencePage /><BuildStatusPage />
        <BuildDocumentCard selected expanded disabled={false} onOpen={() => {}} onRebuild={() => {}}
          item={{ source_id: "s", relative_path: "_managed/s.md", graph_status: "pending", rag_status: "processing" }} />
        <GraphDetails selected={{ node_id: "n", keyword: "知识", summary: "摘要", tags: [], aliases: [],
          ref_count: 1, source_ids: ["s"], group_ids: [] }} paths={[]} directRelationCount={0} isCore={false}
          sourceLabels={new Map()} onSelect={() => {}} onChanged={async () => {}} onDirtyChange={() => {}} />
      </RuntimeTasksProvider>
    </MemoryRouter>);
    for (const label of ["原文件", "处理稿", "来源时间≠事实有效期", "记录处理中", "图谱 · 待处理", "source=s&amp;store=" + id]) {
      expect(html).toContain(label);
    }
    expect(html).not.toMatch(/编辑|删除节点|重新构建|生成回答|定位原文件|打开原文件|已排队/);
  });

  it("does not manufacture interruption or execution on browser refresh or timeout", () => {
    const stored = [{ id: "server-j", serverJobId: "j", title: "任务", status: "running", events: [] }];
    vi.stubGlobal("localStorage", { getItem: () => JSON.stringify(stored) });
    function State() {
      const { tasks } = useRuntimeTasks();
      return <span>{tasks[0].serverJobId}:{tasks[0].status}</span>;
    }
    expect(renderToStaticMarkup(<RuntimeTasksProvider><State /></RuntimeTasksProvider>)).toContain("j:unknown");
    expect(submissionError(new ApiClientError("超时", "TIMEOUT", 0))).toContain("不要重复提交");
  });
});
