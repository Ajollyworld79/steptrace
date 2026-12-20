import type { components } from "./schema";

export type OperationInfo = components["schemas"]["OperationInfo"];
export type AuthStatus = components["schemas"]["AuthStatus"];
export type JsonObject = Record<string, unknown>;

const TOKEN_KEY = "steptrace-token";

/** Reads a token from `?token=` once, then keeps it out of the address bar. The steptrace
 * server trades that link for a cookie itself, so this only matters for the Vite dev server;
 * without a token, requests rely on the cookie. */
export function readToken(): string | null {
  const url = new URL(window.location.href);
  const fromUrl = url.searchParams.get("token");
  if (fromUrl) {
    sessionStorage.setItem(TOKEN_KEY, fromUrl);
    url.searchParams.delete("token");
    window.history.replaceState(null, "", url);
    return fromUrl;
  }
  return sessionStorage.getItem(TOKEN_KEY);
}

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function auth(token: string | null): Record<string, string> {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function request<T>(token: string | null, path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, { ...init, headers: { ...init?.headers, ...auth(token) } });
  const body: unknown = await resp.json().catch(() => null);
  if (!resp.ok) {
    throw new ApiError(resp.status, describeError(body) ?? `HTTP ${resp.status}`);
  }
  return body as T;
}

function describeError(body: unknown): string | null {
  if (!body || typeof body !== "object" || !("detail" in body)) return null;
  const { detail } = body;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((d: { loc?: unknown[]; msg?: string }) => `${(d.loc ?? []).slice(1).join(".")}: ${d.msg}`)
      .join("; ");
  }
  return null;
}

export function listOperations(token: string | null): Promise<OperationInfo[]> {
  return request(token, "/api/ops");
}

function postJson<T>(token: string | null, path: string, body: unknown): Promise<T> {
  return request(token, path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function authStatus(token: string | null): Promise<AuthStatus> {
  return request(token, "/api/auth");
}

export function logIn(user: string, password: string): Promise<null> {
  return postJson(null, "/api/login", { user, password });
}

export function logOut(): Promise<null> {
  return postJson(null, "/api/logout", {});
}

/** Sets or changes the password; `current` is needed once one is set. */
export function setPassword(
  token: string | null,
  change: { user: string; password: string; current?: string },
): Promise<null> {
  return postJson(token, "/api/password", change);
}

export interface ProgressEvent {
  message: string;
  fraction?: number | null;
  data?: JsonObject | null;
}

/** Runs an operation as a background job, reporting progress until its result arrives. */
export async function runJob(
  token: string | null,
  name: string,
  input: JsonObject,
  onProgress: (event: ProgressEvent) => void,
): Promise<JsonObject> {
  const { id } = await request<{ id: string }>(token, `/api/jobs/${name}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  // fetch, not EventSource: EventSource cannot send the Authorization header.
  const resp = await fetch(`/api/jobs/${id}/events`, { headers: auth(token) });
  if (!resp.ok || !resp.body) throw new ApiError(resp.status, `HTTP ${resp.status}`);
  const reader = resp.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (value) buffer += value;
    let end: number;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      const kind = /^event: (.*)$/m.exec(block)?.[1];
      const data = /^data: (.*)$/m.exec(block)?.[1];
      if (!kind || data === undefined) continue; // keep-alive comment
      const payload = JSON.parse(data) as JsonObject;
      if (kind === "progress") onProgress(payload as unknown as ProgressEvent);
      else if (kind === "result") return payload;
      else if (kind === "error") throw new ApiError(400, describeError(payload) ?? "job failed");
    }
    if (done) throw new ApiError(0, "The job ended without a result.");
  }
}

export function runOperation(token: string | null, name: string, input: JsonObject): Promise<JsonObject> {
  return request(token, `/api/ops/${name}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
}
