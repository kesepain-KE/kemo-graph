import {
  AlertTriangle,
  Download,
  Globe2,
  Layers,
  Maximize2,
  Minimize2,
  Network,
  PlusCircle,
  Settings2,
  XCircle,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { useStore } from "../context/StoreContext";
import { useSearchParams } from "react-router-dom";

import { api, submissionError } from "../api/api";
import { ErrorNotice, LoadingState } from "../components/Feedback";
import { PageIntro } from "../components/PageIntro";
import { RefreshButton } from "../components/RefreshButton";
import { manualRefresh } from "../utils/refreshFeedback";
import { useRuntimeTasks } from "../context/RuntimeTasksContext";
import { GraphControlPanel } from "../features/graph/GraphControlPanel";
import { GraphDetails } from "../features/graph/GraphDetails";
import { GraphCanvasTools } from "../features/graph/GraphCanvasTools";
import { GraphNodeSearch } from "../features/graph/GraphNodeSearch";
import { GraphRelationDetails } from "../features/graph/GraphRelationDetails";
import {
  GraphViewport,
  type GraphViewportHandle,
} from "../features/graph/GraphViewport";
import {
  DEFAULT_INITIAL_LOAD_BUDGET,
  GraphGenerationGate,
  isAbortError,
  isGraphRevisionChanged,
  loadGraphFullSnapshot,
  loadGraphSourceLabelsOnDemand,
  loadInitialGraphSnapshot,
  loadMoreGraphPages,
  mergeNeighborhoodIntoSnapshot,
  type GraphCatalog,
  type GraphLoadedSnapshot,
  type GraphLoadProgress,
} from "../features/graph/data/GraphDataLoader";
import {
  makeLayoutCacheKey,
  makeTopologySignature,
} from "../features/graph/data/GraphPositionCache";
import {
  cloneDefaults,
  loadGraphPreferences,
  resolveSemanticNodeVisualStyle,
  saveGraphPreferences,
} from "../features/graph/graphPreferences";
import type {
  GraphNodeKind,
  GraphRenderScene,
} from "../features/graph/engine/GraphRenderer";
import { LayoutController } from "../features/graph/engine/LayoutController";
import type {
  ForceSettings,
  LayoutRuntimeStatus,
} from "../features/graph/engine/layoutTypes";
import { trimSegmentForNodeProtection } from "../features/graph/engine/hitTesting";
import {
  calculateLayoutWorld,
  graphNodeCollisionRadius,
} from "../features/graph/engine/layoutTypes";
import {
  applySvgHardLimits,
  extractCommunityGroupId,
  isCommunitySuperNodeId,
  isCoreGraphNode,
  LOD_LABELS,
  maxNodeRefCount,
  projectGraphForLod,
  SVG_HARD_LIMITS,
  type GraphLodLevel,
} from "../features/graph/lod/graphLod";
import { buildReadableRelationPaths } from "../features/graph/relationPaths";
import {
  computeInitialLayout,
  computeForceLayout,
  type PositionedNode,
} from "../lib/forceLayout";
import type {
  GraphEdge,
  GraphNeighborhoodData,
  GraphNode,
  GraphVisualizationNode,
} from "../types/api";

type Point = { x: number; y: number };
type Interaction =
  | { kind: "pan"; client: Point; pan: Point }
  | { kind: "node"; nodeId: string };

const SVG_NODE_POINTER_SAFETY = 12;
const LOD_ORDER: readonly GraphLodLevel[] = [
  "community",
  "core",
  "standard",
  "local_detail",
];

function nodeRadius(node: GraphNode): number {
  return Math.min(48, 27 + Math.sqrt(Math.max(1, node.ref_count)) * 5.5);
}

function graphLabel(value: string, max = 12): string {
  return value.length > max ? `${value.slice(0, max)}…` : value;
}

function GraphCanvas({
  nodes,
  edges,
  scene,
  onSelect,
  onSelectEdge,
  controlsRef,
  focusRequest,
  svgTruncationNote,
  onSwitchToGpu,
}: {
  nodes: PositionedNode[];
  edges: GraphEdge[];
  scene: GraphRenderScene;
  onSelect: (nodeId: string) => void;
  onSelectEdge: (edgeId: string) => void;
  controlsRef: React.RefObject<Pick<GraphViewportHandle, "focusSelected" | "resetView">>;
  focusRequest: number;
  svgTruncationNote?: string | null;
  onSwitchToGpu?: () => void;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const interactionRef = useRef<Interaction | null>(null);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState<Point>({ x: 0, y: 0 });
  const [panMode, setPanMode] = useState(false);
  const [manualPositions, setManualPositions] = useState<Map<string, Point>>(new Map());
  const layoutWorld = useMemo(() => {
    const radii = new Float32Array(nodes.length);
    for (let index = 0; index < nodes.length; index += 1) {
      radii[index] = graphNodeCollisionRadius(
        nodes[index].ref_count,
        scene.appearance.nodeScale,
      );
    }
    return calculateLayoutWorld(radii);
  }, [nodes, scene.appearance.nodeScale]);
  const maxRef = useMemo(() => maxNodeRefCount(scene.nodes, 1), [scene.nodes]);

  useEffect(() => {
    setManualPositions(new Map());
  }, [nodes]);

  const positions = useMemo(
    () =>
      new Map(
        nodes.map((node) => [
          node.node_id,
          manualPositions.get(node.node_id) ?? { x: node.x, y: node.y },
        ]),
      ),
    [manualPositions, nodes],
  );
  const nodeLabels = useMemo(
    () => new Map(nodes.map((node) => [node.node_id, node.keyword])),
    [nodes],
  );
  const nodesById = useMemo(
    () => new Map(nodes.map((node) => [node.node_id, node])),
    [nodes],
  );

  const toCanvasPoint = (clientX: number, clientY: number): Point => {
    const rect = svgRef.current?.getBoundingClientRect();
    if (!rect) return { x: 0, y: 0 };
    return {
      x: layoutWorld.minX + ((clientX - rect.left) / rect.width) * layoutWorld.width,
      y: layoutWorld.minY + ((clientY - rect.top) / rect.height) * layoutWorld.height,
    };
  };

  const onPointerMove = (event: ReactPointerEvent<SVGSVGElement>) => {
    const interaction = interactionRef.current;
    if (!interaction) return;
    if (interaction.kind === "pan") {
      const current = toCanvasPoint(event.clientX, event.clientY);
      const start = toCanvasPoint(interaction.client.x, interaction.client.y);
      setPan({
        x: interaction.pan.x + current.x - start.x,
        y: interaction.pan.y + current.y - start.y,
      });
      return;
    }
    const point = toCanvasPoint(event.clientX, event.clientY);
    setManualPositions((current) => {
      const next = new Map(current);
      next.set(interaction.nodeId, {
        x: (point.x - pan.x) / zoom,
        y: (point.y - pan.y) / zoom,
      });
      return next;
    });
  };

  const resetView = () => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
    setManualPositions(new Map());
  };
  const focusSelected = () => {
    const point = scene.selectedId ? positions.get(scene.selectedId) : null;
    if (point) setPan({ x: layoutWorld.centerX - point.x * zoom, y: layoutWorld.centerY - point.y * zoom });
  };
  useImperativeHandle(controlsRef, () => ({ focusSelected, resetView }));
  useEffect(() => { if (focusRequest > 0) focusSelected(); }, [focusRequest]);

  const handleWheelRef = useRef<(event: globalThis.WheelEvent) => void>(() => {});
  handleWheelRef.current = (event: globalThis.WheelEvent) => {
    event.preventDefault();
    const pointer = toCanvasPoint(event.clientX, event.clientY);
    const nextZoom = Math.min(2.2, Math.max(0.55, zoom - event.deltaY * 0.001));
    if (nextZoom === zoom) return;
    const worldPoint = {
      x: (pointer.x - pan.x) / zoom,
      y: (pointer.y - pan.y) / zoom,
    };
    setPan({
      x: pointer.x - worldPoint.x * nextZoom,
      y: pointer.y - worldPoint.y * nextZoom,
    });
    setZoom(nextZoom);
  };

  useEffect(() => {
    const svg = svgRef.current;
    if (!svg) return undefined;
    const listener = (event: globalThis.WheelEvent) => handleWheelRef.current(event);
    svg.addEventListener("wheel", listener, { passive: false });
    return () => svg.removeEventListener("wheel", listener);
  }, [nodes.length]);

  if (!nodes.length) {
    return (
      <div className="graph-empty">
        <Network size={40} />
        <h3>当前筛选下没有节点</h3>
        <p>调整群组、搜索词或关系深度后重试。</p>
      </div>
    );
  }

  return (
    <div className="graph-canvas-wrap">
      {svgTruncationNote ? (
        <div className="graph-svg-guard-banner" role="status">
          <AlertTriangle size={13} />
          <span>{svgTruncationNote}</span>
          {onSwitchToGpu ? (
            <button type="button" onClick={onSwitchToGpu}>切换 GPU 模式</button>
          ) : null}
        </div>
      ) : null}
      <svg
        ref={svgRef}
        className="graph-svg"
        viewBox={`${layoutWorld.minX} ${layoutWorld.minY} ${layoutWorld.width} ${layoutWorld.height}`}
        role="img"
        aria-label="可缩放拖拽的知识图谱"
        onPointerDown={(event) => {
          interactionRef.current = {
            kind: "pan",
            client: { x: event.clientX, y: event.clientY },
            pan,
          };
          event.currentTarget.setPointerCapture(event.pointerId);
        }}
        onPointerMove={onPointerMove}
        onPointerUp={(event) => {
          interactionRef.current = null;
          event.currentTarget.releasePointerCapture(event.pointerId);
        }}
        onPointerCancel={() => {
          interactionRef.current = null;
        }}
      >
        <defs>
          <pattern id="grid" width="34" height="34" patternUnits="userSpaceOnUse">
            <path d="M 34 0 L 0 0 0 34" className="graph-grid-line" />
          </pattern>
          <marker
            id="arrow"
            markerWidth="8"
            markerHeight="8"
            refX="7"
            refY="4"
            orient="auto"
          >
            <path d="M0,0 L8,4 L0,8 Z" className="graph-arrow" />
          </marker>
        </defs>
        <rect
          x={layoutWorld.minX}
          y={layoutWorld.minY}
          width={layoutWorld.width}
          height={layoutWorld.height}
          fill="url(#grid)"
        />
        <g transform={`translate(${pan.x} ${pan.y}) scale(${zoom})`}>
          {edges.map((edge) => {
            const source = positions.get(edge.source_node_id);
            const target = positions.get(edge.target_node_id);
            if (!source || !target) return null;
            const midpoint = { x: (source.x + target.x) / 2, y: (source.y + target.y) / 2 };
            const selected = scene.selectedEdgeId === edge.edge_id;
            const related = scene.contextMode === "local" && scene.relatedEdgeIds.has(edge.edge_id);
            const sourceNode = nodesById.get(edge.source_node_id);
            const targetNode = nodesById.get(edge.target_node_id);
            const hitSegment = sourceNode && targetNode
              ? trimSegmentForNodeProtection(
                source,
                target,
                nodeRadius(sourceNode) * scene.appearance.nodeScale + SVG_NODE_POINTER_SAFETY / zoom,
                nodeRadius(targetNode) * scene.appearance.nodeScale + SVG_NODE_POINTER_SAFETY / zoom,
              )
              : null;
            const stroke = selected || related
              ? scene.appearance.colors.selectedRelation
              : scene.contextMode === "local"
                ? scene.appearance.colors.unrelatedRelation
                : scene.appearance.colors.globalRelation;
            const alpha = selected || related || scene.contextMode === "global"
              ? selected ? 0.96 : 0.54
              : scene.appearance.unrelatedOpacity;
            return (
              <g className={`graph-edge-group ${selected ? "is-selected" : ""}`} key={edge.edge_id}>
                <line
                  className="graph-edge"
                  x1={source.x}
                  y1={source.y}
                  x2={target.x}
                  y2={target.y}
                  style={{
                    stroke,
                    opacity: alpha,
                    strokeWidth: (
                      1.1 + Math.max(0, edge.weight) * 2.8
                    ) * scene.appearance.edgeScale + (selected ? 1.8 : 0),
                  }}
                  markerEnd={scene.appearance.showArrows ? "url(#arrow)" : undefined}
                />
                {shouldShowSvgEdgeLabel(edge, scene, zoom) ? (
                  <text
                    className="graph-edge-label"
                    x={midpoint.x}
                    y={midpoint.y - 7}
                    textAnchor="middle"
                    style={{
                      fill: stroke,
                      opacity: scene.appearance.labelOpacity * Math.max(alpha, 0.3),
                    }}
                  >
                    {edge.relation}
                  </text>
                ) : null}
                {hitSegment ? <line
                  className="graph-edge-hit-target"
                  x1={hitSegment.source.x}
                  y1={hitSegment.source.y}
                  x2={hitSegment.target.x}
                  y2={hitSegment.target.y}
                  role="button"
                  tabIndex={0}
                  aria-label={`${nodeLabels.get(edge.source_node_id) ?? edge.source_node_id} 到 ${nodeLabels.get(edge.target_node_id) ?? edge.target_node_id} 的关系：${edge.relation}`}
                  onPointerDown={(event) => {
                    if (panMode) return;
                    event.stopPropagation();
                    onSelectEdge(edge.edge_id);
                  }}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === " ") onSelectEdge(edge.edge_id);
                  }}
                /> : null}
              </g>
            );
          })}

          {nodes.map((node) => {
            const position = positions.get(node.node_id) ?? node;
            const kind = scene.nodeKinds.get(node.node_id) ?? "concept";
            const radius = nodeRadius(node) * scene.appearance.nodeScale;
            const selected = scene.selectedId === node.node_id;
            const highlighted = scene.highlightedIds.has(node.node_id);
            const visualStyle = scene.nodeStyles.get(node.node_id);
            return (
              <g
                key={node.node_id}
                className={`graph-node graph-node--${kind} ${selected ? "is-selected" : ""} ${highlighted ? "is-highlighted" : ""}`}
                transform={`translate(${position.x} ${position.y})`}
                role="button"
                tabIndex={0}
                aria-label={`${node.keyword}，引用 ${node.ref_count} 次`}
                style={{ opacity: visualStyle?.alpha ?? 1 }}
                onPointerDown={(event) => {
                  if (panMode) return;
                  event.stopPropagation();
                  interactionRef.current = { kind: "node", nodeId: node.node_id };
                  svgRef.current?.setPointerCapture(event.pointerId);
                  onSelect(node.node_id);
                }}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") onSelect(node.node_id);
                }}
              >
                <circle className="graph-node__hit-target" r={radius + SVG_NODE_POINTER_SAFETY / zoom} />
                <circle
                  className="graph-node__halo"
                  r={radius + 8}
                  style={{ stroke: visualStyle?.stroke }}
                />
                <circle
                  className="graph-node__body"
                  r={radius}
                  style={{ fill: visualStyle?.fill, stroke: visualStyle?.stroke }}
                />
                {shouldShowSvgNodeLabel(node, kind, selected, highlighted, scene, zoom, maxRef) ? (
                  <text
                    textAnchor="middle"
                    y="4"
                    style={{ fill: visualStyle?.text, opacity: scene.appearance.labelOpacity }}
                  >
                    {graphLabel(node.keyword)}
                  </text>
                ) : null}
              </g>
            );
          })}
        </g>
      </svg>

      <GraphCanvasTools scene={scene} panMode={panMode} onPanMode={() => setPanMode((current) => !current)}
        onFocus={focusSelected} onReset={resetView} zoomLabel={`${Math.round(zoom * 100)}%`}
        onZoom={(delta) => setZoom((current) => Math.min(2.2, Math.max(0.55, current + delta)))} />
    </div>
  );
}

