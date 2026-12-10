import { useEffect } from "react";
import { useUI } from "./store";
import { client } from "./lib/client";
import Setup from "./components/Setup";
import Session from "./components/Session";
import Summary from "./components/Summary";
import PronSheet from "./components/PronSheet";

export default function App() {
  const view = useUI((s) => s.view);
  const toast = useUI((s) => s.toast);
  const pron = useUI((s) => s.pron);

  // Space = the mic button (when not typing); Escape = stop Riya / close the practice sheet.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement;
      if (t.closest("input, textarea, select, [contenteditable]")) return;
      if (useUI.getState().view !== "session") return;
      if (e.code === "Space" && !e.repeat) {
        e.preventDefault();
        if (useUI.getState().pron) client.sayWord();
        else client.micButton();
      } else if (e.key === "Escape") {
        if (useUI.getState().pron) client.closePron();
        else if (client.player?.active) client.interrupt();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  return (
    <>
      <div className="backdrop" aria-hidden />
      {view === "setup" && <Setup />}
      {view === "session" && <Session />}
      {view === "summary" && <Summary />}
      {pron && <PronSheet />}
      <div className="toast-wrap" aria-live="polite">
        {toast && (
          <div className="toast" key={toast.id}>
            {toast.text}
          </div>
        )}
      </div>
    </>
  );
}
