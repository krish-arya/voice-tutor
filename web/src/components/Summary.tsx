import { useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { useUI } from "../store";
import { client } from "../lib/client";
import * as bank from "../lib/bank";
import { fmt } from "./Latency";

export default function Summary() {
  const summary = useUI((s) => s.summary);
  const session = useUI((s) => s.session);
  const metrics = useUI((s) => s.metrics);
  const bankVersion = useUI((s) => s.bankVersion);
  const sessions = useMemo(() => bank.loadBank().sessions, [bankVersion]);
  if (!summary) return null;
  const d = summary.data ?? {};
  const times = metrics.map((m) => m.felt_ms).filter((x): x is number => x != null);
  const avg = times.length ? times.reduce((a, b) => a + b, 0) / times.length : undefined;

  return (
    <main className="summary">
      <header className="sum-head">
        <p className="eyebrow">Session complete</p>
        <h1>
          Nice work{session.facts.name ? `, ${session.facts.name}` : ""}. <em>Here's your report.</em>
        </h1>
        <div className="sum-actions">
          <button type="button" className="btn-primary" onClick={() => client.backToSetup()}>
            Practise again
          </button>
          <button type="button" className="btn-ghost" onClick={() => window.print()}>
            Print / save PDF
          </button>
        </div>
      </header>

      <section className="tiles">
        <Tile n={d.learner_turns ?? session.turns} label={(d.learner_turns ?? session.turns) === 1 ? "turn spoken" : "turns spoken"} />
        <Tile n={d.mistakes?.length ?? session.fixes} label={(d.mistakes?.length ?? session.fixes) === 1 ? "correction" : "corrections"} />
        <Tile
          n={d.level_start && d.level_end && d.level_start !== d.level_end ? `${d.level_start} → ${d.level_end}` : d.level_end ?? session.levelName}
          label={d.level_start && d.level_end && d.level_start !== d.level_end ? "level change (indicative)" : "level (indicative)"}
          wide
        />
        <Tile n={fmt(avg)} label="avg reply time" />
      </section>

      {sessions.length >= 2 && <Progress sessions={sessions} />}

      <article className="report">
        <ReactMarkdown remarkPlugins={[remarkGfm]}>{summary.markdown}</ReactMarkdown>
      </article>
    </main>
  );
}

function Tile({ n, label, wide }: { n: number | string; label: string; wide?: boolean }) {
  return (
    <div className={`tile ${wide ? "wide" : ""}`}>
      <b>{n}</b>
      <span>{label}</span>
    </div>
  );
}

/** Corrections per 10 turns over recent sessions: one series, lower is better. */
function Progress({ sessions }: { sessions: bank.BankSession[] }) {
  const [hover, setHover] = useState<number | null>(null);
  const data = sessions.slice(-10).map((s) => ({ ...s, rate: s.turns ? (s.mistakes / s.turns) * 10 : 0 }));
  const max = Math.max(...data.map((x) => x.rate), 2);
  return (
    <section className="progress">
      <div className="progress-head">
        <h2>Corrections per 10 turns</h2>
        <span className="muted">last {data.length} sessions · lower is better</span>
      </div>
      <div className="pg-plot" onMouseLeave={() => setHover(null)}>
        {data.map((s, i) => (
          <div key={i} className="pg-col" onMouseEnter={() => setHover(i)} onFocus={() => setHover(i)} tabIndex={0}>
            <span className={`pg-bar ${i === data.length - 1 ? "now" : ""} ${hover === i ? "on" : ""}`} style={{ height: `${Math.max(2, (s.rate / max) * 100)}%` }} />
            <span className="pg-x">{new Date(s.date).toLocaleDateString(undefined, { day: "numeric", month: "short" })}</span>
            {hover === i && (
              <span className="pg-tip">
                <b>{s.rate.toFixed(1)}</b> per 10 turns
                <br />
                {s.turns} turns · {s.level}
              </span>
            )}
          </div>
        ))}
      </div>
    </section>
  );
}
