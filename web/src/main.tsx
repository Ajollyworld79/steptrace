import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import { readToken } from "./api/client";
import { App } from "./App";
import "./styles.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App token={readToken()} />
  </StrictMode>,
);
