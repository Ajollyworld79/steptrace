import { useVirtualizer } from "@tanstack/react-virtual";
import { useMemo, useRef, useState } from "react";

import type { components } from "../api/schema";
import { useOps } from "../context";
import { formatTime } from "../format";
import { baseName, shownPath, shownText } from "../paths";
import { BisectView } from "./BisectView";
import { CommandPicker } from "./Pickers";
import { CheckoutView, VerifyView } from "./StateViews";
import { StepDetailView } from "./StepDetailView";

type Run = components["schemas"]["Run"];
type Step = components["schemas"]["Step"];
type StepDetail = components["schemas"]["StepDetail"];
type VerifyOutput = components["schemas"]["VerifyOutput"];
type CheckoutOutput = components["schemas"]["CheckoutOutput"];
type BisectOutput = components["schemas"]["BisectOutput"];
type Pending<T> = T | { error: string } | "loading" | null;

const errorText = (err: unknown) => (err instanceof Error ? err.message : String(err));

const KINDS = ["user", "assistant", "reasoning", "tool", "file_change", "event"] as const;
const KIND_LABELS: Record<string, string> = { file_change: "file change" };
const ROW_HEIGHT = 34;

function Stat({ value, label, tone }: { value: number; label: string; tone?: string }) {
  return (
    <div className={`stat${tone && value > 0 ? ` stat-${tone}` : ""}`}>
      <span className="stat-value">{value.toLocaleString()}</span>
      <span className="stat-label">{label}</span>
    </div>
  );
}

function matches(step: Step, needle: string): boolean {
  const n = needle.toLowerCase();
  return [step.tool ?? "", step.summary ?? "", ...(step.effects ?? []).map((e) => e.path)].some((h) =>
    h.toLowerCase().includes(n),
  );
}

function Effects({ step }: { step: Step }) {
  return (
    <span className="effects">
      {(step.effects ?? []).map((e) => (
        <span key={e.path} className="effect" title={e.path}>
          {e.op} {baseName(e.path)} <span className="add">+{e.added}</span>
          <span className="del">/-{e.removed}</span>
        </span>
      ))}
      {step.side_effects === "opaque" && <span className="badge badge-opaque">opaque</span>}
      {step.side_effects === "unknown" && <span className="badge">unknown</span>}
    </span>
  );
}

