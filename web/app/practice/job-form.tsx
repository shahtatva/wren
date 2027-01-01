"use client";

import { useState } from "react";
import { Actions, Label, Problem, submitting, type Controls } from "@/lib/item-controls";
import type { InterviewType, JobFields } from "@/lib/jobs-api";
import { COPY, DESCRIPTION_MAX, TYPES } from "@/lib/practice-view";
import { AREA, FIELD } from "@/lib/ui";

const NAME_MAX = 200; // the voice server's limit for a company and a role (jobs_routes.py)

/** Adds a job, or changes one: `remove` offers to delete it. What's typed stays as it is while a save is on its way,
 * because the page shows what was saved after it. */
export function JobForm({ id, fields, remove, controls, onSave }: {
  id: string;
  fields: JobFields;
  remove: boolean;
  controls: Controls;
  onSave: (fields: JobFields) => void;
}) {
  const [company, setCompany] = useState(fields.company);
  const [role, setRole] = useState(fields.role);
  const [type, setType] = useState(fields.interview_type);
  const [description, setDescription] = useState(fields.description);
  const field = (name: string) => `job-${id}-${name}`;
  const typed = { company: company.trim(), role: role.trim(), interview_type: type, description: description.trim() };
  const tooLong = typed.description.length > DESCRIPTION_MAX;
  const canSave = typed.company !== "" && typed.role !== "" && typed.description !== "" && !tooLong;
  return (
    <form onSubmit={submitting(() => canSave && onSave(typed))} className="grid gap-3">
      <div>
        <Label htmlFor={field("company")}>Company</Label>
        <input id={field("company")} required autoFocus maxLength={NAME_MAX} readOnly={controls.busy} value={company} onChange={(e) => setCompany(e.target.value)} className={FIELD} />
      </div>
      <div>
        <Label htmlFor={field("role")}>Role</Label>
        <input id={field("role")} required maxLength={NAME_MAX} readOnly={controls.busy} value={role} onChange={(e) => setRole(e.target.value)} className={FIELD} />
      </div>
      <div>
        <Label htmlFor={field("type")}>Interview type</Label>
        <div className="relative">
          <select id={field("type")} disabled={controls.busy} value={type} onChange={(e) => setType(e.target.value as InterviewType)} className={`${FIELD} appearance-none pr-11`}>
            {TYPES.map((t) => (
              <option key={t.id} value={t.id}>
                {t.name}
              </option>
            ))}
          </select>
          <svg viewBox="0 0 24 24" className="pointer-events-none absolute top-1/2 right-[18px] size-[18px] -translate-y-1/2" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
            <path d="M5 9l7 7 7-7" />
          </svg>
        </div>
      </div>
      <div>
        <Label htmlFor={field("description")}>Job description</Label>
        {/* No maxLength: a longer paste would be cut without a word. */}
        <textarea
          id={field("description")}
          required
          rows={8}
          readOnly={controls.busy}
          aria-invalid={tooLong}
          aria-describedby={field("help")}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          className={AREA}
        />
        <div id={field("help")} className="mt-1.5 text-[14px] leading-[1.4]">
          <p className="text-ink-soft">{COPY.descriptionHelp}</p>
          <p role="status" className="font-[650] text-brick">
            {tooLong ? COPY.tooLong : null}
          </p>
        </div>
      </div>
      <div>
        <p role="status" className="text-[15px] font-[650]">
          {controls.busy ? COPY.planning : null}
        </p>
        <Problem error={controls.error} />
        <Actions controls={controls} canSave={canSave} remove={remove ? "Delete job" : null} />
      </div>
    </form>
  );
}
