import { api, ApiClientError } from "../../../api/api";
import type {
  GraphEdge,
  GraphGroup,
  GraphNeighborhoodData,
  GraphVisualizationMetaData,
  GraphVisualizationNode,
} from "../../../types/api";

export type GraphReader = Pick<
  typeof api,
  | "graphVisualizationMeta"
  | "graphVisualizationNodes"
  | "graphVisualizationEdges"
  | "graphNeighborhood"
  | "getDocuments"
>;

export type GraphCatalogReader = Pick<
  typeof api,
  | "graphVisualizationMeta"
  | "graphVisualizationNodes"
  | "graphVisualizationEdges"
  | "getDocuments"
>;

const NODE_PAGE_SIZE = 1000;
const EDGE_PAGE_SIZE = 2000;
const SNAPSHOT_ATTEMPTS = 3;
const DEFAULT_CONCURRENCY = 4;

export const DEFAULT_INITIAL_LOAD_BUDGET = {
  seedPageSize: 160,
  localNodeLimit: 400,
  localEdgeLimit: 1200,
  expandNodePageSize: 500,
  expandEdgePageSize: 1000,
  maxConcurrency: DEFAULT_CONCURRENCY,
  sourceLabelMaxPages: 3,
} as const;

export class GraphSnapshotChangedError extends Error {
  readonly code = "GRAPH_CHANGED";

  constructor(message = "知识图谱在分页加载期间发生变化") {
    super(message);
    this.name = "GraphSnapshotChangedError";
  }
}

export type GraphCatalog = {
  revision: string;
  nodes: GraphVisualizationNode[];
  groups: GraphGroup[];
  meta: GraphVisualizationMetaData;
};

export type GraphDataScope = "bounded" | "full";
export type GraphAnchorOrigin = "requested" | "bounded_seed" | "full_snapshot" | "none";

export type GraphLoadProgress = {
  stage: "meta" | "seed" | "neighborhood" | "nodes" | "edges";
  completed: number;
  total: number;
};

export type GraphLoadedSnapshot = {
  scope: GraphDataScope;
  revision: string;
  meta: GraphVisualizationMetaData;
  nodes: GraphVisualizationNode[];
  edges: GraphEdge[];
  groups: GraphGroup[];
  anchorNodeId: string | null;
  anchorOrigin: GraphAnchorOrigin;
  neighborhood: GraphNeighborhoodData | null;
  loadedNodePages: number;
  loadedEdgePages: number;
  nodePageSize: number;
  edgePageSize: number;
  totalNodePages: number;
  totalEdgePages: number;
  requestCount: number;
};

/**
 * Coordinates AbortController cancellation and monotonic generation checks so
 * stale or cancelled async responses can never overwrite newer graph state.
 */
export class GraphGenerationGate {
  private controller: AbortController | null = null;
  private generation = 0;

  begin(): { generation: number; signal: AbortSignal } {
    this.controller?.abort();
    const controller = new AbortController();
    this.controller = controller;
    this.generation += 1;
    return { generation: this.generation, signal: controller.signal };
  }

  cancel(): void {
    this.controller?.abort();
    this.controller = null;
    this.generation += 1;
  }

  isCurrent(generation: number, signal?: AbortSignal): boolean {
    return generation === this.generation && !signal?.aborted;
  }

  isCurrentGeneration(generation: number): boolean {
    return generation === this.generation;
  }
}

export function sanitizePortableSourceLabel(
  candidate: string | null | undefined,
  fallbackId: string,
): string {
  const trimmed = candidate?.trim();
  if (!trimmed) return fallbackId;
  // Portable views must never expose host absolute paths, UNC shares, or traversal segments.
  if (
    /^[a-zA-Z]:[\\/]/.test(trimmed)
    || trimmed.startsWith("/")
    || trimmed.startsWith("\\")
    || /(?:^|[\\/])\.\.(?:[\\/]|$)/.test(trimmed)
  ) {
    return fallbackId;
  }
  return trimmed;
}

