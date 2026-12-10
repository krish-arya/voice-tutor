import { useState } from "react";
import { useUI } from "../store";
import { client } from "../lib/client";
import type { Phase } from "../lib/types";
import Conversation from "./Conversation";
import Orb from "./Orb";
import { TOPIC_META } from "./Setup";
import { TurnBars, Waterfall, fmt } from "./Latency";

const STATUS: Record<Phase, (hf: boolean) => string> = {
  connecting: () => "Connecting…",
  offline: () => "Offline",
  idle: (hf) => (hf ? "Your turn. Just start talking" : "Tap the button (or Space) and talk"),
  listening: (hf) => (hf ? "Listening… pause when you're done" : "Listening… tap again when you're done"),
  thinking: () => "Riya is thinking…",
  speaking: (hf) => (hf ? "Riya is speaking. Talk anytime to interrupt" : "Riya is speaking. Tap to interrupt"),
  summarising: () => "Writing your session report…",
};

export default function Session() {
  const [panel, setPanel] = useState(false);
  return (
    <div className={`session ${panel ? "panel-open" : ""}`}>
      <Header onPanel={() => setPanel((p) => !p)} />
      <div className="session-main">
        <Conversation />
        <Dock />
      </div>
      <Sidebar onClose={() => setPanel(false)} />
    </div>
  );
}

function Header({ onPanel }: { onPanel: () => void }) {
  const session = useUI((s) => s.session);
  const cfg = useUI((s) => s.cfg);
  const connected = useUI((s) => s.connected);
  const lastFelt = useUI((s) => s.metrics.findLast((m) => m.felt_ms != null)?.felt_ms);
  return (
    <header className="s-head">
      <div className="brand">
        <span className="brand-mark" aria-hidden />
        <span className="brand-name">Riya</span>
        <span className={`dot ${connected ? "ok" : "bad"}`} title={connected ? "Connected" : "Offline"} />
      </div>
      <label className="topic-select">
        <span aria-hidden>{TOPIC_META[session.topic]?.icon ?? "💬"}</span>
        <select value={session.topic} onChange={(e) => client.changeTopic(e.target.value)} aria-label="Situation">
          {(cfg?.topics ?? [{ id: session.topic, label: session.topicLabel }]).map((t) => (
            <option key={t.id} value={t.id}>
              {t.label}
            </option>
          ))}
        </select>
      </label>
      <div className="head-right">
        {session.calibrating ? (
          <span className="pill calibrating" title="Riya adjusts to you over your first few answers">Finding your level…</span>
        ) : (
          session.levelName && <span className="pill">{session.levelName}</span>
        )}
        {lastFelt != null && (
          <span className={`pill lat ${lastFelt < 1500 ? "fast" : lastFelt < 2500 ? "ok" : "slow"}`} title="Time from when you stopped talking to Riya's first sound">
            ⚡ {fmt(lastFelt)}
          </span>
        )}
        <button type="button" className="icon-btn panel-btn" onClick={onPanel} aria-label="Session details">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
            <path d="M4 6h16M4 12h10M4 18h16" />
          </svg>
        </button>
        <button type="button" className="btn-ghost end" onClick={() => client.end()}>
          End & report
        </button>
      </div>
    </header>
  );
}

