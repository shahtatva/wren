"use client";

import { useEffect, useRef, type FormEvent, type ReactNode, type Ref } from "react";
import { DANGER, OUTLINE, PRIMARY, QUIET, QUIET_DANGER } from "./ui";

// The parts of one editable item, shared by What Wren knows and the Practice page: idle, being edited, or asking
// before a delete. The page owns which item is open and the one change on its way (knows-form.ts).

export type Mode = "idle" | "edit" | "confirm";
export type Controls = {
  mode: Mode;
  busy: boolean;
  error: string | null;
  onEdit: () => void;
  onCancel: () => void;
  onAskDelete: () => void;
};

// When an item closes (saved or cancelled), the keyboard comes back to its Edit button, unless focus has
// already gone somewhere else, such as another item's form.
export function useFocusReturn(mode: Mode) {
  const edit = useRef<HTMLButtonElement>(null);
  const was = useRef(mode);
  useEffect(() => {
    const closed = was.current !== "idle" && mode === "idle";
    was.current = mode;
    if (closed && (document.activeElement === null || document.activeElement === document.body)) edit.current?.focus();
  }, [mode]);
  return edit;
}

export function EditButton({ label, onClick, ref }: { label: string; onClick: () => void; ref: Ref<HTMLButtonElement> }) {
  return (
    <button ref={ref} type="button" aria-label={label} onClick={onClick} className={`${QUIET} -mt-2.5 shrink-0 text-[15px]`}>
      Edit
    </button>
  );
}

export function Problem({ error }: { error: string | null }) {
  return error ? (
    <p role="alert" className="mt-2 text-[15px] text-brick">
      {error}
    </p>
  ) : null;
}

export function Actions({ controls, canSave, remove }: { controls: Controls; canSave: boolean; remove: string | null }) {
  return (
    <div className="mt-3 flex flex-wrap items-center gap-2">
      <button type="submit" disabled={controls.busy || !canSave} className={PRIMARY}>
        Save
      </button>
      <button type="button" onClick={controls.onCancel} disabled={controls.busy} className={OUTLINE}>
        Cancel
      </button>
      {remove ? (
        <button type="button" onClick={controls.onAskDelete} disabled={controls.busy} className={`${QUIET_DANGER} ml-auto text-[15px]`}>
          {remove}
        </button>
      ) : null}
    </div>
  );
}

export function Confirm({ question, text, action, controls, onConfirm }: { question: string; text: string; action: string; controls: Controls; onConfirm: () => void }) {
  // The question takes focus, not the delete button, so Enter can't delete by accident.
  const asked = useRef<HTMLParagraphElement>(null);
  useEffect(() => asked.current?.focus(), []);
  return (
    <div>
      <p ref={asked} tabIndex={-1} className="text-[17px] font-bold outline-none">
        {question}
      </p>
      <p className="mt-1 text-[15px] leading-[1.4] break-words text-ink-soft">{text}</p>
      <Problem error={controls.error} />
      <div className="mt-3 flex flex-wrap gap-2">
        <button type="button" onClick={onConfirm} disabled={controls.busy} className={DANGER}>
          {action}
        </button>
        <button type="button" onClick={controls.onCancel} disabled={controls.busy} className={OUTLINE}>
          Cancel
        </button>
      </div>
    </div>
  );
}

export function Idle({ children, edit }: { children: ReactNode; edit: ReactNode }) {
  return (
    <div className="flex items-start gap-3">
      <div className="min-w-0 flex-1">{children}</div>
      {edit}
    </div>
  );
}

export function Label({ htmlFor, children }: { htmlFor: string; children: ReactNode }) {
  return (
    <label htmlFor={htmlFor} className="mb-1 block text-[14px] font-[650]">
      {children}
    </label>
  );
}

export const submitting = (save: () => void) => (event: FormEvent) => {
  event.preventDefault();
  save();
};
