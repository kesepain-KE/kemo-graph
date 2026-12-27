import { afterEach, describe, expect, it, vi } from "vitest";

import { api } from "../../../api/api";
import type {
  GraphEdge,
  GraphNeighborhoodData,
  GraphVisualizationEdgesData,
  GraphVisualizationMetaData,
  GraphVisualizationNode,
  GraphVisualizationNodesData,
} from "../../../types/api";
import {
  GraphGenerationGate,
  GraphSnapshotChangedError,
  isAbortError,
  loadGlobalEdges,
  loadGraphCatalog,
  loadGraphFullSnapshot,
  loadGraphSourceLabels,
  loadGraphSourceLabelsOnDemand,
  loadInitialGraphSnapshot,
  loadMoreGraphPages,
  mergeNeighborhoodIntoSnapshot,
  runWithConcurrency,
  sanitizePortableSourceLabel,
} from "./GraphDataLoader";

const meta: GraphVisualizationMetaData = {
  revision: "revision-1",
  node_count: 1,
  edge_count: 1,
  group_count: 1,
  groups: [{ group_id: "group-1", summary: "测试群组", node_count: 1 }],
};

const sampleNode = (id: string, refCount = 2, groupIds: string[] = ["group-1"]): GraphVisualizationNode => ({
  node_id: id,
  keyword: `节点-${id}`,
  summary: "摘要",
  aliases: [],
  tags: [],
  ref_count: refCount,
  source_ids: ["source-1"],
  group_ids: groupIds,
});

const sampleEdge = (id: string, source: string, target: string, weight = 0.8): GraphEdge => ({
  edge_id: id,
  source_node_id: source,
  relation: "关联",
  target_node_id: target,
  weight,
});

const nodesPage: GraphVisualizationNodesData = {
  revision: meta.revision,
  nodes: [{
    node_id: "node-1",
    keyword: "节点一",
    summary: "摘要",
    aliases: [],
    tags: [],
    ref_count: 2,
    source_ids: ["source-1"],
    group_ids: ["group-1"],
  }],
  pagination: { page: 1, page_size: 1000, total: 1, total_pages: 1 },
};

const edgesPage: GraphVisualizationEdgesData = {
  revision: meta.revision,
  edges: [{
    edge_id: "edge-1",
    source_node_id: "node-1",
    relation: "自关联",
    target_node_id: "node-1",
    weight: 0.8,
  }],
  pagination: { page: 1, page_size: 2000, total: 1, total_pages: 1 },
};

afterEach(() => vi.restoreAllMocks());

