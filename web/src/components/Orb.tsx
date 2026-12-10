import { useEffect, useRef } from "react";
import { client } from "../lib/client";
import type { Phase } from "../lib/types";

/** Riya's presence: a soft glowing orb that breathes with whoever is talking.
 *  Loudness is read straight from the audio graph every frame and written to a CSS variable,
 *  so React never re-renders for audio. */
export default function Orb({ phase, size = 220, onClick, label }: { phase: Phase; size?: number; onClick?: () => void; label?: string }) {
  const ref = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    let raf = 0;
    let smooth = 0;
    const tick = () => {
      const target = client.level();
      smooth += (target - smooth) * (target > smooth ? 0.45 : 0.12);
      ref.current?.style.setProperty("--amp", smooth.toFixed(3));
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, []);

  return (
    <button
      ref={ref}
      type="button"
      className={`orb orb-${phase}`}
      style={{ width: size, height: size }}
      onClick={onClick}
      aria-label={label}
      disabled={!onClick}
    >
      <span className="orb-halo" />
      <span className="orb-ring" />
      <span className="orb-core">
        <span className="orb-blob b1" />
        <span className="orb-blob b2" />
        <span className="orb-blob b3" />
      </span>
      <span className="orb-glyph" aria-hidden>
        {phase === "thinking" || phase === "summarising" ? (
          <span className="dots">
            <i />
            <i />
            <i />
          </span>
        ) : phase === "speaking" ? (
          <svg viewBox="0 0 24 24" width="30" height="30">
            <rect x="6" y="6" width="12" height="12" rx="3" fill="currentColor" />
          </svg>
        ) : (
          <svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
            <rect x="9" y="3" width="6" height="11" rx="3" fill="currentColor" stroke="none" />
            <path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21" />
          </svg>
        )}
      </span>
    </button>
  );
}
