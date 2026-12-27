import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  ApiError,
  authStatus,
  listOperations,
  runJob,
  runOperation,
  type AuthStatus,
  type JsonObject,
  type OperationInfo,
} from "./api/client";
import type { components } from "./api/schema";
import { AccountView, LoginView } from "./components/AuthViews";
import { GuideView } from "./components/GuideView";
import { OperationForm } from "./components/OperationForm";
import { OpsContext, type OpsContextValue } from "./context";
import { SkillView } from "./components/SkillView";
import { Result } from "./results";

type LsOutput = components["schemas"]["LsOutput"];
type RunSummary = components["schemas"]["RunSummary"];

type RunState =
  | { status: "idle" }
  | { status: "running"; progress: string[]; fraction: number | null }
  | { status: "done"; output: JsonObject }
  | { status: "error"; message: string };

interface Page {
  operation: string;
  initial?: JsonObject;
  autoRun: boolean;
  /** Bumped on every navigation so the form remounts with the new input. */
  key: number;
}

/** Sidebar sections and friendlier titles; operations not listed here go under "More". */
const SECTIONS: { title: string; items: Record<string, string> }[] = [
  { title: "Start here", items: { demo: "Demo", skill: "Agent skill" } },
  { title: "Sessions", items: { ls: "All sessions", show: "Timeline", step: "Step details", history: "File history" } },
  { title: "Find the bug", items: { why: "What broke it?", bisect: "Bisect", tests: "Test commands" } },
  { title: "Rebuild files", items: { verify: "Verify", checkout: "Checkout", doctor: "Doctor" } },
  { title: "More", items: {} },
  { title: "Settings", items: { folders: "Session folders" } },
];
/** Operations that change which sessions exist, so the pickers reload them. */
const CHANGES_SESSIONS: Record<string, true> = { demo: true, folders: true };
const TITLES: Record<string, string> = Object.assign({}, ...SECTIONS.map((s) => s.items));

export const titleOf = (name: string) => TITLES[name] ?? name;

function hasRequired(op: OperationInfo): boolean {
  return ((op.input_schema.required ?? []) as string[]).length > 0;
}

function Logo() {
  return (
    <svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true" className="logo">
      <rect x="3" y="5" width="18" height="14" rx="3" fill="currentColor" />
      <path d="M7 12h2l1.5-3 3 6 1.5-3h2" fill="none" stroke="var(--bg)" strokeWidth="1.8" strokeLinejoin="round" />
    </svg>
  );
}

/** The UI's own pages, listed with the operations but not commands themselves. */
const LOCAL_PAGES: Record<string, { section: string; title: string; summary: string; hint?: string }> = {
  guide: {
    section: "Start here",
    title: "Guide",
    summary: "How everything in steptrace works. The same text is docs/user-guide.md in the repository.",
  },
  account: {
    section: "Settings",
    title: "Account",
    summary: "Log in with a password, and log out.",
    hint: "steptrace password",
  },
};

