import {
  Application,
  Circle,
  Container,
  FederatedPointerEvent,
  Graphics,
  GraphicsContext,
  Rectangle,
  Text,
} from "pixi.js";

import type { PositionedNode } from "../../../lib/forceLayout";
import type { GraphEdge } from "../../../types/api";
import { maxNodeRefCount } from "../lod/graphLod";
import {
  GRAPH_MAX_ZOOM,
  GRAPH_MIN_ZOOM,
  graphLabel,
  nodeRadius,
  type GraphRenderScene,
  type GraphRenderer,
  type GraphRendererCallbacks,
} from "./GraphRenderer";
import {
  calculateLayoutWorld,
  graphNodeCollisionRadius,
  type LayoutWorld,
} from "./layoutTypes";
import { distanceToSegment } from "./hitTesting";
import { GraphSpatialIndex, type WorldBounds } from "./spatialIndex";

type ScreenPoint = { x: number; y: number };
type DragState =
  | { kind: "pan"; origin: ScreenPoint; pan: ScreenPoint }
  | { kind: "node"; nodeId: string };

type NodeRenderRecord = {
  index: number;
  nodeId: string;
  container: Container;
  body: Graphics;
  hitCircle: Circle;
  radius: number;
  styleKey: string;
  label: Text | null;
};

export type PixiRendererStats = {
  rebuildCount: number;
  incrementalUpdateCount: number;
  hitAreaUpdateCount: number;
  edgeDrawCount: number;
  contextPoolSize: number;
  nodeTextPoolSize: number;
  activeNodeLabels: number;
  activeEdgeLabels: number;
};

const COLORS = {
  edge: 0x7258c7,
  edgeLabel: 0x78847f,
  core: { fill: 0xe7f3ef, stroke: 0x087f6a },
  concept: { fill: 0xf0edf8, stroke: 0x7258c7 },
  group: { fill: 0xfbf1df, stroke: 0xb9700a },
  text: 0x26332f,
  muted: 0x788580,
} as const;

const NODE_POINTER_SAFETY_PX = 12;
const EDGE_POINTER_THRESHOLD_PX = 10;
const GRAPH_FONT_FAMILY = "Inter, 'Segoe UI', 'Microsoft YaHei', sans-serif";
const VIEWPORT_EDGE_PADDING_WORLD = 200;
const DYNAMIC_EDGE_THROTTLE_THRESHOLD = 4000;
const DYNAMIC_EDGE_DRAW_BUDGET = 6000;
const SPATIAL_EDGE_THRESHOLD = 400;
const MAX_NODE_TEXT_POOL = 1400;
const MAX_EDGE_TEXT_POOL = 360;
const MAX_SHARED_CONTEXTS = 512;

function graphTextResolution(): number {
  return Math.min(3, Math.max(2, (globalThis.devicePixelRatio || 1) * 1.5));
}

/**
 * Explicitly owned shared GraphicsContext pool for PixiJS v8.
 * Individual Graphics nodes MUST be destroyed with `{ context: false }` while
 * this pool remains the sole owner responsible for calling `context.destroy()`.
 */
class SharedNodeContextPool {
  private readonly contexts = new Map<string, GraphicsContext>();

  get size(): number {
    return this.contexts.size;
  }

  acquire(
    radius: number,
    fill: number,
    stroke: number,
    selected: boolean,
    highlighted: boolean,
  ): { key: string; context: GraphicsContext } {
    const quantizedRadius = Math.max(4, Math.round(radius * 2) / 2);
    const key = `${quantizedRadius}:${fill}:${stroke}:${selected ? 1 : 0}:${highlighted ? 1 : 0}`;
    let context = this.contexts.get(key);
    if (!context) {
      context = new GraphicsContext();
      if (selected || highlighted) {
        context
          .circle(0, 0, quantizedRadius + 8)
          .stroke({
            color: stroke,
            alpha: highlighted ? 0.88 : 0.5,
            width: highlighted ? 3 : 1.6,
          });
      }
      context
        .circle(0, 0, quantizedRadius)
        .fill({ color: fill, alpha: 1 })
        .stroke({ color: stroke, width: selected ? 2.8 : 1.6 });
      this.contexts.set(key, context);
    }
    return { key, context };
  }

  pruneUnused(activeKeys: ReadonlySet<string>): void {
    if (this.contexts.size <= MAX_SHARED_CONTEXTS) return;
    for (const [key, context] of this.contexts) {
      if (activeKeys.has(key)) continue;
      context.destroy();
      this.contexts.delete(key);
      if (this.contexts.size <= MAX_SHARED_CONTEXTS / 2) break;
    }
  }

  destroyAll(): void {
    for (const context of this.contexts.values()) {
      context.destroy();
    }
    this.contexts.clear();
  }
}

/**
 * Bounded Text object pool owned by PixiGraphRenderer to avoid destroying and
 * recreating canvas-backed Text textures across selection and zoom LOD changes.
 */
class GraphTextPool {
  private readonly free: Text[] = [];

  constructor(private readonly maxPoolSize: number) {}

  get size(): number {
    return this.free.length;
  }

  obtain(
    textValue: string,
    fill: number,
    strokeColor: number,
    strokeWidth: number,
    fontSize: number,
    letterSpacing: number,
  ): Text {
    const recycled = this.free.pop();
    if (recycled) {
      if (recycled.text !== textValue) recycled.text = textValue;
      recycled.style.fill = fill;
      recycled.style.stroke = { color: strokeColor, width: strokeWidth };
      recycled.visible = true;
      return recycled;
    }
    const label = new Text({
      text: textValue,
      resolution: graphTextResolution(),
      roundPixels: true,
      style: {
        fill,
        fontFamily: GRAPH_FONT_FAMILY,
        fontSize,
        fontWeight: "700",
        align: "center",
        letterSpacing,
        stroke: {
          color: strokeColor,
          width: strokeWidth,
        },
      },
    });
    label.anchor.set(0.5);
    label.eventMode = "none";
    return label;
  }

  release(label: Text): void {
    label.removeFromParent();
    label.visible = false;
    if (this.free.length < this.maxPoolSize) {
      this.free.push(label);
    } else {
      label.destroy();
    }
  }

