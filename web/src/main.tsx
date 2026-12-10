import "@fontsource-variable/inter";
import "@fontsource-variable/fraunces";
import "@fontsource-variable/noto-sans-devanagari";
import "./index.css";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { BACKEND, client } from "./lib/client";
import { setUI } from "./store";
import type { AppConfig } from "./lib/types";

async function loadConfig() {
  try {
    const cfg: AppConfig = await (await fetch(`${BACKEND}/config`)).json();
    const warnings: string[] = [];
    if (!cfg.stt_ready) warnings.push("Speech recognition key is missing. You can still type.");
    if (!cfg.llm_ready) warnings.push("The AI model key is missing. Asha can't answer until it's set.");
    setUI({ cfg, warnings });
  } catch {
    setUI({ warnings: ["Can't reach the server. Is it running?"] });
  }
}

void loadConfig();
client.connect();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
