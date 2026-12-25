import { api, readEndpoints, request } from "./api";
import type { LibraryEntry, MaintenanceJob } from "../types/api";

export type Store = {
  store_id: string;
  display_name: string;
  kind: "default" | "portable";
  scope: string | null;
  available: boolean;
  read_only: boolean;
};
export type Catalog = { stores: Store[]; warnings: string[] };
export type ViewJob = Omit<MaintenanceJob, "status"> & { status: MaintenanceJob["status"] | "interrupted" };
export type LibraryView = "processed" | "originals";
export type Entry = Pick<LibraryEntry, "name" | "path" | "kind" | "source_id">;
export type Evidence = {
  items: Array<{
    source_id: string; chunk_id: string; relative_path: string; text: string;
    time_basis: "source_updated_at" | "origin_modified_at" | "unknown"; source_time: string | null;
  }>;
  has_more: boolean;
};

export const getStores = (signal: AbortSignal) => request<Catalog>("/stores", { signal });
export const validId = (id: string) => /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(id);

export function createStoreClient(id: string) {
  const portable = id !== "default";
  if (portable && !validId(id)) throw new Error("知识库标识无效");
  let scope = new AbortController();
  const scoped = (view: boolean) => async <T>(path: string, options: NonNullable<Parameters<typeof request>[1]> = {}) => {
    const signal = options.signal ? AbortSignal.any([scope.signal, options.signal]) : scope.signal;
    const init = { ...options, signal };
    if (!view) {
      const result = await request<T>(path, init);
      signal.throwIfAborted();
      return result;
    }
    const data = await request<{ store_id: string; result: T }>(`/views/${id}${path}`, init);
    signal.throwIfAborted();
    if (data.store_id !== id) throw new Error("响应知识库不匹配，已拒绝加载");
    return data.result;
  };
  const view = scoped(true);
  const jobList = (limit: number) => view<{ jobs: ViewJob[] }>(`/jobs?limit=${limit}`, { timeoutMs: 5000 });
  const jobDetail = (jobId: string) => view<ViewJob>(`/jobs/${encodeURIComponent(jobId)}`, { timeoutMs: 5000 });
  // The default task panel retains legacy events. Only the view can confirm a restart.
  async function defaultJobs(limit: number): Promise<{ jobs: ViewJob[] }> {
    const { signal } = scope;
    const { jobs } = await api.getJobs(limit, signal);
    signal.throwIfAborted();
    if (!jobs.some(job => job.status === "failed")) return { jobs };
    const projection = await jobList(limit);
    const interrupted = new Set(projection.jobs.filter(job => job.status === "interrupted").map(job => job.job_id));
    return { jobs: jobs.map(job => interrupted.has(job.job_id) ? { ...job, status: "interrupted" } : job) };
  }
  return {
    ...readEndpoints(scoped(portable)),
    abortAll() {
      scope.abort();
      scope = new AbortController();
    },
    getJobs: portable ? jobList : defaultJobs,
    getJob: jobDetail,
    library: (kind: LibraryView, directory: string, search: string, signal: AbortSignal) =>
      view<{ entries: Entry[] }>(`/library?${new URLSearchParams({ view: kind, directory, search })}`, { signal }),
    evidence: (params: { query: string; since?: string; until?: string; include_unknown: boolean }, signal: AbortSignal) =>
      view<Evidence>("/evidence", { method: "POST", body: JSON.stringify({ ...params, mode: "literal" }), signal }),
  };
}
