"use client";

import Link from "next/link";
import { useEffect, useLayoutEffect, useReducer, useRef, useState } from "react";
import { Confirm, EditButton, Idle, useFocusReturn, type Controls } from "@/lib/item-controls";
import { jobsApi, type Interview, type Job, type JobFields, type Practice } from "@/lib/jobs-api";
import { CLOSED, formAfter } from "@/lib/knows-form";
import { NotReady, PageHeader, type NotReadyYet } from "@/lib/page-parts";
import type { Outcome } from "@/lib/page-api";
import { COPY, isJob, practiceRows, rowLine, rowTitle } from "@/lib/practice-view";
import { OUTLINE, PRIMARY } from "@/lib/ui";
import { JobForm } from "./job-form";

// The jobs someone is going for, and the interviews Wren knows about. Each job opens the talk page on its own interview.
// It works like What Wren knows (app/knows): one item open, and one change on its way, at a time. The questions stay
// out of sight, as they would before a real interview.

type Page = NotReadyYet | { state: "ready"; practice: Practice };

const NEW = "new"; // the open item's id while a job is being added
const TITLE = "practice-title";
const BLANK: JobFields = { company: "", role: "", interview_type: "recruiter_screen", description: "" };
const ROW = "border-t-[1.5px] border-feather py-3.5";

const talk = (job: string) => `/talk?job=${encodeURIComponent(job)}`;

