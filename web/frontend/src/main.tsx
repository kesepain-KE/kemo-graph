import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";

import "./store/appearance";
import { App } from "./App";
import { RuntimeTasksProvider } from "./context/RuntimeTasksContext";
import { SearchSessionProvider } from "./context/SearchSessionContext";
import "./styles/tokens.css";
import "./styles/global.css";
import "./styles/pages.css";
import "./styles/graph.css";
import "./styles/graph-studio.css";
import "./styles/about.css";
import "./styles/polish.css";
import "./styles/icon-motion.css";
import "./styles/patterns.css";
import "./styles/store-views.css";
import { StoreProvider } from "./context/StoreContext";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <BrowserRouter>
      <StoreProvider>
        <RuntimeTasksProvider>
          <SearchSessionProvider>
            <App />
          </SearchSessionProvider>
        </RuntimeTasksProvider>
      </StoreProvider>
    </BrowserRouter>
  </React.StrictMode>,
);
