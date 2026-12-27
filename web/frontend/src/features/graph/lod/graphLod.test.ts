import { describe, expect, it } from "vitest";

import type {
  GraphEdge,
  GraphGroup,
  GraphVisualizationMetaData,
  GraphVisualizationNode,
} from "../../../types/api";
import {
  applySvgHardLimits,
  COMMUNITY_NODE_PREFIX,
  extractCommunityGroupId,
  LOD_BUDGETS,
  maxNodeRefCount,
  projectGraphForLod,
  SVG_HARD_LIMITS,
} from "./graphLod";

function makeNodes(count: number): GraphVisualizationNode[] {
  return Array.from({ length: count }, (_, index) => ({
    node_id: `node-${index}`,
    keyword: index === 0 ? "核心概念" : `实体 ${index}`,
    summary: `摘要 ${index}`,
    aliases: [],
    tags: [],
    weight: 0.5,
    ref_count: (index % 15) + 1,
    source_ids: [`src-${index % 5}`],
    group_ids: [`g-${index % 3}`],
  }));
}

function makeEdges(count: number, nodeCount: number): GraphEdge[] {
  return Array.from({ length: count }, (_, index) => ({
    edge_id: `edge-${index}`,
    source_node_id: `node-${index % nodeCount}`,
    relation: "关联",
    target_node_id: `node-${(index + 1) % nodeCount}`,
    weight: 0.2 + ((index % 8) * 0.1),
  }));
}

