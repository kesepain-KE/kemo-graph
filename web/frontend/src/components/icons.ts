export type KemoIconName =
  | "documents"
  | "build"
  | "graph"
  | "search"
  | "settings"
  | "status"
  | "about"
  | "refresh"
  | "scale"
  | "dotMatrix"
  | "sun"
  | "moon"
  | "history"
  | "panelLeft"
  | "check"
  | "copy"
  | "save"
  | "trash"
  | "download"
  | "upload"
  | "spinner";

export type KemoIconEntry = {
  motion: string;
  viewBox?: string;
  body: string;
};

// 双层半透明矢量图标（ki-fill 层次 + 独立子路径微动效类），完整对齐 kemo-agent 与 kemo-adapter-api。
export const KEMO_ICONS: Record<KemoIconName, KemoIconEntry> = {
  dotMatrix: {
    motion: "ki-anim-matrix",
    body: Array.from(
      { length: 9 },
      (_, i) =>
        `<rect x="${3 + (i % 3) * 7}" y="${3 + Math.floor(i / 3) * 7}" width="4" height="4" rx="1.4" fill="currentColor" stroke="none"/>`,
    ).join(""),
  },
  documents: {
    motion: "ki-anim-lines",
    body:
      '<path class="ki-fill" d="M14 3.5H6.8A1.8 1.8 0 0 0 5 5.3V19a1.8 1.8 0 0 0 1.8 1.8h10.4A1.8 1.8 0 0 0 19 19V8.5z"/>' +
      '<path d="M14 3.5H6.8A1.8 1.8 0 0 0 5 5.3V19a1.8 1.8 0 0 0 1.8 1.8h10.4A1.8 1.8 0 0 0 19 19V8.5z"/>' +
      '<polyline class="ki-file-fold" points="14 3.5 14 8.5 19 8.5"/>' +
      '<line class="ki-line-1" x1="8.5" y1="12.5" x2="15.5" y2="12.5"/>' +
      '<line class="ki-line-2" x1="8.5" y1="16" x2="13.5" y2="16"/>',
  },
  build: {
    motion: "ki-anim-draw",
    body:
      '<rect class="ki-fill" x="3.5" y="3.5" width="17" height="17" rx="3"/>' +
      '<rect x="3.5" y="3.5" width="17" height="17" rx="3"/>' +
      '<path class="ki-draw" pathLength="1" d="M7.8 9.2l1.6 1.6 3.1-3.1"/>' +
      '<line x1="14.6" y1="9.2" x2="17.2" y2="9.2"/>' +
      '<path class="ki-draw-2" pathLength="1" d="M7.8 15l1.6 1.6 3.1-3.1"/>' +
      '<line x1="14.6" y1="15" x2="17.2" y2="15"/>',
  },
  graph: {
    motion: "ki-anim-route",
    body:
      '<path class="ki-route-path" pathLength="1" d="M10.6 8.2 7.4 15.2M13.4 8.2l3.2 7M8.6 17.5h6.8"/>' +
      '<circle class="ki-fill ki-wf-a" cx="12" cy="6" r="2.6"/>' +
      '<circle class="ki-wf-a" cx="12" cy="6" r="2.6"/>' +
      '<circle class="ki-fill ki-wf-b" cx="6" cy="17.5" r="2.6"/>' +
      '<circle class="ki-wf-b" cx="6" cy="17.5" r="2.6"/>' +
      '<circle class="ki-fill ki-wf-b" cx="18" cy="17.5" r="2.6"/>' +
      '<circle class="ki-wf-b" cx="18" cy="17.5" r="2.6"/>',
  },
  search: {
    motion: "ki-anim-search",
    body:
      '<g class="ki-search-lens">' +
      '<circle class="ki-fill" cx="10.8" cy="10.8" r="6.8"/>' +
      '<circle cx="10.8" cy="10.8" r="6.8"/>' +
      '<line x1="16" y1="16" x2="20.5" y2="20.5"/>' +
      "</g>",
  },
  settings: {
    motion: "ki-anim-gear",
    body:
      '<g class="ki-gear">' +
      '<circle class="ki-fill" cx="12" cy="12" r="3.2"/>' +
      '<circle cx="12" cy="12" r="3.2"/>' +
      '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a1.8 1.8 0 0 1-2.55 2.55l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a1.8 1.8 0 0 1-3.6 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a1.8 1.8 0 0 1-2.55-2.55l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a1.8 1.8 0 0 1 0-3.6h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a1.8 1.8 0 0 1 2.55-2.55l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a1.8 1.8 0 0 1 3.6 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a1.8 1.8 0 0 1 2.55 2.55l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a1.8 1.8 0 0 1 0 3.6h-.09a1.65 1.65 0 0 0-1.51 1z"/>' +
      "</g>",
  },
  status: {
    motion: "ki-anim-ekg",
    body:
      '<path class="ki-fill" d="M2.5 12h3.8l2.2-6.5 3.6 13 2.5-6.5h6.9v6a2 2 0 0 1-2 2h-15a2 2 0 0 1-2-2z"/>' +
      '<path class="ki-ekg-path" pathLength="1" d="M2.5 12h3.8l2.2-6.5 3.6 13 2.5-6.5h6.9"/>',
  },
  about: {
    motion: "ki-anim-info",
    body:
      '<circle class="ki-fill ki-info-ring" cx="12" cy="12" r="9"/>' +
      '<circle class="ki-info-ring" cx="12" cy="12" r="9"/>' +
      '<line x1="12" y1="16" x2="12" y2="11.5"/>' +
      '<line class="ki-info-dot" x1="12" y1="8.1" x2="12" y2="8.4"/>',
  },
  refresh: {
    motion: "ki-anim-refresh",
    body:
      '<g class="ki-refresh-ring">' +
      '<path d="M20 12a8 8 0 1 1-2.34-5.66L20 8.5"/>' +
      '<polyline points="20 4 20 8.5 15.5 8.5"/>' +
      "</g>",
  },
  scale: {
    motion: "ki-anim-type",
    body:
      '<polyline class="ki-type-bar" points="5 7 5 4.5 19 4.5 19 7"/>' +
      '<line x1="12" y1="4.5" x2="12" y2="19.5"/>' +
      '<line x1="9" y1="19.5" x2="15" y2="19.5"/>',
  },
  sun: {
    motion: "ki-anim-sun",
    body:
      '<circle class="ki-fill" cx="12" cy="12" r="4"/>' +
      '<circle cx="12" cy="12" r="4"/>' +
      '<g class="ki-sun-rays">' +
      '<line x1="12" y1="2.8" x2="12" y2="4.8"/>' +
      '<line x1="12" y1="19.2" x2="12" y2="21.2"/>' +
      '<line x1="2.8" y1="12" x2="4.8" y2="12"/>' +
      '<line x1="19.2" y1="12" x2="21.2" y2="12"/>' +
      '<line x1="5.5" y1="5.5" x2="6.9" y2="6.9"/>' +
      '<line x1="17.1" y1="17.1" x2="18.5" y2="18.5"/>' +
      '<line x1="18.5" y1="5.5" x2="17.1" y2="6.9"/>' +
      '<line x1="6.9" y1="17.1" x2="5.5" y2="18.5"/>' +
      "</g>",
  },
  moon: {
    motion: "ki-anim-moon",
    body:
      '<path class="ki-fill ki-moon-body" d="M20 13.5A8.2 8.2 0 1 1 10.5 4a6.4 6.4 0 0 0 9.5 9.5z"/>' +
      '<path class="ki-moon-body" d="M20 13.5A8.2 8.2 0 1 1 10.5 4a6.4 6.4 0 0 0 9.5 9.5z"/>',
  },
  history: {
    motion: "ki-anim-rewind",
    body:
      '<circle class="ki-fill" cx="12.5" cy="12" r="8"/>' +
      '<path d="M4 12a8.5 8.5 0 1 0 2.5-6L4 8.5M4 4v4.5h4.5"/>' +
      '<polyline class="ki-clock-hand" points="12.5 7.5 12.5 12 15.7 13.8"/>',
  },
  panelLeft: {
    motion: "ki-anim-panel",
    body:
      '<rect class="ki-fill ki-panel-bar" x="3.5" y="4.5" width="5.5" height="15" rx="1.5"/>' +
      '<rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/>' +
      '<line class="ki-panel-divider" x1="9" y1="4.5" x2="9" y2="19.5"/>',
  },
  check: {
    motion: "ki-anim-check",
    body:
      '<circle class="ki-fill" cx="12" cy="12" r="9"/>' +
      '<path class="ki-check-stroke" pathLength="1" d="M7.5 12.5l3 3 6-6.5"/>',
  },
  copy: {
    motion: "ki-anim-copy",
    body:
      '<rect class="ki-copy-back ki-fill" x="9" y="9" width="11" height="11" rx="2"/>' +
      '<rect class="ki-copy-back" x="9" y="9" width="11" height="11" rx="2"/>' +
      '<path class="ki-copy-front" d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  },
  save: {
    motion: "ki-anim-save",
    body:
      '<g class="ki-save-body">' +
      '<path class="ki-fill" d="M5 4h11l3 3v12a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 5 19z"/>' +
      '<path d="M5 4h11l3 3v12a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 5 19z"/>' +
      '<polyline points="8.5 4 8.5 9 14.5 9 14.5 4"/>' +
      '<rect x="8.5" y="13.5" width="7" height="7" rx="0.8"/>' +
      "</g>",
  },
  trash: {
    motion: "ki-anim-trash",
    body:
      '<g class="ki-trash-lid"><line x1="4" y1="6.5" x2="20" y2="6.5"/><path d="M9 6.5V4.8A1.3 1.3 0 0 1 10.3 3.5h3.4A1.3 1.3 0 0 1 15 4.8v1.7"/></g>' +
      '<path class="ki-fill" d="M6.2 6.5h11.6l-.9 12.2a2 2 0 0 1-2 1.8H9.1a2 2 0 0 1-2-1.8z"/>' +
      '<path d="M6.2 6.5l.9 12.2a2 2 0 0 0 2 1.8h5.8a2 2 0 0 0 2-1.8l.9-12.2"/>' +
      '<line x1="10.2" y1="10.5" x2="10.2" y2="16.5"/>' +
      '<line x1="13.8" y1="10.5" x2="13.8" y2="16.5"/>',
  },
  download: {
    motion: "ki-anim-download",
    body:
      '<path class="ki-fill" d="M4 15.5v2.7A1.8 1.8 0 0 0 5.8 20h12.4a1.8 1.8 0 0 0 1.8-1.8v-2.7z"/>' +
      '<path d="M4 15.5v2.7A1.8 1.8 0 0 0 5.8 20h12.4a1.8 1.8 0 0 0 1.8-1.8v-2.7"/>' +
      '<g class="ki-dl-arrow"><line x1="12" y1="4" x2="12" y2="14.5"/><polyline points="7.8 10.8 12 15 16.2 10.8"/></g>',
  },
  upload: {
    motion: "ki-anim-upload",
    body:
      '<path class="ki-fill" d="M4 15.5v2.7A1.8 1.8 0 0 0 5.8 20h12.4a1.8 1.8 0 0 0 1.8-1.8v-2.7z"/>' +
      '<path d="M4 15.5v2.7A1.8 1.8 0 0 0 5.8 20h12.4a1.8 1.8 0 0 0 1.8-1.8v-2.7"/>' +
      '<g class="ki-ul-arrow"><line x1="12" y1="15" x2="12" y2="4.5"/><polyline points="7.8 8.2 12 4 16.2 8.2"/></g>',
  },
  spinner: {
    motion: "ki-anim-spin-unified",
    body:
      '<g class="ki-spin-arc" stroke-width="2.4">' +
      Array.from(
        { length: 10 },
        (_, i) => `<path transform="rotate(${i * 36} 12 12)" opacity="${(i + 1) / 10}" d="M12 2.5v3.8"/>`,
      ).join("") +
      "</g>",
  },
};
