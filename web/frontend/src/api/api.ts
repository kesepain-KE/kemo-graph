import type {
  AnswerQueryData,
  QueryProgressData,
  ApiEnvelope,
  ConfigData,
  ModelCatalogData,
  DeleteDocumentData,
  DocumentBatchDeleteData,
  DocumentContentData,
  DocumentContentUpdateData,
  DocumentListData,
  LibraryData,
  LibraryEntry,
  OriginalPreview,
  ProcessedDocument,
  LogCategory,
  RuntimeLogs,
  FullGraphData,
  GlobalQueryData,
  GraphNeighborhoodData,
  GraphNodeDetails,
  GraphNodeSearchData,
  GraphQueryData,
  GraphVisualizationEdgesData,
  GraphVisualizationMetaData,
  GraphVisualizationNodesData,
  HybridQueryData,
  IngestData,
  IngestMode,
  ImportData,
  MaintenanceJob,
  MaintenanceJobListData,
  RagQueryData,
  RestartData,
  RuntimeStatusData,
  SearchCacheClearData,
  SearchCacheDetailData,
  SearchCacheListData,
  StatusData,
  UploadData,
  UpdateStatusData,
} from "../types/api";

const API_BASE = import.meta.env.VITE_API_BASE ?? "/api/v1";
const DEFAULT_TIMEOUT_MS = 30_000;

type RequestOptions = RequestInit & { timeoutMs?: number | null };

export class ApiClientError extends Error {
  readonly code: string;
  readonly status: number;

  constructor(message: string, code = "INTERNAL", status = 500) {
    super(message);
    this.name = "ApiClientError";
    this.code = code;
    this.status = status;
  }
}

export function submissionError(error: unknown): string {
  if (error instanceof ApiClientError && (error.status === 0 || error.status >= 500 || error.code === "INVALID_RESPONSE")) {
    return "未确认提交结果，服务端可能仍在执行。请先查看运行记录，不要重复提交。";
  }
  return error instanceof Error ? error.message : "无法确认提交结果，请先核查任务状态。";
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, signal: callerSignal, ...init } = options;
  callerSignal?.throwIfAborted();
  const controller = new AbortController();
  const abortFromCaller = () => controller.abort(callerSignal?.reason);
  callerSignal?.addEventListener("abort", abortFromCaller, { once: true });
  const timeout = timeoutMs === null
    ? null
    : globalThis.setTimeout(() => controller.abort(), timeoutMs);

  let response: Response | undefined;
  let envelope: ApiEnvelope<T>;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      signal: controller.signal,
      headers: {
        Accept: "application/json",
        ...(init.body && !(init.body instanceof FormData)
          ? { "Content-Type": "application/json" }
          : {}),
        ...init.headers,
      },
    });
    envelope = (await response.json()) as ApiEnvelope<T>;
  } catch {
    callerSignal?.throwIfAborted();
    if (controller.signal.aborted) {
      throw new ApiClientError("请求超时，请稍后重试。", "TIMEOUT", 0);
    }
    if (response) {
      throw new ApiClientError(
        `后端返回了非 JSON 响应（HTTP ${response.status}）`,
        "INVALID_RESPONSE",
        response.status,
      );
    }
    throw new ApiClientError(
      "无法连接后端服务，请确认 kemo-graph 已启动。",
      "NETWORK_ERROR",
      0,
    );
  } finally {
    if (timeout !== null) globalThis.clearTimeout(timeout);
    callerSignal?.removeEventListener("abort", abortFromCaller);
  }

  callerSignal?.throwIfAborted();
  if (!response.ok || !envelope.ok) {
    const error = envelope.ok ? null : envelope.error;
    throw new ApiClientError(
      error?.message ?? `请求失败（HTTP ${response.status}）`,
      error?.code ?? "INTERNAL",
      response.status,
    );
  }
  return envelope.data;
}

type Transport = typeof request;