function Dock() {
  const phase = useUI((s) => s.phase);
  const handsFree = useUI((s) => s.handsFree);
  const focusVoice = useUI((s) => s.focusVoice);
  const [text, setText] = useState("");
  const send = () => {
    if (!text.trim()) return;
    client.sendText(text);
    setText("");
  };
  const busy = phase === "summarising" || phase === "offline";
  return (
    <div className="dock">
      <div className="dock-orb">
        <Orb phase={phase} size={128} onClick={busy ? undefined : () => client.micButton()} label={STATUS[phase](handsFree)} />
        <p className={`status st-${phase}`} aria-live="polite">
          {STATUS[phase](handsFree)}
        </p>
      </div>
      <div className="dock-bar">
        <button
          type="button"
          className={`switch ${handsFree ? "on" : ""}`}
          role="switch"
          aria-checked={handsFree}
          onClick={() => client.setHandsFree(!handsFree)}
          title="Hands-free: Riya notices when you start and stop talking"
        >
          <span className="knob" />
          <span>Hands-free</span>
        </button>
        <button
          type="button"
          className={`switch ${focusVoice ? "on" : ""}`}
          role="switch"
          aria-checked={focusVoice}
          onClick={() => client.setFocusVoice(!focusVoice)}
          title="Focus on my voice: once Riya knows how loud you are, quieter voices around you (people nearby, TV) are ignored"
        >
          <span className="knob" />
          <span>Only my voice</span>
        </button>
        <form
          className="compose"
          onSubmit={(e) => {
            e.preventDefault();
            send();
          }}
        >
          <input value={text} onChange={(e) => setText(e.target.value)} placeholder="Or type here…" aria-label="Type a message" disabled={busy} />
          <button type="submit" className="icon-btn send" disabled={!text.trim() || busy} aria-label="Send">
            <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M5 12h14M13 6l6 6-6 6" />
            </svg>
          </button>
        </form>
        <button type="button" className="btn-ghost hindi" onClick={() => client.askHindi()} disabled={busy} title="Ask Riya to explain in Hindi" lang="hi">
          हिंदी में समझाओ
        </button>
      </div>
    </div>
  );
}

function Sidebar({ onClose }: { onClose: () => void }) {
  const session = useUI((s) => s.session);
  const metrics = useUI((s) => s.metrics);
  const last = metrics.findLast((m) => m.felt_ms != null); // the learner's own spoken turns only
  const facts = Object.entries(session.facts);
  const score = session.score != null ? Math.min(1, Math.max(0, (session.score - 1) / 4)) : (session.level - 1) / 4;
  return (
    <aside className="side">
      <button type="button" className="icon-btn side-close" onClick={onClose} aria-label="Close">
        ✕
      </button>
      <section className="side-card">
        <h3>Level</h3>
        <div className="level">
          <b>{session.calibrating ? "Finding your level…" : session.levelName || "…"}</b>
          {session.calibrating && <p className="muted small calib-note">Riya starts simple and sets your level after your first few answers.</p>}
          <div className={`meter ${session.calibrating ? "indeterminate" : ""}`} role="meter" aria-valuemin={1} aria-valuemax={5} aria-valuenow={session.score ?? session.level}>
            <span style={{ width: `${score * 100}%` }} />
          </div>
          <div className="meter-scale">
            <span>A1</span>
            <span>A2</span>
            <span>B1</span>
            <span>B2</span>
            <span>C1</span>
          </div>
        </div>
      </section>

      <section className="side-card">
        <h3>This session</h3>
        <div className="mini-stats">
          <div>
            <b>{session.turns}</b>
            <span>turns</span>
          </div>
          <div>
            <b>{session.fixes}</b>
            <span>corrections</span>
          </div>
          <div>
            <b>{session.hindi}</b>
            <span>Hindi helps</span>
          </div>
        </div>
        {session.warmTotal > 0 && (
          <p className="warm-line">
            Warm-up: {session.warmFixed}/{session.warmTotal} old mistakes fixed
          </p>
        )}
      </section>

      <section className="side-card">
        <h3>Riya remembers</h3>
        {facts.length ? (
          <ul className="facts">
            {facts.map(([k, v]) => (
              <li key={k}>
                <span>{k.replace(/_/g, " ")}</span>
                <b>{v}</b>
              </li>
            ))}
          </ul>
        ) : (
          <p className="muted">Things you tell her (your name, job, city) will show up here.</p>
        )}
      </section>

      <section className="side-card">
        <h3>Speed</h3>
        {last ? (
          <>
            <Waterfall m={last} />
            <TurnBars metrics={metrics} />
            {last.llm_model && <p className="muted small">Model: {last.llm_model}</p>}
          </>
        ) : (
          <p className="muted">After your first turn you'll see how fast Riya answered, step by step.</p>
        )}
      </section>
    </aside>
  );
}