export type LoadRequestOptions = {
  signal?: AbortSignal;
  concurrency?: number;
  onProgress?: (progress: GraphLoadProgress) => void;
};

export type InitialSnapshotOptions = {
  requestedNodeId?: string | null;
  depth?: number;
  seedPageSize?: number;
  localNodeLimit?: number;
  localEdgeLimit?: number;
  signal?: AbortSignal;
  onProgress?: (progress: GraphLoadProgress) => void;
};

export type ExpandSnapshotOptions = {
  nodePages?: number;
  edgePages?: number;
  nodePageSize?: number;
  edgePageSize?: number;
  concurrency?: number;
  signal?: AbortSignal;
  onProgress?: (progress: GraphLoadProgress) => void;
};

export type SourceLabelOptions = {
  maxPages?: number;
  pageSize?: number;
  concurrency?: number;
  portable?: boolean;
  signal?: AbortSignal;
};

export type SourceLabelResult = {
  labels: Map<string, string>;
  loadedPages: number;
  totalPages: number;
  hasMore: boolean;
};

export function isAbortError(caught: unknown): boolean {
  if (caught instanceof DOMException && caught.name === "AbortError") return true;
  if (caught instanceof Error && caught.name === "AbortError") return true;
  return (
    typeof caught === "object"
    && caught !== null
    && "name" in caught
    && caught.name === "AbortError"
  );
}

export function isNodeNotFoundError(caught: unknown): boolean {
  return (
    (caught instanceof ApiClientError && (caught.code === "NOT_FOUND" || caught.status === 404))
    || (
      typeof caught === "object"
      && caught !== null
      && "code" in caught
      && caught.code === "NOT_FOUND"
    )
  );
}

export async function runWithConcurrency<T>(
  tasks: Array<() => Promise<T>>,
  concurrency = DEFAULT_CONCURRENCY,
  signal?: AbortSignal,
): Promise<T[]> {
  signal?.throwIfAborted();
  if (tasks.length === 0) return [];
  const limit = Math.max(1, Math.min(Math.floor(concurrency), tasks.length));
  const results = new Array<T>(tasks.length);
  let cursor = 0;
  let stopped = false;

  const worker = async () => {
    while (!stopped) {
      signal?.throwIfAborted();
      const index = cursor;
      cursor += 1;
      if (index >= tasks.length) return;
      try {
        results[index] = await tasks[index]();
      } catch (caught) {
        stopped = true;
        throw caught;
      }
    }
  };

  try {
    await Promise.all(Array.from({ length: limit }, () => worker()));
  } catch (caught) {
    stopped = true;
    throw caught;
  }
  signal?.throwIfAborted();
  return results;
}

export async function loadGraphCatalog(
  client: GraphCatalogReader = api,
  options: LoadRequestOptions = {},
): Promise<GraphCatalog> {
  let lastError: unknown = null;
  for (let attempt = 0; attempt < SNAPSHOT_ATTEMPTS; attempt += 1) {
    options.signal?.throwIfAborted();
    try {
      return await loadGraphCatalogSnapshot(client, options);
    } catch (caught) {
      if (isAbortError(caught)) throw caught;
      lastError = caught;
      if (!isGraphRevisionChanged(caught)) throw caught;
    }
  }
  throw lastError ?? new GraphSnapshotChangedError();
}

async function loadGraphCatalogSnapshot(
  client: GraphCatalogReader,
  options: LoadRequestOptions = {},
): Promise<GraphCatalog> {
  const { signal, concurrency = DEFAULT_CONCURRENCY, onProgress } = options;
  onProgress?.({ stage: "meta", completed: 0, total: 1 });
  const meta = await client.graphVisualizationMeta(signal);
  onProgress?.({ stage: "meta", completed: 1, total: 1 });
  const pages = Math.ceil(meta.node_count / NODE_PAGE_SIZE);
  let completed = 0;
  const responses = await runWithConcurrency(
    Array.from({ length: pages }, (_, index) => async () => {
      const response = await client.graphVisualizationNodes(
        index + 1,
        NODE_PAGE_SIZE,
        meta.revision,
        signal,
      );
      completed += 1;
      onProgress?.({ stage: "nodes", completed, total: pages });
      return response;
    }),
    concurrency,
    signal,
  );
  const nodes = responses.flatMap((response) => response.nodes);
  assertSnapshotPages(
    meta.revision,
    meta.node_count,
    responses.map((response) => ({
      revision: response.revision,
      total: response.pagination.total,
    })),
    nodes.map((node) => node.node_id),
    "节点",
  );
  return {
    revision: meta.revision,
    nodes,
    groups: buildGroupsWithMembers(meta.groups, nodes),
    meta,
  };
}

