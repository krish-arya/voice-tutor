// Wire protocol (server -> client JSON events) and app-level types.

export type Phase = "connecting" | "idle" | "listening" | "thinking" | "speaking" | "summarising" | "offline";

export interface Correction {
  original: string;
  corrected: string;
  explanation_hi: string;
  kind: "grammar" | "vocabulary";
  severity: "minor" | "major";
  spoken: boolean;
  policy: string;
  said?: string;
}

export interface PronFlag {
  index: number;
  word: string;
  key: string;
  confidence: number;
}

export interface Metrics {
  turn_id?: number;
  speculative?: number;
  turn_start?: number;
  stt_final?: number;
  released?: number;
  llm_start?: number;
  llm_first_token?: number;
  first_segment?: number;
  audio_ready?: number;
  first_audio?: number;
  llm_done?: number;
  done?: number;
  llm_model?: string;
  llm_first_token_ms?: number;
  llm_total_ms?: number;
  tts_first_byte_ms?: number;
  segments?: number;
  felt_ms?: number; // measured in the browser: learner stopped -> Riya's voice actually started
}

export interface ServerEvent {
  type: string;
  turn_id?: number;
  client_seq?: number | null;
  [k: string]: any;
}

export type SegmentState = "queued" | "playing" | "done";

export interface SpokenSegment {
  seq: number;
  text: string;
  lang: "en" | "hi";
  role: "reply" | "hindi_help" | "say_english" | "correction" | "correction_why" | "word";
  state: SegmentState;
}

/** On-screen help for answering Riya's question (not spoken). */
export interface AnswerHint {
  meaning_hi: string;
  starter: string;
}

export type Item =
  | { kind: "learner"; id: string; turnId?: number; text: string; words?: string[]; flags?: PronFlag[]; live?: boolean }
  | {
      kind: "tutor";
      id: string;
      turnId: number;
      segments: SpokenSegment[];
      reply?: string;
      hindiHelp?: string;
      sayInEnglish?: string;
      hint?: AnswerHint | null;
      interrupted?: boolean;
      complete?: boolean;
    }
  | { kind: "correction"; id: string; turnId: number; c: Correction }
  | { kind: "review"; id: string; fixed: boolean; said: string; corrected: string }
  | { kind: "levelup"; id: string; up: boolean; oldName: string; newName: string; reason: string; style: string }
  | { kind: "note"; id: string; text: string; tone: "warm" | "topic" | "intr" | "err" | "info" };

export interface Topic {
  id: string;
  label: string;
}

export interface AppConfig {
  topics: Topic[];
  levels: { id: number; label: string }[];
  stt_ready: boolean;
  streaming_stt: boolean;
  llm_ready: boolean;
  llm_model?: string;
}

export interface PronState {
  word: string;
  status: "idle" | "listening" | "checking" | "good" | "bad";
  message: string;
  confidence?: number | null;
  score?: number | null; // audio model: how close it sounded, 0-100
  heardAs?: string;
  ipa?: string;
  heardIpa?: string;
  issues?: PronIssue[];
  tipHi?: string;
}

export interface PronIssue {
  part: string;
  expected: string;
  heard: string;
  tip: string;
}
