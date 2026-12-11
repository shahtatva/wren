import assert from "node:assert/strict";
import { test } from "node:test";

import { draftCheck } from "../lib/draft.ts";
import { MESSAGE_MAX } from "../lib/voice/protocol.ts";

// Live session aff96a67 (2026-12-10): a pasted job description over the cap vanished from the box.
test("a short draft shows no count and can be sent", () => {
  assert.deepEqual(draftCheck("Sprout moved to Friday."), { count: null, tooLong: false });
});

test("a draft near the cap shows its count", () => {
  const check = draftCheck("x".repeat(5000));
  assert.equal(check.tooLong, false);
  assert.equal(check.count, "5,000 / 6,000");
});

test("a draft over the cap is too long, and its count says by how much", () => {
  const check = draftCheck("x".repeat(MESSAGE_MAX + 1));
  assert.equal(check.tooLong, true);
  assert.equal(check.count, "6,001 / 6,000");
});

test("spaces around a draft don't count, as on the server", () => {
  assert.equal(draftCheck(`  ${"x".repeat(MESSAGE_MAX)}  \n`).tooLong, false);
});
