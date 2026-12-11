import { memo, useEffect, useRef, useState } from "react";
import { useUI } from "../store";
import { client } from "../lib/client";
import type { AnswerHint, Item } from "../lib/types";

export default function Conversation() {
  const items = useUI((s) => s.items);
  const phase = useUI((s) => s.phase);
  // the answer hint belongs to the question still waiting for an answer: Riya's latest message only
  const lastTutor = items.findLast((i) => i.kind === "tutor")?.id;
  const end = useRef<HTMLDivElement>(null);
  const box = useRef<HTMLDivElement>(null);

  // follow the conversation, unless the learner scrolled up to read something
  useEffect(() => {
    const el = box.current;
    if (!el) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 220;
    if (nearBottom) end.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [items]);

  return (
    <div className="convo" ref={box}>
      <div className="convo-inner">
        {items.length === 0 && (
          <div className="convo-empty">
            <p>Riya is getting ready…</p>
          </div>
        )}
        {items.map((it) => (
          <Row key={it.id} it={it} latest={it.id === lastTutor} />
        ))}
        {phase === "thinking" && !items.some((i) => i.kind === "learner" && i.live) && <Typing />}
        <div ref={end} className="convo-end" />
      </div>
    </div>
  );
}

const Row = memo(function Row({ it, latest }: { it: Item; latest: boolean }) {
  switch (it.kind) {
    case "learner":
      return <Learner it={it} />;
    case "tutor":
      return <TutorBubble it={it} latest={latest} />;
    case "correction":
      return <CorrectionCard it={it} />;
    case "review":
      return (
        <div className={`card review ${it.fixed ? "good" : "again"}`}>
          <div className="card-tag">{it.fixed ? "✓ Warm-up: fixed!" : "↻ Warm-up: almost"}</div>
          <p>
            Last time: <s>{it.said}</s>
          </p>
          <p>
            Correct: <strong>{it.corrected}</strong>
          </p>
        </div>
      );
    case "levelup":
      return (
        <div className={`levelup ${it.up ? "up" : "down"}`}>
          <span className="lv-badge">{it.up ? "▲" : "▼"}</span>
          <div>
            <b>
              {it.up ? "Level up" : "Making it easier"}: {it.oldName} → {it.newName}
            </b>
            <p>{it.reason}</p>
          </div>
        </div>
      );
    case "note":
      return <div className={`note note-${it.tone}`}>{it.text}</div>;
  }
});

function Learner({ it }: { it: Extract<Item, { kind: "learner" }> }) {
  const flagged = new Map((it.flags ?? []).filter((f) => f.confidence < 1).map((f) => [f.index, f]));
  return (
    <div className={`row me ${it.live ? "live" : ""}`}>
      <div className="bubble me">
        {it.live ? (
          it.text ? (
            <span>
              {it.text}
              <i className="caret" />
            </span>
          ) : (
            <span className="listening">
              <Bars /> Listening…
            </span>
          )
        ) : it.words?.length && flagged.size ? (
          <span>
            {it.words.map((w, i) => {
              const f = flagged.get(i);
              return f ? (
                <button key={i} type="button" className="unclear" onClick={() => client.openPron(f.key)} title="Riya wasn't sure about this word: tap to practise">
                  {w}
                </button>
              ) : (
                <span key={i}>{w} </span>
              );
            })}
          </span>
        ) : (
          it.text
        )}
      </div>
      {!it.live && flagged.size > 0 && <div className="meta-hint">Tap the underlined word to practise saying it</div>}
    </div>
  );
}

const isCorrection = (role: string) => role === "correction" || role === "correction_why";

function TutorBubble({ it, latest }: { it: Extract<Item, { kind: "tutor" }>; latest: boolean }) {
  // the spoken correction lives in its own card (which lights up while it plays), not in the bubble too
  const segs = it.segments.filter((g) => !isCorrection(g.role));
  if (!segs.length && !it.reply) return null;
  return (
    <div className="row tutor">
      <div className="avatar" aria-hidden>
        R
      </div>
      <div className="bubble tutor">
        {segs.length ? (
          segs.map((g) => (
            <span
              key={g.seq}
              lang={g.lang === "hi" ? "hi" : "en"}
              className={`seg seg-${g.state} role-${g.role} ${g.lang === "hi" ? "hi" : ""}`}
            >
              {g.text}{" "}
            </span>
          ))
        ) : (
          <span>{it.reply}</span>
        )}
        {it.sayInEnglish && (
          <div className="say-en">
            <span className="say-en-tag">In English</span> {it.sayInEnglish}
          </div>
        )}
        {it.interrupted && <span className="cut">you interrupted</span>}
        {latest && it.hint && !it.interrupted && <Hint hint={it.hint} />}
      </div>
    </div>
  );
}

/** How to answer Riya's question: what she asked (Hindi) and how to begin (English).
 *  Open by default for beginners; one tap away for everyone else, so it helps without doing the work for them. */
function Hint({ hint }: { hint: AnswerHint }) {
  const level = useUI((s) => s.session.level);
  const [open, setOpen] = useState(level <= 2);
  if (!open) {
    return (
      <button type="button" className="hint-toggle" onClick={() => setOpen(true)} lang="hi">
        💡 संकेत चाहिए?
      </button>
    );
  }
  return (
    <div className="hint">
      <span className="say-en-tag">💡 Hint</span>
      {hint.meaning_hi && (
        <p className="hint-hi" lang="hi">
          {hint.meaning_hi}
        </p>
      )}
      {hint.starter && (
        <p className="hint-starter">
          <span className="hint-label">You can start:</span> <i>{hint.starter}</i>
        </p>
      )}
    </div>
  );
}

function CorrectionCard({ it }: { it: Extract<Item, { kind: "correction" }> }) {
  const c = it.c;
  const speaking = useUI((s) =>
    s.items.some((a) => a.kind === "tutor" && a.turnId === it.turnId && a.segments.some((g) => isCorrection(g.role) && g.state === "playing")),
  );
  return (
    <div className={`card correction ${c.severity} ${speaking ? "speaking" : ""}`}>
      <div className="card-tag">
        {c.kind === "grammar" ? "Grammar" : "Better word"}
        <span className="dotsep">·</span>
        {c.spoken === false ? "noted quietly" : "Riya said it"}
      </div>
      <div className="fix">
        <s>{c.original}</s>
        <span className="arrow">→</span>
        <strong>{c.corrected}</strong>
      </div>
      {c.explanation_hi && (
        <p className="why" lang="hi">
          {c.explanation_hi}
        </p>
      )}
    </div>
  );
}

function Typing() {
  return (
    <div className="row tutor">
      <div className="avatar" aria-hidden>
        R
      </div>
      <div className="bubble tutor typing" aria-label="Riya is thinking">
        <i />
        <i />
        <i />
      </div>
    </div>
  );
}

export function Bars() {
  return (
    <span className="bars" aria-hidden>
      <i />
      <i />
      <i />
      <i />
    </span>
  );
}
