import { lazy } from "react";
import { Navigate, Route, Routes } from "react-router-dom";

import { useStore } from "./context/StoreContext";
import { AppShell } from "./components/AppShell";

const DocumentsPage = lazy(() =>
  import("./pages/DocumentsPage").then((m) => ({ default: m.DocumentsPage })),
);
const BuildStatusPage = lazy(() =>
  import("./pages/BuildStatusPage").then((m) => ({ default: m.BuildStatusPage })),
);
const GraphPage = lazy(() =>
  import("./pages/GraphPage").then((m) => ({ default: m.GraphPage })),
);
const SearchPage = lazy(() =>
  import("./pages/SearchPage").then((m) => ({ default: m.SearchPage })),
);
const SettingsPage = lazy(() =>
  import("./pages/SettingsPage").then((m) => ({ default: m.SettingsPage })),
);
const StatusPage = lazy(() =>
  import("./pages/StatusPage").then((m) => ({ default: m.StatusPage })),
);
const AboutPage = lazy(() =>
  import("./pages/AboutPage").then((m) => ({ default: m.AboutPage })),
);

const StoreLibraryPage = lazy(() => import("./pages/StoreLibraryPage"));
const EvidencePage = lazy(() => import("./pages/EvidencePage"));

export function App() {
  const { portable, link } = useStore();
  const home = <Navigate to={link("/documents")} replace />;
  return (
    <Routes>
      <Route element={<AppShell />}>
        <Route index element={home} />
        <Route path="documents" element={portable ? <StoreLibraryPage /> : <DocumentsPage />} />
        <Route path="build-status" element={<BuildStatusPage />} />
        <Route path="graph" element={<GraphPage />} />
        <Route path="search" element={portable ? <EvidencePage /> : <SearchPage />} />
        <Route path="settings" element={portable ? home : <SettingsPage />} />
        <Route path="status" element={<StatusPage />} />
        <Route path="about" element={<AboutPage />} />
        <Route path="*" element={home} />
      </Route>
    </Routes>
  );
}
