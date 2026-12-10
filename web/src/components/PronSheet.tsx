import { useUI } from "../store";
import { client } from "../lib/client";
import { Bars } from "./Conversation";

export default function PronSheet() {
  const pron = useUI((s) => s.pron)!;
  const listening = pron.status === "listening";
  return (
    <div className="sheet-wrap" onClick={(e) => e.target === e.currentTarget && client.closePron()}>
      <div className={`sheet pron-${pron.status}`} role="dialog" aria-modal="true" aria-label={`Practise the word ${pron.word}`}>
        <button type="button" className="icon-btn sheet-close" onClick={() => client.closePron()} aria-label="Close">
          ✕
        </button>
        <p className="eyebrow">Pronunciation spotlight</p>
        <h2 className="pron-word">{pron.word}</h2>
        <p className="pron-msg" aria-live="polite">
          {listening && <Bars />} {pron.message}
        </p>
        {pron.status !== "listening" && pron.status !== "checking" && (pron.score != null ? (
          <>
            <div className="pron-meter" title="How close it sounded to the standard word (an audio AI's judgement)">
              <span style={{ width: `${pron.score}%` }} />
            </div>
            <p className="pron-score">
              <b>{pron.score}</b>/100
              {pron.ipa && (
                <span className="pron-ipa">
                  target /{pron.ipa}/{pron.heardIpa && pron.status === "bad" ? <> · you /{pron.heardIpa.replace(/^\/|\/$/g, "")}/</> : null}
                </span>
              )}
            </p>
          </>
        ) : pron.confidence != null && (
          <div className="pron-meter" title="How sure speech recognition was">
            <span style={{ width: `${Math.round(pron.confidence * 100)}%` }} />
          </div>
        ))}
        {pron.status === "bad" && !!pron.issues?.length && (
          <ul className="pron-issues">
            {pron.issues.map((i) => (
              <li key={i.part}>
                <b>{i.part}</b>
                {i.expected && i.heard && (
                  <span className="pron-sounds">
                    {" "}
                    {i.expected} → you said {i.heard}
                  </span>
                )}
                {i.tip && <span className="pron-tip">{i.tip}</span>}
              </li>
            ))}
          </ul>
        )}
        {pron.status === "bad" && pron.tipHi && (
          <p className="pron-tip-hi" lang="hi">
            {pron.tipHi}
          </p>
        )}
        <div className="sheet-actions">
          <button type="button" className="btn-ghost" onClick={() => client.hearWord()}>
            🔊 Hear it
          </button>
          <button type="button" className={`btn-primary ${listening ? "rec" : ""}`} onClick={() => client.sayWord()} disabled={pron.status === "checking"}>
            {listening ? "Done" : pron.status === "checking" ? "Checking…" : "🎙 Say it"}
          </button>
        </div>
        {pron.status === "good" && (
          <button type="button" className="link" onClick={() => client.closePron()}>
            Back to the conversation
          </button>
        )}
      </div>
    </div>
  );
}