export function PracticePage() {
  const [page, setPage] = useState<Page>({ state: "loading" });
  const [reads, setReads] = useState(0);
  const [form, dispatch] = useReducer(formAfter<"jobs">, CLOSED);
  const inFlight = useRef(false); // one change on its way at a time, even between two quick taps
  const visit = useRef(0); // which showing of the page this is: a change answers only the one that sent it
  const focusTitle = useRef(false); // put focus on the title once the page has re-rendered

  // Next runs this again when the page is shown again, so it always shows the jobs as they are now. It also runs after
  // a change, because the server works out each row's date, and which interviews have no job. If that read fails, the
  // list stays as it is: the change itself was saved.
  useEffect(() => {
    let live = true;
    jobsApi.load().then((outcome) => {
      if (!live) return;
      if (outcome.ok) setPage({ state: "ready", practice: outcome.value });
      else if (outcome.reason === "signed-out" || outcome.reason === "refused") setPage({ state: outcome.reason, message: outcome.message });
      else setPage((current) => (current.state === "ready" ? current : { state: "failed" }));
    });
    return () => {
      live = false;
    };
  }, [reads]);

  // Leaving the page drops what it showed, what was typed, and the answer to a change on its way: whoever opens it next
  // may be someone else on a shared device. Planning takes seconds, so they can get here first.
  useLayoutEffect(
    () => () => {
      visit.current = visit.current + 1;
      inFlight.current = false;
      dispatch({ type: "reset" });
      setPage({ state: "loading" });
    },
    [],
  );

  useEffect(() => {
    if (focusTitle.current) document.getElementById(TITLE)?.focus();
    focusTitle.current = false;
  });

  /** Send one change, then say what it did. `apply` puts the answer on the page, null when the job was already gone.
   * rowGone: the row with the open form goes too, so focus moves to the title. */
  async function change<T>(send: () => Promise<Outcome<T>>, apply: (practice: Practice, value: T | null) => Practice, done: (value: T) => string, rowGone: boolean) {
    if (inFlight.current) return;
    inFlight.current = true;
    dispatch({ type: "submit" });
    const from = visit.current;
    const outcome = await send();
    if (visit.current !== from) return;
    inFlight.current = false;
    if (outcome.ok || outcome.reason === "gone") {
      const value = outcome.ok ? outcome.value : null;
      setPage((current) => (current.state === "ready" ? { ...current, practice: apply(current.practice, value) } : current));
      setReads((n) => n + 1);
      focusTitle.current = rowGone || !outcome.ok;
      dispatch({ type: "done", section: "jobs", text: outcome.ok ? done(outcome.value) : COPY.gone });
    } else if (outcome.reason === "signed-out" || outcome.reason === "refused") {
      dispatch({ type: "reset" });
      setPage({ state: outcome.reason, message: outcome.message });
    } else {
      dispatch({ type: "failed", message: COPY.notSaved });
    }
  }

  const saved = (job: Job) => (job.planned ? COPY.planned : COPY.notPlanned);
  const without = (jobs: Job[], id: string) => jobs.filter((job) => job.id !== id);
  /** from: the interview it was added from, whose row it takes. An error in the form means the last try failed. */
  const add = (fields: JobFields, from: string | null) =>
    change(
      () => jobsApi.add(fields, page.state === "ready" ? page.practice.jobs.map((job) => job.id) : [], form.error !== null),
      ({ jobs, interviews }, job) => ({ jobs: job ? [job, ...jobs] : jobs, interviews: interviews.filter((entry) => entry.id !== from) }),
      saved,
      from !== null,
    );
  const edit = (id: string, fields: JobFields) =>
    change(
      () => jobsApi.edit(id, fields),
      (practice, job) => ({ ...practice, jobs: job ? practice.jobs.map((old) => (old.id === id ? job : old)) : without(practice.jobs, id) }),
      saved,
      false,
    );
  const remove = (id: string) =>
    change(() => jobsApi.remove(id), (practice) => ({ ...practice, jobs: without(practice.jobs, id) }), () => COPY.deleted, true);

  const controlsFor = (id: string): Controls => ({
    mode: form.open?.id === id ? form.open.mode : "idle",
    busy: form.busy,
    error: form.open?.id === id ? form.error : null,
    onEdit: () => dispatch({ type: "edit", id }),
    onCancel: () => dispatch({ type: "cancel" }),
    onAskDelete: () => dispatch({ type: "ask-delete" }),
  });

  const rows = page.state === "ready" ? practiceRows(page.practice) : [];

  return (
    <main className="mx-auto flex w-full max-w-[40rem] flex-1 flex-col">
      <PageHeader title="Practice" titleId={TITLE} intro={COPY.intro} back={{ href: "/", label: "Back to home" }} />
      {page.state !== "ready" ? (
        <NotReady
          page={page}
          copy={COPY}
          onRetry={() => {
            setPage({ state: "loading" });
            setReads((n) => n + 1);
          }}
        />
      ) : (
        <>
          <div className="px-5 pb-6">
            <AddJob first={rows.length === 0} controls={controlsFor(NEW)} onSave={(fields) => add(fields, null)} />
            {form.flash ? (
              <p role="status" className="mt-4 text-[15px] leading-[1.4] font-[650]">
                {form.flash.text}
              </p>
            ) : null}
            {rows.length > 0 ? (
              <ul className="mt-4">
                {rows.map((row) => (
                  <li key={row.id} className={ROW}>
                    {isJob(row) ? (
                      <JobItem job={row} controls={controlsFor(row.id)} onSave={(fields) => edit(row.id, fields)} onDelete={() => remove(row.id)} />
                    ) : (
                      <InterviewItem interview={row} controls={controlsFor(row.id)} onSave={(fields) => add(fields, row.id)} />
                    )}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="pt-4 text-[15px] text-ink-soft">{COPY.empty}</p>
            )}
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3 bg-toffee px-5 py-5">
            <p className="text-[17px]">No job in mind?</p>
            <Link href={talk("general")} className={OUTLINE}>
              General interview
            </Link>
          </div>
        </>
      )}
      <p className="mt-auto px-5 py-6 text-center text-[13px] text-ink-soft">Wren is an AI, not a person.</p>
    </main>
  );
}

/** first: with nothing on the list, adding a job is the thing to do here. */
function AddJob({ first, controls, onSave }: { first: boolean; controls: Controls; onSave: (fields: JobFields) => void }) {
  const button = useFocusReturn(controls.mode);
  if (controls.mode !== "idle") return <JobForm id={NEW} fields={BLANK} remove={false} controls={controls} onSave={onSave} />;
  return (
    <button ref={button} type="button" onClick={controls.onEdit} className={first ? PRIMARY : OUTLINE}>
      Add a job
    </button>
  );
}

function JobItem({ job, controls, onSave, onDelete }: { job: Job; controls: Controls; onSave: (fields: JobFields) => void; onDelete: () => void }) {
  const button = useFocusReturn(controls.mode);
  const title = rowTitle(job);
  if (controls.mode === "confirm") {
    return <Confirm question={COPY.askDelete} text={title} action="Delete job" controls={controls} onConfirm={onDelete} />;
  }
  if (controls.mode === "edit") return <JobForm id={job.id} fields={job} remove controls={controls} onSave={onSave} />;
  return (
    <Idle edit={<EditButton ref={button} label={`Edit ${job.company}, ${job.role}`} onClick={controls.onEdit} />}>
      <RowText title={title} line={rowLine(job)} />
      <Link href={talk(job.id)} aria-label={`Practice this: ${job.company}, ${job.role}`} className={`${PRIMARY} mt-3`}>
        Practice this
      </Link>
    </Idle>
  );
}

function InterviewItem({ interview, controls, onSave }: { interview: Interview; controls: Controls; onSave: (fields: JobFields) => void }) {
  const button = useFocusReturn(controls.mode);
  if (controls.mode !== "idle") {
    const fields = { ...BLANK, company: interview.company, role: interview.role ?? "", interview_type: interview.interview_type };
    return <JobForm id={interview.id} fields={fields} remove={false} controls={controls} onSave={onSave} />;
  }
  return (
    <>
      <RowText title={rowTitle(interview)} line={rowLine(interview)} />
      <button ref={button} type="button" aria-label={`Add it: the job at ${interview.company}`} onClick={controls.onEdit} className={`${OUTLINE} mt-3`}>
        Add it
      </button>
    </>
  );
}

function RowText({ title, line }: { title: string; line: string }) {
  return (
    <>
      <p className="text-[17px] leading-[1.35] font-bold break-words">{title}</p>
      <p className="text-[17px] leading-[1.4] text-pretty">{line}</p>
    </>
  );
}
