import type { GraphEdge, GraphNode } from "../../types/api";

export type ReadableRelationPath = {
  id: string;
  text: string;
  nodeIds: string[];
  edgeIds: string[];
  weight: number;
};

const MAX_TWO_HOP_CHECKS = 4096;

export function buildReadableRelationPaths(
  anchorId: string | null,
  edges: GraphEdge[],
  nodesById: Map<string, GraphNode>,
  limit = 20,
): ReadableRelationPath[] {
  if (!anchorId || limit <= 0) return [];
  const paths: ReadableRelationPath[] = [];
  const direct: GraphEdge[] = [];
  for (let index = 0; index < edges.length; index += 1) {
    const edge = edges[index];
    if (edge.source_node_id === anchorId || edge.target_node_id === anchorId) {
      direct.push(edge);
    }
  }
  for (let index = 0; index < direct.length; index += 1) {
    paths.push(toReadablePath([direct[index]], nodesById));
    if (paths.length >= limit) return paths;
  }

  // Only enumerate 2-hop paths that actually contain anchorId (at start, middle, or end),
  // avoiding full-graph O(sum(inDeg * outDeg)) scans on unrelated hubs.
  const outgoing = new Map<string, GraphEdge[]>();
  const incoming = new Map<string, GraphEdge[]>();
  for (let index = 0; index < edges.length; index += 1) {
    const edge = edges[index];
    const outBucket = outgoing.get(edge.source_node_id);
    if (outBucket) outBucket.push(edge);
    else outgoing.set(edge.source_node_id, [edge]);

    const inBucket = incoming.get(edge.target_node_id);
    if (inBucket) inBucket.push(edge);
    else incoming.set(edge.target_node_id, [edge]);
  }

  const seen = new Set(paths.map((path) => path.edgeIds.join("|")));
  let checks = 0;
  const tryAdd = (first: GraphEdge, second: GraphEdge): boolean => {
    checks += 1;
    if (checks > MAX_TWO_HOP_CHECKS) return true;
    if (first.edge_id === second.edge_id) return false;
    const n0 = first.source_node_id;
    const n1 = first.target_node_id;
    const n2 = second.target_node_id;
    if (n0 === n1 || n1 === n2 || n0 === n2) return false;
    const key = `${first.edge_id}|${second.edge_id}`;
    if (seen.has(key)) return false;
    seen.add(key);
    paths.push(toReadablePath([first, second], nodesById));
    return paths.length >= limit;
  };

  const anchorOut = outgoing.get(anchorId) ?? [];
  const anchorIn = incoming.get(anchorId) ?? [];

  // Case 1: anchor -> mid -> end
  for (let i = 0; i < anchorOut.length; i += 1) {
    const first = anchorOut[i];
    const nextEdges = outgoing.get(first.target_node_id) ?? [];
    for (let j = 0; j < nextEdges.length; j += 1) {
      if (tryAdd(first, nextEdges[j])) return paths;
    }
  }

  // Case 2: start -> anchor -> end
  for (let i = 0; i < anchorIn.length; i += 1) {
    const first = anchorIn[i];
    for (let j = 0; j < anchorOut.length; j += 1) {
      if (tryAdd(first, anchorOut[j])) return paths;
    }
  }

  // Case 3: start -> mid -> anchor
  for (let i = 0; i < anchorIn.length; i += 1) {
    const second = anchorIn[i];
    const prevEdges = incoming.get(second.source_node_id) ?? [];
    for (let j = 0; j < prevEdges.length; j += 1) {
      if (tryAdd(prevEdges[j], second)) return paths;
    }
  }

  return paths;
}

export function formatRelationPath(
  edges: GraphEdge[],
  nodesById: Map<string, GraphNode>,
): string {
  if (!edges.length) return "";
  const first = edges[0];
  let text = nodeName(first.source_node_id, nodesById);
  for (let index = 0; index < edges.length; index += 1) {
    const edge = edges[index];
    text += ` →[${edge.relation}]→ ${nodeName(edge.target_node_id, nodesById)}`;
  }
  return text;
}

function toReadablePath(
  edges: GraphEdge[],
  nodesById: Map<string, GraphNode>,
): ReadableRelationPath {
  let minWeight = edges[0]?.weight ?? 0;
  for (let index = 1; index < edges.length; index += 1) {
    if (edges[index].weight < minWeight) minWeight = edges[index].weight;
  }
  return {
    id: edges.map((edge) => edge.edge_id).join("|"),
    text: formatRelationPath(edges, nodesById),
    nodeIds: [edges[0].source_node_id, ...edges.map((edge) => edge.target_node_id)],
    edgeIds: edges.map((edge) => edge.edge_id),
    weight: minWeight,
  };
}

function nodeName(nodeId: string, nodesById: Map<string, GraphNode>): string {
  return nodesById.get(nodeId)?.keyword ?? nodeId;
}
