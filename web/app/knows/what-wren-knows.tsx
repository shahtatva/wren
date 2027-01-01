"use client";

import Link from "next/link";
import { useEffect, useLayoutEffect, useReducer, useRef, useState } from "react";
import { knowsApi, type InterviewFields, type KnownProfile, type Knows, type Outcome, type ProfileKey } from "@/lib/knows-api";
import { CLOSED, formAfter } from "@/lib/knows-form";
import {
  COPY, SAVING_POLL_LIMIT_MS, SAVING_POLL_MS, SECTIONS, counts, memoriesIn, orderInterviews, parseRoles, profileRows,
  savingLine, todayIn, type SectionId,
} from "@/lib/knows-view";
import type { Controls } from "@/lib/item-controls";
import { NotReady, PageHeader, type NotReadyYet } from "@/lib/page-parts";
import { FOCUS } from "@/lib/ui";
import { InterviewItem, MemoryItem, ProfileItem } from "./items";

// Trust screens stay plain (wren-voice): the page shows what Wren uses, worded as stored, and says
// what each change does.

type Page = NotReadyYet | { state: "ready"; knows: Knows; today: string };

// What a profile field's Save and Clear send. The time zone isn't edited here.
const saving = (key: ProfileKey, value: string): Partial<KnownProfile> =>
  key === "display_name" ? { display_name: value.trim() || null } : key === "summary" ? { summary: value.trim() } : { target_roles: parseRoles(value) };
const clearing = (key: ProfileKey): Partial<KnownProfile> =>
  key === "display_name" ? { display_name: null } : key === "summary" ? { summary: "" } : { target_roles: [] };

