import { useState } from "react";
import type { components } from "../api/schema";
import { shownPath } from "../paths";
import { DiffBlock } from "./StepDetailView";

type BisectOutput = components["schemas"]["BisectOutput"];

const step = (s: number | null | undefined) => (s == null ? "base" : `#${s}`);

function headline(out: BisectOutput): string {
  switch (out.result) {
    case "found":
      return `First bad step: #${out.first_bad_step} (last good: ${step(out.last_good_step)})`;
    case "no_failure":
      return "The test passes at the end of the session; nothing to bisect.";
    case "fails_at_start":
      return "The test already fails at the base commit, before the agent's changes.";
    default:
      return out.candidates?.length
        ? `Inconclusive: the first bad step is one of ${out.candidates.map((c) => `#${c}`).join(", ")}`
        : "Inconclusive: skipped states hide the first bad step.";
  }
}

const TONE: Record<string, string> = { found: "bad", no_failure: "ok" };

function Report({ text }: { text: string }) {
  const [status, setStatus] = useState("");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setStatus("Copied");
    } catch {
      // Browsers only offer the clipboard on localhost and https.
      setStatus("Could not copy; select the text instead");
    }
  };
  return (
    <details className="report">
      <summary>Report for an issue or your agent</summary>
      <p>
        <button type="button" className="btn btn-small" onClick={copy}>
          Copy as Markdown
        </button>{" "}
        <span className="muted small" role="status">
          {status}
        </span>
      </p>
      <pre className="selectable">{text}</pre>
    </details>
  );
}

export function BisectView({ out, onOpenStep }: { out: BisectOutput; onOpenStep?: (index: number) => void }) {
  const fresh = out.probes.filter((p) => !p.cached).length;
  return (
    <section className="card bisect" aria-label="Bisect result">
      <div className={`bisect-headline callout callout-row callout-${TONE[out.result] ?? "warn"} bisect-${out.result}`}>
        <strong>{headline(out)}</strong>
        {out.result === "found" && onOpenStep && out.first_bad_step != null && (
          <button type="button" className="btn btn-small" onClick={() => onOpenStep(out.first_bad_step!)}>
            Open step
          </button>
        )}
      </div>
      <p className="muted small">
        {out.probes.length} states tested ({fresh} new, {out.probes.length - fresh} cached) in{" "}
        <code className="selectable">{shownPath(out.workdir)}</code>
      </p>
      {out.transitions?.length ? (
        <div className="transitions">
          {out.transitions.map((t) => (
            <span key={`${t.kind}-${t.at_step}`} className={`tag tag-${t.kind === "broke" ? "bad" : "ok"}`}>
              {t.kind} at #{t.at_step}
            </span>
          ))}
        </div>
      ) : null}
      {out.warnings?.length ? (
        <ul className="callout callout-warn warnings">
          {out.warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      ) : null}
      {out.result === "found" && out.report ? <Report text={out.report} /> : null}
      <div className="bisect-grid">
        <div>
          {out.context?.length ? (
            <>
              <h4 className="section-title">What led to it</h4>
              {out.context.map((n) => (
                <blockquote key={n.index} className={`bisect-context context-${n.kind.split(" ")[0]}`}>
                  <span className="context-kind">
                    #{n.index} {n.kind}
                  </span>
                  {n.text.length > 600 ? `${n.text.slice(0, 600)}…` : n.text}
                </blockquote>
              ))}
            </>
          ) : null}
          {(out.culprit?.diffs ?? []).map((d) => (
            <div key={d.path}>
              <h4 className="section-title">
                {d.op} <code>{shownPath(d.path)}</code>
              </h4>
              {d.diff && <DiffBlock diff={d.diff} />}
            </div>
          ))}
        </div>
        <div>
          <h4 className="section-title">Tested states</h4>
          <table className="data-table compact">
            <tbody>
              {out.probes.map((p) => (
                <tr key={p.state}>
                  <th scope="row">{step(p.step)}</th>
                  <td>
                    <span className={`tag verdict-${p.verdict}`}>{p.verdict}</span>
                  </td>
                  <td className="muted">
                    {p.outcomes.length > 1 ? p.outcomes.join(" ") : ""}
                    {p.cached ? " cached" : ""}
                    {p.flaky ? " flaky" : ""}
                    {p.inexact?.length ? (
                      <span className="status-warn" title={p.inexact.join("\n")}>
                        {" "}
                        ~{p.inexact.length} file(s) not exact
                      </span>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  );
}