export async function loadGlobalEdges(
  meta: GraphVisualizationMetaData,
  client: GraphCatalogReader = api,
  options: LoadRequestOptions = {},
): Promise<GraphEdge[]> {
  const { signal, concurrency = DEFAULT_CONCURRENCY, onProgress } = options;
  const pages = Math.ceil(meta.edge_count / EDGE_PAGE_SIZE);
  let completed = 0;
  const responses = await runWithConcurrency(
    Array.from({ length: pages }, (_, index) => async () => {
      const response = await client.graphVisualizationEdges(
        index + 1,
        EDGE_PAGE_SIZE,
        meta.revision,
        signal,
      );
      completed += 1;
      onProgress?.({ stage: "edges", completed, total: pages });
      return response;
    }),
    concurrency,
    signal,
  );
  const edges = responses.flatMap((response) => response.edges);
  assertSnapshotPages(
    meta.revision,
    meta.edge_count,
    responses.map((response) => ({
      revision: response.revision,
      total: response.pagination.total,
    })),
    edges.map((edge) => edge.edge_id),
    "关系",
  );
  return edges;
}

export async function loadGraphFullSnapshot(
  client: GraphReader = api,
  options: LoadRequestOptions = {},
): Promise<GraphLoadedSnapshot> {
  let lastError: unknown = null;
  for (let attempt = 0; attempt < SNAPSHOT_ATTEMPTS; attempt += 1) {
    options.signal?.throwIfAborted();
    try {
      const catalog = await loadGraphCatalogSnapshot(client, options);
      const edges = await loadGlobalEdges(catalog.meta, client, options);
      const totalNodePages = Math.ceil(catalog.meta.node_count / NODE_PAGE_SIZE);
      const totalEdgePages = Math.ceil(catalog.meta.edge_count / EDGE_PAGE_SIZE);
      const anchorNodeId = pickDefaultAnchorId(catalog.nodes);
      return {
        scope: "full",
        revision: catalog.revision,
        meta: catalog.meta,
        nodes: catalog.nodes,
        edges,
        groups: catalog.groups,
        anchorNodeId,
        anchorOrigin: anchorNodeId ? "full_snapshot" : "none",
        neighborhood: null,
        loadedNodePages: totalNodePages,
        loadedEdgePages: totalEdgePages,
        nodePageSize: NODE_PAGE_SIZE,
        edgePageSize: EDGE_PAGE_SIZE,
        totalNodePages,
        totalEdgePages,
        requestCount: 1 + totalNodePages + totalEdgePages,
      };
    } catch (caught) {
      if (isAbortError(caught)) throw caught;
      lastError = caught;
      if (!isGraphRevisionChanged(caught)) throw caught;
    }
  }
  throw lastError ?? new GraphSnapshotChangedError();
}

