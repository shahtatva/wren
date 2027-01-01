"use client";

import { useState } from "react";
import { Actions, Confirm, EditButton, Idle, Label, Problem, submitting, useFocusReturn, type Controls } from "@/lib/item-controls";
import type { InterviewFields, KnownInterview, KnownMemory } from "@/lib/knows-api";
import { COPY, interviewLine, interviewTitle, movedFrom, rolesFit, sourceLabel, type ProfileRow } from "@/lib/knows-view";
import { AREA, FIELD } from "@/lib/ui";

// One remembered item on the "What Wren knows" page: idle, being edited, or asking before a delete
// (lib/item-controls.tsx).

// The voice server's limits, so an edit can't be typed that would only ever fail (knows_routes.py).
const LIMIT = { memory: 1000, company: 200, role: 200, stage: 100, notes: 1000, name: 100, summary: 1000, roles: 1100 };

const clip = (text: string) => (text.length > 60 ? `${text.slice(0, 60)}…` : text);

export function MemoryItem({ memory, tz, controls, onSave, onDelete }: { memory: KnownMemory; tz: string; controls: Controls; onSave: (text: string) => void; onDelete: () => void }) {
  const edit = useFocusReturn(controls.mode);
  const source = sourceLabel(memory.source, tz);
  if (controls.mode === "confirm") {
    return <Confirm question={COPY.askMemory} text={memory.text} action="Delete memory" controls={controls} onConfirm={onDelete} />;
  }
  if (controls.mode === "edit") return <MemoryEditor memory={memory} source={source} controls={controls} onSave={onSave} />;
  return (
    <Idle edit={<EditButton ref={edit} label={`Edit memory: ${clip(memory.text)}`} onClick={controls.onEdit} />}>
      {/* Exactly as stored: this is the text Wren uses. */}
      <p className="text-[17px] leading-[1.4] break-words">{memory.text}</p>
      <p className="mt-1.5 text-[14px] leading-[1.4] text-ink-soft">{source}</p>
    </Idle>
  );
}

function MemoryEditor({ memory, source, controls, onSave }: { memory: KnownMemory; source: string; controls: Controls; onSave: (text: string) => void }) {
  const [text, setText] = useState(memory.text);
  const id = `memory-${memory.id}`;
  return (
    <form onSubmit={submitting(() => text.trim() && onSave(text.trim()))}>
      <label htmlFor={id} className="sr-only">
        Memory
      </label>
      <textarea id={id} rows={3} autoFocus maxLength={LIMIT.memory} value={text} onChange={(event) => setText(event.target.value)} className={AREA} />
      <p className="mt-1.5 text-[14px] leading-[1.4] text-ink-soft">{source}</p>
      <Problem error={controls.error} />
      <Actions controls={controls} canSave={text.trim() !== ""} remove="Delete memory" />
    </form>
  );
}

export function InterviewItem({ interview, tz, controls, onSave, onDelete }: { interview: KnownInterview; tz: string; controls: Controls; onSave: (fields: InterviewFields) => void; onDelete: () => void }) {
  const edit = useFocusReturn(controls.mode);
  const title = interviewTitle(interview);
  if (controls.mode === "confirm") {
    return <Confirm question={COPY.askInterview} text={`${title}. ${interviewLine(interview)}`} action="Delete interview" controls={controls} onConfirm={onDelete} />;
  }
  if (controls.mode === "edit") return <InterviewEditor interview={interview} controls={controls} onSave={onSave} />;
  const moved = movedFrom(interview);
  return (
    <Idle edit={<EditButton ref={edit} label={`Edit ${title}`} onClick={controls.onEdit} />}>
      <p className="text-[17px] leading-[1.35] font-bold break-words">{title}</p>
      <p className="text-[17px] leading-[1.4] break-words">{interviewLine(interview)}</p>
      {moved ? (
        <p className="mt-1 text-[14px] leading-[1.4]">
          Moved from <s>{moved}</s>
        </p>
      ) : null}
      {interview.notes ? <p className="mt-1 text-[15px] leading-[1.4] break-words">{interview.notes}</p> : null}
      <p className="mt-1.5 text-[14px] leading-[1.4] text-ink-soft">{sourceLabel(interview.source, tz)}</p>
    </Idle>
  );
}

