import type {
  GraphEdge,
  GraphGroup,
  GraphNeighborhoodData,
  GraphNode,
  GraphVisualizationMetaData,
  GraphVisualizationNode,
} from "../../../types/api";
import type { GraphDataScope } from "../data/GraphDataLoader";
import type { GraphNodeKind } from "../engine/GraphRenderer";

export type GraphLodLevel = "community" | "core" | "standard" | "local_detail";

export const LOD_LABELS: Record<GraphLodLevel, string> = {
  community: "社区总览",
  core: "核心实体",
  standard: "主要实体",
  local_detail: "局部详情",
};

export const LOD_BUDGETS = {
  community: { maxNodes: 200, maxEdges: 600 },
  core: { maxNodes: 160, maxEdges: 480 },
  standard: { maxNodes: 600, maxEdges: 1500 },
  local_detail: { maxNodes: 400, maxEdges: 1200 },
} as const;

export const SVG_HARD_LIMITS = {
  maxNodes: 350,
  maxEdges: 700,
  maxSyncForceNodes: 120,
  maxSyncForceIterations: 40,
} as const;

export const COMMUNITY_NODE_PREFIX = "community:";

export function isCommunitySuperNodeId(nodeId: string): boolean {
  return nodeId.startsWith(COMMUNITY_NODE_PREFIX);
}

export function extractCommunityGroupId(nodeId: string): string | null {
  return isCommunitySuperNodeId(nodeId)
    ? nodeId.slice(COMMUNITY_NODE_PREFIX.length)
    : null;
}

export function maxFiniteValue(
  values: Iterable<number>,
  fallback = 1,
): number {
  let max = fallback;
  for (const value of values) {
    if (Number.isFinite(value) && value > max) max = value;
  }
  return max;
}

export function minFiniteValue(
  values: Iterable<number>,
  fallback = 0,
): number {
  let min = Number.POSITIVE_INFINITY;
  for (const value of values) {
    if (Number.isFinite(value) && value < min) min = value;
  }
  return Number.isFinite(min) ? min : fallback;
}

export function maxNodeRefCount(
  nodes: ReadonlyArray<{ ref_count: number }>,
  floor = 1,
): number {
  let max = floor;
  for (let index = 0; index < nodes.length; index += 1) {
    const value = nodes[index].ref_count;
    if (Number.isFinite(value) && value > max) max = value;
  }
  return max;
}

export function isCoreGraphNode(node: GraphNode, maxRefCount: number): boolean {
  const explicitlyCore = [node.keyword, ...node.aliases, ...node.tags].some(
    (value) => /(^|[\s_-])core([\s_-]|$)|核心/i.test(value),
  );
  return explicitlyCore || node.ref_count >= Math.max(3, Math.ceil(maxRefCount * 0.65));
}

export type GraphLodProjectionInput = {
  lodLevel: GraphLodLevel;
  dataScope: GraphDataScope;
  meta: GraphVisualizationMetaData | null;
  nodes: GraphVisualizationNode[];
  edges: GraphEdge[];
  groups: GraphGroup[];
  selectedId: string | null;
  highlightedIds: ReadonlySet<string>;
  relatedNodeIds: ReadonlySet<string>;
  neighborhood: GraphNeighborhoodData | null;
  maxRefCount: number;
};

export type GraphLodProjection = {
  effectiveLod: GraphLodLevel;
  nodes: GraphVisualizationNode[];
  edges: GraphEdge[];
  nodeKindsOverride: Map<string, GraphNodeKind> | null;
  truncated: boolean;
  truncationReasons: string[];
  fallbackNotice: string | null;
};