export function WhatWrenKnows() {
  const [page, setPage] = useState<Page>({ state: "loading" });
  const [attempt, setAttempt] = useState(0);
  // Since when the page has seen the last talk still being saved, and when it last looked. Null when nothing is.
  const [lastTalk, setLastTalk] = useState<{ from: number; at: number } | null>(null);
  const [form, dispatch] = useReducer(formAfter<SectionId>, CLOSED);
  const inFlight = useRef(false); // one change on its way at a time, even between two quick taps
  const focusNext = useRef<string | null>(null); // a heading to focus once the page has re-rendered

  // Next shows this page again from its hidden state when the owner comes back, which runs this again,
  // so the page always shows what Wren knows now. A late answer from before is dropped.
  useEffect(() => {
    let live = true;
    knowsApi.load().then((outcome) => {
      if (!live) return;
      if (outcome.ok) {
        const now = Date.now();
        setPage({ state: "ready", knows: outcome.value, today: todayIn(outcome.value.timezone, new Date(now)) });
        setLastTalk((since) => (outcome.value.saving ? { from: since?.from ?? now, at: now } : null));
      }
      else if (outcome.reason === "signed-out" || outcome.reason === "refused") setPage({ state: outcome.reason, message: outcome.message });
      else setPage({ state: "failed" });
    });
    return () => {
      live = false;
    };
  }, [attempt]);

  // Leaving the page closes any open edit, so it doesn't come back half done, and drops what it showed:
  // whoever opens it next may be someone else on a shared device (D03), so they see "Loading" first.
  useLayoutEffect(
    () => () => {
      dispatch({ type: "reset" });
      setPage({ state: "loading" });
      setLastTalk(null);
    },
    [],
  );

  // While the last talk is still being saved, read the page again every SAVING_POLL_MS, for up to
  // SAVING_POLL_LIMIT_MS. Hiding the page stops it.
  const readAgain = page.state === "ready" && lastTalk !== null && lastTalk.at - lastTalk.from < SAVING_POLL_LIMIT_MS;
  useEffect(() => {
    if (!readAgain || lastTalk === null) return;
    const timer = setTimeout(() => {
      const at = Date.now();
      if (at - lastTalk.from < SAVING_POLL_LIMIT_MS) setAttempt((n) => n + 1);
      else setLastTalk({ ...lastTalk, at }); // stop, and say to check back
    }, SAVING_POLL_MS);
    return () => clearTimeout(timer);
  }, [readAgain, lastTalk]);
  const savingNote = page.state === "ready" && lastTalk !== null ? savingLine(page.knows.saving, lastTalk.at - lastTalk.from) : null;

  useEffect(() => {
    if (focusNext.current) document.getElementById(focusNext.current)?.focus();
    focusNext.current = null;
  });

  const update = (change: (knows: Knows) => Knows) =>
    setPage((current) => (current.state === "ready" ? { ...current, knows: change(current.knows) } : current));

  /** Send one change, then say what happened in its section. `gone` (a 404) means the row was already
   * deleted: a delete counts as done, and an edit takes the row off the page. */
  async function change<T>(
    section: SectionId,
    send: () => Promise<Outcome<T>>,
    done: { apply: (value: T) => void; text: string; focusHeading?: boolean },
    gone: { apply: () => void; text: string },
  ) {
    if (inFlight.current) return;
    inFlight.current = true;
    dispatch({ type: "submit" });
    const outcome = await send();
    inFlight.current = false;
    if (outcome.ok || outcome.reason === "gone") {
      if (outcome.ok) done.apply(outcome.value);
      else gone.apply();
      if (done.focusHeading || !outcome.ok) focusNext.current = `h-${section}`;
      dispatch({ type: "done", section, text: outcome.ok ? done.text : gone.text });
    } else if (outcome.reason === "signed-out" || outcome.reason === "refused") {
      dispatch({ type: "reset" });
      setPage({ state: outcome.reason, message: outcome.message });
    } else {
      dispatch({ type: "failed", message: COPY.notSaved });
    }
  }

  const controlsFor = (id: string): Controls => ({
    mode: form.open?.id === id ? form.open.mode : "idle",
    busy: form.busy,
    error: form.open?.id === id ? form.error : null,
    onEdit: () => dispatch({ type: "edit", id }),
    onCancel: () => dispatch({ type: "cancel" }),
    onAskDelete: () => dispatch({ type: "ask-delete" }),
  });

  const header = (
    <PageHeader title="What Wren knows" intro={COPY.intro} back={{ href: "/talk", label: "Back to talk" }}>
      {savingNote ? (
        <p role="status" className="mt-3 max-w-[34ch] text-[15px] leading-[1.45]">
          {savingNote}
        </p>
      ) : null}
    </PageHeader>
  );

  const footer = (
    <footer className="px-5 py-6 text-center">
      {page.state === "ready" ? <p className="text-[15px]">{COPY.end}</p> : null}
      <p className="mt-1 text-[13px] text-ink-soft">Wren is an AI, not a person.</p>
    </footer>
  );

  if (page.state !== "ready") {
    return (
      <main className="mx-auto w-full max-w-[40rem]">
        {header}
        <NotReady
          page={page}
          copy={COPY}
          onRetry={() => {
            setPage({ state: "loading" });
            setAttempt((n) => n + 1);
          }}
        />
        {footer}
      </main>
    );
  }

  const { knows, today } = page;
  const total = counts(knows);
  const tz = knows.timezone;

  const memoryList = (section: SectionId) =>
    memoriesIn(knows, section).map((memory) => (
      <li key={memory.id} className="border-t-[1.5px] border-feather py-3.5">
        <MemoryItem
          memory={memory}
          tz={tz}
          controls={controlsFor(memory.id)}
          onSave={(text) =>
            change(section, () => knowsApi.editMemory(memory.id, text),
              { apply: (saved) => update((k) => ({ ...k, memories: k.memories.map((m) => (m.id === saved.id ? saved : m)) })), text: COPY.saved },
              { apply: () => update((k) => ({ ...k, memories: k.memories.filter((m) => m.id !== memory.id) })), text: COPY.gone })
          }
          onDelete={() =>
            change(section, () => knowsApi.deleteMemory(memory.id),
              { apply: () => update((k) => ({ ...k, memories: k.memories.filter((m) => m.id !== memory.id) })), text: COPY.deletedMemory, focusHeading: true },
              { apply: () => update((k) => ({ ...k, memories: k.memories.filter((m) => m.id !== memory.id) })), text: COPY.deletedMemory })
          }
        />
      </li>
    ));

  const interviewList = orderInterviews(knows.pipeline, today).map((interview) => {
    const without = (k: Knows) => ({ ...k, pipeline: k.pipeline.filter((row) => row.id !== interview.id) });
    return (
      <li key={interview.id} className="border-t-[1.5px] border-feather py-3.5">
        <InterviewItem
          interview={interview}
          tz={tz}
          controls={controlsFor(interview.id)}
          onSave={(fields: InterviewFields) =>
            change("interviews", () => knowsApi.editInterview(interview.id, fields),
              { apply: (saved) => update((k) => ({ ...k, pipeline: k.pipeline.map((row) => (row.id === saved.id ? saved : row)) })), text: COPY.saved },
              { apply: () => update(without), text: COPY.gone })
          }
          onDelete={() =>
            change("interviews", () => knowsApi.deleteInterview(interview.id),
              { apply: () => update(without), text: COPY.deletedInterview, focusHeading: true },
              { apply: () => update(without), text: COPY.deletedInterview })
          }
        />
      </li>
    );
  });

  const profileList = profileRows(knows).map((row) => {
    const key = row.key; // the time zone row has no Edit button, so only the three profile fields send changes
    const setProfile = (profile: KnownProfile) => update((k) => ({ ...k, profile }));
    return (
      <li key={key} className="border-t-[1.5px] border-feather py-3.5">
        <ProfileItem
          row={row}
          controls={controlsFor(`profile:${key}`)}
          onSave={(value) =>
            key !== "timezone" &&
            change("about", () => knowsApi.editProfile(saving(key, value)), { apply: setProfile, text: COPY.saved }, { apply: () => {}, text: COPY.notSaved })
          }
          onClear={() =>
            key !== "timezone" &&
            change("about", () => knowsApi.editProfile(clearing(key)), { apply: setProfile, text: COPY.cleared, focusHeading: true }, { apply: () => {}, text: COPY.notSaved })
          }
        />
      </li>
    );
  });

  const listFor = (section: SectionId) =>
    section === "about" ? profileList : section === "interviews" ? interviewList : memoryList(section);

  return (
    <main className="mx-auto w-full max-w-[40rem]">
      {header}
      <nav aria-label="Sections" className="flex gap-5 overflow-x-auto px-5 pb-3.5 whitespace-nowrap [scrollbar-width:none]">
        {SECTIONS.map((section) => (
          <a key={section.id} href={`#${section.id}`} className={`inline-flex min-h-11 items-center gap-1.5 rounded text-[15px] underline-offset-4 hover:underline ${FOCUS}`}>
            {section.name}
            <span className="text-ink-soft">{total[section.id]}</span>
          </a>
        ))}
      </nav>
      {SECTIONS.map((section, index) => {
        const items = listFor(section.id);
        return (
          <section
            key={section.id}
            id={section.id}
            aria-labelledby={`h-${section.id}`}
            className={`px-5 pt-6 pb-2.5 ${index % 2 === 0 ? "bg-background" : "bg-toffee"}`}
          >
            <h2 id={`h-${section.id}`} tabIndex={-1} className={`casual rounded text-[27px] leading-[1.1] font-[750] text-wren ${FOCUS}`}>
              {section.name}
            </h2>
            <p className="mt-1.5 text-[15px] leading-[1.4] text-ink-soft">{section.note}</p>
            {section.id === "interviews" ? (
              <p className="text-[15px] leading-[1.4] text-ink-soft">
                Job descriptions are on the{" "}
                <Link href="/practice" className={`rounded underline underline-offset-4 ${FOCUS}`}>
                  Practice page
                </Link>
                .
              </p>
            ) : null}
            {form.flash?.section === section.id ? (
              <p role="status" className="mt-3 text-[15px] font-[650]">
                {form.flash.text}
              </p>
            ) : null}
            {items.length > 0 ? (
              <ul className="mt-2">{items}</ul>
            ) : (
              <p className="py-3.5 text-[15px] text-ink-soft">{COPY.empty}</p>
            )}
          </section>
        );
      })}
      {footer}
    </main>
  );
}
