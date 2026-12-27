import type { GraphEdge } from "../../../types/api";
import { isPointInsideCircle } from "./hitTesting";

export type WorldBounds = {
  minX: number;
  minY: number;
  maxX: number;
  maxY: number;
};

const MAX_CELLS_PER_EDGE = 16;

function packCellKey(cx: number, cy: number): number {
  return (cx + 1_048_576) * 2_097_152 + (cy + 1_048_576);
}

/**
 * Lightweight 2D spatial grid index for node protection hit-testing and
 * edge AABB viewport culling / pointer picking.
 *
 * Cross-screen edges spanning more than MAX_CELLS_PER_EDGE grid cells are
 * stored in an oversized bucket so long edges are never dropped during culling
 * or picking.
 */
export class GraphSpatialIndex {
  private nodeCellSize = 128;
  private maxNodeRadius = 48;
  private readonly nodeBuckets = new Map<number, number[]>();

  private edgeCellSize = 256;
  private readonly edgeBuckets = new Map<number, number[]>();
  private readonly oversizedEdges: number[] = [];
  private edgeStamp = new Uint32Array(0);
  private currentStamp = 0;

  private nodeCount = 0;
  private edgeCount = 0;

  rebuildNodes(
    posX: Float32Array,
    posY: Float32Array,
    radii: Float32Array,
    count: number,
  ): void {
    this.nodeBuckets.clear();
    this.nodeCount = count;
    if (count === 0) return;

    let maxRadius = 16;
    for (let index = 0; index < count; index += 1) {
      if (radii[index] > maxRadius) maxRadius = radii[index];
    }
    this.maxNodeRadius = maxRadius;
    this.nodeCellSize = Math.max(64, Math.ceil(maxRadius * 2.5));

    const invCell = 1 / this.nodeCellSize;
    for (let index = 0; index < count; index += 1) {
      const cx = Math.floor(posX[index] * invCell);
      const cy = Math.floor(posY[index] * invCell);
      const key = packCellKey(cx, cy);
      const bucket = this.nodeBuckets.get(key);
      if (bucket) bucket.push(index);
      else this.nodeBuckets.set(key, [index]);
    }
  }

  rebuildEdges(
    edges: ReadonlyArray<GraphEdge>,
    nodeIndexById: ReadonlyMap<string, number>,
    posX: Float32Array,
    posY: Float32Array,
    worldWidth: number,
  ): void {
    this.edgeBuckets.clear();
    this.oversizedEdges.length = 0;
    this.edgeCount = edges.length;
    if (this.edgeStamp.length < edges.length) {
      this.edgeStamp = new Uint32Array(edges.length);
      this.currentStamp = 0;
    }
    if (edges.length === 0) return;

    const targetCellsPerSide = Math.max(8, Math.min(64, Math.ceil(Math.sqrt(edges.length / 6))));
    this.edgeCellSize = Math.max(120, Math.ceil(Math.max(1000, worldWidth) / targetCellsPerSide));
    const invCell = 1 / this.edgeCellSize;

    for (let index = 0; index < edges.length; index += 1) {
      const edge = edges[index];
      const src = nodeIndexById.get(edge.source_node_id);
      const dst = nodeIndexById.get(edge.target_node_id);
      if (src === undefined || dst === undefined) continue;

      const minX = Math.min(posX[src], posX[dst]);
      const maxX = Math.max(posX[src], posX[dst]);
      const minY = Math.min(posY[src], posY[dst]);
      const maxY = Math.max(posY[src], posY[dst]);

      const cMinX = Math.floor(minX * invCell);
      const cMaxX = Math.floor(maxX * invCell);
      const cMinY = Math.floor(minY * invCell);
      const cMaxY = Math.floor(maxY * invCell);
      const span = (cMaxX - cMinX + 1) * (cMaxY - cMinY + 1);

      if (span > MAX_CELLS_PER_EDGE) {
        this.oversizedEdges.push(index);
        continue;
      }

      for (let cy = cMinY; cy <= cMaxY; cy += 1) {
        for (let cx = cMinX; cx <= cMaxX; cx += 1) {
          const key = packCellKey(cx, cy);
          const bucket = this.edgeBuckets.get(key);
          if (bucket) bucket.push(index);
          else this.edgeBuckets.set(key, [index]);
        }
      }
    }
  }