export function projectGraphForLod(input: GraphLodProjectionInput): GraphLodProjection {
  const {
    lodLevel,
    dataScope,
    meta,
    nodes,
    edges,
    groups,
    selectedId,
    highlightedIds,
    relatedNodeIds,
    neighborhood,
    maxRefCount,
  } = input;

  const truncationReasons: string[] = [];
  if (meta) {
    if (dataScope === "bounded" && (nodes.length < meta.node_count || edges.length < meta.edge_count)) {
      truncationReasons.push(
        `按需子图：已载入 ${nodes.length} / ${meta.node_count} 节点，${edges.length} / ${meta.edge_count} 关系`,
      );
    }
    if (neighborhood?.truncated) {
      truncationReasons.push(`局部邻域已达节点上限（${neighborhood.node_limit}）`);
    }
    if (neighborhood?.edges_truncated) {
      truncationReasons.push(`局部邻域已达关系上限（${neighborhood.edge_limit}）`);
    }
  }

  if (lodLevel === "community") {
    if (groups.length > 0) {
      return projectCommunityOverview(groups, nodes, edges, truncationReasons);
    }
    const coreFallback = projectCoreEntities(
      nodes,
      edges,
      selectedId,
      highlightedIds,
      relatedNodeIds,
      maxRefCount,
      truncationReasons,
    );
    return {
      ...coreFallback,
      fallbackNotice: "当前知识库尚未生成社区摘要，已显示核心实体概览",
    };
  }

  if (lodLevel === "core") {
    return projectCoreEntities(
      nodes,
      edges,
      selectedId,
      highlightedIds,
      relatedNodeIds,
      maxRefCount,
      truncationReasons,
    );
  }

  if (lodLevel === "standard") {
    return projectBudgetedEntities(
      "standard",
      nodes,
      edges,
      selectedId,
      highlightedIds,
      relatedNodeIds,
      maxRefCount,
      LOD_BUDGETS.standard.maxNodes,
      LOD_BUDGETS.standard.maxEdges,
      truncationReasons,
    );
  }

  // Only local_detail renders the complete loaded graph without LOD budget capping
  // (bounded mode renders the already-bounded subgraph; full mode overlays local highlights on the full graph).
  return {
    effectiveLod: "local_detail",
    nodes,
    edges,
    nodeKindsOverride: null,
    truncated: truncationReasons.length > 0,
    truncationReasons,
    fallbackNotice: null,
  };
}

function projectCommunityOverview(
  groups: GraphGroup[],
  loadedNodes: GraphVisualizationNode[],
  loadedEdges: GraphEdge[],
  baseReasons: string[],
): GraphLodProjection {
  const reasons = [...baseReasons];
  const sortedGroups = [...groups].sort(
    (left, right) =>
      (right.node_count ?? right.node_ids?.length ?? 0)
      - (left.node_count ?? left.node_ids?.length ?? 0)
      || left.group_id.localeCompare(right.group_id),
  );
  const limitedGroups = sortedGroups.slice(0, LOD_BUDGETS.community.maxNodes);
  if (sortedGroups.length > limitedGroups.length) {
    reasons.push(`社区总览已限制前 ${limitedGroups.length} / ${sortedGroups.length} 个社区`);
  }

  const groupIds = new Set(limitedGroups.map((group) => group.group_id));
  const nodeKindsOverride = new Map<string, GraphNodeKind>();
  const communityNodes: GraphVisualizationNode[] = limitedGroups.map((group, index) => {
    const id = `${COMMUNITY_NODE_PREFIX}${group.group_id}`;
    nodeKindsOverride.set(id, "group");
    const count = Math.max(1, group.node_count ?? group.node_ids?.length ?? 1);
    return {
      node_id: id,
      keyword: summarizeCommunityTitle(group, index),
      summary: group.summary || `社区 ${index + 1}（${count} 个节点）`,
      aliases: [],
      tags: ["社区摘要"],
      weight: 1,
      ref_count: count,
      source_ids: [],
      group_ids: [group.group_id],
    };
  });

  // Aggregate inter-community edges from loaded edges whose endpoints belong to distinct communities.
  const nodeGroups = new Map<string, string[]>();
  for (const node of loadedNodes) {
    if (node.group_ids.length > 0) nodeGroups.set(node.node_id, node.group_ids);
  }
  const pairStats = new Map<string, { source: string; target: string; count: number; weightSum: number }>();
  for (const edge of loadedEdges) {
    const srcGroups = nodeGroups.get(edge.source_node_id);
    const dstGroups = nodeGroups.get(edge.target_node_id);
    if (!srcGroups || !dstGroups) continue;
    for (const srcGroup of srcGroups) {
      if (!groupIds.has(srcGroup)) continue;
      for (const dstGroup of dstGroups) {
        if (srcGroup === dstGroup || !groupIds.has(dstGroup)) continue;
        const [left, right] = srcGroup < dstGroup ? [srcGroup, dstGroup] : [dstGroup, srcGroup];
        const key = `${left}|${right}`;
        const existing = pairStats.get(key);
        if (existing) {
          existing.count += 1;
          existing.weightSum += Math.max(0.1, edge.weight);
        } else {
          pairStats.set(key, {
            source: `${COMMUNITY_NODE_PREFIX}${left}`,
            target: `${COMMUNITY_NODE_PREFIX}${right}`,
            count: 1,
            weightSum: Math.max(0.1, edge.weight),
          });
        }
      }
    }
  }

  const allCommunityEdges: GraphEdge[] = [...pairStats.entries()]
    .sort((left, right) => right[1].count - left[1].count || left[0].localeCompare(right[0]))
    .map(([key, stat]) => ({
      edge_id: `community-edge:${key}`,
      source_node_id: stat.source,
      target_node_id: stat.target,
      relation: `跨社区关联 (${stat.count})`,
      weight: Math.min(1, stat.weightSum / Math.max(1, stat.count)),
      support_count: stat.count,
    }));

  const communityEdges = allCommunityEdges.slice(0, LOD_BUDGETS.community.maxEdges);
  if (allCommunityEdges.length > communityEdges.length) {
    reasons.push(`跨社区关系已限制前 ${communityEdges.length} / ${allCommunityEdges.length} 条`);
  }

  return {
    effectiveLod: "community",
    nodes: communityNodes,
    edges: communityEdges,
    nodeKindsOverride,
    truncated: reasons.length > 0,
    truncationReasons: reasons,
    fallbackNotice: null,
  };
}

