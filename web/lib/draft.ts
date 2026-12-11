// The message box's check before sending. Live session aff96a67 (2026-12-10): a pasted job description over
// the cap vanished. Now the box shows a count near the cap, and a draft over it stays put with a notice.
// No maxLength on the input: a paste over it would be cut short without a word.

import { MESSAGE_MAX } from "./voice/protocol.ts";

const SHOW_COUNT_FROM = 0.8; // the count appears once a draft is this close to the cap

/** `count` is for the line under the box, or null while the draft is short. Spaces around it don't
 * count, as on the server. */
export function draftCheck(draft: string): { count: string | null; tooLong: boolean } {
  const length = draft.trim().length;
  const count = length >= MESSAGE_MAX * SHOW_COUNT_FROM ? `${format(length)} / ${format(MESSAGE_MAX)}` : null;
  return { count, tooLong: length > MESSAGE_MAX };
}

function format(n: number): string {
  return n.toLocaleString("en-US");
}
