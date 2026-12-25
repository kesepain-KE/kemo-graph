import { afterEach, describe, expect, it, vi } from "vitest";

import { api, request } from "./api";

function response<T>(data: T): Response {
  return new Response(JSON.stringify({ ok: true, data, error: null }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("management API", () => {
  it("does not send or report a timeout for an already cancelled request", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const caller = new AbortController();
    caller.abort();
    await expect(request("/status", { signal: caller.signal })).rejects.toMatchObject({ name: "AbortError" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("propagates caller cancellation while reading a response body", async () => {
    const caller = new AbortController();
    vi.stubGlobal("fetch", async (_url: string, init: RequestInit) => ({
      json: async () => {
        caller.abort();
        init.signal!.throwIfAborted();
        return { ok: true, data: {} };
      },
    }));
    await expect(request("/status", { signal: caller.signal })).rejects.toMatchObject({ name: "AbortError" });
  });

  it("still reports TIMEOUT when the request deadline expires", async () => {
    vi.useFakeTimers();
    try {
      vi.stubGlobal("fetch", (_url: string, init: RequestInit) => new Promise((_, reject) => {
        init.signal!.addEventListener("abort", () => reject(init.signal!.reason));
      }));
      const pending = request("/status", { signal: new AbortController().signal, timeoutMs: 50 });
      vi.advanceTimersByTime(50);
      await expect(pending).rejects.toMatchObject({ code: "TIMEOUT", status: 0 });
    } finally {
      vi.useRealTimers();
    }
  });

  it("sends an optional progress UUID without changing query bodies", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ query: "test", results: [] }))
      .mockResolvedValueOnce(response({ available: true, status: "running", steps: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const progressId = "123e4567-e89b-42d3-a456-426614174000";

    await api.queryRag("test", { top_k: 3 }, progressId);
    await api.getQueryProgress(progressId);

    const [queryUrl, queryInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(queryUrl).toBe("/api/v1/query/rag");
    expect(new Headers(queryInit.headers).get("X-Kemo-Progress-Id")).toBe(progressId);
    expect(JSON.parse(String(queryInit.body))).toEqual({ query: "test", top_k: 3 });
    expect(fetchMock.mock.calls[1][0]).toBe(`/api/v1/query/progress/${progressId}`);
  });

  it("reads a bounded log category and passes cancellation to fetch", async () => {
    const fetchMock = vi.fn().mockImplementation(async () => response({ entries: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const controller = new AbortController();
    await api.getSystemLogs("query", "2026-09-13", controller.signal);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/system/logs?category=query&date=2026-09-13&limit=200");
    expect(fetchMock.mock.calls[0][1].signal).toBeInstanceOf(AbortSignal);
  });
  it("browses real directories, moves originals and imports into an encoded directory", async () => {
    const fetchMock = vi.fn().mockImplementation(async () => response({}));
    vi.stubGlobal("fetch", fetchMock);
    await api.getLibrary("研究资料/论文", "图谱");
    await api.createLibraryEntry("研究资料", "论文", "directory");
    await api.moveLibraryEntry("研究资料/old.docx", "研究资料/论文/new.docx");
    await api.importFile(new File(["text"], "a.txt"), false, "研究资料");
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      `/api/v1/library?${new URLSearchParams({ directory: "研究资料/论文", search: "图谱" })}`,
      "/api/v1/library/entries", "/api/v1/library/entries",
      `/api/v1/import?ingest=false&directory=${encodeURIComponent("研究资料")}`,
    ]);
    expect(JSON.parse(fetchMock.mock.calls[2][1].body)).toEqual({ path: "研究资料/old.docx", destination: "研究资料/论文/new.docx" });
  });
  it("loads documents and document content from the real endpoints", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          documents: [],
          pagination: { page: 1, page_size: 20, total: 0, total_pages: 0 },
        }),
      )
      .mockResolvedValueOnce(
        response({ source_id: "s1", relative_path: "a.md", content: "# A" }),
      );
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.getDocuments()).resolves.toEqual({
      documents: [],
      pagination: { page: 1, page_size: 20, total: 0, total_pages: 0 },
    });
    await expect(api.getDocumentContent("s/1")).resolves.toMatchObject({ content: "# A" });
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/documents");
    expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/documents/s%2F1/content");
  });

  it("sends document pagination, server filters and directory-scoped deletion", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({
        documents: [],
        pagination: { page: 2, page_size: 6, total: 8, total_pages: 2 },
        summary: {
          total_active: 8,
          pending_documents: 2,
          needs_rebuild_documents: 3,
          graph: { pending: 1, processing: 1, ready: 5, failed: 1 },
          rag: { pending: 2, processing: 0, ready: 5, failed: 1 },
        },
      }))
      .mockResolvedValueOnce(response({ requested: 3, deleted: 3, failed: 0, documents: [], failures: [] }));
    vi.stubGlobal("fetch", fetchMock);

    await api.getDocuments(2, 6, "active", undefined, {
      directory: "研究资料",
      search: "画布 设计",
      graphStatus: "ready",
      ragStatus: "failed",
      includeSummary: true,
    });
    await api.deleteAllDocuments("研究资料");

    expect(fetchMock.mock.calls[0][0]).toBe(
      `/api/v1/documents?${new URLSearchParams({
        page: "2",
        page_size: "6",
        status: "active",
        directory: "研究资料",
        search: "画布 设计",
        graph_status: "ready",
        rag_status: "failed",
        include_summary: "true",
      }).toString()}`,
    );
    expect(fetchMock.mock.calls[1][0]).toBe(
      `/api/v1/documents?confirm=delete-all&directory=${encodeURIComponent("研究资料")}`,
    );
  });

  it("updates Markdown with a hash precondition and supports scoped bulk deletion", async () => {
    const previousHash = "a".repeat(64);
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          source_id: "s1",
          relative_path: "a.md",
          changed: true,
          previous_content_hash: previousHash,
          content_hash: "b".repeat(64),
          graph_status: "pending",
          rag_status: "pending",
        }),
      )
      .mockResolvedValueOnce(
        response({ requested: 2, deleted: 2, failed: 0, documents: [], failures: [] }),
      )
      .mockResolvedValueOnce(
        response({ requested: 2, deleted: 2, failed: 0, documents: [], failures: [] }),
      );
    vi.stubGlobal("fetch", fetchMock);

    await api.updateDocumentContent("s/1", "# Changed", previousHash);
    await api.deleteDocuments(["s1", "s2"]);
    await api.deleteAllDocuments();

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/v1/documents/s%2F1/content",
      "/api/v1/documents/delete-batch",
      "/api/v1/documents?confirm=delete-all",
    ]);
    expect(fetchMock.mock.calls[0][1].method).toBe("PUT");
    expect(JSON.parse(String(fetchMock.mock.calls[0][1].body))).toEqual({
      content: "# Changed",
      expected_content_hash: previousHash,
    });
    expect(JSON.parse(String(fetchMock.mock.calls[1][1].body))).toEqual({
      source_ids: ["s1", "s2"],
    });
    expect(fetchMock.mock.calls[2][1].method).toBe("DELETE");
  });

  it("uploads Markdown content as the JSON contract requires", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response({ source_id: "s1", filename: "a.md", path: "a.md", size: 3 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const file = new File(["# A"], "a.md", { type: "text/markdown" });

    await api.uploadFile(file);

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ filename: "a.md", content: "# A" });
  });

  it("imports binary documents through multipart without forcing a JSON content type", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response({
        source_id: "s1",
        original_filename: "guide.pdf",
        detected_format: "pdf",
        markdown_relative_path: "guide-stable.md",
        conversion_status: "completed",
        ingest_status: "completed",
        size: 4,
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const file = new File([new Uint8Array([1, 2, 3, 4])], "guide.pdf");

    await api.importFile(file);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/v1/import?ingest=true&directory=");
    expect(init.body).toBeInstanceOf(FormData);
    expect(new Headers(init.headers).has("Content-Type")).toBe(false);
  });

  it("checks and applies GitHub updates through the maintenance API", async () => {
    const updateStatus = {
      current_version: "1.0.0",
      latest_version: "1.1.0",
      update_available: true,
      force_update_available: false,
      installation_mode: "git",
      checked_at: "2026-08-02T00:00:00Z",
      worktree_clean: true,
      dirty_files: [],
      can_apply: true,
      can_force_apply: false,
      blocking_reasons: [],
      phase: "idle",
      restart_required: false,
      error: null,
      repository_url: "https://github.com/kesepain-KE/kemo-graph",
      version_url: "https://raw.githubusercontent.com/kesepain-KE/kemo-graph/main/version.yaml",
    };
    const updateJob = {
      job_id: "update-1",
      kind: "update",
      status: "queued",
      progress: 0,
      detail: "queued",
      result: null,
      error: null,
      created_at: "2026-08-02T00:00:00Z",
      started_at: null,
      finished_at: null,
      updated_at: "2026-08-02T00:00:00Z",
      events: [],
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response(updateStatus))
      .mockResolvedValueOnce(response(updateStatus))
      .mockResolvedValueOnce(response(updateJob));
    vi.stubGlobal("fetch", fetchMock);

    await api.getUpdateStatus();
    await api.checkUpdate();
    await api.applyUpdate();

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/v1/update/status",
      "/api/v1/update/check",
      "/api/v1/update/apply",
    ]);
    expect(fetchMock.mock.calls[1][1].method).toBe("POST");
    expect(fetchMock.mock.calls[2][1].method).toBe("POST");
  });

  it("sends a force flag when reinstalling the same remote version", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response({
        job_id: "update-force-1",
        kind: "update",
        status: "queued",
        progress: 0,
        detail: "queued",
        result: null,
        error: null,
        created_at: "2026-08-02T00:00:00Z",
        started_at: null,
        finished_at: null,
        updated_at: "2026-08-02T00:00:00Z",
        events: [],
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await api.applyUpdate(true);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/v1/update/apply");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ force: true });
  });

  it("requests a process-level restart and reads the replacement PID", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          restart_id: "restart-1",
          old_pid: 123,
          status: "scheduled",
          message: "scheduled",
        }),
      )
      .mockResolvedValueOnce(
        response({
          pid: 456,
          restart_available: true,
          restart_pending: false,
          version: "1.0.0",
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    await api.restartService();
    await api.getRuntimeStatus();

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/v1/system/restart",
      "/api/v1/system/runtime",
    ]);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1].body))).toEqual({
      confirm: "restart",
    });
    expect(fetchMock.mock.calls[0][1].method).toBe("POST");
  });

  it("submits ingest and graph maintenance work to persistent background jobs", async () => {
    const job = {
      job_id: "job-1",
      kind: "ingest",
      status: "queued",
      progress: 0,
      detail: "queued",
      result: null,
      error: null,
      created_at: "2026-08-01T00:00:00Z",
      started_at: null,
      finished_at: null,
      updated_at: "2026-08-01T00:00:00Z",
      events: [],
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response(job))
      .mockResolvedValueOnce(response({ ...job, kind: "summarize" }))
      .mockResolvedValueOnce(response({ ...job, kind: "organize_graph" }))
      .mockResolvedValueOnce(response({ ...job, kind: "rebuild_knowledge_base" }))
      .mockResolvedValueOnce(response({ ...job, kind: "rebuild_all" }));
    vi.stubGlobal("fetch", fetchMock);

    await api.startIngestJob(["a.md"], "both");
    await api.startSummarizeJob();
    await api.organizeGraph({ use_llm: false, summarize: false });
    await api.rebuildKnowledgeBase();
    await api.rebuildAll();

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/v1/jobs/ingest",
      "/api/v1/jobs/summarize",
      "/api/v1/maintenance/organize-graph",
      "/api/v1/maintenance/rebuild-knowledge-base",
      "/api/v1/maintenance/rebuild-all",
    ]);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1].body))).toEqual({
      paths: ["a.md"],
      mode: "both",
    });
    expect(JSON.parse(String(fetchMock.mock.calls[2][1].body))).toEqual({
      use_llm: false,
      summarize: false,
    });
    expect(fetchMock.mock.calls.every(([, init]) => init.method === "POST")).toBe(true);
  });

  it("can retry failed documents without enumerating every source path", async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({
      job_id: "job-retry",
      kind: "ingest",
      status: "queued",
      progress: 0,
      detail: "queued",
      result: null,
      error: null,
      created_at: "2026-09-13T00:00:00Z",
      started_at: null,
      finished_at: null,
      updated_at: "2026-09-13T00:00:00Z",
      events: [],
    }));
    vi.stubGlobal("fetch", fetchMock);

    await api.startIngestJob(null, "both", true);

    expect(JSON.parse(String(fetchMock.mock.calls[0][1].body))).toEqual({
      paths: null,
      mode: "both",
      retry_failed: true,
    });
  });

  it("lists jobs and encodes a job id when loading its event history", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ jobs: [] }))
      .mockResolvedValueOnce(response({ job_id: "job/1", events: [] }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.getJobs(25)).resolves.toEqual({ jobs: [] });
    await expect(api.getJob("job/1")).resolves.toMatchObject({ job_id: "job/1" });
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/jobs?limit=25");
    expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/jobs/job%2F1");
  });

  it("forces query refresh and manages shared search history", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        response({ query: "alpha", answer: "answer", retrieval: { graph: {}, rag: {} } }),
      )
      .mockResolvedValueOnce(response({ query: "alpha", results: [] }))
      .mockResolvedValueOnce(
        response({ items: [], total: 0, page: 2, page_size: 5 }),
      )
      .mockResolvedValueOnce(
        response({ cache_key: "cache/1", query_mode: "rag", result: {} }),
      )
      .mockResolvedValueOnce(response({ deleted: 2, stale_only: true }));
    vi.stubGlobal("fetch", fetchMock);

    await api.queryAnswer("alpha", { graph_depth: 4, rag_top_k: 8, force: true });
    await api.queryRag("alpha", { top_k: 8, force: true });
    await api.getSearchCache(2, 5);
    await api.getSearchCacheDetail("cache/1");
    await api.clearSearchCache(true);

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/v1/query/answer?force=true",
      "/api/v1/query/rag?force=true",
      "/api/v1/search/cache?page=2&page_size=5",
      "/api/v1/search/cache/cache%2F1",
      "/api/v1/search/cache?stale_only=true",
    ]);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1].body))).toEqual({
      query: "alpha",
      graph_depth: 4,
      rag_top_k: 8,
    });
    expect(JSON.parse(String(fetchMock.mock.calls[1][1].body))).toEqual({
      query: "alpha",
      top_k: 8,
    });
    expect(fetchMock.mock.calls[4][1].method).toBe("DELETE");
  });

  it("loads revisioned visualization pages and deterministic neighborhoods", async () => {
    const revision = "a".repeat(64);
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          revision,
          node_count: 4,
          edge_count: 3,
          group_count: 1,
          groups: [],
        }),
      )
      .mockResolvedValueOnce(
        response({
          revision,
          nodes: [],
          pagination: { page: 2, page_size: 500, total: 0, total_pages: 0 },
        }),
      )
      .mockResolvedValueOnce(
        response({
          revision,
          edges: [],
          pagination: { page: 3, page_size: 750, total: 0, total_pages: 0 },
        }),
      )
      .mockResolvedValueOnce(
        response({
          revision,
          anchor_node_id: "node/1",
          depth: 3,
          direction: "backward",
          node_limit: 400,
          edge_limit: 900,
          truncated: false,
          edges_truncated: false,
          nodes: [],
          edges: [],
          groups: [],
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    await api.graphVisualizationMeta();
    await api.graphVisualizationNodes(2, 500, revision);
    await api.graphVisualizationEdges(3, 750, revision);
    await api.graphNeighborhood("node/1", {
      depth: 3,
      direction: "backward",
      limit: 400,
      edgeLimit: 900,
      expectedRevision: revision,
    });

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/v1/graph/visualization/meta",
      `/api/v1/graph/visualization/nodes?page=2&page_size=500&expected_revision=${revision}`,
      `/api/v1/graph/visualization/edges?page=3&page_size=750&expected_revision=${revision}`,
      `/api/v1/graph/neighborhood/node%2F1?depth=3&direction=backward&limit=400&edge_limit=900&expected_revision=${revision}`,
    ]);
  });

  it("normalizes connection failures into a friendly error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("fetch failed")));

    await expect(api.getConfig()).rejects.toMatchObject({
      code: "NETWORK_ERROR",
      status: 0,
    });
  });
});
