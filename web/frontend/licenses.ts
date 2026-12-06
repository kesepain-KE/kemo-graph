import { readFileSync, readdirSync } from "node:fs";
import { basename, dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { Plugin } from "vite";
import type { LicenseEntry, LicenseInventory } from "./src/types/licenses";

const frontend = dirname(fileURLToPath(import.meta.url));
const noticeName = /^(licen[cs]e|copying|notice|copyright)([._-]|$)/i;

export function createLicenseInventory(root = frontend) {
  const sourceRoot = resolve(root, "../..");
  const files = new Map<string, string>();
  const components: LicenseEntry[] = [];
  const text = (path: string) => readFileSync(resolve(sourceRoot, path), "utf8");
  const add = (entry: Omit<LicenseEntry, "files">, paths: string[]) => {
    const result: LicenseEntry = { ...entry, files: paths.map((path, i) => {
      const url = `licenses/${entry.id}-${i}.txt`;
      files.set(url, text(path));
      return { name: basename(path), url: `/${url}` };
    }) };
    return result;
  };
  const projectLicense = add({
    id: "kemo-graph", name: "Kemo Graph", version: "随当前版本", license: "Apache-2.0",
    source: "LICENSE", group: "bundled",
  }, ["LICENSE"]);
  components.push(add({
    id: "sqlite-simple", name: "sqlite_simple", version: "0.7.1", license: "MIT（采用双许可中的 MIT）",
    source: "core/sqlite_simple/README.md · LICENSE.simple", group: "bundled",
  }, ["core/sqlite_simple/LICENSE.simple"]));
  components.push(add({
    id: "cppjieba", name: "cppjieba 与分词词典", version: "194c144d8b5e", license: "MIT",
    source: "core/sqlite_simple/README.md · LICENSE.cppjieba", group: "bundled",
  }, ["core/sqlite_simple/LICENSE.cppjieba"]));
  components.push(add({
    id: "markitdown", name: "MarkItDown 许可声明", version: "内置转换层，非上游版本",
    license: "MIT", source: "markitdown/README.md · LICENSE-MIT.txt", group: "bundled",
  }, ["markitdown/LICENSE-MIT.txt"]));

  const lock = JSON.parse(readFileSync(resolve(root, "package-lock.json"), "utf8"));
  for (const [path, pkg] of Object.entries(lock.packages) as [string, {
    version: string; dev?: boolean; license?: string;
  }][]) {
    if (!path || pkg.dev) continue;
    const dir = resolve(root, path);
    const meta = JSON.parse(readFileSync(resolve(dir, "package.json"), "utf8"));
    if (meta.version !== pkg.version) throw new Error(`许可清单与锁文件版本不一致：${path}`);
    const paths = readdirSync(dir, { withFileTypes: true })
      .filter((entry) => entry.isFile() && noticeName.test(entry.name))
      .map((entry) => `web/frontend/${path}/${entry.name}`);
    components.push(add({
      id: `npm-${Buffer.from(path).toString("base64url")}`,
      name: meta.name, version: pkg.version, license: pkg.license || meta.license || "未声明",
      source: `web/frontend/package-lock.json · ${path}`, group: "frontend",
      ...(!paths.length ? { review: "安装包未附独立许可正文，需核对该版本的上游声明。" } : {}),
    }, paths));
  }

  const pdfRoot = "web/frontend/node_modules/@file-viewer/renderer-pdf/dist/vendor/pdfjs";
  const pdf = JSON.parse(text(`${pdfRoot}/provenance.json`));
  components.push(add({
    id: "pdfjs", name: "PDF.js 内置运行时", version: pdf.version, license: pdf.licenseSpdx,
    source: `${pdfRoot}/provenance.json`, group: "bundled",
  }, [`${pdfRoot}/LICENSE`, `${pdfRoot}/NOTICE`]));
  for (const [id, name, directory] of [
    ["pdf-cmaps", "PDF 字符映射资源", `${pdfRoot}/cmaps`],
    ["pdf-fonts", "PDF 标准字体（Foxit / Liberation）", `${pdfRoot}/standard_fonts`],
    ["pdf-wasm", "PDF WASM 解码与色彩组件", `${pdfRoot}/wasm`],
  ]) {
    const paths = readdirSync(resolve(sourceRoot, directory), { withFileTypes: true })
      .filter((entry) => entry.isFile() && noticeName.test(entry.name))
      .map((entry) => `${directory}/${entry.name}`);
    components.push(add({
      id, name, version: `随 PDF.js ${pdf.version}`, license: "各组件分别许可，见原文",
      source: directory, group: "bundled",
    }, paths));
  }

  for (const line of text("requirements.txt").split(/\r?\n/).filter((line) => line.trim())) {
    const match = line.match(/^([\w-]+)(?:\[[^\]]+\])?(.*)$/);
    if (!match) throw new Error(`无法识别的依赖声明：${line}`);
    components.push({
      id: `python-${match[1]}`, name: match[1], version: match[2], license: "发布前核对",
      source: `requirements.txt · ${line}`, group: "backend", files: [],
      review: "仅声明版本范围；未提供后端依赖锁文件，需按实际安装包核对许可正文与传递依赖。",
    });
  }
  const inventory: LicenseInventory = { project: projectLicense, components };
  files.set("licenses/index.json", JSON.stringify(inventory));
  return { inventory, files };
}

export function licenseNotices(): Plugin {
  return {
    name: "kemo-graph-license-notices",
    configureServer(server) {
      const { files } = createLicenseInventory();
      server.middlewares.use((req, res, next) => {
        const path = (req.url ?? "").split("?")[0].replace(/^\//, "");
        const value = files.get(path);
        if (value === undefined) return next();
        res.setHeader("Content-Type", path.endsWith(".json") ? "application/json; charset=utf-8" : "text/plain; charset=utf-8");
        res.end(value);
      });
    },
    generateBundle() {
      for (const [fileName, source] of createLicenseInventory().files) {
        this.emitFile({ type: "asset", fileName, source });
      }
    },
  };
}
