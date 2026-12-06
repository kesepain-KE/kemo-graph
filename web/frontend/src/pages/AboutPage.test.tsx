import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { version } from "../../package.json";
import { AboutDetails, AboutPage, DeveloperDetails } from "./AboutPage";

describe("about page", () => {
  it("defaults to about with three accessible secondary tabs", () => {
    const html = renderToStaticMarkup(<AboutPage />);
    expect([...html.matchAll(/role="tab"[^>]*aria-label="([^"]+)"/g)].map((match) => match[1]))
      .toEqual(["关于", "开源许可", "开发者介绍"]);
    expect(html).toContain('id="about-tab-about"');
    expect(html.match(/aria-selected="true"/g)).toHaveLength(1);
    expect(html).toContain('aria-labelledby="about-tab-about"');
    expect(html).not.toContain('status-panel__header');
  });

  it("uses the graph brand, existing version and graph project links", () => {
    const html = renderToStaticMarkup(<AboutDetails />);
    expect(html).toContain('src="/kemo-graph-logo.png"');
    expect(html).toContain(`v${version}`);
    expect(html).toContain('width="126" height="126"');
    expect(html).toContain("https://github.com/kesepain-KE/kemo-graph");
    expect(html).toContain("知识图谱");
    expect(html).toContain("混合检索");
  });

  it("keeps the public maintainer identity and avatar in the first card", () => {
    const html = renderToStaticMarkup(<DeveloperDetails />);
    expect(html.indexOf('src="/kesepain-avatar.jpg"')).toBeLessThan(html.indexOf("</section>"));
    expect(html).toContain('href="mailto:kesepain@kesepain.com"');
    expect(html).toContain('href="https://kesepain.com/"');
    expect(html).toContain('rel="noopener noreferrer"');
  });
});