function InterviewEditor({ interview, controls, onSave }: { interview: KnownInterview; controls: Controls; onSave: (fields: InterviewFields) => void }) {
  const [company, setCompany] = useState(interview.company);
  const [role, setRole] = useState(interview.role ?? "");
  const [stage, setStage] = useState(interview.stage);
  const [date, setDate] = useState(interview.next_date ?? "");
  const [time, setTime] = useState(interview.next_time ?? "");
  const [notes, setNotes] = useState(interview.notes ?? "");
  const id = (field: string) => `interview-${interview.id}-${field}`;
  const canSave = company.trim() !== "" && stage.trim() !== "";
  // The row is corrected whole, so every field goes, with blanks as nothing.
  const save = () =>
    canSave &&
    onSave({
      company: company.trim(),
      role: role.trim() || null,
      stage: stage.trim(),
      next_date: date || null,
      next_time: time || null,
      notes: notes.trim() || null,
    });
  return (
    <form onSubmit={submitting(save)} className="grid gap-3">
      <div>
        <Label htmlFor={id("company")}>Company</Label>
        <input id={id("company")} required autoFocus maxLength={LIMIT.company} value={company} onChange={(e) => setCompany(e.target.value)} className={FIELD} />
      </div>
      <div>
        <Label htmlFor={id("role")}>Role</Label>
        <input id={id("role")} maxLength={LIMIT.role} value={role} onChange={(e) => setRole(e.target.value)} className={FIELD} />
      </div>
      <div>
        <Label htmlFor={id("stage")}>Stage</Label>
        <input id={id("stage")} required maxLength={LIMIT.stage} value={stage} onChange={(e) => setStage(e.target.value)} className={FIELD} />
      </div>
      <div className="grid grid-cols-2 gap-3">
        <div>
          <Label htmlFor={id("date")}>Date</Label>
          <input id={id("date")} type="date" value={date} onChange={(e) => setDate(e.target.value)} className={FIELD} />
        </div>
        <div>
          <Label htmlFor={id("time")}>Time</Label>
          <input id={id("time")} type="time" value={time} onChange={(e) => setTime(e.target.value)} className={FIELD} />
        </div>
      </div>
      <div>
        <Label htmlFor={id("notes")}>Notes</Label>
        <textarea id={id("notes")} rows={3} maxLength={LIMIT.notes} value={notes} onChange={(e) => setNotes(e.target.value)} className={AREA} />
      </div>
      <Problem error={controls.error} />
      <Actions controls={controls} canSave={canSave} remove="Delete interview" />
    </form>
  );
}

export function ProfileItem({ row, controls, onSave, onClear }: { row: ProfileRow; controls: Controls; onSave: (value: string) => void; onClear: () => void }) {
  const edit = useFocusReturn(controls.mode);
  if (controls.mode === "confirm") {
    return <Confirm question={COPY.askClear} text={row.value ?? ""} action="Clear" controls={controls} onConfirm={onClear} />;
  }
  if (controls.mode === "edit") return <ProfileEditor row={row} controls={controls} onSave={onSave} />;
  return (
    <Idle edit={row.editable ? <EditButton ref={edit} label={`Edit ${row.label}`} onClick={controls.onEdit} /> : null}>
      <p className="text-[17px] leading-[1.35] font-bold">{row.label}</p>
      <p className={`text-[17px] leading-[1.4] break-words ${row.value ? "" : "text-ink-soft"}`}>{row.value ?? COPY.notSet}</p>
    </Idle>
  );
}

function ProfileEditor({ row, controls, onSave }: { row: ProfileRow; controls: Controls; onSave: (value: string) => void }) {
  const [value, setValue] = useState(row.value ?? "");
  const id = `profile-${row.key}`;
  const roles = row.key === "target_roles";
  const canSave = !roles || rolesFit(value);
  const field =
    row.key === "summary" ? (
      <textarea id={id} rows={3} autoFocus maxLength={LIMIT.summary} value={value} onChange={(e) => setValue(e.target.value)} className={AREA} />
    ) : (
      <input
        id={id}
        autoFocus
        maxLength={roles ? LIMIT.roles : LIMIT.name}
        aria-describedby={roles ? `${id}-help` : undefined}
        value={value}
        onChange={(e) => setValue(e.target.value)}
        className={FIELD}
      />
    );
  return (
    <form onSubmit={submitting(() => canSave && onSave(value))}>
      <Label htmlFor={id}>{row.label}</Label>
      {field}
      {roles ? (
        <p id={`${id}-help`} className="mt-1.5 text-[14px] text-ink-soft">
          {COPY.rolesHelp}
        </p>
      ) : null}
      <Problem error={controls.error} />
      <Actions controls={controls} canSave={canSave} remove={row.value ? "Clear" : null} />
    </form>
  );
}
