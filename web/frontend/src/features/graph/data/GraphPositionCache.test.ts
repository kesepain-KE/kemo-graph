import { describe, expect, it } from "vitest";

import { DEFAULT_FORCE_SETTINGS } from "../engine/layoutTypes";
import { makeLayoutCacheKey, makeTopologySignature } from "./GraphPositionCache";

describe("graph position cache key", () => {
  it("is stable for the same snapshot and force settings", () => {
    const key = makeLayoutCacheKey(
      "revision-1",
      "local",
      "node-1",
      2,
      DEFAULT_FORCE_SETTINGS,
    );
    expect(key).toBe(makeLayoutCacheKey(
      "revision-1",
      "local",
      "node-1",
      2,
      { ...DEFAULT_FORCE_SETTINGS },
    ));
    expect(key.startsWith("unbounded-v2|")).toBe(true);
  });

  it("changes across snapshots, anchors and physical parameters", () => {
    const base = makeLayoutCacheKey(
      "revision-1",
      "local",
      "node-1",
      2,
      DEFAULT_FORCE_SETTINGS,
    );
    expect(makeLayoutCacheKey(
      "revision-2",
      "local",
      "node-1",
      2,
      DEFAULT_FORCE_SETTINGS,
    )).not.toBe(base);
    expect(makeLayoutCacheKey(
      "revision-1",
      "local",
      "node-2",
      2,
      DEFAULT_FORCE_SETTINGS,
    )).not.toBe(base);
    expect(makeLayoutCacheKey(
      "revision-1",
      "local",
      "node-1",
      2,
      { ...DEFAULT_FORCE_SETTINGS, linkDistance: 160 },
    )).not.toBe(base);
    expect(makeLayoutCacheKey(
      "revision-1",
      "local",
      "node-1",
      2,
      DEFAULT_FORCE_SETTINGS,
      1.25,
    )).not.toBe(base);
  });

  it("incorporates filtered edge topology into cache keys via makeTopologySignature", () => {
    const nodes = [{ node_id: "a", ref_count: 2 }, { node_id: "b", ref_count: 1 }];
    const sig1 = makeTopologySignature(nodes, [{ edge_id: "e1", weight: 0.8 }]);
    const sig2 = makeTopologySignature(nodes, [{ edge_id: "e2", weight: 0.8 }]);
    expect(sig1).not.toBe(sig2);
    expect(makeLayoutCacheKey("rev", "global", null, 0, DEFAULT_FORCE_SETTINGS, 1, sig1))
      .not.toBe(makeLayoutCacheKey("rev", "global", null, 0, DEFAULT_FORCE_SETTINGS, 1, sig2));
  });
});
