import { useMemo } from "react";
import { useUI } from "../store";
import { client } from "../lib/client";
import * as bank from "../lib/bank";
import Orb from "./Orb";

export const TOPIC_META: Record<string, { icon: string; blurb: string; hi: string }> = {
  job_interview: { icon: "💼", blurb: "Practise answers for your next interview", hi: "इंटरव्यू की तैयारी" },
  restaurant: { icon: "🍛", blurb: "Order food, ask questions, pay the bill", hi: "रेस्टोरेंट में ऑर्डर" },
  introduction: { icon: "👋", blurb: "Talk about yourself, family and work", hi: "अपना परिचय दें" },
  everyday: { icon: "☕", blurb: "Easy chat about your day and plans", hi: "रोज़ की बातचीत" },
  doctor: { icon: "🩺", blurb: "Say how you feel, understand the advice", hi: "डॉक्टर से बात" },
  shopping: { icon: "🛍️", blurb: "Sizes, prices, a discount, a return", hi: "दुकान पर ख़रीदारी" },
  travel: { icon: "🚆", blurb: "Tickets, delays and asking the way", hi: "सफ़र और रास्ता पूछना" },
  customer_care: { icon: "📞", blurb: "Explain a problem and get it fixed", hi: "कस्टमर केयर को कॉल" },
  office: { icon: "🏢", blurb: "Updates, meetings and asking for leave", hi: "ऑफ़िस में बातचीत" },
  bank: { icon: "🏦", blurb: "Accounts, cards, UPI and small loans", hi: "बैंक में काम" },
};

const FALLBACK_TOPICS = Object.keys(TOPIC_META).map((id) => ({ id, label: id }));
const SHORT_LEVEL = ["A1", "A2", "B1", "B2", "C1"];

export default function Setup() {
  const cfg = useUI((s) => s.cfg);
  const topic = useUI((s) => s.topic);
  const level = useUI((s) => s.level);
  const connected = useUI((s) => s.connected);
  const warnings = useUI((s) => s.warnings);
  const bankVersion = useUI((s) => s.bankVersion);
  const set = useUI((s) => s.set);

  const b = useMemo(() => bank.loadBank(), [bankVersion]);
  const open = b.mistakes.filter((m) => !m.fixed);
  const fixed = b.mistakes.filter((m) => m.fixed).length;
  const words = b.words.filter((w) => !w.passed);
  const last = b.sessions.at(-1);

  const topics = cfg?.topics ?? FALLBACK_TOPICS;
  const levels = cfg?.levels ?? SHORT_LEVEL.map((l, i) => ({ id: i + 1, label: l }));

  return (
    <main className="setup">
      <section className="hero">
        <div className="hero-copy">
          <p className="eyebrow">
            <span className={`dot ${connected ? "ok" : ""}`} /> Your AI speaking partner
          </p>
          <h1>
            Speak English
            <br />
            <em>without the fear.</em>
          </h1>
          <p className="lede">
            Talk with <strong>Riya</strong>, a patient tutor who listens, answers in about a second, and gently fixes your
            mistakes. Stuck? Say it in Hindi. <span lang="hi">वो आपकी मदद करेगी।</span>
          </p>
          {warnings.map((w) => (
            <p className="warn" key={w}>
              {w}
            </p>
          ))}
        </div>
        <div className="hero-orb">
          <Orb
            phase={connected ? "idle" : "connecting"}
            size={240}
            onClick={connected ? () => void client.start() : undefined}
            label="Start talking"
          />
          <span className="orb-cta">{connected ? "Tap to start talking" : "Connecting…"}</span>
        </div>
      </section>

      <section className="panel">
        <h2 className="section-title">
          <span>1</span> Pick a situation
        </h2>
        <div className="topics">
          {topics.map((t) => {
            const meta = TOPIC_META[t.id] ?? { icon: "💬", blurb: "", hi: "" };
            return (
              <button
                key={t.id}
                type="button"
                className={`topic-card ${topic === t.id ? "on" : ""}`}
                onClick={() => set({ topic: t.id })}
                aria-pressed={topic === t.id}
              >
                <span className="topic-icon" aria-hidden>
                  {meta.icon}
                </span>
                <span className="topic-label">{t.label === t.id ? t.id[0].toUpperCase() + t.id.slice(1).replaceAll("_", " ") : t.label}</span>
                <span className="topic-blurb">{meta.blurb}</span>
                <span className="topic-hi" lang="hi">
                  {meta.hi}
                </span>
              </button>
            );
          })}
        </div>

        <h2 className="section-title">
          <span>2</span> Your level
        </h2>
        <div className="chips" role="radiogroup" aria-label="Level">
          <button type="button" role="radio" aria-checked={level === "auto"} className={`chip ${level === "auto" ? "on" : ""}`} onClick={() => set({ level: "auto" })}>
            ✨ Let Riya figure it out
          </button>
          {levels.map((l) => (
            <button
              key={l.id}
              type="button"
              role="radio"
              aria-checked={level === String(l.id)}
              className={`chip ${level === String(l.id) ? "on" : ""}`}
              onClick={() => set({ level: String(l.id) })}
              title={l.label}
            >
              {l.label}
            </button>
          ))}
        </div>

        <div className="start-row">
          <button type="button" className="btn-primary big" disabled={!connected} onClick={() => void client.start()}>
            {connected ? "Start talking" : "Connecting…"}
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
              <path d="M5 12h14M13 6l6 6-6 6" />
            </svg>
          </button>
          <p className="hint">
            Hands-free: just talk, and pause when you're done. Use headphones for the best experience.
          </p>
        </div>
      </section>

      {(b.mistakes.length > 0 || b.sessions.length > 0) && (
        <section className="panel bank">
          <div className="bank-head">
            <h2 className="section-title plain">Your practice notebook</h2>
            <button
              type="button"
              className="link"
              onClick={() => {
                if (confirm("Clear your saved mistakes and history on this device?")) {
                  bank.clearBank();
                  set((s) => ({ bankVersion: s.bankVersion + 1 }));
                }
              }}
            >
              Clear
            </button>
          </div>
          <div className="bank-stats">
            <Stat n={open.length} label="mistakes to retry" />
            <Stat n={fixed} label="fixed for good" />
            <Stat n={words.length} label="words to practise" />
            <Stat n={b.sessions.length} label="sessions" />
          </div>
          {open.length > 0 && (
            <>
              <p className="bank-note">Riya will start your next session with a quick warm-up on these:</p>
              <ul className="bank-list">
                {open.slice(0, 3).map((m) => (
                  <li key={m.id}>
                    <s>{m.said}</s>
                    <span className="arrow">→</span>
                    <strong>{m.corrected}</strong>
                  </li>
                ))}
              </ul>
            </>
          )}
          {last && (
            <p className="bank-last">
              Last session: {new Date(last.date).toLocaleDateString(undefined, { day: "numeric", month: "short" })} · {last.turns} {last.turns === 1 ? "turn" : "turns"} · {last.level}
              {last.feltMs ? ` · replies in ${(last.feltMs / 1000).toFixed(1)} s` : ""}
            </p>
          )}
        </section>
      )}
      <footer className="foot">ZenBricks · Riya voice tutor</footer>
    </main>
  );
}

function Stat({ n, label }: { n: number; label: string }) {
  return (
    <div className="stat">
      <b>{n}</b>
      <span>{label}</span>
    </div>
  );
}