export async function loadInitialGraphSnapshot(
  client: GraphReader = api,
  options: InitialSnapshotOptions = {},
): Promise<GraphLoadedSnapshot> {
  const {
    requestedNodeId = null,
    depth = 2,
    seedPageSize = DEFAULT_INITIAL_LOAD_BUDGET.seedPageSize,
    localNodeLimit = DEFAULT_INITIAL_LOAD_BUDGET.localNodeLimit,
    localEdgeLimit = DEFAULT_INITIAL_LOAD_BUDGET.localEdgeLimit,
    signal,
    onProgress,
  } = options;

  let lastError: unknown = null;
  for (let attempt = 0; attempt < SNAPSHOT_ATTEMPTS; attempt += 1) {
    signal?.throwIfAborted();
    try {
      let requestCount = 0;
      onProgress?.({ stage: "meta", completed: 0, total: 1 });
      const meta = await client.graphVisualizationMeta(signal);
      requestCount += 1;
      onProgress?.({ stage: "meta", completed: 1, total: 1 });

      const expandNodePageSize = DEFAULT_INITIAL_LOAD_BUDGET.expandNodePageSize;
      const expandEdgePageSize = DEFAULT_INITIAL_LOAD_BUDGET.expandEdgePageSize;
      const totalNodePages = Math.ceil(meta.node_count / expandNodePageSize);
      const totalEdgePages = Math.ceil(meta.edge_count / expandEdgePageSize);

      if (meta.node_count === 0) {
        return {
          scope: "full",
          revision: meta.revision,
          meta,
          nodes: [],
          edges: [],
          groups: meta.groups.map((group) => ({ ...group, node_ids: [] })),
          anchorNodeId: null,
          anchorOrigin: "none",
          neighborhood: null,
          loadedNodePages: 0,
          loadedEdgePages: 0,
          nodePageSize: expandNodePageSize,
          edgePageSize: expandEdgePageSize,
          totalNodePages: 0,
          totalEdgePages: 0,
          requestCount,
        };
      }

      if (requestedNodeId) {
        try {
          onProgress?.({ stage: "neighborhood", completed: 0, total: 1 });
          const neighborhood = await client.graphNeighborhood(requestedNodeId, {
            depth,
            direction: "both",
            limit: localNodeLimit,
            edgeLimit: localEdgeLimit,
            expectedRevision: meta.revision,
            signal,
          });
          requestCount += 1;
          onProgress?.({ stage: "neighborhood", completed: 1, total: 1 });
          if (neighborhood.revision !== meta.revision) {
            throw new GraphSnapshotChangedError("局部邻域快照版本不一致");
          }
          const nodes = dedupeNodes(neighborhood.nodes);
          const edges = dedupeEdges(neighborhood.edges);
          const complete = nodes.length >= meta.node_count && edges.length >= meta.edge_count;
          return {
            scope: complete ? "full" : "bounded",
            revision: meta.revision,
            meta,
            nodes,
            edges,
            groups: buildGroupsWithMembers(meta.groups, nodes),
            anchorNodeId: requestedNodeId,
            anchorOrigin: "requested",
            neighborhood,
            loadedNodePages: 0,
            loadedEdgePages: 0,
            nodePageSize: expandNodePageSize,
            edgePageSize: expandEdgePageSize,
            totalNodePages,
            totalEdgePages,
            requestCount,
          };
        } catch (caught) {
          if (isAbortError(caught) || isGraphRevisionChanged(caught)) throw caught;
          if (!isNodeNotFoundError(caught)) throw caught;
          // Requested node no longer exists; fall through to bounded seed page.
        }
      }

      const boundedSeedSize = Math.max(1, Math.min(seedPageSize, meta.node_count));
      onProgress?.({ stage: "seed", completed: 0, total: 1 });
      const seedResponse = await client.graphVisualizationNodes(
        1,
        boundedSeedSize,
        meta.revision,
        signal,
      );
      requestCount += 1;
      onProgress?.({ stage: "seed", completed: 1, total: 1 });
      if (
        seedResponse.revision !== meta.revision
        || seedResponse.pagination.total !== meta.node_count
      ) {
        throw new GraphSnapshotChangedError("种子节点快照版本不一致");
      }

      // Bounded seed anchor: picked from the keyword-ordered first seed page without
      // scanning the entire graph. Not guaranteed to be the global maximum ref_count node.
      const anchorNodeId = pickBoundedSeedAnchorId(seedResponse.nodes);
      let neighborhood: GraphNeighborhoodData | null = null;
      if (anchorNodeId) {
        onProgress?.({ stage: "neighborhood", completed: 0, total: 1 });
        neighborhood = await client.graphNeighborhood(anchorNodeId, {
          depth,
          direction: "both",
          limit: localNodeLimit,
          edgeLimit: localEdgeLimit,
          expectedRevision: meta.revision,
          signal,
        });
        requestCount += 1;
        onProgress?.({ stage: "neighborhood", completed: 1, total: 1 });
        if (neighborhood.revision !== meta.revision) {
          throw new GraphSnapshotChangedError("锚点邻域快照版本不一致");
        }
      }

      const nodes = dedupeNodes([
        ...(neighborhood?.nodes ?? []),
        ...seedResponse.nodes,
      ]);
      const edges = dedupeEdges(neighborhood?.edges ?? []);
      const complete = nodes.length >= meta.node_count && edges.length >= meta.edge_count;
      return {
        scope: complete ? "full" : "bounded",
        revision: meta.revision,
        meta,
        nodes,
        edges,
        groups: buildGroupsWithMembers(meta.groups, nodes),
        anchorNodeId,
        anchorOrigin: anchorNodeId ? (complete ? "full_snapshot" : "bounded_seed") : "none",
        neighborhood,
        loadedNodePages: boundedSeedSize >= expandNodePageSize ? 1 : 0,
        loadedEdgePages: 0,
        nodePageSize: expandNodePageSize,
        edgePageSize: expandEdgePageSize,
        totalNodePages,
        totalEdgePages,
        requestCount,
      };
    } catch (caught) {
      if (isAbortError(caught)) throw caught;
      lastError = caught;
      if (!isGraphRevisionChanged(caught)) throw caught;
    }
  }
  throw lastError ?? new GraphSnapshotChangedError();
}

