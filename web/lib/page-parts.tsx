"use client";

import Link from "next/link";
import type { ReactNode } from "react";
import { Bird } from "./bird";
import { FOCUS, OUTLINE, QUIET } from "./ui";

// What What Wren knows and the Practice page share around their lists: the header, and what shows until there's a list.

export type NotReadyYet =
  | { state: "loading" }
  | { state: "signed-out" | "refused"; message: string } // the server's words
  | { state: "failed" };

function Chevron() {
  return (
    <svg viewBox="0 0 24 24" className="size-[18px]" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <path d="M15 5l-7 7 7 7" />
    </svg>
  );
}

/** titleId lets the page put focus on its title, when the row that had it is gone. The title keeps two lines' height,
 * so the intro always starts below the bird. */
export function PageHeader({ title, titleId, intro, back, children }: {
  title: string;
  titleId?: string;
  intro: string;
  back: { href: string; label: string };
  children?: ReactNode;
}) {
  return (
    <>
      <div className="px-3 pt-1.5">
        <Link href={back.href} className={`inline-flex min-h-11 items-center gap-1 rounded px-2 text-[15px] underline-offset-4 hover:underline ${FOCUS}`}>
          <Chevron />
          {back.label}
        </Link>
      </div>
      <header className="relative px-5 pt-2.5 pb-5">
        <h1
          id={titleId}
          tabIndex={titleId ? -1 : undefined}
          className={`casual flex min-h-[86px] max-w-[230px] items-end rounded text-[42px] leading-[1.02] font-extrabold tracking-[-0.015em] text-wren ${FOCUS}`}
        >
          {title}
        </h1>
        <div aria-hidden className="absolute top-0 right-[18px] h-[90px] w-[120px]">
          <Bird pose="perched" className="h-full w-full" />
          <svg viewBox="0 0 160 120" className="absolute inset-0 h-full w-full overflow-visible" fill="none">
            <path d="M10 117 Q80 112 158 118" style={{ stroke: "var(--branch)" }} strokeWidth={5} strokeLinecap="round" />
          </svg>
        </div>
        <p className="mt-4 max-w-[34ch] text-[17px] leading-[1.45] text-pretty">{intro}</p>
        {children}
      </header>
    </>
  );
}

export function NotReady({ page, copy, onRetry }: { page: NotReadyYet; copy: { loading: string; loadFailed: string }; onRetry: () => void }) {
  return (
    <div className="px-5 pb-4 text-[17px] leading-[1.45]">
      {page.state === "loading" ? (
        <p role="status">{copy.loading}</p>
      ) : page.state === "failed" ? (
        <>
          <p role="alert">{copy.loadFailed}</p>
          <button type="button" onClick={onRetry} className={`${OUTLINE} mt-3`}>
            Try again
          </button>
        </>
      ) : (
        <>
          <p>{page.message}</p>
          <Link href="/talk" className={`${QUIET} mt-2`}>
            {page.state === "signed-out" ? "Sign in" : "Back to Wren"}
          </Link>
        </>
      )}
    </div>
  );
}