function SvgGraphFallback({
  scene,
  forceSettings,
  layoutKey,
  onSelect,
  onSelectEdge,
  onLayoutStatus,
  onSwitchToGpu,
  controlsRef,
  focusRequest,
}: {
  scene: GraphRenderScene;
  forceSettings: ForceSettings;
  layoutKey: string;
  onSelect: (nodeId: string) => void;
  onSelectEdge: (edgeId: string) => void;
  onLayoutStatus?: (status: LayoutRuntimeStatus) => void;
  onSwitchToGpu?: () => void;
  controlsRef: React.RefObject<Pick<GraphViewportHandle, "focusSelected" | "resetView">>;
  focusRequest: number;
}) {
  const limited = useMemo(
    () => applySvgHardLimits(scene.nodes, scene.edges, {
      selectedId: scene.selectedId,
      selectedEdgeId: scene.selectedEdgeId,
      highlightedIds: scene.highlightedIds,
      relatedNodeIds: scene.relatedNodeIds,
    }),
    [
      scene.edges,
      scene.highlightedIds,
      scene.nodes,
      scene.relatedNodeIds,
      scene.selectedEdgeId,
      scene.selectedId,
    ],
  );

  // Instant non-blocking initial coordinates: never run unbounded synchronous O(N^2) force layout.
  const initialNodes = useMemo(() => {
    const hasWorker = "Worker" in globalThis;
    if (!hasWorker && limited.nodes.length <= SVG_HARD_LIMITS.maxSyncForceNodes) {
      return computeForceLayout(
        limited.nodes,
        limited.edges,
        SVG_HARD_LIMITS.maxSyncForceIterations,
        scene.appearance.nodeScale,
      );
    }
    return computeInitialLayout(limited.nodes, scene.appearance.nodeScale);
  }, [limited.edges, limited.nodes, scene.appearance.nodeScale]);

  const [workerCoords, setWorkerCoords] = useState<Map<string, Point> | null>(null);
  const onLayoutStatusRef = useRef(onLayoutStatus);
  onLayoutStatusRef.current = onLayoutStatus;

  useEffect(() => {
    setWorkerCoords(null);
    if (!("Worker" in globalThis) || initialNodes.length === 0) return undefined;
    const controller = new LayoutController(
      (nodeIds, positions) => {
        const next = new Map<string, Point>();
        for (let index = 0; index < nodeIds.length; index += 1) {
          next.set(nodeIds[index], {
            x: positions[index * 2],
            y: positions[index * 2 + 1],
          });
        }
        setWorkerCoords(next);
      },
      (status) => onLayoutStatusRef.current?.(status),
    );
    void controller.start(
      initialNodes,
      limited.edges,
      forceSettings,
      `${layoutKey}|svg`,
      {
        performanceMode: "compatible",
        nodeScale: scene.appearance.nodeScale,
      },
    );
    return () => controller.destroy();
  }, [
    forceSettings,
    initialNodes,
    layoutKey,
    limited.edges,
    scene.appearance.nodeScale,
  ]);

  const positioned = useMemo<PositionedNode[]>(() => {
    if (!workerCoords) return initialNodes;
    return initialNodes.map((node) => {
      const point = workerCoords.get(node.node_id);
      return point ? { ...node, x: point.x, y: point.y } : node;
    });
  }, [initialNodes, workerCoords]);

  const truncationNote = limited.truncated
    ? `SVG 元素上限：已显示 ${limited.nodes.length}/${scene.nodes.length} 节点，${limited.edges.length}/${scene.edges.length} 关系`
    : null;

  return (
    <GraphCanvas
      nodes={positioned}
      edges={limited.edges}
      scene={{ ...scene, nodes: positioned, edges: limited.edges }}
      onSelect={onSelect}
      onSelectEdge={onSelectEdge}
      controlsRef={controlsRef}
      focusRequest={focusRequest}
      svgTruncationNote={truncationNote}
      onSwitchToGpu={onSwitchToGpu}
    />
  );
}

