import { useState } from "react";
import type { Metrics } from "../lib/types";

// Where the time went in the last reply, measured from the moment the learner stopped talking (0 ms).
// Stages are consecutive in time, so they get consecutive steps of one hue (ordered, not categorical).
const STAGES: { key: keyof Metrics; label: string; hint: string }[] = [
  { key: "stt_final", label: "Hearing", hint: "final words from speech recognition" },
  { key: "llm_first_token", label: "Thinking", hint: "the AI model's first token" },
  { key: "first_segment", label: "First sentence", hint: "first speakable sentence ready" },
  { key: "audio_ready", label: "Voice", hint: "first audio from text-to-speech" },
];

export const felt = (m: Metrics) => m.felt_ms ?? m.first_audio;
export const fmt = (ms?: number) => (ms == null ? "–" : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(2)} s`);

export function Waterfall({ m }: { m: Metrics }) {
  const total = Math.max(felt(m) ?? 0, ...STAGES.map((s) => (m[s.key] as number | undefined) ?? 0), 1);
  let prev = 0;
  const rows = STAGES.map((s, i) => {
    const raw = m[s.key] as number | undefined;
    const end = raw == null ? prev : Math.max(prev, raw);
    const row = { ...s, i, start: prev, end, dur: end - prev, missing: raw == null, early: raw != null && raw < 0 };
    prev = end;
    return row;
  });
  return (
    <div className="wf">
      <div className="wf-rows">
        {rows.map((r) => (
          <div className="wf-row" key={r.key} title={`${r.label}: ${r.hint}`}>
            <span className="wf-label">{r.label}</span>
            <span className="wf-track">
              <span
                className={`wf-bar s${r.i}`}
                style={{ left: `${(r.start / total) * 100}%`, width: `max(4px, ${(r.dur / total) * 100}%)` }}
              />
            </span>
            <span className="wf-val">{r.missing ? "–" : r.early ? "early" : `+${Math.round(r.dur)}`}</span>
          </div>
        ))}
      </div>
      <p className="wf-axis">
        From when you stopped talking. Riya's voice started at <b>{fmt(felt(m))}</b>
      </p>
    </div>
  );
}

/** One bar per turn: time to Riya's first sound. Single series, so the title names it (no legend). */
export function TurnBars({ metrics }: { metrics: Metrics[] }) {
  const [hover, setHover] = useState<number | null>(null);
  // only the learner's own turns (felt_ms is measured from their last word), not Riya's greeting
  const data = metrics.filter((m) => m.felt_ms != null).slice(-14);
  if (data.length < 2) return null;
  const max = Math.max(...data.map((m) => m.felt_ms!), 1500);
  const avg = data.reduce((a, m) => a + m.felt_ms!, 0) / data.length;
  return (
    <div className="tb">
      <div className="tb-head">
        <span>Reply time per turn</span>
        <span className="tb-avg">avg {fmt(avg)}</span>
      </div>
      <div className="tb-plot" onMouseLeave={() => setHover(null)}>
        <span className="tb-grid" style={{ bottom: `${(1000 / max) * 100}%` }}>
          <em>1 s</em>
        </span>
        {data.map((m, i) => (
          <span key={i} className="tb-hit" onMouseEnter={() => setHover(i)} onFocus={() => setHover(i)} tabIndex={0}>
            <span className={`tb-bar ${hover === i ? "on" : ""}`} style={{ height: `${(m.felt_ms! / max) * 100}%` }} />
          </span>
        ))}
        {hover != null && (
          <span className="tb-tip" style={{ left: `${((hover + 0.5) / data.length) * 100}%` }}>
            Reply {hover + 1} · <b>{fmt(data[hover].felt_ms)}</b>
          </span>
        )}
      </div>
    </div>
  );
}
