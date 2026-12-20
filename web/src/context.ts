import { createContext, useContext } from "react";

import type { JsonObject, ProgressEvent } from "./api/client";
import type { components } from "./api/schema";

type RunSummary = components["schemas"]["RunSummary"];

export interface OpsContextValue {
  /** Calls an operation directly, e.g. to load step details inside the timeline. */
  run: (operation: string, input: JsonObject) => Promise<JsonObject>;
  /** Runs an operation as a job, streaming its progress. */
  job: (
    operation: string,
    input: JsonObject,
    onProgress: (event: ProgressEvent) => void,
  ) => Promise<JsonObject>;
  /** Opens another operation's page with its form filled in and runs it. */
  navigate: (operation: string, input: JsonObject) => void;
  /** Whether the server offers an operation. */
  has: (operation: string) => boolean;
  /** Every session, loaded once and shared by the pickers. */
  sessions: () => Promise<RunSummary[]>;
  /** Forgets the loaded sessions, after something changed which ones exist. */
  reloadSessions: () => void;
}

export const OpsContext = createContext<OpsContextValue | null>(null);

export function useOps(): OpsContextValue {
  const ctx = useContext(OpsContext);
  if (!ctx) throw new Error("useOps outside OpsContext");
  return ctx;
}