export function Timeline({ run }: { run: Run }) {
  const ops = useOps();
  const [filter, setFilter] = useState("");
  const [hidden, setHidden] = useState<Set<string>>(() => new Set(["reasoning"]));
  const [editsOnly, setEditsOnly] = useState(false);
  const [selected, setSelected] = useState<number | null>(null);
  const [detail, setDetail] = useState<StepDetail | { error: string } | null>(null);
  const [repo, setRepo] = useState("");
  const [verify, setVerify] = useState<Pending<VerifyOutput>>(null);
  const [checkout, setCheckout] = useState<Pending<CheckoutOutput>>(null);
  const [testCommand, setTestCommand] = useState("");
  const [bisect, setBisect] = useState<Pending<BisectOutput>>(null);
  const [bisectStatus, setBisectStatus] = useState<Map<number, string>>(() => new Map());
  const [bisectMessage, setBisectMessage] = useState("");
  const scrollRef = useRef<HTMLDivElement>(null);

  const fidelity = useMemo(() => {
    if (!verify || verify === "loading" || "error" in verify) return new Map<number, string[]>();
    return new Map(verify.steps.map((s) => [s.index, [s.status, ...(s.reasons ?? [])]]));
  }, [verify]);
  const repoInput = () => (repo.trim() ? { repo: repo.trim() } : {});

  const runVerify = () => {
    setVerify("loading");
    ops
      .run("verify", { run: run.id, ...repoInput() })
      .then((out) => setVerify(out as unknown as VerifyOutput))
      .catch((err: unknown) => setVerify({ error: errorText(err) }));
  };

  const runBisect = () => {
    setBisect("loading");
    setBisectStatus(new Map());
    ops
      .job("bisect", { run: run.id, test: testCommand, ...repoInput() }, (event) => {
        setBisectMessage(event.message);
        const step = event.data?.step;
        if (typeof step !== "number") return; // the base commit has no row
        const status = event.data?.phase === "testing" ? "testing" : String(event.data?.verdict ?? "");
        setBisectStatus((prev) => new Map(prev).set(step, status));
      })
      .then((out) => {
        const result = out as unknown as BisectOutput;
        setBisect(result);
        if (result.first_bad_step != null) {
          setBisectStatus((prev) => new Map(prev).set(result.first_bad_step!, "culprit"));
        }
      })
      .catch((err: unknown) => setBisect({ error: errorText(err) }));
  };

  const runCheckout = (at: number) => {
    setCheckout("loading");
    ops
      .run("checkout", { run: run.id, at, ...repoInput() })
      .then((out) => setCheckout(out as unknown as CheckoutOutput))
      .catch((err: unknown) => setCheckout({ error: errorText(err) }));
  };

  const steps = useMemo(
    () =>
      run.steps.filter(
        (s) =>
          !hidden.has(s.kind) &&
          (!editsOnly || (s.effects ?? []).length > 0 || s.side_effects === "opaque") &&
          (!filter || matches(s, filter)),
      ),
    [run.steps, hidden, editsOnly, filter],
  );

  // We do not use React Compiler; the virtualizer's unmemoizable API is fine here.
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({
    count: steps.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => ROW_HEIGHT,
    overscan: 20,
    initialRect: { width: 900, height: 600 },
  });

  const open = (index: number) => {
    setSelected(index);
    setDetail(null);
    setCheckout(null);
    ops
      .run("step", { run: run.id, index })
      .then((d) => setDetail(d as unknown as StepDetail))
      .catch((err: unknown) => setDetail({ error: err instanceof Error ? err.message : String(err) }));
  };

  const toggle = (kind: string) => {
    const next = new Set(hidden);
    if (next.has(kind)) next.delete(kind);
    else next.add(kind);
    setHidden(next);
  };

  const c = run.counts;
  const d = run.diagnostics;
  const notes = [
    ...(d.warnings ?? []),
    ...Object.entries(d.unknown_entry_types ?? {}).map(([t, n]) => `Unknown entry type skipped: ${t} (${n})`),
    ...Object.entries(d.unknown_fields ?? {}).map(([t, f]) => `New fields on ${t}: ${f.join(", ")}`),
    ...(d.unparsable_lines ? [`${d.unparsable_lines} unparsable line(s) skipped`] : []),
  ];

  return (
    <div className="timeline-page">
      <section className="card run-card">
        <div className="run-title">
          <span className={`agent-badge agent-${run.agent}`}>{run.agent}</span>
          <h3>{run.title ?? run.id}</h3>
        </div>
        <div className="meta-row">
          {run.version && <span className="meta">v{run.version}</span>}
          {run.git_branch && <span className="meta">⎇ {run.git_branch}</span>}
          {run.git_commit && <code className="meta">{run.git_commit.slice(0, 10)}</code>}
          {run.cwd && (
            <code className="meta meta-path" title={shownPath(run.cwd)}>
              <bdi dir="ltr">{shownPath(run.cwd)}</bdi>
            </code>
          )}
          <code className="meta selectable" title="Session id">
            {run.id}
          </code>
        </div>
        <div className="stats">
          <Stat value={c.steps} label="steps" />
          <Stat value={c.tool_calls} label="tool calls" />
          <Stat value={c.file_changes} label={`file changes · ${c.files_touched} files`} tone="accent" />
          <Stat value={c.opaque_steps} label="opaque steps" tone="warn" />
          <Stat value={c.errors} label="errors" tone="bad" />
        </div>
        {notes.length > 0 && (
          <ul className="callout callout-warn warnings" aria-label="Diagnostics">
            {notes.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        )}
      </section>

      {c.file_changes > 0 && (
        <div className="action-grid">
          <form
            className="card action-card action-primary"
            onSubmit={(e) => {
              e.preventDefault();
              runBisect();
            }}
          >
            <h4>Find the step that broke a test</h4>
            <p className="muted">
              Rebuilds the repository after each file change and runs your test on about log₂ of them.
            </p>
            <div className="action-row">
              <CommandPicker
                ariaLabel="Test command"
                run={run.id}
                value={testCommand}
                onChange={setTestCommand}
                required
              />
              <button type="submit" className="btn btn-primary" disabled={bisect === "loading"}>
                {bisect === "loading" ? "Bisecting…" : "Bisect"}
              </button>
            </div>
            {bisect === "loading" && (
              <p className="live-status">
                <span className="spinner" aria-hidden="true" /> {bisectMessage}
              </p>
            )}
          </form>
          <div className="card action-card">
            <h4>Check the rebuild</h4>
            <p className="muted">Proves each rebuilt file against the log and marks steps you can’t trust.</p>
            <div className="action-row">
              <input
                type="text"
                placeholder="Repository path, if it moved"
                aria-label="Repository path"
                value={repo}
                onChange={(e) => setRepo(e.target.value)}
              />
              <button type="button" className="btn" onClick={runVerify} disabled={verify === "loading"}>
                {verify === "loading" ? "Verifying…" : "Verify files"}
              </button>
            </div>
          </div>
        </div>
      )}
      {bisect && bisect !== "loading" && "error" in bisect && (
        <p role="alert" className="callout callout-bad">
          {bisect.error}
        </p>
      )}
      {bisect && bisect !== "loading" && !("error" in bisect) && <BisectView out={bisect} onOpenStep={open} />}
      {verify && verify !== "loading" && "error" in verify && (
        <p role="alert" className="callout callout-bad">
          {verify.error}
        </p>
      )}
      {verify && verify !== "loading" && !("error" in verify) && <VerifyView out={verify} />}

      <section className="card timeline-card">
        <div className="timeline-controls">
          <input
            type="search"
            className="search"
            placeholder="Filter by tool, text or file"
            aria-label="Filter steps"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
          <div className="pill-group" role="group" aria-label="Step kinds">
            {KINDS.map((k) => (
              <label key={k} className={`pill kind-pill kind-${k}`}>
                <input type="checkbox" checked={!hidden.has(k)} onChange={() => toggle(k)} />
                {KIND_LABELS[k] ?? k}
              </label>
            ))}
          </div>
          <label className="toggle">
            <input type="checkbox" checked={editsOnly} onChange={(e) => setEditsOnly(e.target.checked)} />
            <span className="toggle-track" aria-hidden="true" />
            edits only
          </label>
          <span className="muted count">
            {steps.length.toLocaleString()} / {run.steps.length.toLocaleString()}
          </span>
        </div>

        <div className="timeline-body">
        <div className="timeline-scroll" ref={scrollRef} role="list" aria-label="Steps">
          <div style={{ height: virtualizer.getTotalSize(), position: "relative" }}>
            {virtualizer.getVirtualItems().map((row) => {
              const s = steps[row.index]!;
              const [fid, ...why] = fidelity.get(s.index) ?? [];
              const probe = bisectStatus.get(s.index);
              return (
                <div
                  key={s.index}
                  role="listitem"
                  className={`step-row kind-${s.kind}${s.status === "error" ? " is-error" : ""}${
                    selected === s.index ? " is-selected" : ""
                  }${fid ? ` fid-${fid}` : ""}${probe ? ` bisect-${probe}` : ""}`}
                  title={fid ? `${fid}: ${why.join("; ")}` : undefined}
                  style={{ transform: `translateY(${row.start}px)`, height: ROW_HEIGHT }}
                  onClick={() => open(s.index)}
                >
                  <span className="col-index">
                    {fid && <span className="fid-dot" aria-label={fid} />}
                    {s.index}
                  </span>
                  <span className="col-time">{formatTime(s.timestamp)}</span>
                  <span className="col-kind">
                    <span className="kind-dot" aria-hidden="true" />
                    {KIND_LABELS[s.kind] ?? s.kind}
                    {s.sidechain ? " ·sub" : ""}
                  </span>
                  <span className="col-tool">{s.tool}</span>
                  <span className="col-summary">{shownText(s.summary)}</span>
                  <Effects step={s} />
                </div>
              );
            })}
          </div>
        </div>
        <aside className="timeline-detail" aria-live="polite">
          {selected === null && (
            <div className="empty-state">
              <p>Select a step to see its input, result and diffs.</p>
              {c.file_changes > 0 && <p className="muted">You can restore the files to any step from here.</p>}
            </div>
          )}
          {selected !== null && !detail && <p className="muted">Loading step {selected}…</p>}
          {detail && "error" in detail && <p role="alert">{detail.error}</p>}
          {selected !== null && c.file_changes > 0 && (
            <div className="restore">
              <button
                type="button"
                className="btn btn-small"
                onClick={() => runCheckout(selected)}
                disabled={checkout === "loading"}
              >
                {checkout === "loading" ? "Restoring…" : `Restore files to after step ${selected}`}
              </button>
              {checkout && checkout !== "loading" && "error" in checkout && <p role="alert">{checkout.error}</p>}
              {checkout && checkout !== "loading" && !("error" in checkout) && <CheckoutView out={checkout} />}
            </div>
          )}
          {selected !== null && (fidelity.get(selected)?.length ?? 0) > 1 && (
            <p className="fid-reasons">{fidelity.get(selected)!.slice(1).join("; ")}</p>
          )}
          {detail && "step" in detail && <StepDetailView detail={detail} />}
        </aside>
        </div>
      </section>
    </div>
  );
}