export async function loadMoreGraphPages(
  snapshot: GraphLoadedSnapshot,
  client: GraphReader = api,
  options: ExpandSnapshotOptions = {},
): Promise<GraphLoadedSnapshot> {
  if (snapshot.scope === "full") return snapshot;
  const {
    nodePages = 1,
    edgePages = 1,
    nodePageSize = snapshot.nodePageSize || DEFAULT_INITIAL_LOAD_BUDGET.expandNodePageSize,
    edgePageSize = snapshot.edgePageSize || DEFAULT_INITIAL_LOAD_BUDGET.expandEdgePageSize,
    concurrency = 2,
    signal,
    onProgress,
  } = options;
  signal?.throwIfAborted();

  const totalNodePages = Math.ceil(snapshot.meta.node_count / nodePageSize);
  const totalEdgePages = Math.ceil(snapshot.meta.edge_count / edgePageSize);
  const nextNodeStart = snapshot.loadedNodePages + 1;
  const nextNodeEnd = Math.min(totalNodePages, snapshot.loadedNodePages + Math.max(0, nodePages));
  const nextEdgeStart = snapshot.loadedEdgePages + 1;
  const nextEdgeEnd = Math.min(totalEdgePages, snapshot.loadedEdgePages + Math.max(0, edgePages));

  const nodeTasks: Array<() => Promise<{ revision: string; total: number; nodes: GraphVisualizationNode[] }>> = [];
  for (let page = nextNodeStart; page <= nextNodeEnd; page += 1) {
    nodeTasks.push(async () => {
      const response = await client.graphVisualizationNodes(
        page,
        nodePageSize,
        snapshot.revision,
        signal,
      );
      return {
        revision: response.revision,
        total: response.pagination.total,
        nodes: response.nodes,
      };
    });
  }

  const edgeTasks: Array<() => Promise<{ revision: string; total: number; edges: GraphEdge[] }>> = [];
  for (let page = nextEdgeStart; page <= nextEdgeEnd; page += 1) {
    edgeTasks.push(async () => {
      const response = await client.graphVisualizationEdges(
        page,
        edgePageSize,
        snapshot.revision,
        signal,
      );
      return {
        revision: response.revision,
        total: response.pagination.total,
        edges: response.edges,
      };
    });
  }

  if (nodeTasks.length === 0 && edgeTasks.length === 0) {
    const complete = snapshot.nodes.length >= snapshot.meta.node_count
      && snapshot.edges.length >= snapshot.meta.edge_count;
    return complete ? { ...snapshot, scope: "full" } : snapshot;
  }

  onProgress?.({ stage: "nodes", completed: 0, total: nodeTasks.length + edgeTasks.length });
  const [nodeResponses, edgeResponses] = await Promise.all([
    runWithConcurrency(nodeTasks, concurrency, signal),
    runWithConcurrency(edgeTasks, concurrency, signal),
  ]);
  onProgress?.({
    stage: "edges",
    completed: nodeTasks.length + edgeTasks.length,
    total: nodeTasks.length + edgeTasks.length,
  });

  if (nodeResponses.some((response) => (
    response.revision !== snapshot.revision
    || response.total !== snapshot.meta.node_count
  ))) {
    throw new GraphSnapshotChangedError("增量节点快照版本不一致");
  }
  if (edgeResponses.some((response) => (
    response.revision !== snapshot.revision
    || response.total !== snapshot.meta.edge_count
  ))) {
    throw new GraphSnapshotChangedError("增量关系快照版本不一致");
  }

  const mergedNodes = dedupeNodes([
    ...snapshot.nodes,
    ...nodeResponses.flatMap((response) => response.nodes),
  ]);
  const mergedEdges = dedupeEdges([
    ...snapshot.edges,
    ...edgeResponses.flatMap((response) => response.edges),
  ]);
  const loadedNodePages = Math.max(snapshot.loadedNodePages, nextNodeEnd);
  const loadedEdgePages = Math.max(snapshot.loadedEdgePages, nextEdgeEnd);
  const complete = (
    (loadedNodePages >= totalNodePages && mergedNodes.length >= snapshot.meta.node_count)
    && (loadedEdgePages >= totalEdgePages && mergedEdges.length >= snapshot.meta.edge_count)
  );

  return {
    ...snapshot,
    scope: complete ? "full" : "bounded",
    nodes: mergedNodes,
    edges: mergedEdges,
    groups: buildGroupsWithMembers(snapshot.meta.groups, mergedNodes),
    loadedNodePages,
    loadedEdgePages,
    nodePageSize,
    edgePageSize,
    totalNodePages,
    totalEdgePages,
    requestCount: snapshot.requestCount + nodeTasks.length + edgeTasks.length,
  };
}

