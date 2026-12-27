import { describe, expect, it } from "vitest";
import { Container, Graphics } from "pixi.js";

import type { PositionedNode } from "../../../lib/forceLayout";
import type { GraphEdge } from "../../../types/api";
import { DEFAULT_GRAPH_PREFERENCES } from "../graphPreferences";
import type { GraphRenderScene } from "./GraphRenderer";
import { PixiGraphRenderer } from "./PixiGraphRenderer";

function makeScene(overrides: Partial<GraphRenderScene> = {}): GraphRenderScene {
  const nodes: PositionedNode[] = [
    {
      node_id: "n-1",
      keyword: "Alpha",
      summary: "",
      aliases: [],
      tags: [],
      ref_count: 5,
      x: 200,
      y: 200,
    },
    {
      node_id: "n-2",
      keyword: "Beta",
      summary: "",
      aliases: [],
      tags: [],
      ref_count: 2,
      x: 500,
      y: 320,
    },
  ];
  const edges: GraphEdge[] = [{
    edge_id: "e-1",
    source_node_id: "n-1",
    relation: "关联",
    target_node_id: "n-2",
    weight: 0.7,
  }];
  return {
    nodes,
    edges,
    selectedId: "n-1",
    selectedEdgeId: null,
    highlightedIds: new Set(),
    relatedNodeIds: new Set(["n-1", "n-2"]),
    relatedEdgeIds: new Set(["e-1"]),
    contextMode: "local",
    nodeKinds: new Map([["n-1", "core"], ["n-2", "concept"]]),
    nodeStyles: new Map(),
    appearance: { ...DEFAULT_GRAPH_PREFERENCES.appearance },
    performance: { ...DEFAULT_GRAPH_PREFERENCES.performance },
    ...overrides,
  };
}

function attachHeadlessApp(renderer: PixiGraphRenderer, scene: GraphRenderScene): void {
  const r = renderer as unknown as Record<string, unknown>;
  const stage = new Container();
  const world = r.world as Container;
  const edgeLayer = r.edgeLayer as Container;
  const labelLayer = r.labelLayer as Container;
  const nodeLayer = r.nodeLayer as Container;
  const edgeGraphics = new Graphics();
  edgeLayer.addChild(edgeGraphics);
  world.addChild(edgeLayer, labelLayer, nodeLayer);
  stage.addChild(world);

  r.edgeGraphics = edgeGraphics;
  r.app = {
    screen: { width: 1280, height: 800 },
    stage,
    ticker: {
      maxFPS: 120,
      add: () => {},
      remove: () => {},
    },
    canvas: {
      removeEventListener: () => {},
    },
    destroy: () => {},
  };
  r.scene = scene;
  r.lastAppliedScene = scene;
  (r.updateLayoutWorld as (s: GraphRenderScene) => void)(scene);
  (r.rebuildScene as () => void)();
  (r.applyViewport as (force: boolean) => void)(true);
}

describe("PixiGraphRenderer incremental updates and resource ownership", () => {
  it("skips duplicate updates for the exact same scene reference", () => {
    const renderer = new PixiGraphRenderer();
    const scene = makeScene();
    attachHeadlessApp(renderer, scene);

    const before = renderer.getStats();
    renderer.update(scene);
    const after = renderer.getStats();

    expect(before.rebuildCount).toBe(1);
    expect(after.rebuildCount).toBe(1);
    expect(after.incrementalUpdateCount).toBe(0);
    renderer.destroy();
  });

  it("updates selection and theme incrementally without destroying node containers", () => {
    const renderer = new PixiGraphRenderer();
    const scene1 = makeScene({ selectedId: "n-1" });
    attachHeadlessApp(renderer, scene1);

    const nodeContainers = (renderer as unknown as { nodeContainers: Map<string, Container> }).nodeContainers;
    const originalN1 = nodeContainers.get("n-1");

    const scene2 = makeScene({
      nodes: scene1.nodes,
      edges: scene1.edges,
      selectedId: "n-2",
      appearance: { ...scene1.appearance, canvasPreset: "obsidian" },
    });
    renderer.update(scene2);

    const stats = renderer.getStats();
    expect(stats.rebuildCount).toBe(1);
    expect(stats.incrementalUpdateCount).toBe(1);
    expect(nodeContainers.get("n-1")).toBe(originalN1);
    renderer.destroy();
  });

  it("does not rebuild node hit areas during pure pan and does not rebuild scene across zoom LOD bands", () => {
    const renderer = new PixiGraphRenderer();
    const scene = makeScene();
    attachHeadlessApp(renderer, scene);

    const initialStats = renderer.getStats();
    const r = renderer as unknown as {
      pan: { x: number; y: number };
      applyViewport: (force: boolean) => void;
    };
    r.pan = { x: 25, y: 15 };
    r.applyViewport(false);
    expect(renderer.getStats().hitAreaUpdateCount).toBe(initialStats.hitAreaUpdateCount);

    renderer.zoomBy(0.8);
    expect(renderer.getStats().rebuildCount).toBe(1);
    renderer.destroy();
  });

  it("explicitly releases all pooled GraphicsContext and Text resources on destroy", () => {
    const renderer = new PixiGraphRenderer();
    const scene = makeScene();
    attachHeadlessApp(renderer, scene);
    expect(renderer.getStats().contextPoolSize).toBeGreaterThan(0);

    renderer.destroy();
    const afterDestroy = renderer.getStats();
    expect(afterDestroy.contextPoolSize).toBe(0);
    expect(afterDestroy.nodeTextPoolSize).toBe(0);
    expect(afterDestroy.activeNodeLabels).toBe(0);
    expect(afterDestroy.activeEdgeLabels).toBe(0);
  });
});
