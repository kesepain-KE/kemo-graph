import { describe, expect, it } from "vitest";

import type { GraphEdge, GraphNode } from "../../types/api";
import { buildReadableRelationPaths, formatRelationPath } from "./relationPaths";

const nodes = new Map<string, GraphNode>(["a", "b", "c"].map((nodeId) => [
  nodeId,
  {
    node_id: nodeId,
    keyword: nodeId.toLocaleUpperCase(),
    summary: "",
    aliases: [],
    tags: [],
    ref_count: 1,
  },
]));
const edges: GraphEdge[] = [
  {
    edge_id: "ab",
    source_node_id: "a",
    relation: "依赖",
    target_node_id: "b",
    weight: 0.9,
  },
  {
    edge_id: "bc",
    source_node_id: "b",
    relation: "产生",
    target_node_id: "c",
    weight: 0.7,
  },
];

describe("readable graph paths", () => {
  it("formats directed one-hop and two-hop paths", () => {
    expect(formatRelationPath(edges.slice(0, 1), nodes)).toBe("A →[依赖]→ B");
    expect(formatRelationPath(edges, nodes)).toBe("A →[依赖]→ B →[产生]→ C");
  });

  it("includes direct and chained paths around the selected anchor", () => {
    const paths = buildReadableRelationPaths("b", edges, nodes);
    expect(paths.map((path) => path.text)).toContain("A →[依赖]→ B →[产生]→ C");
    expect(buildReadableRelationPaths("a", edges, nodes).map((p) => p.text)).toContain("A →[依赖]→ B →[产生]→ C");
    expect(buildReadableRelationPaths("c", edges, nodes).map((p) => p.text)).toContain("A →[依赖]→ B →[产生]→ C");
  });

  it("stays fast for a low-degree anchor even when an unrelated super-hub exists", () => {
    const bigEdges: GraphEdge[] = [...edges];
    for (let i = 0; i < 2000; i += 1) {
      bigEdges.push({
        edge_id: `hub-in-${i}`,
        source_node_id: `in-${i}`,
        relation: "流入",
        target_node_id: "hub",
        weight: 0.5,
      });
      bigEdges.push({
        edge_id: `hub-out-${i}`,
        source_node_id: "hub",
        relation: "流出",
        target_node_id: `out-${i}`,
        weight: 0.5,
      });
    }
    const started = performance.now();
    const paths = buildReadableRelationPaths("a", bigEdges, nodes, 24);
    const elapsed = performance.now() - started;
    expect(paths.map((path) => path.text)).toContain("A →[依赖]→ B →[产生]→ C");
    expect(elapsed).toBeLessThan(100);
  });
});
