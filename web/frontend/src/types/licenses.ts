export type LicenseEntry = {
  id: string;
  name: string;
  version: string;
  license: string;
  source: string;
  group: "bundled" | "frontend" | "backend";
  review?: string;
  files: { name: string; url: string }[];
};

export type LicenseInventory = {
  project: LicenseEntry;
  components: LicenseEntry[];
};