  destroyAll(): void {
    for (let index = 0; index < this.free.length; index += 1) {
      this.free[index].destroy();
    }
    this.free.length = 0;
  }
}

export class PixiGraphRenderer implements GraphRenderer {
  readonly backend = "pixi-webgl";

  private app: Application | null = null;
  private readonly world = new Container();
  private readonly edgeLayer = new Container();
  private readonly labelLayer = new Container();
  private readonly nodeLayer = new Container();
  private edgeGraphics: Graphics | null = null;
  private callbacks: GraphRendererCallbacks | null = null;
  private scene: GraphRenderScene | null = null;
  private lastAppliedScene: GraphRenderScene | null = null;
  private zoom = 1;
  private pan: ScreenPoint = { x: 0, y: 0 };
  private panMode = false;
  private drag: DragState | null = null;
  private resizeObserver: ResizeObserver | null = null;

  private readonly nodeContainers = new Map<string, Container>();
  private readonly nodeRecords = new Map<string, NodeRenderRecord>();
  private readonly edgeLabels = new Map<string, Text>();
  private readonly sceneNodesById = new Map<string, PositionedNode>();
  private readonly nodeIndexById = new Map<string, number>();
  private posX = new Float32Array(0);
  private posY = new Float32Array(0);
  private nodeRadii = new Float32Array(0);

  private readonly contextPool = new SharedNodeContextPool();
  private readonly nodeTextPool = new GraphTextPool(MAX_NODE_TEXT_POOL);
  private readonly edgeTextPool = new GraphTextPool(MAX_EDGE_TEXT_POOL);
  private readonly spatialIndex = new GraphSpatialIndex();
  private nodeSpatialDirty = true;
  private edgeSpatialDirty = true;

  private nodeLabelIds = new Set<string>();
  private edgeLabelIds = new Set<string>();
  private readonly manualPositions = new Map<string, ScreenPoint>();
  private readonly externalPositions = new Map<string, ScreenPoint>();
  private fpsWindowStartedAt = 0;
  private fpsFrames = 0;
  private maxRefCount = 1;
  private labelLodKey = "";
  private edgesDirty = false;
  private dynamicPositionFrames = 0;
  private frameCounter = 0;
  private lastHitAreaScale = Number.NaN;
  private lastHitAreaNodeScale = Number.NaN;
  private lastDrawnEdgeBounds: WorldBounds | null = null;
  private wheelFrame: number | null = null;
  private pendingWheelDelta = 0;
  private pendingWheelAnchor: ScreenPoint | null = null;
  private layoutWorld: LayoutWorld = calculateLayoutWorld(new Float32Array());

  private rebuildCount = 0;
  private incrementalUpdateCount = 0;
  private hitAreaUpdateCount = 0;
  private edgeDrawCount = 0;

  private readonly onWheel = (event: WheelEvent) => {
    event.preventDefault();
    const direction = event.deltaY < 0 ? 1 : -1;
    const magnitude = Math.min(0.16, Math.max(0.025, Math.abs(event.deltaY) * 0.0015));
    this.pendingWheelDelta += direction * magnitude;
    this.pendingWheelAnchor = { x: event.offsetX, y: event.offsetY };
    if (this.wheelFrame !== null) return;
    this.wheelFrame = requestAnimationFrame(() => {
      this.wheelFrame = null;
      const delta = this.pendingWheelDelta;
      const anchor = this.pendingWheelAnchor;
      this.pendingWheelDelta = 0;
      this.pendingWheelAnchor = null;
      this.zoomBy(delta, anchor ?? undefined);
    });
  };

  getStats(): PixiRendererStats {
    let activeNodeLabels = 0;
    for (const record of this.nodeRecords.values()) {
      if (record.label) activeNodeLabels += 1;
    }
    return {
      rebuildCount: this.rebuildCount,
      incrementalUpdateCount: this.incrementalUpdateCount,
      hitAreaUpdateCount: this.hitAreaUpdateCount,
      edgeDrawCount: this.edgeDrawCount,
      contextPoolSize: this.contextPool.size,
      nodeTextPoolSize: this.nodeTextPool.size,
      activeNodeLabels,
      activeEdgeLabels: this.edgeLabels.size,
    };
  }

  async mount(
    host: HTMLElement,
    scene: GraphRenderScene,
    callbacks: GraphRendererCallbacks,
  ): Promise<void> {
    this.destroy();
    this.scene = scene;
    this.lastAppliedScene = scene;
    this.updateLayoutWorld(scene);
    this.callbacks = callbacks;

    const app = new Application();
    await app.init({
      preference: "webgl",
      powerPreference: "high-performance",
      antialias: true,
      backgroundAlpha: 0,
      autoDensity: true,
      resolution: Math.min(globalThis.devicePixelRatio || 1, 2),
      resizeTo: host,
    });
    this.app = app;
    app.ticker.maxFPS = scene.performance.maxFps;
    this.fpsWindowStartedAt = performance.now();
    this.fpsFrames = 0;
    app.ticker.add(this.handleFrame);
    app.canvas.className = "graph-pixi-canvas";
    app.canvas.setAttribute("aria-hidden", "true");
    host.replaceChildren(app.canvas);

    this.edgeLayer.interactiveChildren = false;
    this.edgeLayer.eventMode = "none";
    this.labelLayer.interactiveChildren = false;
    this.labelLayer.eventMode = "none";
    this.world.addChild(this.edgeLayer, this.labelLayer, this.nodeLayer);
    this.edgeGraphics = new Graphics();
    this.edgeGraphics.eventMode = "none";
    this.edgeLayer.addChild(this.edgeGraphics);
    app.stage.addChild(this.world);
    app.stage.eventMode = "static";
    app.stage.cursor = "grab";
    this.updateStageHitArea();
    app.stage.on("pointerdown", this.handleStagePointerDown);
    app.stage.on("pointermove", this.handlePointerMove);
    app.stage.on("pointerup", this.handlePointerUp);
    app.stage.on("pointerupoutside", this.handlePointerUp);
    app.stage.on("pointertap", this.handleStagePointerTap);
    app.canvas.addEventListener("wheel", this.onWheel, { passive: false });

    this.resizeObserver = new ResizeObserver(() => {
      this.updateStageHitArea();
      this.applyViewport(true);
    });
    this.resizeObserver.observe(host);
    this.rebuildScene();
    this.applyViewport(true);
  }

