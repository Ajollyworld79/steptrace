import type { components } from "../api/schema";
import { useOps } from "../context";
import { BisectView } from "./BisectView";
import { CopyableText } from "./CopyableText";
import { DiffBlock } from "./StepDetailView";

type WhyOutput = components["schemas"]["WhyOutput"];
type CommitInfo = components["schemas"]["CommitInfo"];

const named = (c: CommitInfo) => `${c.hash.slice(0, 8)} (${c.at.slice(0, 10)}): ${c.subject}`;

function headline(out: WhyOutput): string {
  switch (out.result) {
    case "found": {
      const where = out.culprit ? `commit ${named(out.culprit)}` : "a change that is not committed yet";
      if (!out.session) return `Broken by ${where}`;
      const agent = out.session.run_id.split(":")[0];
      return `Broken by step #${out.session.first_bad_step} of a ${agent} session, in ${where}`;
    }
    case "passes_now":
      return "The test passes on the code as it is now.";
    case "never_passed":
      return `The test fails now and in every older commit tried (${out.probes.length} states).`;
    default:
      return out.candidates?.length
        ? `Inconclusive: one of ${out.candidates.length} commits broke it.`
        : "Inconclusive: the test could not be run on the current code.";
  }
}

const TONE: Record<string, string> = { found: "bad", passes_now: "ok" };

export function WhyView({ out }: { out: WhyOutput }) {
  const ops = useOps();
  const session = out.session;
  return (
    <>
      <section className="card" aria-label="What broke it">
        <div className={`callout callout-${TONE[out.result] ?? "warn"}`}>
          <strong>{headline(out)}</strong>
        </div>
        {out.last_good && <p className="muted small">Last good: commit {named(out.last_good)}</p>}
        {out.warnings?.length ? (
          <ul className="callout callout-warn warnings">
            {out.warnings.map((w) => (
              <li key={w}>{w}</li>
            ))}
          </ul>
        ) : null}
        {out.candidates?.length ? (
          <ul>
            {out.candidates.map((c) => (
              <li key={c.hash}>{named(c)}</li>
            ))}
          </ul>
        ) : null}
        {out.result === "found" && out.report ? (
          <details>
            <summary>Report for an issue or your agent</summary>
            <CopyableText text={out.report} />
          </details>
        ) : null}
        {!session && out.diff ? <DiffBlock diff={out.diff} /> : null}
        <h4 className="section-title">Tested commits</h4>
        <table className="data-table compact">
          <tbody>
            {out.probes.map((p) => (
              <tr key={p.commit?.hash ?? "now"}>
                <th scope="row">{p.commit ? p.commit.hash.slice(0, 8) : "now"}</th>
                <td>
                  <span className={`tag verdict-${p.verdict}`}>{p.verdict}</span>
                </td>
                <td>
                  {p.commit ? `${p.commit.at.slice(0, 10)} ${p.commit.subject}` : "uncommitted changes included"}
                </td>
                <td className="muted">
                  {p.cached ? "cached" : ""}
                  {p.flaky ? " flaky" : ""}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      {session && (
        <>
          <h3>In the session{out.session_title ? `: ${out.session_title}` : ""}</h3>
          <BisectView
            out={session}
            onOpenStep={(index) => ops.navigate("step", { run: session.run_id, index })}
          />
        </>
      )}
    </>
  );
}