function projectCoreEntities(
  nodes: GraphVisualizationNode[],
  edges: GraphEdge[],
  selectedId: string | null,
  highlightedIds: ReadonlySet<string>,
  relatedNodeIds: ReadonlySet<string>,
  maxRefCount: number,
  baseReasons: string[],
): GraphLodProjection {
  const coreNodes = nodes.filter((node) => (
    node.node_id === selectedId
    || highlightedIds.has(node.node_id)
    || isCoreGraphNode(node, maxRefCount)
  ));
  const pool = coreNodes.length > 0 ? coreNodes : nodes;
  return projectBudgetedEntities(
    "core",
    pool,
    edges,
    selectedId,
    highlightedIds,
    relatedNodeIds,
    maxRefCount,
    LOD_BUDGETS.core.maxNodes,
    LOD_BUDGETS.core.maxEdges,
    baseReasons,
    nodes.length,
  );
}

function projectBudgetedEntities(
  effectiveLod: "core" | "standard",
  nodes: GraphVisualizationNode[],
  edges: GraphEdge[],
  selectedId: string | null,
  highlightedIds: ReadonlySet<string>,
  relatedNodeIds: ReadonlySet<string>,
  maxRefCount: number,
  maxNodes: number,
  maxEdges: number,
  baseReasons: string[],
  originalNodeTotal = nodes.length,
): GraphLodProjection {
  const reasons = [...baseReasons];
  const rankedNodes = [...nodes].sort((left, right) => (
    nodePriority(right, selectedId, highlightedIds, relatedNodeIds, maxRefCount)
    - nodePriority(left, selectedId, highlightedIds, relatedNodeIds, maxRefCount)
    || left.node_id.localeCompare(right.node_id)
  ));
  const selectedNodes = rankedNodes.slice(0, maxNodes);
  if (originalNodeTotal > selectedNodes.length) {
    reasons.push(`${LOD_LABELS[effectiveLod]}已筛选 ${selectedNodes.length} / ${originalNodeTotal} 节点`);
  }
  const nodeIds = new Set(selectedNodes.map((node) => node.node_id));
  const inducedEdges = edges.filter((edge) => (
    nodeIds.has(edge.source_node_id) && nodeIds.has(edge.target_node_id)
  ));
  let selectedEdges = inducedEdges;
  if (inducedEdges.length > maxEdges) {
    selectedEdges = [...inducedEdges]
      .sort((left, right) => {
        const leftPriority = edgeLodPriority(left, selectedId, highlightedIds);
        const rightPriority = edgeLodPriority(right, selectedId, highlightedIds);
        return rightPriority - leftPriority
          || right.weight - left.weight
          || left.edge_id.localeCompare(right.edge_id);
      })
      .slice(0, maxEdges);
    reasons.push(`${LOD_LABELS[effectiveLod]}已限制前 ${selectedEdges.length} / ${inducedEdges.length} 条关系`);
  }
  return {
    effectiveLod,
    nodes: selectedNodes,
    edges: selectedEdges,
    nodeKindsOverride: null,
    truncated: reasons.length > 0,
    truncationReasons: reasons,
    fallbackNotice: null,
  };
}