  update(scene: GraphRenderScene): void {
    if (this.lastAppliedScene === scene && this.app) return;
    const prevScene = this.scene;
    const sameTopology = this.hasSameNodeTopology(prevScene, scene);
    this.scene = scene;
    this.lastAppliedScene = scene;

    if (this.app) {
      this.app.ticker.maxFPS = scene.performance.maxFps;
    }

    if (sameTopology && this.app && this.nodeRecords.size === scene.nodes.length) {
      this.applyIncrementalSceneUpdate(prevScene!, scene);
      return;
    }

    this.updateLayoutWorld(scene);
    const activeIds = new Set(scene.nodes.map((node) => node.node_id));
    for (const nodeId of this.manualPositions.keys()) {
      if (!activeIds.has(nodeId)) this.manualPositions.delete(nodeId);
    }
    for (const nodeId of this.externalPositions.keys()) {
      if (!activeIds.has(nodeId)) this.externalPositions.delete(nodeId);
    }
    if (this.app) {
      this.rebuildScene();
      this.applyViewport(true);
    }
  }

  setPositions(nodeIds: string[], positions: Float32Array): void {
    if (positions.length !== nodeIds.length * 2) return;
    const draggedId = this.drag?.kind === "node" ? this.drag.nodeId : null;
    for (let index = 0; index < nodeIds.length; index += 1) {
      const nodeId = nodeIds[index];
      if (nodeId === draggedId) continue;
      const x = positions[index * 2];
      const y = positions[index * 2 + 1];
      this.externalPositions.set(nodeId, { x, y });
      const nodeIdx = this.nodeIndexById.get(nodeId);
      if (nodeIdx !== undefined) {
        this.posX[nodeIdx] = x;
        this.posY[nodeIdx] = y;
      }
      this.nodeContainers.get(nodeId)?.position.set(x, y);
    }
    this.nodeSpatialDirty = true;
    this.edgeSpatialDirty = true;
    this.lastDrawnEdgeBounds = null;
    this.dynamicPositionFrames = 2;
    this.edgesDirty = true;
  }

  zoomBy(delta: number, anchor?: ScreenPoint): void {
    if (!this.app) return;
    const previousLodKey = this.labelLodKey;
    const previousScale = this.fitScale() * this.zoom;
    const point = anchor ?? {
      x: this.app.screen.width / 2,
      y: this.app.screen.height / 2,
    };
    const worldPoint = {
      x: (point.x - this.world.position.x) / Math.max(0.0001, previousScale),
      y: (point.y - this.world.position.y) / Math.max(0.0001, previousScale),
    };
    const nextZoom = Math.min(
      GRAPH_MAX_ZOOM,
      Math.max(GRAPH_MIN_ZOOM, this.zoom + delta),
    );
    if (nextZoom === this.zoom) return;
    this.zoom = nextZoom;
    const nextScale = this.fitScale() * this.zoom;
    const baseX = (this.app.screen.width - this.layoutWorld.width * nextScale) / 2
      - this.layoutWorld.minX * nextScale;
    const baseY = (this.app.screen.height - this.layoutWorld.height * nextScale) / 2
      - this.layoutWorld.minY * nextScale;
    this.pan = {
      x: point.x - worldPoint.x * nextScale - baseX,
      y: point.y - worldPoint.y * nextScale - baseY,
    };
    this.applyViewport(true);
    const nextLodKey = this.currentLabelLodKey();
    if (nextLodKey !== previousLodKey) {
      this.labelLodKey = nextLodKey;
      this.prepareLabelCandidates();
      this.syncNodeLabels(false);
      this.edgesDirty = true;
    }
  }

  focusNode(nodeId: string | null): void {
    if (!nodeId || !this.scene || !this.app) {
      this.pan = { x: 0, y: 0 };
      this.applyViewport(true);
      return;
    }
    const idx = this.nodeIndexById.get(nodeId);
    if (idx === undefined) return;
    const scale = this.fitScale() * this.zoom;
    this.pan = {
      x: (this.layoutWorld.centerX - this.posX[idx]) * scale,
      y: (this.layoutWorld.centerY - this.posY[idx]) * scale,
    };
    this.applyViewport(true);
  }

  resetView(): void {
    this.zoom = 1;
    this.pan = { x: 0, y: 0 };
    this.manualPositions.clear();
    this.syncPositionsFromScene();
    this.nodeSpatialDirty = true;
    this.edgeSpatialDirty = true;
    this.lastDrawnEdgeBounds = null;
    this.applyViewport(true);
    this.prepareLabelCandidates();
    this.labelLodKey = this.currentLabelLodKey();
    this.syncNodeLabels(false);
    this.edgesDirty = true;
  }

  setPanMode(enabled: boolean): void {
    this.panMode = enabled;
  }

  destroy(): void {
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    if (this.wheelFrame !== null) cancelAnimationFrame(this.wheelFrame);
    this.wheelFrame = null;
    this.pendingWheelDelta = 0;
    this.pendingWheelAnchor = null;

    this.releaseAllNodeLabels();
    this.releaseAllEdgeLabels();
    this.clearNodeLayerWithoutContextDestroy();
    this.clearEdgeLayer();

    this.nodeTextPool.destroyAll();
    this.edgeTextPool.destroyAll();
    this.contextPool.destroyAll();
    this.spatialIndex.clear();

    this.world.removeFromParent();
    if (this.app) {
      this.app.ticker.remove(this.handleFrame);
      this.app.canvas.removeEventListener("wheel", this.onWheel);
      this.app.destroy({ removeView: true });
    }
    this.app = null;
    this.callbacks = null;
    this.scene = null;
    this.lastAppliedScene = null;
    this.drag = null;
    this.edgeGraphics = null;
    this.nodeContainers.clear();
    this.nodeRecords.clear();
    this.edgeLabels.clear();
    this.sceneNodesById.clear();
    this.nodeIndexById.clear();
    this.posX = new Float32Array(0);
    this.posY = new Float32Array(0);
    this.nodeRadii = new Float32Array(0);
    this.nodeLabelIds.clear();
    this.edgeLabelIds.clear();
    this.externalPositions.clear();
    this.world.removeChildren();
    this.fpsFrames = 0;
    this.edgesDirty = false;
    this.nodeSpatialDirty = true;
    this.edgeSpatialDirty = true;
    this.lastDrawnEdgeBounds = null;
    this.lastHitAreaScale = Number.NaN;
    this.lastHitAreaNodeScale = Number.NaN;
    this.labelLodKey = "";
  }