  isPointInsideNodeProtection(
    x: number,
    y: number,
    safetyPadding: number,
    posX: Float32Array,
    posY: Float32Array,
    radii: Float32Array,
  ): boolean {
    if (this.nodeCount === 0) return false;
    const searchRadius = this.maxNodeRadius + Math.max(0, safetyPadding);
    const invCell = 1 / this.nodeCellSize;
    const cMinX = Math.floor((x - searchRadius) * invCell);
    const cMaxX = Math.floor((x + searchRadius) * invCell);
    const cMinY = Math.floor((y - searchRadius) * invCell);
    const cMaxY = Math.floor((y + searchRadius) * invCell);
    const point = { x, y };

    for (let cy = cMinY; cy <= cMaxY; cy += 1) {
      for (let cx = cMinX; cx <= cMaxX; cx += 1) {
        const bucket = this.nodeBuckets.get(packCellKey(cx, cy));
        if (!bucket) continue;
        for (let i = 0; i < bucket.length; i += 1) {
          const idx = bucket[i];
          if (
            isPointInsideCircle(
              point,
              { x: posX[idx], y: posY[idx] },
              radii[idx] + safetyPadding,
            )
          ) {
            return true;
          }
        }
      }
    }
    return false;
  }

  queryEdgesInBounds(bounds: WorldBounds): number[] {
    if (this.edgeCount === 0) return [];
    const stamp = this.nextStamp();
    const out: number[] = [];

    for (let i = 0; i < this.oversizedEdges.length; i += 1) {
      const idx = this.oversizedEdges[i];
      this.edgeStamp[idx] = stamp;
      out.push(idx);
    }

    const invCell = 1 / this.edgeCellSize;
    const cMinX = Math.floor(bounds.minX * invCell);
    const cMaxX = Math.floor(bounds.maxX * invCell);
    const cMinY = Math.floor(bounds.minY * invCell);
    const cMaxY = Math.floor(bounds.maxY * invCell);

    // If the viewport covers huge number of grid cells (zoomed way out),
    // avoid iterating empty cells by scanning occupied buckets or returning all.
    const cellSpan = (cMaxX - cMinX + 1) * (cMaxY - cMinY + 1);
    if (cellSpan > Math.max(256, this.edgeBuckets.size * 2)) {
      for (let idx = 0; idx < this.edgeCount; idx += 1) {
        if (this.edgeStamp[idx] !== stamp) {
          this.edgeStamp[idx] = stamp;
          out.push(idx);
        }
      }
      return out;
    }

    for (let cy = cMinY; cy <= cMaxY; cy += 1) {
      for (let cx = cMinX; cx <= cMaxX; cx += 1) {
        const bucket = this.edgeBuckets.get(packCellKey(cx, cy));
        if (!bucket) continue;
        for (let i = 0; i < bucket.length; i += 1) {
          const idx = bucket[i];
          if (this.edgeStamp[idx] !== stamp) {
            this.edgeStamp[idx] = stamp;
            out.push(idx);
          }
        }
      }
    }
    return out;
  }

  queryEdgesNearPoint(x: number, y: number, radius: number): number[] {
    const r = Math.max(0, radius);
    return this.queryEdgesInBounds({
      minX: x - r,
      minY: y - r,
      maxX: x + r,
      maxY: y + r,
    });
  }

  clear(): void {
    this.nodeBuckets.clear();
    this.edgeBuckets.clear();
    this.oversizedEdges.length = 0;
    this.nodeCount = 0;
    this.edgeCount = 0;
  }

  private nextStamp(): number {
    this.currentStamp += 1;
    if (this.currentStamp >= 0xffff_fffe) {
      this.edgeStamp.fill(0);
      this.currentStamp = 1;
    }
    return this.currentStamp;
  }
}
