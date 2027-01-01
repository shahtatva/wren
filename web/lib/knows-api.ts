// What the "What Wren knows" page reads and changes, through the voice server's /knows routes. The
// browser talks only to the voice server (spec: "The voice server's side"). No React, so `node --test`
// can check it.

// The import names its .ts file so `node --test` can load this module, as web/tests do.
import { PageApi, type Outcome } from "./page-api.ts";

export type MemoryKind = "story" | "feedback" | "episode" | "vibe";
/** Where an item came from: its session's mode and start, or, when that session is gone, mode null and
 * when the item was saved. */
export type Source = { mode: "checkin" | "mock" | null; at: string };
export type KnownMemory = { id: string; kind: MemoryKind; text: string; source: Source };
/** Dates are "YYYY-MM-DD" and times "HH:MM", local to the owner. */
export type InterviewFields = { company: string; role: string | null; stage: string; next_date: string | null; next_time: string | null; notes: string | null };
export type KnownInterview = InterviewFields & { id: string; source: Source; moved_from: { next_date: string | null; next_time: string | null }[] };
export type KnownProfile = { display_name: string | null; summary: string; target_roles: string[] };
export type ProfileKey = keyof KnownProfile;
/** saving: a talk that ended moments ago is still being saved, so the page says so and reads again. */
export type Knows = { timezone: string; profile: KnownProfile | null; pipeline: KnownInterview[]; memories: KnownMemory[]; saving: boolean };

export type { Outcome };

export class KnowsApi extends PageApi {
  async load(): Promise<Outcome<Knows>> {
    const outcome = await this.call<Knows>("GET", "/knows");
    // A voice server from before the saving line doesn't send it: nothing is being saved.
    return outcome.ok ? { ok: true, value: { ...outcome.value, saving: outcome.value.saving === true } } : outcome;
  }

  editMemory(id: string, text: string): Promise<Outcome<KnownMemory>> {
    return this.call("PATCH", `/knows/memories/${encodeURIComponent(id)}`, { text });
  }

  deleteMemory(id: string): Promise<Outcome<null>> {
    return this.call("DELETE", `/knows/memories/${encodeURIComponent(id)}`);
  }

  editInterview(id: string, fields: InterviewFields): Promise<Outcome<KnownInterview>> {
    return this.call("PATCH", `/knows/pipeline/${encodeURIComponent(id)}`, fields);
  }

  deleteInterview(id: string): Promise<Outcome<null>> {
    return this.call("DELETE", `/knows/pipeline/${encodeURIComponent(id)}`);
  }

  editProfile(changes: Partial<KnownProfile>): Promise<Outcome<KnownProfile>> {
    return this.call("PATCH", "/knows/profile", changes);
  }
}

/** The page's link to the voice server, with the talk page's sign-in. */
export const knowsApi = new KnowsApi();