  private readonly handleStagePointerDown = (event: FederatedPointerEvent) => {
    if (!this.app) return;
    this.drag = {
      kind: "pan",
      origin: { x: event.global.x, y: event.global.y },
      pan: { ...this.pan },
    };
    this.app.stage.cursor = "grabbing";
  };

  private readonly handlePointerMove = (event: FederatedPointerEvent) => {
    if (!this.drag) return;
    if (this.drag.kind === "pan") {
      this.pan = {
        x: this.drag.pan.x + event.global.x - this.drag.origin.x,
        y: this.drag.pan.y + event.global.y - this.drag.origin.y,
      };
      this.applyViewport(false);
      return;
    }
    const local = this.world.toLocal(event.global);
    const nodeId = this.drag.nodeId;
    this.manualPositions.set(nodeId, { x: local.x, y: local.y });
    const nodeIdx = this.nodeIndexById.get(nodeId);
    if (nodeIdx !== undefined) {
      this.posX[nodeIdx] = local.x;
      this.posY[nodeIdx] = local.y;
    }
    const container = this.nodeContainers.get(nodeId);
    container?.position.set(local.x, local.y);
    this.callbacks?.onNodeDrag?.(nodeId, local.x, local.y);
    this.nodeSpatialDirty = true;
    this.edgeSpatialDirty = true;
    this.lastDrawnEdgeBounds = null;
    this.edgesDirty = true;
  };

  private readonly handlePointerUp = () => {
    if (this.drag?.kind === "node") {
      const nodeId = this.drag.nodeId;
      const position = this.manualPositions.get(nodeId);
      if (position) this.externalPositions.set(nodeId, position);
      this.manualPositions.delete(nodeId);
      this.callbacks?.onNodeDragEnd?.(nodeId);
    }
    this.drag = null;
    if (this.app) this.app.stage.cursor = "grab";
  };

  private readonly handleStagePointerTap = (event: FederatedPointerEvent) => {
    if (this.panMode || !this.scene || !this.callbacks?.onSelectEdge || !this.app) return;
    const point = this.world.toLocal(event.global);
    const worldScale = Math.max(0.0001, this.world.scale.x);
    const nodeSafety = NODE_POINTER_SAFETY_PX / worldScale;

    this.ensureNodeSpatialIndex();
    const insideNodeProtection = this.spatialIndex.isPointInsideNodeProtection(
      point.x,
      point.y,
      nodeSafety,
      this.posX,
      this.posY,
      this.nodeRadii,
    );
    if (insideNodeProtection) return;

    const threshold = EDGE_POINTER_THRESHOLD_PX / worldScale;
    let match: GraphEdge | null = null;
    let matchDistance = threshold;

    const edges = this.scene.edges;
    if (edges.length > SPATIAL_EDGE_THRESHOLD) {
      this.ensureEdgeSpatialIndex();
      const candidates = this.spatialIndex.queryEdgesNearPoint(point.x, point.y, threshold);
      for (let i = 0; i < candidates.length; i += 1) {
        const edge = edges[candidates[i]];
        const srcIdx = this.nodeIndexById.get(edge.source_node_id);
        const dstIdx = this.nodeIndexById.get(edge.target_node_id);
        if (srcIdx === undefined || dstIdx === undefined) continue;
        const distance = distanceToSegment(
          point,
          { x: this.posX[srcIdx], y: this.posY[srcIdx] },
          { x: this.posX[dstIdx], y: this.posY[dstIdx] },
        );
        if (distance <= matchDistance) {
          match = edge;
          matchDistance = distance;
        }
      }
    } else {
      for (let i = 0; i < edges.length; i += 1) {
        const edge = edges[i];
        const srcIdx = this.nodeIndexById.get(edge.source_node_id);
        const dstIdx = this.nodeIndexById.get(edge.target_node_id);
        if (srcIdx === undefined || dstIdx === undefined) continue;
        const distance = distanceToSegment(
          point,
          { x: this.posX[srcIdx], y: this.posY[srcIdx] },
          { x: this.posX[dstIdx], y: this.posY[dstIdx] },
        );
        if (distance <= matchDistance) {
          match = edge;
          matchDistance = distance;
        }
      }
    }

    if (match) this.callbacks.onSelectEdge(match.edge_id);
  };

  private hasSameNodeTopology(
    previous: GraphRenderScene | null,
    next: GraphRenderScene,
  ): boolean {
    if (!previous) return false;
    if (previous.nodes.length !== next.nodes.length) return false;
    if (previous.appearance.nodeScale !== next.appearance.nodeScale) return false;
    if (previous.nodes === next.nodes) return true;
    for (let index = 0; index < next.nodes.length; index += 1) {
      if (previous.nodes[index].node_id !== next.nodes[index].node_id) return false;
    }
    return true;
  }

  private applyIncrementalSceneUpdate(
    prevScene: GraphRenderScene,
    nextScene: GraphRenderScene,
  ): void {
    this.incrementalUpdateCount += 1;
    const edgesChanged = prevScene.edges !== nextScene.edges;
    if (edgesChanged) {
      this.edgeSpatialDirty = true;
    }

    const activeContextKeys = new Set<string>();
    const themeOrLabelAppearanceChanged = (
      prevScene.appearance.canvasPreset !== nextScene.appearance.canvasPreset
      || prevScene.appearance.labelOpacity !== nextScene.appearance.labelOpacity
    );

    for (let index = 0; index < nextScene.nodes.length; index += 1) {
      const node = nextScene.nodes[index];
      this.sceneNodesById.set(node.node_id, node);
      const record = this.nodeRecords.get(node.node_id);
      if (!record) continue;

      const palette = this.resolveNodePalette(node, nextScene);
      const selected = nextScene.selectedId === node.node_id;
      const highlighted = nextScene.highlightedIds.has(node.node_id);
      const alpha = nextScene.nodeStyles.get(node.node_id)?.alpha ?? 1;
      if (record.container.alpha !== alpha) {
        record.container.alpha = alpha;
      }

      const { key, context } = this.contextPool.acquire(
        record.radius,
        palette.fill,
        palette.stroke,
        selected,
        highlighted,
      );
      activeContextKeys.add(key);
      if (record.styleKey !== key) {
        record.body.context = context;
        record.styleKey = key;
      }
    }

    this.contextPool.pruneUnused(activeContextKeys);
    this.prepareLabelCandidates();
    this.labelLodKey = this.currentLabelLodKey();
    this.syncNodeLabels(themeOrLabelAppearanceChanged);
    this.lastDrawnEdgeBounds = null;
    this.edgesDirty = true;
    this.drawEdges();
  }

