import { describe, expect, it } from "vitest";

import type { GraphEdge } from "../../../types/api";
import { GraphSpatialIndex } from "./spatialIndex";

describe("GraphSpatialIndex", () => {
  it("detects node protection radii accurately", () => {
    const index = new GraphSpatialIndex();
    const posX = new Float32Array([100, 600, 1200]);
    const posY = new Float32Array([100, 400, 800]);
    const radii = new Float32Array([30, 35, 40]);
    index.rebuildNodes(posX, posY, radii, 3);

    expect(index.isPointInsideNodeProtection(125, 100, 12, posX, posY, radii)).toBe(true);
    expect(index.isPointInsideNodeProtection(160, 100, 12, posX, posY, radii)).toBe(false);
    expect(index.isPointInsideNodeProtection(1245, 800, 12, posX, posY, radii)).toBe(true);
  });

  it("retains both local edges and oversized cross-screen edges in bounds and point queries", () => {
    const index = new GraphSpatialIndex();
    const posX = new Float32Array([0, 120, 0, 10_000]);
    const posY = new Float32Array([0, 80, 50, 10_000]);
    const nodeIndex = new Map([
      ["a", 0],
      ["b", 1],
      ["c", 2],
      ["d", 3],
    ]);
    const edges: GraphEdge[] = [
      { edge_id: "short", source_node_id: "a", relation: "r", target_node_id: "b", weight: 0.8 },
      { edge_id: "long", source_node_id: "c", relation: "r", target_node_id: "d", weight: 0.9 },
    ];
    index.rebuildEdges(edges, nodeIndex, posX, posY, 10_000);

    const midHits = index.queryEdgesNearPoint(5000, 5000, 20);
    expect(midHits).toContain(1);

    const originHits = index.queryEdgesInBounds({ minX: -50, minY: -50, maxX: 150, maxY: 150 });
    expect(originHits).toContain(0);
    expect(originHits).toContain(1);
  });
});