export function mergeNeighborhoodIntoSnapshot(
  snapshot: GraphLoadedSnapshot,
  neighborhood: GraphNeighborhoodData,
): GraphLoadedSnapshot {
  if (neighborhood.revision !== snapshot.revision) {
    throw new GraphSnapshotChangedError("邻域快照与当前图谱版本不一致");
  }
  const mergedNodes = dedupeNodes([...snapshot.nodes, ...neighborhood.nodes]);
  const mergedEdges = dedupeEdges([...snapshot.edges, ...neighborhood.edges]);
  const complete = mergedNodes.length >= snapshot.meta.node_count
    && mergedEdges.length >= snapshot.meta.edge_count;
  return {
    ...snapshot,
    scope: snapshot.scope === "full" || complete ? "full" : "bounded",
    nodes: mergedNodes,
    edges: mergedEdges,
    groups: buildGroupsWithMembers(snapshot.meta.groups, mergedNodes),
    anchorNodeId: neighborhood.anchor_node_id,
    neighborhood,
  };
}

export async function loadGraphSourceLabels(
  client: GraphCatalogReader = api,
  options: SourceLabelOptions = {},
): Promise<Map<string, string>> {
  const result = await loadGraphSourceLabelsOnDemand(client, {
    ...options,
    maxPages: options.maxPages ?? Number.POSITIVE_INFINITY,
  });
  return result.labels;
}