  private rebuildScene(): void {
    if (!this.scene) return;
    this.rebuildCount += 1;
    this.releaseAllNodeLabels();
    this.releaseAllEdgeLabels();
    this.clearNodeLayerWithoutContextDestroy();

    this.nodeContainers.clear();
    this.nodeRecords.clear();
    this.sceneNodesById.clear();
    this.nodeIndexById.clear();

    const count = this.scene.nodes.length;
    this.posX = new Float32Array(count);
    this.posY = new Float32Array(count);
    this.nodeRadii = new Float32Array(count);

    for (let index = 0; index < count; index += 1) {
      const node = this.scene.nodes[index];
      this.sceneNodesById.set(node.node_id, node);
      this.nodeIndexById.set(node.node_id, index);
      const position = this.manualPositions.get(node.node_id)
        ?? this.externalPositions.get(node.node_id)
        ?? node;
      this.posX[index] = position.x;
      this.posY[index] = position.y;
      this.nodeRadii[index] = nodeRadius(node.ref_count) * this.scene.appearance.nodeScale;
    }

    this.maxRefCount = maxNodeRefCount(this.scene.nodes, 1);
    this.nodeSpatialDirty = true;
    this.edgeSpatialDirty = true;
    this.lastDrawnEdgeBounds = null;
    this.lastHitAreaScale = Number.NaN;
    this.lastHitAreaNodeScale = Number.NaN;

    this.prepareLabelCandidates();
    this.labelLodKey = this.currentLabelLodKey();

    const activeContextKeys = new Set<string>();
    for (let index = 0; index < count; index += 1) {
      this.drawNode(this.scene.nodes[index], index, activeContextKeys);
    }
    this.contextPool.pruneUnused(activeContextKeys);
    this.drawEdges();
  }

  private syncPositionsFromScene(): void {
    if (!this.scene) return;
    for (let index = 0; index < this.scene.nodes.length; index += 1) {
      const node = this.scene.nodes[index];
      const position = this.manualPositions.get(node.node_id)
        ?? this.externalPositions.get(node.node_id)
        ?? node;
      this.posX[index] = position.x;
      this.posY[index] = position.y;
      this.nodeContainers.get(node.node_id)?.position.set(position.x, position.y);
    }
  }

  private drawEdges(): void {
    if (!this.scene || !this.edgeGraphics) return;
    this.edgeDrawCount += 1;
    this.edgeGraphics.clear();
    const visibleBounds = this.visibleWorldBounds(VIEWPORT_EDGE_PADDING_WORLD);
    this.lastDrawnEdgeBounds = visibleBounds;

    const edges = this.scene.edges;
    const visibleLabelIds = new Set<string>();
    const isDynamicLarge = this.dynamicPositionFrames > 0
      && edges.length > DYNAMIC_EDGE_THROTTLE_THRESHOLD;
    const edgeBudget = isDynamicLarge ? DYNAMIC_EDGE_DRAW_BUDGET : Number.POSITIVE_INFINITY;
    let drawnEdges = 0;

    let candidateIndices: number[] | null = null;
    if (!isDynamicLarge && edges.length > SPATIAL_EDGE_THRESHOLD) {
      this.ensureEdgeSpatialIndex();
      candidateIndices = this.spatialIndex.queryEdgesInBounds(visibleBounds);
    }

    const drawSingleEdge = (edge: GraphEdge): boolean => {
      const srcIdx = this.nodeIndexById.get(edge.source_node_id);
      const dstIdx = this.nodeIndexById.get(edge.target_node_id);
      if (srcIdx === undefined || dstIdx === undefined) return false;
      const sx = this.posX[srcIdx];
      const sy = this.posY[srcIdx];
      const tx = this.posX[dstIdx];
      const ty = this.posY[dstIdx];
      if (!segmentCoordsIntersectBounds(sx, sy, tx, ty, visibleBounds)) return false;

      const selected = this.scene!.selectedEdgeId === edge.edge_id;
      const related = this.scene!.contextMode === "local"
        && this.scene!.relatedEdgeIds.has(edge.edge_id);
      const edgeColor = colorNumber(
        selected || related
          ? this.scene!.appearance.colors.selectedRelation
          : this.scene!.contextMode === "local"
            ? this.scene!.appearance.colors.unrelatedRelation
            : this.scene!.appearance.colors.globalRelation,
      );
      const edgeAlpha = selected || related || this.scene!.contextMode === "global"
        ? selected ? 0.96 : 0.42
        : this.scene!.appearance.unrelatedOpacity;
      const width = (
        1.1 + Math.max(0, edge.weight) * 2.8
      ) * this.scene!.appearance.edgeScale + (selected ? 1.8 : 0);

      this.edgeGraphics!
        .moveTo(sx, sy)
        .lineTo(tx, ty)
        .stroke({ color: edgeColor, alpha: edgeAlpha, width });

      if (this.scene!.appearance.showArrows && !isDynamicLarge) {
        this.drawArrow(
          this.edgeGraphics!,
          sx,
          sy,
          tx,
          ty,
          this.nodeRadii[dstIdx] || 28,
          edgeColor,
          edgeAlpha,
        );
      }

      if (this.edgeLabelIds.has(edge.edge_id)) {
        this.updateEdgeLabel(edge, sx, sy, tx, ty, edgeColor, edgeAlpha);
        visibleLabelIds.add(edge.edge_id);
      }
      drawnEdges += 1;
      return true;
    };

    if (isDynamicLarge) {
      // Priority pass: always draw selected & local related edges first under dynamic budget.
      for (let index = 0; index < edges.length && drawnEdges < edgeBudget; index += 1) {
        const edge = edges[index];
        if (edge.edge_id === this.scene.selectedEdgeId || this.scene.relatedEdgeIds.has(edge.edge_id)) {
          drawSingleEdge(edge);
        }
      }
      for (let index = 0; index < edges.length && drawnEdges < edgeBudget; index += 1) {
        const edge = edges[index];
        if (edge.edge_id === this.scene.selectedEdgeId || this.scene.relatedEdgeIds.has(edge.edge_id)) {
          continue;
        }
        drawSingleEdge(edge);
      }
    } else if (candidateIndices) {
      for (let i = 0; i < candidateIndices.length; i += 1) {
        drawSingleEdge(edges[candidateIndices[i]]);
      }
    } else {
      for (let index = 0; index < edges.length; index += 1) {
        drawSingleEdge(edges[index]);
      }
    }

    for (const [edgeId, label] of this.edgeLabels) {
      if (visibleLabelIds.has(edgeId)) {
        label.visible = true;
      } else {
        this.edgeLabels.delete(edgeId);
        this.edgeTextPool.release(label);
      }
    }
    this.edgesDirty = false;
  }

