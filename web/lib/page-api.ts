// How a page reads and changes what the voice server keeps: one request, with the talk page's sign-in, and what came
// of it. The browser talks only to the voice server. No React, so `node --test` can check it.

// The imports name their .ts files so `node --test` can load this module, as web/tests do.
import { SIGNED_OUT, auth } from "./auth.ts";
import { VOICE_SERVER_URL } from "./voice-server.ts";

export type Outcome<T> =
  | { ok: true; value: T }
  | { ok: false; reason: "signed-out" | "refused"; message: string } // 401, or a 403 with a message: the server's words
  | { ok: false; reason: "gone" | "failed" }; // 404; anything else, network errors included

type Options = { base?: string; fetch?: typeof globalThis.fetch; token?: () => Promise<string | null> };

const FAILED = { ok: false, reason: "failed" } as const;
const GONE = { ok: false, reason: "gone" } as const;

async function messageOf(response: Response): Promise<string | null> {
  try {
    const data = await response.json();
    return typeof data?.message === "string" ? data.message : null;
  } catch {
    return null;
  }
}

/** What KnowsApi and JobsApi share. */
export class PageApi {
  // Plain fields, so `node --test` can strip the types.
  private readonly base: string;
  private readonly fetcher: typeof globalThis.fetch;
  private readonly token: () => Promise<string | null>;

  constructor(options: Options = {}) {
    this.base = options.base ?? VOICE_SERVER_URL;
    this.fetcher = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
    this.token = options.token ?? (() => auth.getAccessToken());
  }

  protected async call<T>(method: string, path: string, body?: object): Promise<Outcome<T>> {
    let token: string | null;
    try {
      token = await this.token();
    } catch {
      return FAILED; // a sign-in that can't be refreshed right now: try again later, don't sign out
    }
    // No token still asks: on the owner's machine the voice server lets the dev identity in.
    const headers: Record<string, string> = {};
    if (token) headers.authorization = `Bearer ${token}`;
    if (body) headers["content-type"] = "application/json";
    let response: Response;
    try {
      response = await this.fetcher(`${this.base}${path}`, { method, headers, body: body ? JSON.stringify(body) : undefined });
    } catch {
      return FAILED;
    }
    if (response.status === 204) return { ok: true, value: null as T };
    if (response.ok) {
      try {
        return { ok: true, value: (await response.json()) as T };
      } catch {
        return FAILED;
      }
    }
    if (response.status === 404) return GONE;
    const message = await messageOf(response);
    if (response.status === 401) return { ok: false, reason: "signed-out", message: message ?? SIGNED_OUT };
    if (response.status === 403 && message) return { ok: false, reason: "refused", message };
    return FAILED;
  }
}