function shouldShowSvgEdgeLabel(
  edge: GraphEdge,
  scene: GraphRenderScene,
  zoom: number,
): boolean {
  if (scene.selectedEdgeId === edge.edge_id) return true;
  if (scene.appearance.relationLabels === "never") return false;
  if (scene.appearance.relationLabels === "always") return scene.edges.length <= 2000;
  const touchesSelected = Boolean(scene.selectedId) && (
    edge.source_node_id === scene.selectedId || edge.target_node_id === scene.selectedId
  );
  if (scene.appearance.relationLabels === "selected") return touchesSelected;
  return touchesSelected || (zoom >= 1.55 && scene.edges.length <= 500);
}

function shouldShowSvgNodeLabel(
  node: PositionedNode,
  kind: "core" | "concept" | "group",
  selected: boolean,
  highlighted: boolean,
  scene: GraphRenderScene,
  zoom: number,
  maxRef: number,
): boolean {
  if (selected || highlighted) return true;
  if (scene.performance.labelDensity === "high") return scene.nodes.length <= 3000 || zoom >= 1.35;
  if (scene.performance.labelDensity === "low") return kind === "core" && (scene.nodes.length <= 800 || zoom >= 1.7);
  if (scene.nodes.length <= 500) return true;
  return kind === "core" || node.ref_count >= Math.max(3, maxRef * 0.55) || zoom >= 1.6;
}