  private drawArrow(
    graphics: Graphics,
    sx: number,
    sy: number,
    tx: number,
    ty: number,
    targetRadius: number,
    edgeColor: number,
    edgeAlpha: number,
  ): void {
    const dx = tx - sx;
    const dy = ty - sy;
    const distance = Math.hypot(dx, dy);
    if (distance < 1) return;
    const ux = dx / distance;
    const uy = dy / distance;
    const tipX = tx - ux * targetRadius;
    const tipY = ty - uy * targetRadius;
    const baseX = tipX - ux * 10;
    const baseY = tipY - uy * 10;
    const sideX = -uy * 4.2;
    const sideY = ux * 4.2;
    graphics
      .poly([
        tipX,
        tipY,
        baseX + sideX,
        baseY + sideY,
        baseX - sideX,
        baseY - sideY,
      ])
      .fill({ color: edgeColor, alpha: Math.min(1, edgeAlpha + 0.2) });
  }

  private updateEdgeLabel(
    edge: GraphEdge,
    sx: number,
    sy: number,
    tx: number,
    ty: number,
    edgeColor: number,
    edgeAlpha: number,
  ): void {
    const strokeColor = this.scene?.appearance.canvasPreset === "obsidian" ? 0x10131b : 0xfafbfa;
    let label = this.edgeLabels.get(edge.edge_id);
    if (!label) {
      label = this.edgeTextPool.obtain(
        edge.relation,
        edgeColor,
        strokeColor,
        4,
        11.5,
        0.1,
      );
      this.edgeLabels.set(edge.edge_id, label);
      this.labelLayer.addChild(label);
    } else {
      if (label.text !== edge.relation) label.text = edge.relation;
      label.style.fill = edgeColor;
      label.style.stroke = { color: strokeColor, width: 4 };
    }
    label.visible = true;
    label.alpha = (this.scene?.appearance.labelOpacity ?? 1) * Math.max(0.25, edgeAlpha);
    label.position.set((sx + tx) / 2, (sy + ty) / 2 - 7);
  }

  private prepareLabelCandidates(): void {
    if (!this.scene) return;
    const nodeBudget = this.nodeLabelBudget();
    const rankedNodes = [...this.scene.nodes].sort((left, right) => {
      const score = (node: PositionedNode) => {
        if (node.node_id === this.scene?.selectedId) return 4_000_000;
        if (this.scene?.highlightedIds.has(node.node_id)) return 3_000_000;
        const kindBonus = this.scene?.nodeKinds.get(node.node_id) === "core" ? 1_000_000 : 0;
        return kindBonus + (node.ref_count / this.maxRefCount) * 100_000;
      };
      return score(right) - score(left) || left.node_id.localeCompare(right.node_id);
    });
    this.nodeLabelIds = new Set(
      rankedNodes.slice(0, nodeBudget).map((node) => node.node_id),
    );
    if (this.scene.selectedId) this.nodeLabelIds.add(this.scene.selectedId);
    for (const highlightedId of this.scene.highlightedIds) {
      this.nodeLabelIds.add(highlightedId);
    }

    const mode = this.scene.appearance.relationLabels;
    const focusedEdgeId = this.scene.selectedEdgeId;
    if (focusedEdgeId) {
      this.edgeLabelIds = new Set([focusedEdgeId]);
      return;
    }
    if (mode === "never") {
      this.edgeLabelIds = new Set();
      return;
    }
    const selectedId = this.scene.selectedId;
    const selectedEdges: GraphEdge[] = [];
    if (selectedId) {
      for (let index = 0; index < this.scene.edges.length; index += 1) {
        const edge = this.scene.edges[index];
        if (edge.source_node_id === selectedId || edge.target_node_id === selectedId) {
          selectedEdges.push(edge);
        }
      }
    }
    if (mode === "selected" || (mode === "auto" && this.zoom < 1.55)) {
      this.edgeLabelIds = new Set(
        selectedEdges.slice(0, 96).map((edge) => edge.edge_id),
      );
      return;
    }
    const budget = this.edgeLabelBudget(mode === "always");
    const selectedEdgeIds = new Set(selectedEdges.map((edge) => edge.edge_id));
    const rankedEdges = [...this.scene.edges].sort((left, right) => {
      const selectedDelta = Number(selectedEdgeIds.has(right.edge_id))
        - Number(selectedEdgeIds.has(left.edge_id));
      return selectedDelta || right.weight - left.weight || left.edge_id.localeCompare(right.edge_id);
    });
    this.edgeLabelIds = new Set(
      rankedEdges.slice(0, budget).map((edge) => edge.edge_id),
    );
  }

