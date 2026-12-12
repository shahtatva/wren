import assert from "node:assert/strict";
import { test } from "node:test";

import { birdView } from "../lib/bird-state.ts";
import type { VoiceStatus } from "../lib/voice/client.ts";

const view = (status: VoiceStatus, { micOn = true, hearing = true, mock = false } = {}) => birdView({ status, micOn, hearing, mock });

const HIDDEN = { shown: false, label: "Mute" } as const;
const MUTE = { shown: true, label: "Mute" } as const;
const UNMUTE = { shown: true, label: "Unmute" } as const;

test("before the first tap Wren perches still and offers to start, with no Mute button yet", () => {
  assert.deepEqual(view("idle", { hearing: false }), {
    pose: "perched", status: "Not started", label: "Start talking", hint: "Tap Wren to start", mute: HIDDEN,
  });
});

test("reconnecting looks around and offers to reconnect, even with the mic off", () => {
  assert.deepEqual(view("reconnecting", { micOn: false }), {
    pose: "reconnecting", status: "Muted", label: "Reconnect", hint: "Tap Wren to reconnect", mute: HIDDEN,
  });
  assert.equal(view("reconnecting").mute.shown, false);
});

test("connecting looks around, with nothing to tap for yet", () => {
  const connecting = view("connecting", { hearing: false });
  assert.deepEqual({ ...connecting, mute: connecting.mute.shown }, {
    pose: "looking", status: "Connecting", label: "Unmute", hint: null, mute: false,
  });
});

test("speaking follows the voice, even with the mic off", () => {
  assert.deepEqual(view("speaking"), { pose: "speaking", status: "Wren is talking", label: "Mute", hint: null, mute: MUTE });
  assert.deepEqual(view("speaking", { micOn: false }), { pose: "speaking", status: "Muted", label: "Unmute", hint: null, mute: UNMUTE });
});

test("thinking hops, even with the mic off", () => {
  assert.equal(view("thinking").status, "Thinking");
  assert.equal(view("thinking").pose, "thinking");
  assert.equal(view("thinking", { micOn: false }).pose, "thinking");
  assert.deepEqual(view("thinking").mute, MUTE);
});

test("when Wren stops for you, it leans in", () => {
  assert.deepEqual(view("paused"), { pose: "leaning", status: "Listening to you", label: "Mute", hint: null, mute: MUTE });
});

test("muted, Wren tucks its head, and both the bird and the button offer Unmute", () => {
  assert.deepEqual(view("listening", { micOn: false }), { pose: "tucked", status: "Muted", label: "Unmute", hint: null, mute: UNMUTE });
});

test("with the mic on but nothing hearing, the page says so instead of Listening", () => {
  assert.deepEqual(view("listening", { hearing: false }), {
    pose: "tucked", status: "Not listening", label: "Unmute", hint: null, mute: UNMUTE,
  });
});

test("listening cocks its head, with a Mute button beside it", () => {
  assert.deepEqual(view("listening"), { pose: "listening", status: "Listening", label: "Mute", hint: null, mute: MUTE });
});

test("in a mock interview the mic button is the control, so there's no second one and the hint names it", () => {
  assert.equal(view("listening", { mock: true }).hint, "Tap the mic to mute");
  assert.equal(view("listening", { mock: true }).mute.shown, false);
  assert.equal(view("listening", { micOn: false, mock: true }).hint, "Tap the mic to unmute");
  assert.equal(view("reconnecting", { mock: true }).hint, "Tap the mic to reconnect");
});