/** Lists every operation the API exposes, so the UI covers whatever the CLI can do. */
export function App({ token }: { token: string | null }) {
  const [ops, setOps] = useState<OperationInfo[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [page, setPage] = useState<Page | null>(null);
  const [run, setRun] = useState<RunState>({ status: "idle" });
  // Only the latest call may show its result: one that finishes after the user has left the
  // page belongs to another operation, whose view cannot render it.
  const latestCall = useRef(0);
  const [version, setVersion] = useState<string | null>(null);
  const [sessionsVersion, setSessionsVersion] = useState(0);
  const [login, setLogin] = useState<AuthStatus | null>(null);
  const [loginVersion, setLoginVersion] = useState(0);

  useEffect(() => {
    listOperations(token)
      .then((list) => {
        setOps(list);
        const first = list.find((o) => o.name !== "version");
        if (list.some((o) => o.name === "version")) {
          runOperation(token, "version", {})
            .then((out) => setVersion(String(out.version)))
            .catch(() => undefined); // only a line in the sidebar
        }
        // The landing page runs straight away when it needs no input (the session list).
        setPage(
          (current) =>
            current ?? (first ? { operation: first.name, autoRun: !hasRequired(first), key: 0 } : null),
        );
      })
      .catch((err: unknown) => {
        if (err instanceof ApiError && err.status === 401) {
          authStatus(token)
            .then(setLogin)
            .catch(() => setLoadError("Could not reach the steptrace server."));
        } else setLoadError(err instanceof ApiError ? err.message : "Could not reach the steptrace server.");
      });
  }, [token, loginVersion]);

  const navigate = useCallback((operation: string, input: JsonObject) => {
    latestCall.current++;
    setRun({ status: "idle" });
    setPage((p) => ({ operation, initial: input, autoRun: true, key: (p?.key ?? 0) + 1 }));
    window.scrollTo?.({ top: 0 });
  }, []);

  const ctx = useMemo<OpsContextValue>(() => {
    const names = new Set((ops ?? []).map((o) => o.name));
    let sessions: Promise<RunSummary[]> | null = null;
    return {
      run: (name, input) => runOperation(token, name, input),
      job: (name, input, onProgress) => runJob(token, name, input, onProgress),
      navigate,
      has: (name) => names.has(name),
      sessions: () =>
        (sessions ??= runOperation(token, "ls", { limit: 1000 }).then((out) => (out as unknown as LsOutput).runs)),
      reloadSessions: () => setSessionsVersion((v) => v + 1),
    };
    // sessionsVersion: reload the session list after `demo` adds one or the folders change.
  }, [token, navigate, ops, sessionsVersion]); // eslint-disable-line react-hooks/exhaustive-deps

  if (login && !ops) {
    return (
      <LoginView
        status={login}
        onLoggedIn={() => {
          setLogin(null);
          setLoginVersion((v) => v + 1);
        }}
      />
    );
  }
  if (loadError) return <main className="notice" role="alert">{loadError}</main>;
  if (!ops) return <main className="notice">Loading…</main>;

  const op = ops.find((o) => o.name === page?.operation);
  // The version is at the foot of the sidebar instead of on a page of its own.
  const listed = new Set(["version", ...SECTIONS.flatMap((s) => Object.keys(s.items))]);
  const sections = SECTIONS.map((s) => ({
    title: s.title,
    items: [
      ...Object.entries(LOCAL_PAGES)
        .filter(([, p]) => p.section === s.title)
        .map(([key, p]) => ({ key, title: p.title, summary: p.summary })),
      ...ops
        .filter((o) => (s.title === "More" ? !listed.has(o.name) : o.name in s.items))
        .map((o) => ({ key: o.name, title: titleOf(o.name), summary: o.summary })),
    ],
  })).filter((s) => s.items.length > 0);
  const local = page ? LOCAL_PAGES[page.operation] : undefined;

  const execute = (input: JsonObject) => {
    if (!op) return;
    const id = ++latestCall.current;
    const show = (next: RunState | ((r: RunState) => RunState)) => {
      if (id === latestCall.current) setRun(next);
    };
    show({ status: "running", progress: [], fraction: null });
    const call = op.long_running
      ? runJob(token, op.name, input, (event) =>
          show((r) =>
            r.status === "running"
              ? { ...r, progress: [...r.progress, event.message], fraction: event.fraction ?? r.fraction }
              : r,
          ),
        )
      : runOperation(token, op.name, input);
    call
      .then((output) => {
        show({ status: "done", output });
        if (CHANGES_SESSIONS[op.name]) setSessionsVersion((v) => v + 1);
      })
      .catch((err: unknown) =>
        show({ status: "error", message: err instanceof Error ? err.message : String(err) }),
      );
  };

  return (
    <OpsContext.Provider value={ctx}>
      <div className="layout">
        <nav aria-label="Operations" className="sidebar">
          <h1 className="brand">
            <Logo /> steptrace
          </h1>
          {sections.map((s) => (
            <div key={s.title} className="nav-section">
              <h2>{s.title}</h2>
              <ul>
                {s.items.map((item) => (
                  <li key={item.key}>
                    <button
                      type="button"
                      aria-current={item.key === page?.operation ? "page" : undefined}
                      title={item.summary}
                      onClick={() => {
                        latestCall.current++;
                        setPage((p) => ({ operation: item.key, autoRun: false, key: (p?.key ?? 0) + 1 }));
                        setRun({ status: "idle" });
                      }}
                    >
                      {item.title}
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          ))}
          <p className="sidebar-foot">
            {version && <span className="sidebar-version">steptrace {version}</span>}
            Your repositories are never touched
          </p>
        </nav>
        {local && page && (
          <main className="content">
            <header className="page-head">
              <div>
                <h2>{local.title}</h2>
                <p>{local.summary}</p>
              </div>
              {local.hint && (
                <code className="cli-hint" title="The same in the terminal">
                  {local.hint}
                </code>
              )}
            </header>
            {page.operation === "guide" ? <GuideView /> : <AccountView token={token} />}
          </main>
        )}
        {op && page && (
          <main className="content">
            <header className="page-head">
              <div>
                <h2>{titleOf(op.name)}</h2>
                <p>{op.summary}</p>
              </div>
              <code className="cli-hint" title="The same in the terminal">
                steptrace {op.name}
              </code>
            </header>
            {op.name === "skill" ? (
              <SkillView />
            ) : (
              <OperationForm
                key={page.key}
                schema={op.input_schema}
                busy={run.status === "running"}
                onSubmit={execute}
                initial={page.initial}
                autoRun={page.autoRun}
              />
            )}
            <section aria-live="polite" className="result">
              {run.status === "running" && (
                <div className="card progress-card">
                  <div className="progress-head">
                    <span className="spinner" aria-hidden="true" />
                    <strong>{run.progress.at(-1) ?? "Working…"}</strong>
                  </div>
                  {run.fraction != null && (
                    <div className="progress-bar">
                      <span style={{ width: `${Math.round(run.fraction * 100)}%` }} />
                    </div>
                  )}
                  {run.progress.length > 1 && (
                    <ol className="progress-log" aria-label="Progress">
                      {run.progress.slice(-6, -1).map((m, i) => (
                        <li key={`${i}-${m}`}>{m}</li>
                      ))}
                    </ol>
                  )}
                </div>
              )}
              {run.status === "done" && <Result operation={op.name} output={run.output} />}
              {run.status === "error" && (
                <p role="alert" className="callout callout-bad">
                  {run.message}
                </p>
              )}
            </section>
          </main>
        )}
      </div>
    </OpsContext.Provider>
  );
}