  private syncNodeLabels(forceRestyle: boolean): void {
    if (!this.scene) return;
    const strokeColor = this.scene.appearance.canvasPreset === "obsidian" ? 0x121620 : 0xffffff;
    const labelOpacity = this.scene.appearance.labelOpacity;

    for (const record of this.nodeRecords.values()) {
      const shouldShow = this.nodeLabelIds.has(record.nodeId);
      if (!shouldShow) {
        if (record.label) {
          this.nodeTextPool.release(record.label);
          record.label = null;
        }
        continue;
      }

      const node = this.sceneNodesById.get(record.nodeId);
      if (!node) continue;
      const palette = this.resolveNodePalette(node, this.scene);
      const text = graphLabel(node.keyword);

      if (!record.label) {
        const label = this.nodeTextPool.obtain(
          text,
          palette.text,
          strokeColor,
          1.5,
          13,
          -0.1,
        );
        label.alpha = labelOpacity;
        record.container.addChild(label);
        record.label = label;
      } else if (forceRestyle || record.label.text !== text || record.label.style.fill !== palette.text) {
        if (record.label.text !== text) record.label.text = text;
        record.label.style.fill = palette.text;
        record.label.style.stroke = { color: strokeColor, width: 1.5 };
        record.label.alpha = labelOpacity;
      } else if (record.label.alpha !== labelOpacity) {
        record.label.alpha = labelOpacity;
      }
    }
  }

  private nodeLabelBudget(): number {
    if (!this.scene) return 0;
    const base = this.scene.performance.labelDensity === "low"
      ? 180
      : this.scene.performance.labelDensity === "high"
        ? 800
        : 480;
    const zoomFactor = this.zoom >= 2.2 ? 1.75 : this.zoom >= 1.35 ? 1.35 : 1;
    return Math.min(this.scene.nodes.length, Math.round(base * zoomFactor));
  }

  private edgeLabelBudget(always: boolean): number {
    if (!this.scene) return 0;
    const base = this.scene.performance.labelDensity === "low"
      ? 48
      : this.scene.performance.labelDensity === "high"
        ? 220
        : 110;
    return Math.min(
      this.scene.edges.length,
      Math.round(base * (always ? 1.45 : 1) * (this.zoom >= 2.2 ? 1.35 : 1)),
    );
  }

  private currentLabelLodKey(): string {
    if (!this.scene) return "empty";
    const zoomBand = this.zoom >= 2.2 ? 3 : this.zoom >= 1.55 ? 2 : this.zoom >= 1.35 ? 1 : 0;
    return [
      zoomBand,
      this.scene.performance.labelDensity,
      this.scene.appearance.relationLabels,
    ].join(":");
  }

  private resolveNodePalette(
    node: PositionedNode,
    scene: GraphRenderScene,
  ): { fill: number; stroke: number; text: number } {
    const kind = scene.nodeKinds.get(node.node_id) ?? "concept";
    const fallbackPalette = COLORS[kind];
    const visualStyle = scene.nodeStyles.get(node.node_id);
    return {
      fill: visualStyle ? colorNumber(visualStyle.fill) : fallbackPalette.fill,
      stroke: visualStyle ? colorNumber(visualStyle.stroke) : fallbackPalette.stroke,
      text: visualStyle ? colorNumber(visualStyle.text) : COLORS.text,
    };
  }

  private drawNode(
    node: PositionedNode,
    index: number,
    activeContextKeys: Set<string>,
  ): void {
    if (!this.scene) return;
    const palette = this.resolveNodePalette(node, this.scene);
    const visualStyle = this.scene.nodeStyles.get(node.node_id);
    const radius = this.nodeRadii[index];
    const selected = this.scene.selectedId === node.node_id;
    const highlighted = this.scene.highlightedIds.has(node.node_id);

    const container = new Container();
    container.position.set(this.posX[index], this.posY[index]);
    container.eventMode = "static";
    container.interactiveChildren = false;
    container.cursor = "pointer";
    const hitCircle = new Circle(0, 0, radius + this.nodeHitPaddingWorld());
    container.hitArea = hitCircle;
    container.alpha = visualStyle?.alpha ?? 1;

    const { key, context } = this.contextPool.acquire(
      radius,
      palette.fill,
      palette.stroke,
      selected,
      highlighted,
    );
    activeContextKeys.add(key);
    const body = new Graphics(context);
    body.eventMode = "none";
    container.addChild(body);

    let label: Text | null = null;
    if (this.shouldShowNodeLabel(node, selected, highlighted)) {
      const strokeColor = this.scene.appearance.canvasPreset === "obsidian" ? 0x121620 : 0xffffff;
      label = this.nodeTextPool.obtain(
        graphLabel(node.keyword),
        palette.text,
        strokeColor,
        1.5,
        13,
        -0.1,
      );
      label.alpha = this.scene.appearance.labelOpacity;
      container.addChild(label);
    }

    container.on("pointerdown", (event: FederatedPointerEvent) => {
      if (this.panMode) return;
      event.stopPropagation();
      this.drag = { kind: "node", nodeId: node.node_id };
      const idx = this.nodeIndexById.get(node.node_id);
      const ax = idx !== undefined ? this.posX[idx] : node.x;
      const ay = idx !== undefined ? this.posY[idx] : node.y;
      this.callbacks?.onNodeDragStart?.(node.node_id, ax, ay);
      this.callbacks?.onSelect(node.node_id);
    });
    container.on("pointerup", this.handlePointerUp);
    container.on("pointerupoutside", this.handlePointerUp);
    container.on("pointertap", (event: FederatedPointerEvent) => event.stopPropagation());

    this.nodeContainers.set(node.node_id, container);
    this.nodeRecords.set(node.node_id, {
      index,
      nodeId: node.node_id,
      container,
      body,
      hitCircle,
      radius,
      styleKey: key,
      label,
    });
    this.nodeLayer.addChild(container);
  }

  private fitScale(): number {
    if (!this.app) return 1;
    return Math.min(
      this.app.screen.width / this.layoutWorld.width,
      this.app.screen.height / this.layoutWorld.height,
    );
  }

