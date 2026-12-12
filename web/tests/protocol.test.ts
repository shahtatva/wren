import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { MESSAGE_MAX, parseServerMessage, reconnects, unpackAudio } from "../lib/voice/protocol.ts";

test("unpackAudio reads the header", () => {
  const buf = new ArrayBuffer(8);
  const view = new DataView(buf);
  view.setUint16(0, 258); // turn, big-endian
  view.setUint16(2, 3); // segment
  view.setInt16(4, -2, true); // samples, little-endian like linear16
  view.setInt16(6, 1000, true);
  const { turn, seg, pcm } = unpackAudio(buf);
  assert.equal(turn, 258);
  assert.equal(seg, 3);
  assert.deepEqual(Array.from(pcm), [-2, 1000]);
});

test("unpackAudio rejects a frame shorter than its header", () => {
  assert.throws(() => unpackAudio(new ArrayBuffer(3)));
});

test("parseServerMessage keeps known messages and drops the rest", () => {
  assert.deepEqual(parseServerMessage('{"type":"interrupt","turn":4}'), { type: "interrupt", turn: 4 });
  assert.equal(parseServerMessage("not json"), null);
  assert.equal(parseServerMessage('{"no":"type"}'), null);
});

test("only a refusal or the session cap stops the page from reconnecting", () => {
  assert.equal(reconnects(4401), false); // refused: retrying won't change it
  assert.equal(reconnects(4410), false); // the session is over
  assert.equal(reconnects(1006), true); // the connection dropped
  assert.equal(reconnects(1000), true);
});

test("a typed message has the voice server's cap", () => {
  // The page checks a draft against MESSAGE_MAX before sending, so it must match the server's USER_TEXT_MAX.
  const server = readFileSync(new URL("../../voice/app/voice/protocol.py", import.meta.url), "utf8");
  const cap = /^USER_TEXT_MAX = (\d+)$/m.exec(server);
  assert.ok(cap, "voice/app/voice/protocol.py names USER_TEXT_MAX");
  assert.equal(MESSAGE_MAX, Number(cap[1]));
  assert.ok(MESSAGE_MAX >= 6000, "a long pasted job description fits");
});

test("the server's mute reaches the page, and nothing else that calls itself one", () => {
  assert.deepEqual(parseServerMessage('{"type":"mic","on":false,"reason":"asked"}'), {
    type: "mic",
    on: false,
    reason: "asked",
  });
  assert.equal(parseServerMessage('{"type":"mic","on":false,"reason":"because"}'), null);
  assert.equal(parseServerMessage('{"type":"mic","on":"no","reason":"asked"}'), null);
});
