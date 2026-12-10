import { create } from "zustand";
import type { AppConfig, Item, Metrics, Phase, PronState } from "./lib/types";

export type View = "setup" | "session" | "summary";

export interface SessionInfo {
  topic: string;
  topicLabel: string;
  level: number;
  levelName: string;
  calibrating: boolean; // "let Riya figure it out": level not found yet
  score?: number;
  facts: Record<string, string>;
  turns: number;
  fixes: number;
  hindi: number;
  warmFixed: number;
  warmTotal: number;
}

export interface UIState {
  view: View;
  connected: boolean;
  cfg: AppConfig | null;
  warnings: string[];
  // setup choices
  topic: string;
  level: string; // "auto" | "1".."5"
  // live session
  phase: Phase;
  handsFree: boolean;
  focusVoice: boolean; // near-field gate: ignore quieter voices around the learner
  session: SessionInfo;
  items: Item[];
  metrics: Metrics[];
  pron: PronState | null;
  summary: { markdown: string; data: any } | null;
  toast: { text: string; id: number } | null;
  bankVersion: number; // bump to re-read localStorage in components
  set: (p: Partial<UIState> | ((s: UIState) => Partial<UIState>)) => void;
}

export const emptySession = (): SessionInfo => ({
  topic: "", topicLabel: "", level: 2, levelName: "", calibrating: false, facts: {}, turns: 0, fixes: 0, hindi: 0, warmFixed: 0, warmTotal: 0,
});

export const useUI = create<UIState>((set) => ({
  view: "setup",
  connected: false,
  cfg: null,
  warnings: [],
  topic: "job_interview",
  level: "auto",
  phase: "connecting",
  handsFree: true,
  focusVoice: true,
  session: emptySession(),
  items: [],
  metrics: [],
  pron: null,
  summary: null,
  toast: null,
  bankVersion: 0,
  set: (p) => set(typeof p === "function" ? p : () => p),
}));

export const ui = () => useUI.getState();
export const setUI = (p: Partial<UIState> | ((s: UIState) => Partial<UIState>)) => useUI.getState().set(p);

let toastTimer = 0;
export function toast(text: string) {
  const id = Date.now();
  setUI({ toast: { text, id } });
  clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => setUI({ toast: null }), 3800);
}