export async function loadGraphSourceLabelsOnDemand(
  client: GraphCatalogReader = api,
  options: SourceLabelOptions = {},
): Promise<SourceLabelResult> {
  const {
    maxPages = DEFAULT_INITIAL_LOAD_BUDGET.sourceLabelMaxPages,
    pageSize = 100,
    concurrency = 2,
    portable = false,
    signal,
  } = options;
  signal?.throwIfAborted();
  const first = await client.getDocuments(1, pageSize, "all", signal);
  const totalPages = Math.max(1, first.pagination.total_pages);
  const targetPages = Number.isFinite(maxPages)
    ? Math.max(1, Math.min(totalPages, Math.floor(maxPages)))
    : totalPages;

  const remaining = targetPages > 1
    ? await runWithConcurrency(
      Array.from(
        { length: targetPages - 1 },
        (_, index) => () => client.getDocuments(index + 2, pageSize, "all", signal),
      ),
      concurrency,
      signal,
    )
    : [];

  const labels = new Map<string, string>();
  for (const page of [first, ...remaining]) {
    for (const document of page.documents) {
      const display = portable
        ? sanitizePortableSourceLabel(document.relative_path || document.source_path, document.source_id)
        : (document.source_path || document.original_path || document.relative_path || document.source_id);
      labels.set(document.source_id, display);
    }
  }
  return {
    labels,
    loadedPages: targetPages,
    totalPages,
    hasMore: targetPages < totalPages,
  };
}

export function isGraphRevisionChanged(caught: unknown): boolean {
  return caught instanceof GraphSnapshotChangedError
    || (caught instanceof ApiClientError && caught.code === "GRAPH_CHANGED")
    || (
      typeof caught === "object"
      && caught !== null
      && "code" in caught
      && caught.code === "GRAPH_CHANGED"
    );
}

/**
 * Picks the highest ref_count anchor from a bounded keyword-ordered seed page
 * (preserving original page order on ties). Intentionally bounded: does not
 * scan the full graph to locate a global maximum ref_count entity.
 */
export function pickBoundedSeedAnchorId(nodes: GraphVisualizationNode[]): string | null {
  if (nodes.length === 0) return null;
  let best = nodes[0];
  for (let index = 1; index < nodes.length; index += 1) {
    if (nodes[index].ref_count > best.ref_count) best = nodes[index];
  }
  return best.node_id;
}

export const pickDefaultAnchorId = pickBoundedSeedAnchorId;

function buildGroupsWithMembers(
  groups: GraphGroup[],
  nodes: GraphVisualizationNode[],
): GraphGroup[] {
  const members = new Map<string, string[]>();
  for (const node of nodes) {
    for (const groupId of node.group_ids) {
      const groupMembers = members.get(groupId);
      if (groupMembers) groupMembers.push(node.node_id);
      else members.set(groupId, [node.node_id]);
    }
  }
  return groups.map((group) => ({
    ...group,
    node_ids: [...(members.get(group.group_id) ?? [])].sort(),
  }));
}

function dedupeNodes(nodes: GraphVisualizationNode[]): GraphVisualizationNode[] {
  const byId = new Map<string, GraphVisualizationNode>();
  for (const node of nodes) {
    if (!byId.has(node.node_id)) byId.set(node.node_id, node);
  }
  return [...byId.values()];
}

function dedupeEdges(edges: GraphEdge[]): GraphEdge[] {
  const byId = new Map<string, GraphEdge>();
  for (const edge of edges) {
    if (!byId.has(edge.edge_id)) byId.set(edge.edge_id, edge);
  }
  return [...byId.values()];
}

function assertSnapshotPages(
  expectedRevision: string,
  expectedTotal: number,
  pages: Array<{ revision: string; total: number }>,
  ids: string[],
  itemLabel: string,
): void {
  if (pages.some((page) => (
    page.revision !== expectedRevision || page.total !== expectedTotal
  ))) {
    throw new GraphSnapshotChangedError(`${itemLabel}分页快照版本不一致`);
  }
  if (ids.length !== expectedTotal || new Set(ids).size !== ids.length) {
    throw new GraphSnapshotChangedError(`${itemLabel}分页数据不完整或包含重复项`);
  }
}