  private applyViewport(forceEdgeRedraw = false): void {
    if (!this.app) return;
    const scale = this.fitScale() * this.zoom;
    const scaleChanged = Math.abs(scale - this.lastHitAreaScale) > 1e-4;
    const nodeScale = this.scene?.appearance.nodeScale ?? 1;
    const nodeScaleChanged = nodeScale !== this.lastHitAreaNodeScale;

    this.world.scale.set(scale);
    this.world.position.set(
      (this.app.screen.width - this.layoutWorld.width * scale) / 2
        - this.layoutWorld.minX * scale
        + this.pan.x,
      (this.app.screen.height - this.layoutWorld.height * scale) / 2
        - this.layoutWorld.minY * scale
        + this.pan.y,
    );

    if (scaleChanged || nodeScaleChanged) {
      this.updateNodeHitAreas();
      this.lastHitAreaScale = scale;
      this.lastHitAreaNodeScale = nodeScale;
      this.lastDrawnEdgeBounds = null;
      this.edgesDirty = true;
      return;
    }

    if (forceEdgeRedraw || !this.lastDrawnEdgeBounds) {
      this.edgesDirty = true;
      return;
    }

    const innerBounds = this.visibleWorldBounds(16);
    if (!boundsContainedIn(innerBounds, this.lastDrawnEdgeBounds)) {
      this.edgesDirty = true;
    }
  }

  private nodeHitPaddingWorld(): number {
    return NODE_POINTER_SAFETY_PX / Math.max(0.0001, this.world.scale.x);
  }

  private updateNodeHitAreas(): void {
    if (!this.scene) return;
    this.hitAreaUpdateCount += 1;
    const padding = this.nodeHitPaddingWorld();
    for (const record of this.nodeRecords.values()) {
      record.hitCircle.radius = record.radius + padding;
    }
  }

  private updateLayoutWorld(scene: GraphRenderScene): void {
    const radii = new Float32Array(scene.nodes.length);
    for (let index = 0; index < scene.nodes.length; index += 1) {
      radii[index] = graphNodeCollisionRadius(
        scene.nodes[index].ref_count,
        scene.appearance.nodeScale,
      );
    }
    this.layoutWorld = calculateLayoutWorld(radii);
  }

  private shouldShowNodeLabel(
    node: PositionedNode,
    selected: boolean,
    highlighted: boolean,
  ): boolean {
    return selected || highlighted || this.nodeLabelIds.has(node.node_id);
  }

  private readonly handleFrame = () => {
    this.frameCounter += 1;
    if (this.dynamicPositionFrames > 0) {
      this.dynamicPositionFrames -= 1;
      if (this.dynamicPositionFrames === 0) {
        // Positions settled: trigger a clean full visible redraw with arrows.
        this.edgesDirty = true;
      }
    }

    if (this.edgesDirty) {
      const shouldThrottle = this.dynamicPositionFrames > 0
        && (this.scene?.edges.length ?? 0) > DYNAMIC_EDGE_THROTTLE_THRESHOLD
        && (this.frameCounter % 2 !== 0);
      if (!shouldThrottle) {
        this.drawEdges();
      }
    }

    this.fpsFrames += 1;
    const now = performance.now();
    const elapsed = now - this.fpsWindowStartedAt;
    if (elapsed < 650) return;
    this.callbacks?.onFpsChange?.(this.fpsFrames * 1000 / Math.max(1, elapsed));
    this.fpsFrames = 0;
    this.fpsWindowStartedAt = now;
  };

  private updateStageHitArea(): void {
    if (!this.app) return;
    this.app.stage.hitArea = new Rectangle(
      0,
      0,
      this.app.screen.width,
      this.app.screen.height,
    );
  }

  private visibleWorldBounds(padding: number): WorldBounds {
    if (!this.app) {
      return {
        minX: this.layoutWorld.minX,
        minY: this.layoutWorld.minY,
        maxX: this.layoutWorld.maxX,
        maxY: this.layoutWorld.maxY,
      };
    }
    const scale = Math.max(0.0001, this.world.scale.x);
    return {
      minX: -this.world.position.x / scale - padding,
      minY: -this.world.position.y / scale - padding,
      maxX: (this.app.screen.width - this.world.position.x) / scale + padding,
      maxY: (this.app.screen.height - this.world.position.y) / scale + padding,
    };
  }

  private ensureNodeSpatialIndex(): void {
    if (!this.nodeSpatialDirty) return;
    this.spatialIndex.rebuildNodes(
      this.posX,
      this.posY,
      this.nodeRadii,
      this.posX.length,
    );
    this.nodeSpatialDirty = false;
  }

  private ensureEdgeSpatialIndex(): void {
    if (!this.edgeSpatialDirty || !this.scene) return;
    this.spatialIndex.rebuildEdges(
      this.scene.edges,
      this.nodeIndexById,
      this.posX,
      this.posY,
      this.layoutWorld.width,
    );
    this.edgeSpatialDirty = false;
  }

  private releaseAllNodeLabels(): void {
    for (const record of this.nodeRecords.values()) {
      if (record.label) {
        this.nodeTextPool.release(record.label);
        record.label = null;
      }
    }
  }

  private releaseAllEdgeLabels(): void {
    for (const label of this.edgeLabels.values()) {
      this.edgeTextPool.release(label);
    }
    this.edgeLabels.clear();
  }

  private clearNodeLayerWithoutContextDestroy(): void {
    for (const child of this.nodeLayer.removeChildren()) {
      child.destroy({ children: true, context: false });
    }
  }

  private clearEdgeLayer(): void {
    for (const child of this.edgeLayer.removeChildren()) {
      child.destroy({ children: true, context: true });
    }
  }
}

function colorNumber(value: string): number {
  const parsed = Number.parseInt(value.replace(/^#/, ""), 16);
  return Number.isFinite(parsed) ? parsed : 0x7258c7;
}

function segmentCoordsIntersectBounds(
  sx: number,
  sy: number,
  tx: number,
  ty: number,
  bounds: WorldBounds,
): boolean {
  return !(
    Math.max(sx, tx) < bounds.minX
    || Math.min(sx, tx) > bounds.maxX
    || Math.max(sy, ty) < bounds.minY
    || Math.min(sy, ty) > bounds.maxY
  );
}

function boundsContainedIn(inner: WorldBounds, outer: WorldBounds): boolean {
  return (
    inner.minX >= outer.minX
    && inner.minY >= outer.minY
    && inner.maxX <= outer.maxX
    && inner.maxY <= outer.maxY
  );
}