describe("graphLod", () => {
  it("projects communities and inter-community relations at L0", () => {
    const groups: GraphGroup[] = [
      { group_id: "g-0", summary: "前端渲染与交互。详细说明", node_count: 10, node_ids: ["node-0", "node-3"] },
      { group_id: "g-1", summary: "后端索引与存储", node_count: 8, node_ids: ["node-1", "node-4"] },
      { group_id: "g-2", summary: "向量检索", node_count: 5, node_ids: ["node-2"] },
    ];
    const nodes = makeNodes(6);
    const edges = makeEdges(6, 6);
    const meta: GraphVisualizationMetaData = {
      revision: "rev-1",
      node_count: 500,
      edge_count: 800,
      group_count: 3,
      groups,
    };

    const projection = projectGraphForLod({
      lodLevel: "community",
      dataScope: "bounded",
      meta,
      nodes,
      edges,
      groups,
      selectedId: "node-0",
      highlightedIds: new Set(),
      relatedNodeIds: new Set(["node-0", "node-1"]),
      neighborhood: null,
      maxRefCount: maxNodeRefCount(nodes),
    });

    expect(projection.effectiveLod).toBe("community");
    expect(projection.nodes).toHaveLength(3);
    expect(projection.nodes[0].node_id).toBe(`${COMMUNITY_NODE_PREFIX}g-0`);
    expect(extractCommunityGroupId(projection.nodes[0].node_id)).toBe("g-0");
    expect(projection.nodeKindsOverride?.get(`${COMMUNITY_NODE_PREFIX}g-0`)).toBe("group");
    expect(projection.edges.length).toBeGreaterThan(0);
    expect(projection.truncated).toBe(true);
  });

  it("falls back visibly from community LOD to core entities when no groups exist", () => {
    const nodes = makeNodes(30);
    const edges = makeEdges(40, 30);
    const projection = projectGraphForLod({
      lodLevel: "community",
      dataScope: "bounded",
      meta: { revision: "rev", node_count: 1520, edge_count: 1632, group_count: 0, groups: [] },
      nodes,
      edges,
      groups: [],
      selectedId: "node-0",
      highlightedIds: new Set(),
      relatedNodeIds: new Set(["node-0"]),
      neighborhood: null,
      maxRefCount: maxNodeRefCount(nodes),
    });

    expect(projection.effectiveLod).toBe("core");
    expect(projection.fallbackNotice).toContain("社区摘要");
    expect(projection.nodes.length).toBeLessThanOrEqual(LOD_BUDGETS.core.maxNodes);
  });

  it("enforces standard LOD node and edge budgets even when dataScope is full, preserving selected/highlighted nodes and truncation reasons", () => {
    const nodes = makeNodes(2400);
    // Ensure nodes 0..597 are the highest ref_count cluster so their 6000 edges remain induced after the 600-node cap.
    for (let i = 0; i < 598; i += 1) {
      nodes[i] = { ...nodes[i], ref_count: 50 };
    }
    nodes[2399] = { ...nodes[2399], ref_count: 1, keyword: "低引选中节点" };
    nodes[2398] = { ...nodes[2398], ref_count: 1, keyword: "低引高亮节点" };
    const edges: GraphEdge[] = [];
    for (let i = 0; i < 6000; i += 1) {
      edges.push({
        edge_id: `dense-${i}`,
        source_node_id: `node-${i % 598}`,
        relation: "关联",
        target_node_id: `node-${(i + 1 + Math.floor(i / 598)) % 598}`,
        weight: 0.2 + ((i % 7) * 0.1),
      });
    }
    edges.push({
      edge_id: "selected-edge",
      source_node_id: "node-2399",
      relation: "核心直连",
      target_node_id: "node-2398",
      weight: 0.1,
    });

    const projection = projectGraphForLod({
      lodLevel: "standard",
      dataScope: "full",
      meta: { revision: "rev", node_count: 2400, edge_count: edges.length, group_count: 0, groups: [] },
      nodes,
      edges,
      groups: [],
      selectedId: "node-2399",
      highlightedIds: new Set(["node-2398"]),
      relatedNodeIds: new Set(),
      neighborhood: null,
      maxRefCount: maxNodeRefCount(nodes),
    });

    expect(projection.effectiveLod).toBe("standard");
    expect(projection.nodes).toHaveLength(LOD_BUDGETS.standard.maxNodes);
    expect(projection.edges).toHaveLength(LOD_BUDGETS.standard.maxEdges);
    expect(projection.truncated).toBe(true);
    expect(projection.truncationReasons.some((reason) => reason.includes("主要实体已筛选"))).toBe(true);
    expect(projection.truncationReasons.some((reason) => reason.includes("主要实体已限制"))).toBe(true);
    const ids = new Set(projection.nodes.map((node) => node.node_id));
    expect(ids.has("node-2399")).toBe(true);
    expect(ids.has("node-2398")).toBe(true);
    expect(projection.edges.some((edge) => edge.edge_id === "selected-edge")).toBe(true);
  });

  it("allows full graph rendering only under local_detail when dataScope is full", () => {
    const nodes = makeNodes(900);
    const edges = makeEdges(1800, 900);
    const projection = projectGraphForLod({
      lodLevel: "local_detail",
      dataScope: "full",
      meta: { revision: "rev", node_count: 900, edge_count: 1800, group_count: 0, groups: [] },
      nodes,
      edges,
      groups: [],
      selectedId: "node-0",
      highlightedIds: new Set(),
      relatedNodeIds: new Set(),
      neighborhood: null,
      maxRefCount: maxNodeRefCount(nodes),
    });

    expect(projection.effectiveLod).toBe("local_detail");
    expect(projection.nodes).toHaveLength(900);
    expect(projection.edges).toHaveLength(1800);
    expect(projection.truncated).toBe(false);
  });

  it("enforces SVG hard element caps while keeping selected, highlighted, and related nodes", () => {
    const nodes = makeNodes(1520);
    const edges = makeEdges(1632, 1520);
    const result = applySvgHardLimits(nodes, edges, {
      selectedId: "node-1519",
      highlightedIds: new Set(["node-1500"]),
      relatedNodeIds: new Set(["node-1518"]),
    });

    expect(result.truncated).toBe(true);
    expect(result.nodes.length).toBeLessThanOrEqual(SVG_HARD_LIMITS.maxNodes);
    expect(result.edges.length).toBeLessThanOrEqual(SVG_HARD_LIMITS.maxEdges);
    expect(result.omittedNodes).toBe(1520 - SVG_HARD_LIMITS.maxNodes);
    const ids = new Set(result.nodes.map((node) => node.node_id));
    expect(ids.has("node-1519")).toBe(true);
    expect(ids.has("node-1500")).toBe(true);
    expect(ids.has("node-1518")).toBe(true);
  });
});