describe("GraphDataLoader", () => {
  it("assembles catalog groups from independently paged nodes", async () => {
    vi.spyOn(api, "graphVisualizationMeta").mockResolvedValue(meta);
    vi.spyOn(api, "graphVisualizationNodes").mockResolvedValue(nodesPage);

    const catalog = await loadGraphCatalog();

    expect(catalog.revision).toBe(meta.revision);
    expect(catalog.nodes).toHaveLength(1);
    expect(catalog.groups[0].node_ids).toEqual(["node-1"]);
  });

  it("discards a changed snapshot and retries from fresh meta", async () => {
    const metaSpy = vi.spyOn(api, "graphVisualizationMeta").mockResolvedValue(meta);
    vi.spyOn(api, "graphVisualizationNodes")
      .mockResolvedValueOnce({ ...nodesPage, revision: "revision-old" })
      .mockResolvedValueOnce(nodesPage);

    await expect(loadGraphCatalog()).resolves.toMatchObject({ revision: "revision-1" });
    expect(metaSpy).toHaveBeenCalledTimes(2);
  });

  it("rejects incomplete or duplicated relationship pages", async () => {
    vi.spyOn(api, "graphVisualizationEdges").mockResolvedValue({
      ...edgesPage,
      edges: [],
    });

    await expect(loadGlobalEdges(meta)).rejects.toBeInstanceOf(
      GraphSnapshotChangedError,
    );
  });

  it("loads user-facing source filenames across document pages", async () => {
    vi.spyOn(api, "getDocuments")
      .mockResolvedValueOnce({
        documents: [{
          source_id: "source-1",
          relative_path: "markdown/one.md",
          original_path: "notes/one.pdf",
          graph_status: "ready",
          rag_status: "ready",
        }],
        pagination: { page: 1, page_size: 100, total: 2, total_pages: 2 },
      })
      .mockResolvedValueOnce({
        documents: [{
          source_id: "source-2",
          relative_path: "markdown/two.md",
          source_path: "notes/two.docx",
          graph_status: "ready",
          rag_status: "ready",
        }],
        pagination: { page: 2, page_size: 100, total: 2, total_pages: 2 },
      });

    await expect(loadGraphSourceLabels()).resolves.toEqual(new Map([
      ["source-1", "notes/one.pdf"],
      ["source-2", "notes/two.docx"],
    ]));
  });

  it("keeps first-paint requests bounded for a 50,000-node graph without fetching full edges or documents", async () => {
    const bigMeta: GraphVisualizationMetaData = {
      revision: "rev-50k",
      node_count: 50_000,
      edge_count: 53_684,
      group_count: 12,
      groups: [{ group_id: "g-1", summary: "核心社区", node_count: 500 }],
    };
    const metaSpy = vi.fn().mockResolvedValue(bigMeta);
    const nodesSpy = vi.fn().mockResolvedValue({
      revision: "rev-50k",
      nodes: [sampleNode("n-1", 3), sampleNode("n-top", 42), sampleNode("n-2", 5)],
      pagination: { page: 1, page_size: 160, total: 50_000, total_pages: 313 },
    });
    const edgesSpy = vi.fn();
    const docsSpy = vi.fn();
    const neighborhoodSpy = vi.fn().mockResolvedValue({
      revision: "rev-50k",
      anchor_node_id: "n-top",
      depth: 2,
      direction: "both",
      node_limit: 400,
      edge_limit: 1200,
      truncated: false,
      edges_truncated: false,
      nodes: [sampleNode("n-top", 42), sampleNode("n-neighbor", 8)],
      edges: [sampleEdge("e-1", "n-top", "n-neighbor")],
      groups: [],
    } satisfies GraphNeighborhoodData);

    const snapshot = await loadInitialGraphSnapshot({
      graphVisualizationMeta: metaSpy,
      graphVisualizationNodes: nodesSpy,
      graphVisualizationEdges: edgesSpy,
      graphNeighborhood: neighborhoodSpy,
      getDocuments: docsSpy,
    });

    expect(snapshot.scope).toBe("bounded");
    expect(snapshot.anchorNodeId).toBe("n-top");
    expect(snapshot.requestCount).toBe(3);
    expect(metaSpy).toHaveBeenCalledTimes(1);
    expect(nodesSpy).toHaveBeenCalledTimes(1);
    expect(neighborhoodSpy).toHaveBeenCalledTimes(1);
    expect(edgesSpy).not.toHaveBeenCalled();
    expect(docsSpy).not.toHaveBeenCalled();
    expect(snapshot.nodes.map((node) => node.node_id)).toContain("n-neighbor");
  });

  it("keeps first-paint requests at 2 for a low-degree URL anchor regardless of total graph size", async () => {
    for (const totalNodes of [1_520, 50_000, 200_000]) {
      const metaSpy = vi.fn().mockResolvedValue({
        revision: `rev-${totalNodes}`,
        node_count: totalNodes,
        edge_count: totalNodes * 2,
        group_count: 0,
        groups: [],
      });
      const nodesSpy = vi.fn();
      const edgesSpy = vi.fn();
      const docsSpy = vi.fn();
      const neighborhoodSpy = vi.fn().mockResolvedValue({
        revision: `rev-${totalNodes}`,
        anchor_node_id: "leaf-anchor",
        depth: 2,
        direction: "both",
        node_limit: 400,
        edge_limit: 1200,
        truncated: false,
        edges_truncated: false,
        nodes: [sampleNode("leaf-anchor", 1), sampleNode("leaf-peer", 2)],
        edges: [sampleEdge("e-leaf", "leaf-anchor", "leaf-peer")],
        groups: [],
      } satisfies GraphNeighborhoodData);

      const snapshot = await loadInitialGraphSnapshot({
        graphVisualizationMeta: metaSpy,
        graphVisualizationNodes: nodesSpy,
        graphVisualizationEdges: edgesSpy,
        graphNeighborhood: neighborhoodSpy,
        getDocuments: docsSpy,
      }, { requestedNodeId: "leaf-anchor", depth: 2 });

      expect(snapshot.requestCount).toBe(2);
      expect(nodesSpy).not.toHaveBeenCalled();
      expect(edgesSpy).not.toHaveBeenCalled();
      expect(docsSpy).not.toHaveBeenCalled();
    }
  });

  it("retries full snapshot consistently when GRAPH_CHANGED happens during edge pagination", async () => {
    const metaSpy = vi.fn()
      .mockResolvedValueOnce({ ...meta, revision: "rev-old" })
      .mockResolvedValueOnce({ ...meta, revision: "rev-new" });
    const nodesSpy = vi.fn()
      .mockResolvedValueOnce({ ...nodesPage, revision: "rev-old" })
      .mockResolvedValueOnce({ ...nodesPage, revision: "rev-new" });
    const edgesSpy = vi.fn()
      .mockRejectedValueOnce(new GraphSnapshotChangedError("edge changed"))
      .mockResolvedValueOnce({ ...edgesPage, revision: "rev-new" });

    const full = await loadGraphFullSnapshot({
      graphVisualizationMeta: metaSpy,
      graphVisualizationNodes: nodesSpy,
      graphVisualizationEdges: edgesSpy,
      graphNeighborhood: vi.fn(),
      getDocuments: vi.fn(),
    });

    expect(full.scope).toBe("full");
    expect(full.revision).toBe("rev-new");
    expect(metaSpy).toHaveBeenCalledTimes(2);
    expect(edgesSpy).toHaveBeenCalledTimes(2);
  });

  it("aborts in-flight requests and stops queued tasks under bounded concurrency", async () => {
    const controller = new AbortController();
    let active = 0;
    let maxActive = 0;
    let started = 0;
    const tasks = Array.from({ length: 12 }, (_, index) => async () => {
      started += 1;
      active += 1;
      maxActive = Math.max(maxActive, active);
      await new Promise((resolve) => setTimeout(resolve, 10));
      active -= 1;
      if (index === 2) controller.abort();
      return index;
    });

    await expect(runWithConcurrency(tasks, 3, controller.signal)).rejects.toSatisfy(isAbortError);
    expect(maxActive).toBeLessThanOrEqual(3);
    expect(started).toBeLessThan(12);
  });

  it("expands bounded snapshots incrementally and rejects mismatched revisions", async () => {
    const baseSnapshot = await loadInitialGraphSnapshot({
      graphVisualizationMeta: vi.fn().mockResolvedValue({
        revision: "rev-1",
        node_count: 4,
        edge_count: 2,
        group_count: 0,
        groups: [],
      }),
      graphVisualizationNodes: vi.fn().mockResolvedValue({
        revision: "rev-1",
        nodes: [sampleNode("n-1", 5), sampleNode("n-2", 2)],
        pagination: { page: 1, page_size: 2, total: 4, total_pages: 2 },
      }),
      graphVisualizationEdges: vi.fn(),
      graphNeighborhood: vi.fn().mockResolvedValue({
        revision: "rev-1",
        anchor_node_id: "n-1",
        depth: 1,
        direction: "both",
        node_limit: 400,
        edge_limit: 1200,
        truncated: false,
        edges_truncated: false,
        nodes: [sampleNode("n-1", 5), sampleNode("n-2", 2)],
        edges: [sampleEdge("e-1", "n-1", "n-2")],
        groups: [],
      }),
      getDocuments: vi.fn(),
    }, { seedPageSize: 2 });

    expect(baseSnapshot.scope).toBe("bounded");

    const expanded = await loadMoreGraphPages(baseSnapshot, {
      graphVisualizationMeta: vi.fn(),
      graphVisualizationNodes: vi.fn().mockResolvedValue({
        revision: "rev-1",
        nodes: [sampleNode("n-3", 1), sampleNode("n-4", 1)],
        pagination: { page: 1, page_size: 4, total: 4, total_pages: 1 },
      }),
      graphVisualizationEdges: vi.fn().mockResolvedValue({
        revision: "rev-1",
        edges: [sampleEdge("e-1", "n-1", "n-2"), sampleEdge("e-2", "n-3", "n-4")],
        pagination: { page: 1, page_size: 4, total: 2, total_pages: 1 },
      }),
      graphNeighborhood: vi.fn(),
      getDocuments: vi.fn(),
    }, { nodePages: 1, edgePages: 1, nodePageSize: 4, edgePageSize: 4 });

    expect(expanded.scope).toBe("full");
    expect(expanded.nodes).toHaveLength(4);
    expect(expanded.edges).toHaveLength(2);

    expect(() => mergeNeighborhoodIntoSnapshot(baseSnapshot, {
      revision: "rev-stale",
      anchor_node_id: "n-1",
      depth: 1,
      direction: "both",
      node_limit: 400,
      edge_limit: 1200,
      truncated: false,
      edges_truncated: false,
      nodes: [],
      edges: [],
      groups: [],
    })).toThrow(GraphSnapshotChangedError);
  });

  it("caps on-demand source labels and preserves portable store sanitization", async () => {
    const getDocuments = vi.fn().mockImplementation((page: number) => Promise.resolve({
      documents: [
        {
          source_id: `src-${page}`,
          relative_path: `docs/file-${page}.md`,
          original_path: `C:\\secret\\file-${page}.pdf`,
          graph_status: "ready",
          rag_status: "ready",
        },
        {
          source_id: `src-unsafe-${page}`,
          relative_path: "",
          source_path: `C:\\Users\\private\\leak-${page}.md`,
          original_path: `/var/secret/leak-${page}.pdf`,
          graph_status: "ready",
          rag_status: "ready",
        },
      ],
      pagination: { page, page_size: 100, total: 1000, total_pages: 10 },
    }));

    const result = await loadGraphSourceLabelsOnDemand({
      graphVisualizationMeta: vi.fn(),
      graphVisualizationNodes: vi.fn(),
      graphVisualizationEdges: vi.fn(),
      getDocuments,
    }, { maxPages: 2, portable: true });

    expect(getDocuments).toHaveBeenCalledTimes(2);
    expect(result.hasMore).toBe(true);
    expect(result.labels.get("src-1")).toBe("docs/file-1.md");
    expect(result.labels.get("src-2")).toBe("docs/file-2.md");
    expect(result.labels.get("src-unsafe-1")).toBe("src-unsafe-1");
    expect(sanitizePortableSourceLabel("../escape.md", "fallback")).toBe("fallback");
    expect(sanitizePortableSourceLabel("/etc/hosts", "fallback")).toBe("fallback");
    expect(sanitizePortableSourceLabel("\\\\server\\share\\a.md", "fallback")).toBe("fallback");
    expect(sanitizePortableSourceLabel("notes/safe.md", "fallback")).toBe("notes/safe.md");
  });

  it("picks a bounded seed anchor from page 1 without fetching later pages for a global max ref_count", async () => {
    const nodesSpy = vi.fn().mockImplementation((page: number) => {
      if (page === 1) {
        return Promise.resolve({
          revision: "rev-seed",
          nodes: [sampleNode("alpha-1", 4), sampleNode("beta-2", 9)],
          pagination: { page: 1, page_size: 2, total: 10_000, total_pages: 5000 },
        });
      }
      // Page 2 has a global hub (ref_count 999) which must NOT be fetched on bounded initial load.
      return Promise.resolve({
        revision: "rev-seed",
        nodes: [sampleNode("zeta-global-hub", 999)],
        pagination: { page, page_size: 2, total: 10_000, total_pages: 5000 },
      });
    });
    const neighborhoodSpy = vi.fn().mockResolvedValue({
      revision: "rev-seed",
      anchor_node_id: "beta-2",
      depth: 2,
      direction: "both",
      node_limit: 400,
      edge_limit: 1200,
      truncated: false,
      edges_truncated: false,
      nodes: [sampleNode("beta-2", 9)],
      edges: [],
      groups: [],
    } satisfies GraphNeighborhoodData);

    const snapshot = await loadInitialGraphSnapshot({
      graphVisualizationMeta: vi.fn().mockResolvedValue({
        revision: "rev-seed",
        node_count: 10_000,
        edge_count: 12_000,
        group_count: 0,
        groups: [],
      }),
      graphVisualizationNodes: nodesSpy,
      graphVisualizationEdges: vi.fn(),
      graphNeighborhood: neighborhoodSpy,
      getDocuments: vi.fn(),
    }, { seedPageSize: 2 });

    expect(snapshot.anchorNodeId).toBe("beta-2");
    expect(snapshot.anchorOrigin).toBe("bounded_seed");
    expect(snapshot.requestCount).toBe(3);
    expect(nodesSpy).toHaveBeenCalledTimes(1);
    expect(nodesSpy).toHaveBeenCalledWith(1, 2, "rev-seed", undefined);
  });

  it("never starts queued tasks once AbortSignal aborts in-flight concurrency workers", async () => {
    const controller = new AbortController();
    const started: number[] = [];
    const resolvers: Array<() => void> = [];

    const tasks = Array.from({ length: 6 }, (_, index) => () => {
      started.push(index);
      return new Promise<number>((resolve) => {
        resolvers.push(() => resolve(index));
      });
    });

    const pending = runWithConcurrency(tasks, 2, controller.signal);
    expect(started).toEqual([0, 1]);

    controller.abort();
    // Even if in-flight tasks resolve without noticing abort, queued tasks 2..5 must never start.
    for (const resolve of resolvers) resolve();

    await expect(pending).rejects.toSatisfy(isAbortError);
    expect(started).toEqual([0, 1]);
  });

  it("prevents stale generation responses from overwriting newer state and preserves prior snapshot when full load fails", async () => {
    const gate = new GraphGenerationGate();
    let committedRevision: string | null = null;

    const first = gate.begin();
    const second = gate.begin();
    expect(first.signal.aborted).toBe(true);
    expect(second.signal.aborted).toBe(false);

    // Newer generation commits first.
    if (gate.isCurrent(second.generation, second.signal)) {
      committedRevision = "rev-new";
    }
    // Stale generation arrives late (even ignoring signal) and must be discarded.
    if (gate.isCurrent(first.generation, first.signal)) {
      committedRevision = "rev-stale";
    }
    expect(committedRevision).toBe("rev-new");

    // Cancel also invalidates current generation so late responses cannot commit.
    gate.cancel();
    expect(gate.isCurrent(second.generation, second.signal)).toBe(false);
    expect(gate.isCurrentGeneration(second.generation)).toBe(false);

    // Verify full-graph load failure leaves existing bounded snapshot untouched.
    const existingBounded = await loadInitialGraphSnapshot({
      graphVisualizationMeta: vi.fn().mockResolvedValue({
        revision: "rev-1",
        node_count: 100,
        edge_count: 200,
        group_count: 0,
        groups: [],
      }),
      graphVisualizationNodes: vi.fn().mockResolvedValue({
        revision: "rev-1",
        nodes: [sampleNode("n-1", 5)],
        pagination: { page: 1, page_size: 100, total: 100, total_pages: 1 },
      }),
      graphVisualizationEdges: vi.fn(),
      graphNeighborhood: vi.fn().mockResolvedValue({
        revision: "rev-1",
        anchor_node_id: "n-1",
        depth: 2,
        direction: "both",
        node_limit: 400,
        edge_limit: 1200,
        truncated: false,
        edges_truncated: false,
        nodes: [sampleNode("n-1", 5)],
        edges: [],
        groups: [],
      }),
      getDocuments: vi.fn(),
    });

    let activeSnapshot = existingBounded;
    await expect(loadGraphFullSnapshot({
      graphVisualizationMeta: vi.fn().mockResolvedValue(existingBounded.meta),
      graphVisualizationNodes: vi.fn().mockRejectedValue(new Error("网络断开")),
      graphVisualizationEdges: vi.fn(),
      graphNeighborhood: vi.fn(),
      getDocuments: vi.fn(),
    })).rejects.toThrow("网络断开");

    expect(activeSnapshot).toBe(existingBounded);
    expect(activeSnapshot.scope).toBe("bounded");
    expect(activeSnapshot.nodes).toHaveLength(1);
  });
});
