// Mistake bank, kept in this browser only (localStorage). Same storage key as v1, so history carries over.
// Corrections and unclear words are saved as they happen, so closing the tab mid-session loses nothing.
// The next session sends the top unfixed mistakes to the server, which opens with a warm-up on them.
import type { Correction, PronFlag } from "./types";

const KEY = "tutor.bank.v1";
const OLD_KEY = "asha.bank.v1"; // the tutor's old name: still read, so saved mistakes carry over

export interface BankMistake {
  id: string;
  said: string;
  corrected: string;
  explanation_hi: string;
  kind: string;
  severity: string;
  topic: string;
  date: number;
  count: number;
  tries: number;
  fixed: boolean;
  fixedAt?: number;
}
export interface BankWord {
  word: string;
  lowest: number;
  passed: boolean;
  date: number;
}
export interface BankSession {
  date: number;
  turns: number;
  mistakes: number;
  warmFixed: number;
  warmTotal: number;
  level: string;
  topic: string;
  feltMs?: number;
}
export interface Bank {
  mistakes: BankMistake[];
  words: BankWord[];
  sessions: BankSession[];
}

const norm = (t: string) =>
  String(t || "").toLowerCase().replace(/[^\w\s']/g, " ").replace(/\s+/g, " ").trim();

function hashId(t: string) {
  let h = 5381;
  for (const ch of t) h = ((h << 5) + h + ch.charCodeAt(0)) | 0;
  return "m" + (h >>> 0).toString(36);
}

export function loadBank(): Bank {
  try {
    const b = JSON.parse(localStorage.getItem(KEY) || localStorage.getItem(OLD_KEY) || "{}");
    return { mistakes: b.mistakes || [], words: b.words || [], sessions: b.sessions || [] };
  } catch {
    return { mistakes: [], words: [], sessions: [] };
  }
}

function save(b: Bank) {
  try {
    localStorage.setItem(KEY, JSON.stringify(b));
  } catch {
    /* storage full or disabled: the session still works, it just isn't remembered */
  }
}

export function clearBank() {
  localStorage.removeItem(KEY);
  localStorage.removeItem(OLD_KEY);
}

export function addMistake(c: Correction, topic: string) {
  const b = loadBank();
  const id = hashId(norm(c.original) + "|" + norm(c.corrected));
  const old = b.mistakes.find((x) => x.id === id);
  if (old) {
    old.count++;
    old.fixed = false;
    old.date = Date.now();
  } else {
    b.mistakes.push({
      id, said: c.original, corrected: c.corrected, explanation_hi: c.explanation_hi, kind: c.kind,
      severity: c.severity, topic, date: Date.now(), count: 1, tries: 0, fixed: false,
    });
  }
  // keep it small: drop the oldest fixed ones first, then the oldest overall
  b.mistakes.sort((x, y) => Number(x.fixed) - Number(y.fixed) || y.date - x.date);
  b.mistakes = b.mistakes.slice(0, 60);
  save(b);
}

export function recordReview(id: string, fixed: boolean) {
  const b = loadBank();
  const it = b.mistakes.find((x) => x.id === id);
  if (it) {
    it.tries++;
    if (fixed) {
      it.fixed = true;
      it.fixedAt = Date.now();
    }
  }
  save(b);
}

export function flagWords(flags: PronFlag[] | undefined) {
  if (!flags?.length) return;
  const b = loadBank();
  for (const f of flags) {
    const w = b.words.find((x) => x.word === f.key);
    if (w) {
      w.lowest = Math.min(w.lowest, f.confidence);
      w.passed = false;
    } else b.words.push({ word: f.key, lowest: f.confidence, passed: false, date: Date.now() });
  }
  b.words = b.words.slice(-80);
  save(b);
}

export function wordPassed(word: string) {
  const b = loadBank();
  const w = b.words.find((x) => x.word === word);
  if (w) w.passed = true;
  save(b);
}

/** Up to 2 unfixed mistakes for the warm-up: serious ones first, then the most recent. */
export function reviewPicks() {
  return loadBank()
    .mistakes.filter((m) => !m.fixed)
    .sort((a, b) => Number(b.severity === "major") - Number(a.severity === "major") || b.date - a.date)
    .slice(0, 2)
    .map(({ id, said, corrected, explanation_hi }) => ({ id, said, corrected, explanation_hi }));
}

export function recordSession(s: BankSession) {
  const b = loadBank();
  b.sessions.push(s);
  b.sessions = b.sessions.slice(-30);
  save(b);
}
