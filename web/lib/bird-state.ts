// What the talk button shows for each voice state: Wren's pose, the status line, the button's label, the
// hint under it and the Mute button beside it. Pure, so `node --test` can check every row (spec: "The
// bird", Poses; docs/superpowers/specs/2026-12-10-listening-controls-design.md, section 7).

// The import names its .ts file so `node --test` can load this module, as web/tests do.
import type { VoiceStatus } from "./voice/client.ts";

export type Pose = "perched" | "looking" | "reconnecting" | "speaking" | "thinking" | "leaning" | "tucked" | "listening";

export const STATUS: Record<VoiceStatus, string> = {
  idle: "Not started",
  connecting: "Connecting",
  listening: "Listening",
  thinking: "Thinking",
  speaking: "Wren is talking",
  paused: "Listening to you",
  reconnecting: "Reconnecting",
};

export type BirdInput = { status: VoiceStatus; micOn: boolean; hearing: boolean; mock: boolean };
/** `mute`: the quiet Mute button beside Wren, shown during a session outside a mock (in a mock the mic button
 * is the control). It does what a tap on Wren does. `hint` is null while it shows: the button says it. */
export type BirdView = {
  pose: Pose;
  status: string;
  label: string;
  hint: string | null;
  mute: { shown: boolean; label: "Mute" | "Unmute" };
};

// What a tap does, by the button's label. In a mock interview the mic is the button, so the hint names it.
// One vocabulary: Mute, then the status "Muted", then Unmute.
const ACTION: Record<string, { wren: string; mic: string }> = {
  "Start talking": { wren: "start", mic: "start" },
  Reconnect: { wren: "reconnect", mic: "reconnect" },
  Unmute: { wren: "unmute", mic: "unmute" },
  Mute: { wren: "mute", mic: "mute" },
};

// The first row that matches wins.
function poseFor({ status, micOn, hearing }: BirdInput): Pose {
  if (status === "idle") return "perched";
  if (status === "reconnecting") return "reconnecting";
  if (status === "connecting") return "looking";
  if (status === "speaking") return "speaking"; // even with the mic off, as when Wren answers a typed message
  if (status === "thinking") return "thinking";
  if (status === "paused") return "leaning"; // Wren stopped for you
  if (!micOn || !hearing) return "tucked";
  return "listening";
}

export function birdView(input: BirdInput): BirdView {
  const { status, micOn, hearing, mock } = input;
  const started = status !== "idle";
  const muted = started && !micOn;
  // Listening is off for any reason, muted or not hearing (paused after quiet, or speech-to-text down): a tap
  // on Wren or on the button turns it back on, so both offer Unmute.
  const label = !started ? "Start talking" : status === "reconnecting" ? "Reconnect" : muted || !hearing ? "Unmute" : "Mute";
  const action = ACTION[label];
  const button = started && !mock && status !== "connecting" && status !== "reconnecting";
  return {
    pose: poseFor(input),
    // Never "Listening" when nothing is: the mic is on, but nothing hears it.
    status: muted ? "Muted" : status === "listening" && !hearing ? "Not listening" : STATUS[status],
    label,
    hint: mock ? `Tap the mic to ${action.mic}` : button || status === "connecting" ? null : `Tap Wren to ${action.wren}`,
    mute: { shown: button, label: label === "Unmute" ? "Unmute" : "Mute" },
  };
}