export function GraphPage() {
  const viewportRef = useRef<GraphViewportHandle>(null);
  const fallbackRef = useRef<Pick<GraphViewportHandle, "focusSelected" | "resetView">>(null);
  const fullscreenRef = useRef<HTMLDivElement>(null);
  const snapshotGateRef = useRef(new GraphGenerationGate());
  const neighborhoodGateRef = useRef(new GraphGenerationGate());
  const sourceLabelsGateRef = useRef(new GraphGenerationGate());

  const { client, id, portable } = useStore();
  const [searchParams, setSearchParams] = useSearchParams();
  const { refreshServerTasks } = useRuntimeTasks();

  const [snapshot, setSnapshot] = useState<GraphLoadedSnapshot | null>(null);
  const [localGraph, setLocalGraph] = useState<GraphNeighborhoodData | null>(null);
  const [lodLevel, setLodLevel] = useState<GraphLodLevel>("local_detail");
  const [sourceLabels, setSourceLabels] = useState<Map<string, string>>(new Map());
  const [sourceLabelsLoaded, setSourceLabelsLoaded] = useState(false);
  const [sourceLabelsLoading, setSourceLabelsLoading] = useState(false);
  const [sourceLabelsHasMore, setSourceLabelsHasMore] = useState(false);
  const [preferences, setPreferences] = useState(portable ? cloneDefaults : loadGraphPreferences);
  const [loading, setLoading] = useState(true);
  const [expanding, setExpanding] = useState(false);
  const [loadProgress, setLoadProgress] = useState<GraphLoadProgress | null>(null);
  const [graphLoading, setGraphLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [rendererBackend, setRendererBackend] = useState("正在初始化");
  const [layoutStatus, setLayoutStatus] = useState<LayoutRuntimeStatus | null>(null);
  const [fps, setFps] = useState(0);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [panelMode, setPanelMode] = useState<"details" | "controls">("details");
  const [detailsDirty, setDetailsDirty] = useState(false);
  const [detailEpoch, setDetailEpoch] = useState(0);
  const [searchResultIds, setSearchResultIds] = useState<string[]>([]);
  const [focusRequest, setFocusRequest] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(searchParams.get("node"));
  const [selectedEdgeId, setSelectedEdgeId] = useState<string | null>(null);
  const [summarySubmitting, setSummarySubmitting] = useState(false);

  const viewMode = preferences.view.mode;
  const depth = preferences.view.depth;
  const selectedIdRef = useRef(selectedId);
  selectedIdRef.current = selectedId;

  useEffect(() => { if (!portable) saveGraphPreferences(preferences); }, [preferences, portable]);

  useEffect(() => {
    const snapshotGate = snapshotGateRef.current;
    const neighborhoodGate = neighborhoodGateRef.current;
    const sourceLabelsGate = sourceLabelsGateRef.current;
    return () => {
      snapshotGate.cancel();
      neighborhoodGate.cancel();
      sourceLabelsGate.cancel();
    };
  }, []);

  useEffect(() => {
    const syncFullscreenState = () => {
      const container = fullscreenRef.current;
      const active = document.fullscreenElement === container;
      setIsFullscreen(active);
      if (container && !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
        container.animate(
          active
            ? [
                { opacity: 0.72, transform: "scale(0.955)" },
                { opacity: 1, transform: "scale(1)" },
              ]
            : [
                { opacity: 0.84, transform: "scale(1.03)" },
                { opacity: 1, transform: "scale(1)" },
              ],
          { duration: 320, easing: "cubic-bezier(0.16, 1, 0.3, 1)" },
        );
      }
      requestAnimationFrame(() => viewportRef.current?.reheat());
    };
    document.addEventListener("fullscreenchange", syncFullscreenState);
    return () => document.removeEventListener("fullscreenchange", syncFullscreenState);
  }, []);

  const ensureSourceLabels = useCallback(() => {
    if (sourceLabelsLoaded || sourceLabelsLoading) return;
    const gate = sourceLabelsGateRef.current;
    const { generation, signal } = gate.begin();
    setSourceLabelsLoading(true);
    void loadGraphSourceLabelsOnDemand(client, {
      maxPages: DEFAULT_INITIAL_LOAD_BUDGET.sourceLabelMaxPages,
      portable,
      signal,
    }).then((result) => {
      if (!gate.isCurrent(generation, signal)) return;
      setSourceLabels(result.labels);
      setSourceLabelsHasMore(result.hasMore);
      setSourceLabelsLoaded(true);
      setSourceLabelsLoading(false);
    }).catch((caught: unknown) => {
      if (!gate.isCurrent(generation, signal) || isAbortError(caught)) return;
      setSourceLabelsLoading(false);
    });
  }, [client, portable, sourceLabelsLoaded, sourceLabelsLoading]);

  const cancelActiveLoad = useCallback(() => {
    snapshotGateRef.current.cancel();
    setExpanding(false);
    setLoadProgress(null);
  }, []);

  const loadGraph = useCallback(async (preferredNodeId?: string | null): Promise<boolean> => {
    const gate = snapshotGateRef.current;
    neighborhoodGateRef.current.cancel();
    const { generation, signal } = gate.begin();

    setLoading(true);
    setExpanding(false);
    setLoadProgress(null);
    setError(null);

    try {
      const requestedNode = preferredNodeId !== undefined
        ? preferredNodeId
        : (selectedIdRef.current ?? searchParams.get("node"));
      const initial = await loadInitialGraphSnapshot(client, {
        requestedNodeId: requestedNode,
        depth,
        signal,
        onProgress: (progress) => {
          if (gate.isCurrent(generation, signal)) {
            setLoadProgress(progress);
          }
        },
      });
      if (!gate.isCurrent(generation, signal)) {
        return false;
      }
      setSnapshot(initial);
      setLocalGraph(initial.neighborhood);
      setSelectedEdgeId(null);
      setDetailEpoch((current) => current + 1);
      setSelectedId(initial.anchorNodeId);
      setLodLevel("local_detail");
      return true;
    } catch (caught) {
      if (!gate.isCurrent(generation, signal) || isAbortError(caught)) {
        return false;
      }
      setError(caught instanceof Error ? caught.message : "无法加载图谱");
      return false;
    } finally {
      if (gate.isCurrentGeneration(generation)) {
        setLoading(false);
        setLoadProgress(null);
      }
    }
  }, [client, depth, searchParams]);

  const loadMorePages = useCallback(async () => {
    if (!snapshot || snapshot.scope === "full" || expanding || loading) return;
    const gate = snapshotGateRef.current;
    const { generation, signal } = gate.begin();

    setExpanding(true);
    setError(null);
    try {
      const expanded = await loadMoreGraphPages(snapshot, client, {
        nodePages: 1,
        edgePages: 1,
        signal,
        onProgress: (progress) => {
          if (gate.isCurrent(generation, signal)) {
            setLoadProgress(progress);
          }
        },
      });
      if (!gate.isCurrent(generation, signal)) return;
      setSnapshot(expanded);
    } catch (caught) {
      if (!gate.isCurrent(generation, signal) || isAbortError(caught)) {
        return;
      }
      if (isGraphRevisionChanged(caught)) {
        setError("图谱已更新，正在重新载入一致快照…");
        void loadGraph();
      } else {
        setError(caught instanceof Error ? caught.message : "增量加载失败");
      }
    } finally {
      if (gate.isCurrentGeneration(generation)) {
        setExpanding(false);
        setLoadProgress(null);
      }
    }
  }, [client, expanding, loadGraph, loading, snapshot]);

  const loadFullGraph = useCallback(async () => {
    if (expanding || loading) return;
    const gate = snapshotGateRef.current;
    neighborhoodGateRef.current.cancel();
    const { generation, signal } = gate.begin();

    setExpanding(true);
    setError(null);
    try {
      const full = await loadGraphFullSnapshot(client, {
        signal,
        onProgress: (progress) => {
          if (gate.isCurrent(generation, signal)) {
            setLoadProgress(progress);
          }
        },
      });
      if (!gate.isCurrent(generation, signal)) return;
      setSnapshot(full);
      setLocalGraph(null);
      setDetailEpoch((current) => current + 1);
      setSelectedId((current) => (
        current && full.nodes.some((node) => node.node_id === current)
          ? current
          : full.anchorNodeId
      ));
      if (lodLevel === "community" && full.groups.length === 0) {
        setLodLevel("local_detail");
      }
    } catch (caught) {
      if (!gate.isCurrent(generation, signal) || isAbortError(caught)) {
        return;
      }
      // Keep the existing bounded snapshot & view intact on failure.
      setError(caught instanceof Error ? caught.message : "加载完整图谱失败");
    } finally {
      if (gate.isCurrentGeneration(generation)) {
        setExpanding(false);
        setLoadProgress(null);
      }
    }
  }, [client, expanding, loading, lodLevel]);

  const summarizeGroups = async () => {
    if (portable) return;
    setSummarySubmitting(true);
    setError(null);
    try {
      await refreshServerTasks(await api.startSummarizeJob());
    } catch (caught) {
      setError(submissionError(caught));
    } finally {
      setSummarySubmitting(false);
    }
  };

  useEffect(() => {
    sourceLabelsGateRef.current.cancel();
    setSourceLabels(new Map());
    setSourceLabelsLoaded(false);
    setSourceLabelsLoading(false);
    setSourceLabelsHasMore(false);
    void loadGraph(searchParams.get("node"));
    // Initial load re-runs when switching stores.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, id]);

  useEffect(() => {
    if (!snapshot || !selectedId || isCommunitySuperNodeId(selectedId)) {
      setGraphLoading(false);
      return undefined;
    }
    const alreadyMatches = localGraph !== null
      && localGraph.revision === snapshot.revision
      && localGraph.anchor_node_id === selectedId
      && localGraph.depth === depth;
    if (viewMode !== "local" && snapshot.nodes.some((node) => node.node_id === selectedId)) {
      setGraphLoading(false);
      return undefined;
    }
    if (alreadyMatches) {
      setGraphLoading(false);
      return undefined;
    }

    const gate = neighborhoodGateRef.current;
    const { generation, signal } = gate.begin();

    setGraphLoading(true);
    const limit = snapshot.scope === "full" ? 5000 : DEFAULT_INITIAL_LOAD_BUDGET.localNodeLimit;
    const edgeLimit = snapshot.scope === "full" ? 20000 : DEFAULT_INITIAL_LOAD_BUDGET.localEdgeLimit;

    void client.graphNeighborhood(selectedId, {
      depth,
      direction: "both",
      limit,
      edgeLimit,
      expectedRevision: snapshot.revision,
      signal,
    }).then((neighborhood) => {
      if (!gate.isCurrent(generation, signal)) return;
      if (neighborhood.revision !== snapshot.revision) {
        setError("图谱刚刚发生更新，正在重新载入一致快照…");
        void loadGraph(selectedId);
        return;
      }
      setLocalGraph(neighborhood);
      setSnapshot((current) => {
        if (!current || current.revision !== neighborhood.revision) return current;
        return mergeNeighborhoodIntoSnapshot(current, neighborhood);
      });
      setGraphLoading(false);
    }).catch((caught: unknown) => {
      if (!gate.isCurrent(generation, signal) || isAbortError(caught)) {
        return;
      }
      setGraphLoading(false);
      if (isGraphRevisionChanged(caught)) {
        setError("图谱刚刚发生更新，正在重新载入一致快照…");
        void loadGraph(selectedId);
      } else {
        setError(caught instanceof Error ? caught.message : "无法加载图谱数据");
      }
    });

    return () => {
      gate.cancel();
    };
  }, [client, depth, loadGraph, localGraph, selectedId, snapshot?.revision, snapshot?.scope, viewMode]);

  const catalog = useMemo<GraphCatalog | null>(() => (
    snapshot
      ? {
          revision: snapshot.revision,
          nodes: snapshot.nodes,
          groups: snapshot.groups,
          meta: snapshot.meta,
        }
      : null
  ), [snapshot]);

  const activeLocalGraph = viewMode === "local"
    && localGraph?.revision === snapshot?.revision
    && localGraph?.anchor_node_id === selectedId
    && localGraph.depth === depth
    ? localGraph
    : null;

  const relatedNodeIds = useMemo(() => {
    if (viewMode !== "local") return new Set<string>();
    const ids = new Set(activeLocalGraph?.nodes.map((node) => node.node_id) ?? []);
    if (selectedId) ids.add(selectedId);
    return ids;
  }, [activeLocalGraph, selectedId, viewMode]);

  const relatedEdgeIds = useMemo(() => new Set(
    viewMode === "local" ? (activeLocalGraph?.edges ?? []).map((edge) => edge.edge_id) : [],
  ), [activeLocalGraph, viewMode]);

  const highlightedNodes = useMemo(() => {
    const ids = new Set(searchResultIds);
    return (snapshot?.nodes ?? []).filter((node) => ids.has(node.node_id));
  }, [snapshot, searchResultIds]);

  const highlightedIds = useMemo(
    () => new Set(highlightedNodes.map((node) => node.node_id)),
    [highlightedNodes],
  );

  const groupFilter = useMemo(() => {
    if (preferences.filters.groupId === "all") return null;
    const group = snapshot?.groups.find(
      (item) => item.group_id === preferences.filters.groupId,
    );
    return group?.node_ids?.length ? new Set(group.node_ids) : new Set<string>();
  }, [snapshot, preferences.filters.groupId]);

  const visibleNodes = useMemo<GraphVisualizationNode[]>(() => (
    (snapshot?.nodes ?? []).filter((node) => (
      (!groupFilter || groupFilter.has(node.node_id))
      && (preferences.filters.sourceId === "all" || node.source_ids.includes(preferences.filters.sourceId))
      && (preferences.filters.tag === "all" || node.tags.includes(preferences.filters.tag))
      && (node.weight ?? 0) >= preferences.filters.minNodeWeight
      && node.ref_count >= preferences.filters.minRefCount
    ))
  ), [
    snapshot,
    groupFilter,
    preferences.filters.minNodeWeight,
    preferences.filters.minRefCount,
    preferences.filters.sourceId,
    preferences.filters.tag,
  ]);

  const visibleIds = useMemo(
    () => new Set(visibleNodes.map((node) => node.node_id)),
    [visibleNodes],
  );

  const activeRelationTypes = useMemo(
    () => [...new Set((snapshot?.edges ?? []).map((edge) => edge.relation))].sort(),
    [snapshot],
  );

  const visibleEdges = useMemo(() => (
    (snapshot?.edges ?? []).filter((edge) => (
      visibleIds.has(edge.source_node_id)
      && visibleIds.has(edge.target_node_id)
      && edge.weight >= preferences.filters.minEdgeWeight
      && (
        preferences.filters.relation === "all"
        || edge.relation === preferences.filters.relation
      )
    ))
  ), [
    snapshot,
    preferences.filters.minEdgeWeight,
    preferences.filters.relation,
    visibleIds,
  ]);

  const maxRefCount = useMemo(
    () => maxNodeRefCount(snapshot?.nodes ?? [], 1),
    [snapshot],
  );

  const lodProjection = useMemo(() => projectGraphForLod({
    lodLevel,
    dataScope: snapshot?.scope ?? "bounded",
    meta: snapshot?.meta ?? null,
    nodes: visibleNodes,
    edges: visibleEdges,
    groups: snapshot?.groups ?? [],
    selectedId,
    highlightedIds,
    relatedNodeIds,
    neighborhood: activeLocalGraph ?? snapshot?.neighborhood ?? null,
    maxRefCount,
  }), [
    activeLocalGraph,
    highlightedIds,
    lodLevel,
    maxRefCount,
    relatedNodeIds,
    selectedId,
    snapshot,
    visibleEdges,
    visibleNodes,
  ]);

  const positionedNodes = useMemo(
    () => computeInitialLayout(lodProjection.nodes, preferences.appearance.nodeScale),
    [lodProjection.nodes, preferences.appearance.nodeScale],
  );

  const selected = useMemo(
    () => (snapshot?.nodes ?? []).find((node) => node.node_id === selectedId) ?? null,
    [selectedId, snapshot],
  );
  const selectedEdge = useMemo(
    () => lodProjection.edges.find((edge) => edge.edge_id === selectedEdgeId) ?? null,
    [lodProjection.edges, selectedEdgeId],
  );

  const relatedRelationEdges = useMemo(() => (
    selectedEdge ? [selectedEdge] : []
  ), [selectedEdge]);
  const selectedRelationNodeIds = useMemo(() => new Set(
    relatedRelationEdges.flatMap((edge) => [edge.source_node_id, edge.target_node_id]),
  ), [relatedRelationEdges]);
  const selectedRelationEdgeIds = useMemo(() => new Set(
    relatedRelationEdges.map((edge) => edge.edge_id),
  ), [relatedRelationEdges]);
  const selectedEdges = useMemo(
    () => visibleEdges.filter((edge) => (
      edge.source_node_id === selectedId || edge.target_node_id === selectedId
    )),
    [selectedId, visibleEdges],
  );
  const nodesById = useMemo(
    () => new Map<string, GraphNode>(
      (snapshot?.nodes ?? []).map((node) => [node.node_id, node]),
    ),
    [snapshot],
  );

  const nodeKinds = useMemo(() => {
    if (lodProjection.nodeKindsOverride) return lodProjection.nodeKindsOverride;
    return new Map<string, GraphNodeKind>(
      positionedNodes.map((node) => [
        node.node_id,
        isCoreGraphNode(node, maxRefCount) ? "core" : "concept",
      ]),
    );
  }, [lodProjection.nodeKindsOverride, maxRefCount, positionedNodes]);

  const effectiveContextMode = lodProjection.effectiveLod === "community"
    ? "global"
    : selectedEdge
      ? "local"
      : viewMode;

  const nodeStyles = useMemo(() => new Map(
    lodProjection.nodes.map((node) => {
      const highlighted = highlightedIds.has(node.node_id);
      const isSelected = effectiveContextMode === "local" && node.node_id === selectedId;
      const isRelated = effectiveContextMode === "local" && relatedNodeIds.has(node.node_id);
      const isSelectedRelationEndpoint = selectedEdge !== null && (
        node.node_id === selectedEdge.source_node_id || node.node_id === selectedEdge.target_node_id
      );
      const isRelationNode = selectedRelationNodeIds.has(node.node_id);
      const color = selectedEdge
        ? isSelectedRelationEndpoint
          ? preferences.appearance.colors.selectedNode
          : isRelationNode
            ? preferences.appearance.colors.relatedNode
            : preferences.appearance.colors.unrelatedNode
        : effectiveContextMode === "global"
          ? preferences.appearance.colors.globalNode
          : isSelected
            ? preferences.appearance.colors.selectedNode
            : isRelated
              ? preferences.appearance.colors.relatedNode
              : preferences.appearance.colors.unrelatedNode;
      const alpha = selectedEdge
        ? isSelectedRelationEndpoint || isRelationNode || highlighted
          ? 1
          : preferences.appearance.unrelatedOpacity
        : effectiveContextMode === "global" || isSelected || isRelated || highlighted
          ? 1
          : preferences.appearance.unrelatedOpacity;
      return [
        node.node_id,
        resolveSemanticNodeVisualStyle(
          node,
          color,
          preferences.appearance.canvasPreset,
          alpha,
        ),
      ];
    }),
  ), [
    effectiveContextMode,
    highlightedIds,
    lodProjection.nodes,
    preferences.appearance,
    relatedNodeIds,
    selectedEdge,
    selectedId,
    selectedRelationNodeIds,
  ]);

  const contextEdges = useMemo(() => (
    viewMode === "local" && activeLocalGraph
      ? activeLocalGraph.edges.filter((edge) => (
        visibleIds.has(edge.source_node_id) && visibleIds.has(edge.target_node_id)
      ))
      : visibleEdges
  ), [activeLocalGraph, viewMode, visibleEdges, visibleIds]);

  const selectedPaths = useMemo(
    () => buildReadableRelationPaths(selectedId, contextEdges, nodesById, 24),
    [contextEdges, nodesById, selectedId],
  );
  const selectedIsCore = selected ? isCoreGraphNode(selected, maxRefCount) : false;
  const sceneHighlightedIds = useMemo(() => (
    selectedEdge
      ? new Set([...highlightedIds, ...selectedRelationNodeIds])
      : highlightedIds
  ), [highlightedIds, selectedEdge, selectedRelationNodeIds]);

  const graphScene = useMemo<GraphRenderScene>(() => ({
    nodes: positionedNodes,
    edges: lodProjection.edges,
    selectedId: selectedEdge || lodProjection.effectiveLod === "community" ? null : selectedId,
    selectedEdgeId,
    highlightedIds: sceneHighlightedIds,
    relatedNodeIds: selectedEdge ? selectedRelationNodeIds : relatedNodeIds,
    relatedEdgeIds: selectedEdge ? selectedRelationEdgeIds : relatedEdgeIds,
    contextMode: effectiveContextMode,
    nodeKinds,
    nodeStyles,
    appearance: preferences.appearance,
    performance: preferences.performance,
  }), [
    effectiveContextMode,
    lodProjection.edges,
    lodProjection.effectiveLod,
    nodeKinds,
    nodeStyles,
    positionedNodes,
    preferences.appearance,
    preferences.performance,
    relatedEdgeIds,
    relatedNodeIds,
    sceneHighlightedIds,
    selectedEdge,
    selectedEdgeId,
    selectedId,
    selectedRelationEdgeIds,
    selectedRelationNodeIds,
  ]);

  const topologySignature = useMemo(
    () => makeTopologySignature(lodProjection.nodes, lodProjection.edges),
    [lodProjection.edges, lodProjection.nodes],
  );

  const layoutKey = useMemo(() => id + "|" + makeLayoutCacheKey(
    snapshot?.revision ?? "empty",
    viewMode,
    viewMode === "local" ? selectedId : null,
    viewMode === "local" ? depth : 0,
    preferences.force,
    preferences.appearance.nodeScale,
    topologySignature,
  ), [
    depth,
    id,
    preferences.appearance.nodeScale,
    preferences.force,
    selectedId,
    snapshot?.revision,
    topologySignature,
    viewMode,
  ]);

  const selectNode = (nodeId: string) => {
    const communityGroupId = extractCommunityGroupId(nodeId);
    if (communityGroupId) {
      setSelectedEdgeId(null);
      setPreferences((current) => ({
        ...current,
        filters: { ...current.filters, groupId: communityGroupId },
      }));
      setLodLevel("standard");
      const group = snapshot?.groups.find((item) => item.group_id === communityGroupId);
      const firstMember = group?.node_ids?.[0];
      if (firstMember) {
        setSelectedId(firstMember);
      }
      return true;
    }

    if (nodeId !== selectedId && detailsDirty && !window.confirm("放弃尚未保存的摘要修改并切换节点？")) return false;
    setSelectedId(nodeId);
    setSelectedEdgeId(null);
    setPanelMode("details");
    setLodLevel("local_detail");
    setPreferences((current) => ({
      ...current,
      view: { ...current.view, mode: "local" },
    }));
    setSearchParams(portable ? { store: id, node: nodeId } : { node: nodeId }, { replace: true });
    return true;
  };

  const selectEdge = (edgeId: string) => {
    if (detailsDirty && !window.confirm("放弃尚未保存的摘要修改并查看关系？")) return;
    setSelectedEdgeId(edgeId);
    setPanelMode("details");
  };

  const returnToGlobal = () => {
    setSelectedEdgeId(null);
    setPreferences((current) => ({
      ...current,
      view: { ...current.view, mode: "global" },
    }));
    if (snapshot?.scope === "bounded") {
      setLodLevel(snapshot.groups.length > 0 ? "community" : "core");
    } else {
      setLodLevel("local_detail");
    }
  };

  const handleLodChange = (nextLod: GraphLodLevel) => {
    setSelectedEdgeId(null);
    setLodLevel(nextLod);
    if (nextLod === "community" || nextLod === "core") {
      setPreferences((current) => ({
        ...current,
        view: { ...current.view, mode: "global" },
      }));
    } else if (nextLod === "local_detail") {
      setPreferences((current) => ({
        ...current,
        view: { ...current.view, mode: "local" },
      }));
    }
  };

  const toggleFullscreen = async () => {
    setError(null);
    try {
      if (document.fullscreenElement === fullscreenRef.current) {
        await document.exitFullscreen();
        return;
      }
      if (!fullscreenRef.current || !document.fullscreenEnabled) {
        throw new Error("当前浏览器未开放全屏显示能力");
      }
      await fullscreenRef.current.requestFullscreen();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "无法进入图谱全屏模式");
    }
  };

  const progressText = loadProgress
    ? `${loadProgress.stage === "nodes" ? "节点" : loadProgress.stage === "edges" ? "关系" : "图谱"} ${loadProgress.completed}/${Math.max(1, loadProgress.total)}`
    : null;

  return (
    <section
      className="graph-page page-stack"
      data-graph-scope={snapshot?.scope ?? "loading"}
      data-graph-lod={lodProjection.effectiveLod}
      data-graph-truncated={lodProjection.truncated ? "true" : "false"}
    >
      <PageIntro
        title="知识图谱"
        actions={
          <>
            <GraphNodeSearch query={preferences.filters.query} revision={snapshot?.revision}
              onQueryChange={(query) => setPreferences((current) => ({ ...current, filters: { ...current.filters, query } }))}
              onResults={setSearchResultIds} onSelect={(nodeId) => {
                if (!selectNode(nodeId)) return;
                setPreferences((current) => ({
                  ...current, filters: { ...current.filters, groupId: "all", sourceId: "all", tag: "all", minNodeWeight: 0, minRefCount: 0 },
                }));
                setFocusRequest((current) => current + 1);
              }} />
            <div className="graph-page-actions">
              <RefreshButton className="button button--secondary" iconSize={16} busy={loading} onClick={() => {
                if (detailsDirty && !window.confirm("放弃尚未保存的摘要修改并刷新图谱？")) return;
                setDetailsDirty(false);
                void manualRefresh(async () => {
                  if (!(await loadGraph())) throw new Error("无法加载图谱");
                });
              }} disabled={loading}>
                刷新图谱
              </RefreshButton>
              {!portable && <button
                className="button button--primary"
                type="button"
                onClick={() => void summarizeGroups()}
                disabled={summarySubmitting}
                title="根据当前图谱重新生成节点群摘要"
              >
                <Network className={summarySubmitting ? "spin" : ""} size={16} />
                {summarySubmitting ? "正在提交" : "总结节点群"}
              </button>}
            </div>
          </>
        }
      />
      {error ? <ErrorNotice message={error} /> : null}

      <div
        ref={fullscreenRef}
        className={`graph-layout graph-layout--studio ${preferences.appearance.canvasPreset === "obsidian" ? "is-theme-dark" : "is-theme-light"} ${isFullscreen ? "is-fullscreen-mode" : ""}`}
      >
        <section className={`graph-canvas card ${preferences.appearance.canvasPreset === "obsidian" ? "is-obsidian" : ""}`}>
          {loading ? <LoadingState label="正在按需加载图谱快照…" /> : null}
          {!loading ? (
            <GraphViewport
              key={preferences.performance.mode}
              ref={viewportRef}
              scene={graphScene}
              onSelect={selectNode}
              onSelectEdge={selectEdge}
              onBackendChange={(backend) => {
                setRendererBackend(backend);
                if (backend === "svg") setFps(0);
              }}
              onLayoutStatus={setLayoutStatus}
              onFpsChange={setFps}
              layoutKey={layoutKey}
              forceSettings={preferences.force}
              focusRequest={focusRequest}
              fallbackRef={fallbackRef}
              fallback={
                <SvgGraphFallback
                  scene={graphScene}
                  forceSettings={preferences.force}
                  layoutKey={layoutKey}
                  onSelect={selectNode}
                  onSelectEdge={selectEdge}
                  onLayoutStatus={setLayoutStatus}
                  onSwitchToGpu={() => setPreferences((current) => ({
                    ...current,
                    performance: { ...current.performance, mode: "high" },
                  }))}
                  controlsRef={fallbackRef}
                  focusRequest={focusRequest}
                />
              }
            />
          ) : null}
          <div className="graph-fullscreen-toolbar" aria-label="图谱全屏工具">
            <button
              className={`graph-fullscreen-button graph-return-global ${viewMode === "global" ? "is-active" : ""}`}
              type="button"
              onClick={returnToGlobal}
              aria-pressed={viewMode === "global"}
              title={snapshot?.scope === "bounded" ? "切换到总览视图（按需子图，可显式加载全图）" : "显示全部知识节点和关系"}
            >
              <Globe2 size={16} />
              <span>回归全局</span>
            </button>
            <button
              className="graph-fullscreen-button"
              type="button"
              onClick={() => void toggleFullscreen()}
              disabled={!document.fullscreenEnabled}
              title={isFullscreen ? "退出全屏" : "全屏查看知识图谱"}
              aria-pressed={isFullscreen}
            >
              {isFullscreen ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
              <span>{isFullscreen ? "退出全屏" : "全屏图谱"}</span>
            </button>
          </div>

          {!loading && snapshot ? (
            <div className="graph-lod-bar" aria-label="图谱层级与按需加载状态">
              <div className="graph-lod-bar__levels" role="group" aria-label="图谱层级切换">
                <Layers size={13} aria-hidden="true" />
                {LOD_ORDER.map((level) => (
                  <button
                    key={level}
                    type="button"
                    className={lodLevel === level ? "is-active" : ""}
                    aria-pressed={lodLevel === level}
                    onClick={() => handleLodChange(level)}
                  >
                    {LOD_LABELS[level]}
                  </button>
                ))}
              </div>
              <div className="graph-lod-bar__status" role="status">
                <span className={`graph-lod-pill ${lodProjection.truncated ? "is-partial" : "is-complete"}`}>
                  {lodProjection.truncated ? "按需截断" : "完整视图"}
                </span>
                <span
                  className="graph-lod-bar__counts"
                  title={[
                    snapshot.anchorOrigin === "bounded_seed" ? "默认锚点取自有界种子页，不扫描全图" : null,
                    ...lodProjection.truncationReasons,
                  ].filter(Boolean).join("；")}
                >
                  {`已载入 ${snapshot.nodes.length}/${snapshot.meta.node_count} 节点 · ${snapshot.edges.length}/${snapshot.meta.edge_count} 关系`}
                  {lodProjection.nodes.length !== snapshot.nodes.length
                    ? `（当前显示 ${lodProjection.nodes.length}）`
                    : ""}
                </span>
                {lodProjection.fallbackNotice ? (
                  <span className="graph-lod-bar__hint">{lodProjection.fallbackNotice}</span>
                ) : null}
              </div>
              <div className="graph-lod-bar__actions">
                {expanding ? (
                  <button
                    type="button"
                    className="graph-lod-action is-cancel"
                    onClick={cancelActiveLoad}
                  >
                    <XCircle size={13} />
                    <span>{progressText ? `取消 (${progressText})` : "取消加载"}</span>
                  </button>
                ) : snapshot.scope === "bounded" ? (
                  <>
                    <button
                      type="button"
                      className="graph-lod-action"
                      onClick={() => void loadMorePages()}
                      title="按分页预算增量加载更多节点和关系"
                    >
                      <PlusCircle size={13} />
                      <span>加载更多</span>
                    </button>
                    <button
                      type="button"
                      className="graph-lod-action is-primary"
                      onClick={() => void loadFullGraph()}
                      title="显式下载并展示当前知识库的全部节点与关系"
                    >
                      <Download size={13} />
                      <span>加载完整图谱</span>
                    </button>
                  </>
                ) : null}
              </div>
            </div>
          ) : null}

          <button className="graph-settings-button graph-fullscreen-button" type="button" aria-label="图谱设置"
            aria-pressed={panelMode === "controls"} onClick={() => {
              if (panelMode === "details" && detailsDirty && !window.confirm("放弃尚未保存的摘要修改并打开设置？")) return;
              setPanelMode((current) => current === "controls" ? "details" : "controls");
            }}><Settings2 size={15} /><span>图谱设置</span></button>

        </section>

        {panelMode === "details" ? (
          <aside
            className={`graph-node-detail-card card ${preferences.appearance.canvasPreset === "obsidian" ? "is-theme-dark" : "is-theme-light"}`}
            aria-label="节点或关系详情"
          >
            <div className="graph-node-detail-card__scroll">
              {selectedEdge ? (
                <GraphRelationDetails
                  selected={selectedEdge}
                  related={relatedRelationEdges}
                  nodesById={nodesById}
                  onSelectNode={selectNode}
                />
              ) : (
                <GraphDetails
                  key={detailEpoch}
                  selected={selected}
                  paths={selectedPaths}
                  directRelationCount={selectedEdges.length}
                  isCore={selectedIsCore}
                  sourceLabels={sourceLabels}
                  onSelect={selectNode}
                  onChanged={async () => {
                    await loadGraph();
                  }}
                  onDirtyChange={setDetailsDirty}
                />
              )}
            </div>
          </aside>
        ) : null}

        {panelMode === "controls" ? (
          <GraphControlPanel
            preferences={preferences}
            onPreferencesChange={setPreferences}
            catalog={catalog}
            activeNodes={visibleNodes}
            activeRelationTypes={activeRelationTypes}
            highlightedNodes={highlightedNodes}
            sourceLabels={sourceLabels}
            onEnsureSourceLabels={ensureSourceLabels}
            sourceLabelsLoading={sourceLabelsLoading}
            sourceLabelsHasMore={sourceLabelsHasMore}
            rendererBackend={rendererBackend}
            layoutStatus={layoutStatus}
            fps={fps}
            loading={loading || graphLoading || expanding}
            onSelect={selectNode}
            onReheat={() => viewportRef.current?.reheat()}
            fullscreen={isFullscreen}
            onShowDetails={() => setPanelMode("details")}
            onRequestClose={() => setPanelMode("details")}
          />
        ) : null}
      </div>
    </section>
  );
}
