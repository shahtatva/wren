"use client";

import { useCallback, useLayoutEffect, useRef, type Ref } from "react";
import { Bird, Perch } from "@/lib/bird";
import type { BirdView } from "@/lib/bird-state";
import { FOCUS, QUIET, QUIET_BASE } from "@/lib/ui";

function MicGlyph({ off, className = "size-9" }: { off: boolean; className?: string }) {
  return (
    <svg viewBox="0 0 24 24" className={className} fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden>
      <rect x="9" y="3" width="6" height="11" rx="3" />
      <path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21" strokeLinecap="round" />
      {off ? <path d="M4 4l16 16" strokeLinecap="round" /> : null}
    </svg>
  );
}

/** Wren on its branch is the talk button, and its posture shows what Wren is doing. The talk page writes
 * Wren's voice level to the root (--level), which moves the beak. In a mock interview a plain mic button
 * takes Wren's place, so the interviewer gets no bird. The status line and the button's label are the
 * talk page's from before Perch; the hint repeats the label for sighted users, so screen readers skip it. */
export function Stage({ view, mock, onTalk, levelRef }: { view: BirdView; mock: boolean; onTalk: () => void; levelRef: Ref<HTMLDivElement> }) {
  const off = view.label === "Unmute";
  // A mock swaps the bird for the mic button and back, which replaces the button. If the keyboard was on the
  // old one, the new one takes focus, so the next Space still reaches it. The old button's ref cleanup runs
  // while it's still on the page, before the new button's ref is set.
  const hadFocus = useRef(false);
  const talkButton = useCallback((node: HTMLButtonElement | null) => {
    if (node === null) return;
    if (hadFocus.current) node.focus();
    hadFocus.current = false;
    return () => {
      hadFocus.current = document.activeElement === node;
    };
  }, []);
  return (
    <div ref={levelRef}>
      {mock ? (
        <div className="grid h-[clamp(150px,28dvh,236px)] place-items-center">
          <button
            ref={talkButton}
            type="button"
            aria-label={view.label}
            onClick={onTalk}
            className={`grid size-[72px] cursor-pointer place-items-center rounded-full text-background ${off ? "bg-ink-soft" : "bg-wren"} ${FOCUS}`}
          >
            <MicGlyph off={off} />
          </button>
        </div>
      ) : (
        <Perch pose={view.pose} className="-mx-5">
          <button ref={talkButton} type="button" aria-label={view.label} onClick={onTalk} className={`perch-bird cursor-pointer rounded-[28px] ${FOCUS}`}>
            <Bird />
          </button>
        </Perch>
      )}
      <p id="voice-status" aria-live="polite" className="text-center font-[650]">
        {view.status}
      </p>
      {/* One row under the status: the hint before a session and while reconnecting, the Mute button during
          one. It keeps its height, so the message box doesn't move when one replaces the other. */}
      <div className="flex min-h-11 items-center justify-center">
        {view.mute.shown ? (
          <MuteButton label={view.mute.label} onClick={onTalk} />
        ) : view.hint ? (
          <p aria-hidden className="text-center text-sm text-ink-soft">
            {view.hint}
          </p>
        ) : null}
      </div>
    </div>
  );
}

/** Mute beside Wren: quiet, so the bird stays the one bold thing on screen. Its visible label is its name.
 * Muted, the glyph gets its slash and the label turns wren-colored, so the state reads at a glance. It does
 * what a tap on Wren does, and stays in place, so focus stays on it after a toggle. */
export function MuteButton({ label, onClick }: { label: "Mute" | "Unmute"; onClick: () => void }) {
  const muted = label === "Unmute";
  return (
    <button type="button" onClick={onClick} className={`${QUIET_BASE} gap-1.5 ${muted ? "text-wren" : "text-ink-soft"}`}>
      <MicGlyph off={muted} className="size-5" />
      {label}
    </button>
  );
}

// While an interviewer has the floor: say who, and keep one tap to step out in reach. The small bird is
// only a sign that Wren is waiting nearby: never a button, never posed, and never given the voice level,
// so it doesn't mouth the interviewer's words.
export function MockBar({ name, onStepOut }: { name: string | null; onStepOut: () => void }) {
  const stepOut = useRef<HTMLButtonElement>(null);
  // The bar leaves with the interview, and its button with it. If the button had focus, the message box
  // takes it, so the keyboard isn't dropped back at the top of the page. A layout effect's cleanup runs
  // while the button is still on the page.
  useLayoutEffect(() => {
    const button = stepOut.current;
    return () => {
      if (button !== null && document.activeElement === button) document.getElementById("message")?.focus();
    };
  }, []);
  return (
    <div className="flex items-center justify-between gap-3 pt-1">
      <p className="min-w-0 text-[15px] font-[650] break-words">{name ? `Mock interview with ${name}` : "Mock interview"}</p>
      <div className="flex shrink-0 items-center gap-2">
        <Bird pose="perched" className="h-8 w-11" />
        <button ref={stepOut} type="button" onClick={onStepOut} className={QUIET}>
          Step out
        </button>
      </div>
    </div>
  );
}
