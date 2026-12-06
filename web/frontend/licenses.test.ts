import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { createLicenseInventory } from "./licenses";

const { inventory, files } = createLicenseInventory();

describe("project-specific license inventory", () => {
  it("ships the original project, tokenizer and conversion notices", () => {
    const pairs = [
      [inventory.project, "../../LICENSE"],
      [inventory.components.find((entry) => entry.id === "sqlite-simple")!, "../../core/sqlite_simple/LICENSE.simple"],
      [inventory.components.find((entry) => entry.id === "cppjieba")!, "../../core/sqlite_simple/LICENSE.cppjieba"],
      [inventory.components.find((entry) => entry.id === "markitdown")!, "../../markitdown/LICENSE-MIT.txt"],
    ] as const;
    for (const [entry, path] of pairs) {
      expect(files.get(entry.files[0].url.slice(1))).toBe(readFileSync(new URL(path, import.meta.url), "utf8"));
    }
    expect(inventory.components.find((entry) => entry.id === "pdfjs")?.files).toHaveLength(2);
    expect(inventory.components.find((entry) => entry.id === "pdf-wasm")?.files).toHaveLength(6);
  });

  it("uses this lockfile, excludes build-only packages and separates unverified entries", () => {
    const lock = JSON.parse(readFileSync(fileURLToPath(new URL("./package-lock.json", import.meta.url)), "utf8"));
    const runtime = inventory.components.filter((entry) => entry.group === "frontend");
    expect(runtime.length).toBe(Object.entries(lock.packages).filter(([path, pkg]) => path && !(pkg as { dev?: boolean }).dev).length);
    expect(runtime.find((entry) => entry.name === "react")?.version).toBe(lock.packages["node_modules/react"].version);
    expect(runtime.some((entry) => entry.name === "vite")).toBe(false);
    expect(new Set(inventory.components.map((entry) => entry.id)).size).toBe(inventory.components.length);
    for (const entry of inventory.components) {
      if (!entry.review) expect(entry.files.length).toBeGreaterThan(0);
      if (entry.group === "backend") expect(entry.review).toContain("未提供后端依赖锁文件");
      for (const file of entry.files) expect(files.get(file.url.slice(1))?.trim().length).toBeGreaterThan(0);
    }
  });
});