export function readEndpoints(request: Transport) {
  return {
    status: () => request<StatusData>("/status", { timeoutMs: 5_000 }),
    graphVisualizationMeta: (signal?: AbortSignal) =>
      request<GraphVisualizationMetaData>("/graph/visualization/meta", { signal }),
    searchGraphNodes: (query: string, offset = 0, signal?: AbortSignal) =>
      request<GraphNodeSearchData>(`/graph/search?${new URLSearchParams({ query, offset: String(offset), limit: "20" })}`, { signal }),
    getNode: (nodeId: string, signal?: AbortSignal) =>
      request<GraphNodeDetails>(`/nodes/${encodeURIComponent(nodeId)}`, { signal }),
    graphVisualizationNodes: (
      page = 1,
      pageSize = 1000,
      expectedRevision?: string,
      signal?: AbortSignal,
    ) => {
      const parameters = new URLSearchParams({
        page: String(page),
        page_size: String(pageSize),
      });
      if (expectedRevision) parameters.set("expected_revision", expectedRevision);
      return request<GraphVisualizationNodesData>(
        `/graph/visualization/nodes?${parameters.toString()}`,
        { signal },
      );
    },
    graphVisualizationEdges: (
      page = 1,
      pageSize = 2000,
      expectedRevision?: string,
      signal?: AbortSignal,
    ) => {
      const parameters = new URLSearchParams({
        page: String(page),
        page_size: String(pageSize),
      });
      if (expectedRevision) parameters.set("expected_revision", expectedRevision);
      return request<GraphVisualizationEdgesData>(
        `/graph/visualization/edges?${parameters.toString()}`,
        { signal },
      );
    },
    graphNeighborhood: (
      nodeId: string,
      options: {
        depth?: number;
        direction?: "forward" | "backward" | "both";
        limit?: number;
        edgeLimit?: number;
        expectedRevision?: string;
        signal?: AbortSignal;
      } = {},
    ) => {
      const parameters = new URLSearchParams();
      if (options.depth !== undefined) parameters.set("depth", String(options.depth));
      if (options.direction) parameters.set("direction", options.direction);
      if (options.limit !== undefined) parameters.set("limit", String(options.limit));
      if (options.edgeLimit !== undefined) {
        parameters.set("edge_limit", String(options.edgeLimit));
      }
      if (options.expectedRevision) {
        parameters.set("expected_revision", options.expectedRevision);
      }
      const query = parameters.size ? `?${parameters.toString()}` : "";
      return request<GraphNeighborhoodData>(
        `/graph/neighborhood/${encodeURIComponent(nodeId)}${query}`,
        { signal: options.signal },
      );
    },
    getDocuments: (
      page = 1,
      pageSize = 20,
      status?: "active" | "pending" | "all",
      signal?: AbortSignal,
      options?: {
        directory?: string;
        search?: string;
        graphStatus?: string;
        ragStatus?: string;
        includeSummary?: boolean;
      },
    ) => {
      const parameters = new URLSearchParams();
      if (page !== 1) parameters.set("page", String(page));
      if (pageSize !== 20) parameters.set("page_size", String(pageSize));
      if (status) parameters.set("status", status);
      if (options?.directory !== undefined) parameters.set("directory", options.directory);
      if (options?.search) parameters.set("search", options.search);
      if (options?.graphStatus && options.graphStatus !== "all") parameters.set("graph_status", options.graphStatus);
      if (options?.ragStatus && options.ragStatus !== "all") parameters.set("rag_status", options.ragStatus);
      if (options?.includeSummary) parameters.set("include_summary", "true");
      const query = parameters.size ? `?${parameters.toString()}` : "";
      return request<DocumentListData>(`/documents${query}`, { signal });
    },
    getProcessedDocument: (sourceId: string, signal?: AbortSignal) =>
      request<ProcessedDocument>(`/documents/${encodeURIComponent(sourceId)}/processed`, { signal }),
  };
}

