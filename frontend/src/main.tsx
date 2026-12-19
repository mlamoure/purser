import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HashRouter } from "react-router-dom";
import App from "./App";
import { livePersister } from "./lib/live";
import { TooltipProvider } from "./components/Tooltip";
import { hashRouteFor } from "./lib/hashRoute";
// Inter, bundled with the app (#818): no font host is reached at run time.
import "@fontsource-variable/inter";
import "./index.css";

// A path-style link (/selection?id=…) opens its hash route (lib/hashRoute.ts).
const moved = hashRouteFor(window.location);
if (moved) window.history.replaceState(null, "", moved);

// Every query names the GETs it reads, so /live can keep them current (#1331).
const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: 1, refetchOnWindowFocus: false, persister: livePersister } },
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <HashRouter>
        <TooltipProvider>
          <App />
        </TooltipProvider>
      </HashRouter>
    </QueryClientProvider>
  </React.StrictMode>,
);