export type SvgBudgetResult<TNode extends GraphNode> = {
  nodes: TNode[];
  edges: GraphEdge[];
  truncated: boolean;
  omittedNodes: number;
  omittedEdges: number;
};

export function applySvgHardLimits<TNode extends GraphNode>(
  nodes: TNode[],
  edges: GraphEdge[],
  options: {
    selectedId: string | null;
    selectedEdgeId?: string | null;
    highlightedIds: ReadonlySet<string>;
    relatedNodeIds: ReadonlySet<string>;
    maxNodes?: number;
    maxEdges?: number;
  },
): SvgBudgetResult<TNode> {
  const maxNodes = options.maxNodes ?? SVG_HARD_LIMITS.maxNodes;
  const maxEdges = options.maxEdges ?? SVG_HARD_LIMITS.maxEdges;
  const maxRef = maxNodeRefCount(nodes, 1);

  let limitedNodes = nodes;
  if (nodes.length > maxNodes) {
    limitedNodes = [...nodes]
      .sort((left, right) => (
        nodePriority(right, options.selectedId, options.highlightedIds, options.relatedNodeIds, maxRef)
        - nodePriority(left, options.selectedId, options.highlightedIds, options.relatedNodeIds, maxRef)
        || left.node_id.localeCompare(right.node_id)
      ))
      .slice(0, maxNodes);
  }
  const nodeIds = new Set(limitedNodes.map((node) => node.node_id));
  const inducedEdges = edges.filter((edge) => (
    nodeIds.has(edge.source_node_id) && nodeIds.has(edge.target_node_id)
  ));

  let limitedEdges = inducedEdges;
  if (inducedEdges.length > maxEdges) {
    limitedEdges = [...inducedEdges]
      .sort((left, right) => {
        const leftPriority = edgePriority(left, options.selectedId, options.selectedEdgeId ?? null);
        const rightPriority = edgePriority(right, options.selectedId, options.selectedEdgeId ?? null);
        return rightPriority - leftPriority
          || right.weight - left.weight
          || left.edge_id.localeCompare(right.edge_id);
      })
      .slice(0, maxEdges);
  }

  const omittedNodes = Math.max(0, nodes.length - limitedNodes.length);
  const omittedEdges = Math.max(0, edges.length - limitedEdges.length);
  return {
    nodes: limitedNodes,
    edges: limitedEdges,
    truncated: omittedNodes > 0 || omittedEdges > 0,
    omittedNodes,
    omittedEdges,
  };
}

function nodePriority(
  node: GraphNode,
  selectedId: string | null,
  highlightedIds: ReadonlySet<string>,
  relatedNodeIds: ReadonlySet<string>,
  maxRefCount: number,
): number {
  if (node.node_id === selectedId) return 10_000_000;
  if (highlightedIds.has(node.node_id)) return 8_000_000 + node.ref_count;
  const relatedBonus = relatedNodeIds.has(node.node_id) ? 4_000_000 : 0;
  const coreBonus = isCoreGraphNode(node, maxRefCount) ? 1_000_000 : 0;
  return relatedBonus + coreBonus + node.ref_count * 100 + (node.weight ?? 0) * 10;
}

function edgeLodPriority(
  edge: GraphEdge,
  selectedId: string | null,
  highlightedIds: ReadonlySet<string>,
): number {
  if (selectedId && (edge.source_node_id === selectedId || edge.target_node_id === selectedId)) {
    return 3;
  }
  if (highlightedIds.has(edge.source_node_id) || highlightedIds.has(edge.target_node_id)) {
    return 2;
  }
  return 1;
}

function edgePriority(
  edge: GraphEdge,
  selectedId: string | null,
  selectedEdgeId: string | null,
): number {
  if (selectedEdgeId && edge.edge_id === selectedEdgeId) return 3;
  if (selectedId && (edge.source_node_id === selectedId || edge.target_node_id === selectedId)) return 2;
  return 1;
}

function summarizeCommunityTitle(group: GraphGroup, index: number): string {
  const trimmed = (group.summary || "").replace(/\s+/g, " ").trim();
  if (!trimmed) return `社区 ${index + 1}`;
  const firstSentence = trimmed.split(/[。！？\n]/)[0]?.trim() || trimmed;
  return firstSentence.length > 14 ? `${firstSentence.slice(0, 14)}…` : firstSentence;
}