export const api = {
  ...readEndpoints(request),
  getUpdateStatus: () =>
    request<UpdateStatusData>("/update/status", { timeoutMs: 5_000 }),
  checkUpdate: () =>
    request<UpdateStatusData>("/update/check", { method: "POST", timeoutMs: 15_000 }),
  applyUpdate: (force = false) =>
    request<MaintenanceJob>("/update/apply", {
      method: "POST",
      ...(force ? { body: JSON.stringify({ force: true }) } : {}),
      timeoutMs: 15_000,
    }),
  getRuntimeStatus: () =>
    request<RuntimeStatusData>("/system/runtime", { timeoutMs: 3_000 }),
  getSystemLogs: (category: LogCategory, date: string, signal?: AbortSignal) =>
    request<RuntimeLogs>(`/system/logs?${new URLSearchParams({ category, date, limit: "200" })}`, { signal, timeoutMs: 10_000 }),
  getQueryProgress: (id: string, signal?: AbortSignal) =>
    request<QueryProgressData>(`/query/progress/${encodeURIComponent(id)}`, { signal, timeoutMs: 3_000 }),
  restartService: () =>
    request<RestartData>("/system/restart", {
      method: "POST",
      body: JSON.stringify({ confirm: "restart" }),
      timeoutMs: 10_000,
    }),
  ingest: (paths: string[] | null = null, mode: IngestMode = "both") =>
    request<IngestData>("/ingest", {
      method: "POST",
      body: JSON.stringify({ paths, mode }),
      timeoutMs: null,
    }),
  startIngestJob: (paths: string[] | null = null, mode: IngestMode = "both", retryFailed = false) =>
    request<MaintenanceJob>("/jobs/ingest", {
      method: "POST",
      body: JSON.stringify({ paths, mode, ...(retryFailed ? { retry_failed: true } : {}) }),
    }),
  startSummarizeJob: () =>
    request<MaintenanceJob>("/jobs/summarize", { method: "POST" }),
  organizeGraph: (options: { use_llm?: boolean; summarize?: boolean } = {}) =>
    request<MaintenanceJob>("/maintenance/organize-graph", {
      method: "POST",
      body: JSON.stringify({
        use_llm: options.use_llm ?? true,
        summarize: options.summarize ?? true,
      }),
    }),
  rebuildKnowledgeBase: () =>
    request<MaintenanceJob>("/maintenance/rebuild-knowledge-base", { method: "POST" }),
  rebuildAll: () =>
    request<MaintenanceJob>("/maintenance/rebuild-all", { method: "POST" }),
  getJobs: (limit = 100, signal?: AbortSignal) =>
    request<MaintenanceJobListData>(`/jobs?limit=${limit}`, { signal, timeoutMs: 5_000 }),
  getJob: (jobId: string) =>
    request<MaintenanceJob>(`/jobs/${encodeURIComponent(jobId)}`, { timeoutMs: 5_000 }),
  queryGraph: (
    query: string,
    options: {
      depth?: number;
      direction?: string;
      confidence?: number;
      force?: boolean;
    } = {},
    progressId?: string,
  ) => {
    const { force = false, ...payload } = options;
    return request<GraphQueryData>(`/query/graph${force ? "?force=true" : ""}`, {
      method: "POST",
      ...(progressId ? { headers: { "X-Kemo-Progress-Id": progressId } } : {}),
      body: JSON.stringify({ query, ...payload }),
      timeoutMs: 2 * 60_000,
    });
  },
  queryRag: (
    query: string,
    options: { top_k?: number; threshold?: number; force?: boolean } = {},
    progressId?: string,
  ) => {
    const { force = false, ...payload } = options;
    return request<RagQueryData>(`/query/rag${force ? "?force=true" : ""}`, {
      method: "POST",
      ...(progressId ? { headers: { "X-Kemo-Progress-Id": progressId } } : {}),
      body: JSON.stringify({ query, ...payload }),
      timeoutMs: 2 * 60_000,
    });
  },
  queryHybrid: (
    query: string,
    options: {
      graph_depth?: number;
      rag_top_k?: number;
      graph_confidence?: number;
      rag_threshold?: number;
      force?: boolean;
    } = {},
    progressId?: string,
  ) => {
    const { force = false, ...payload } = options;
    return request<HybridQueryData>(`/query/hybrid${force ? "?force=true" : ""}`, {
      method: "POST",
      ...(progressId ? { headers: { "X-Kemo-Progress-Id": progressId } } : {}),
      body: JSON.stringify({ query, ...payload }),
      timeoutMs: 2 * 60_000,
    });
  },
  queryAnswer: (
    query: string,
    options: {
      graph_depth?: number;
      rag_top_k?: number;
      graph_confidence?: number;
      rag_threshold?: number;
      force?: boolean;
    } = {},
    progressId?: string,
  ) => {
    const { force = false, ...payload } = options;
    return request<AnswerQueryData>(`/query/answer${force ? "?force=true" : ""}`, {
      method: "POST",
      ...(progressId ? { headers: { "X-Kemo-Progress-Id": progressId } } : {}),
      body: JSON.stringify({ query, ...payload }),
      timeoutMs: 3 * 60_000,
    });
  },
  queryGlobal: (
    query: string,
    options: { top_k?: number; force?: boolean } = {},
    progressId?: string,
  ) => {
    const { force = false, ...payload } = options;
    return request<GlobalQueryData>(`/query/global${force ? "?force=true" : ""}`, {
      method: "POST",
      ...(progressId ? { headers: { "X-Kemo-Progress-Id": progressId } } : {}),
      body: JSON.stringify({ query, ...payload }),
      timeoutMs: 2 * 60_000,
    });
  },
  getSearchCache: (page = 1, pageSize = 20) => {
    const parameters = new URLSearchParams({
      page: String(page),
      page_size: String(pageSize),
    });
    return request<SearchCacheListData>(`/search/cache?${parameters.toString()}`);
  },
  getSearchCacheDetail: (cacheKey: string) =>
    request<SearchCacheDetailData>(`/search/cache/${encodeURIComponent(cacheKey)}`),
  clearSearchCache: (staleOnly = false) =>
    request<SearchCacheClearData>(
      `/search/cache${staleOnly ? "?stale_only=true" : ""}`,
      { method: "DELETE" },
    ),
  fullGraph: (nodesPage?: number, nodesPageSize = 100) => {
    const query = nodesPage === undefined
      ? ""
      : `?nodes_page=${nodesPage}&nodes_page_size=${nodesPageSize}`;
    return request<FullGraphData>(`/graph${query}`);
  },
  updateNodeSummary: (nodeId: string, summary: string, expectedSummary: string) =>
    request<GraphNodeDetails>(`/nodes/${encodeURIComponent(nodeId)}`, {
      method: "PATCH", body: JSON.stringify({ summary, expected_summary: expectedSummary }),
    }),
  deleteNode: (nodeId: string) =>
    request<{ deleted_node_id: string }>(`/nodes/${encodeURIComponent(nodeId)}`, { method: "DELETE" }),
  deleteDocument: (sourceId: string) =>
    request<DeleteDocumentData>(`/documents/${encodeURIComponent(sourceId)}`, {
      method: "DELETE",
    }),
  getLibrary: (directory = "", search = "", signal?: AbortSignal) =>
    request<LibraryData>(`/library?${new URLSearchParams({ directory, search })}`, { signal }),
  refreshLibrary: () =>
    request<{ updated: string[]; deleted: string[]; errors: Array<{ path: string; message: string }> }>("/library/refresh", {
      method: "POST", body: JSON.stringify({}), timeoutMs: null,
    }),
  createLibraryEntry: (directory: string, name: string, kind: "file" | "directory") =>
    request<LibraryEntry>("/library/entries", { method: "POST", body: JSON.stringify({ directory, name, kind }) }),
  moveLibraryEntry: (path: string, destination: string) =>
    request<{ path: string }>("/library/entries", { method: "PATCH", body: JSON.stringify({ path, destination }) }),
  transferLibraryEntry: (path: string, directory: string, mode: "copy" | "cut", conflict: "error" | "keep_both" = "error") =>
    request<{ path: string }>("/library/transfer", {
      method: "POST", body: JSON.stringify({ path, directory, mode, conflict }), timeoutMs: null,
    }),
  deleteLibraryEntry: (path: string) =>
    request<{ deleted: string }>("/library/entries", { method: "DELETE", body: JSON.stringify({ path }), timeoutMs: null }),
  buildLibraryEntry: (path: string, reprocess = false) =>
    request<MaintenanceJob>("/library/build", { method: "POST", body: JSON.stringify({ path, reprocess }) }),
  previewOriginal: (path: string, signal?: AbortSignal) =>
    request<OriginalPreview>(`/library/preview?${new URLSearchParams({ path })}`, { signal }),
  originalUrl: (path: string, download = false) =>
    `${API_BASE}/library/original?${new URLSearchParams({ path, download: String(download) })}`,
  sourceLocation: (sourceId: string) =>
    request<{ path: string }>(`/documents/${encodeURIComponent(sourceId)}/source`),
  getDocumentContent: (sourceId: string) =>
    request<DocumentContentData>(
      `/documents/${encodeURIComponent(sourceId)}/content`,
    ),
  updateProcessedDocument: (sourceId: string, content: string, expectedContentHash: string) =>
    request<ProcessedDocument & { changed: boolean }>(`/documents/${encodeURIComponent(sourceId)}/processed`, {
      method: "PUT",
      body: JSON.stringify({ content, expected_content_hash: expectedContentHash }),
    }),
  rebuildDocument: (sourceId: string) =>
    request<MaintenanceJob>(`/documents/${encodeURIComponent(sourceId)}/rebuild`, { method: "POST" }),
  retryFailedBuilds: () =>
    request<MaintenanceJob>("/build/retry-failed", { method: "POST" }),
  updateDocumentContent: (
    sourceId: string,
    content: string,
    expectedContentHash?: string,
  ) =>
    request<DocumentContentUpdateData>(
      `/documents/${encodeURIComponent(sourceId)}/content`,
      {
        method: "PUT",
        body: JSON.stringify({
          content,
          expected_content_hash: expectedContentHash ?? null,
        }),
        timeoutMs: 2 * 60_000,
      },
    ),
  deleteDocuments: (sourceIds: string[]) =>
    request<DocumentBatchDeleteData>("/documents/delete-batch", {
      method: "POST",
      body: JSON.stringify({ source_ids: sourceIds }),
      timeoutMs: 2 * 60_000,
    }),
  deleteAllDocuments: (directory?: string) =>
    request<DocumentBatchDeleteData>(
      `/documents?confirm=delete-all${directory !== undefined ? `&directory=${encodeURIComponent(directory)}` : ""}`,
      {
        method: "DELETE",
        timeoutMs: null,
      },
    ),
  getConfig: () => request<ConfigData>("/config"),
  getModels: (signal?: AbortSignal) =>
    request<ModelCatalogData>("/config/models", { signal }),
  saveConfig: (config: ConfigData) =>
    request<ConfigData>("/config", {
      method: "PUT",
      body: JSON.stringify(config),
    }),
  uploadFile: async (file: File) =>
    request<UploadData>("/upload", {
      method: "POST",
      body: JSON.stringify({ filename: file.name, content: await file.text() }),
      timeoutMs: 2 * 60_000,
    }),
  importFile: (file: File, ingestAfterImport = true, directory = "") => {
    const body = new FormData();
    body.append("file", file, file.name);
    return request<ImportData>(`/import?ingest=${ingestAfterImport}&directory=${encodeURIComponent(directory)}`, {
      method: "POST",
      body,
      timeoutMs: null,
    });
  },
};
