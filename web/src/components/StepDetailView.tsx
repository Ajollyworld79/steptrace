import type { components } from "../api/schema";
import { formatTime } from "../format";
import { shownPath } from "../paths";

type StepDetail = components["schemas"]["StepDetail"];

export function DiffBlock({ diff }: { diff: string }) {
  return (
    <pre className="diff">
      {diff.split("\n").map((line, i) => {
        const cls = line.startsWith("@@")
          ? "hunk"
          : line.startsWith("+++") || line.startsWith("---")
            ? "file"
            : line.startsWith("+")
              ? "add"
              : line.startsWith("-")
                ? "del"
                : undefined;
        return (
          <span key={i} className={cls}>
            {line}
            {"\n"}
          </span>
        );
      })}
    </pre>
  );
}

export function StepDetailView({ detail }: { detail: StepDetail }) {
  const s = detail.step;
  return (
    <article className="step-detail" aria-label={`Step ${s.index}`}>
      <header>
        <strong>
          #{s.index} {s.kind}
        </strong>{" "}
        {s.tool && <code>{s.tool}</code>} <span className="muted">{formatTime(s.timestamp)}</span>{" "}
        {s.status && <span className={`status status-${s.status}`}>{s.status}</span>}
      </header>
      {detail.input != null && (
        <section>
          <h4>input</h4>
          <pre>{typeof detail.input === "string" ? detail.input : JSON.stringify(detail.input, null, 2)}</pre>
        </section>
      )}
      {detail.result && (
        <section>
          <h4>result</h4>
          <pre>{detail.result}</pre>
        </section>
      )}
      {(detail.diffs ?? []).map((d) => (
        <section key={d.path}>
          <h4>
            {d.op} <code>{shownPath(d.path)}</code>
          </h4>
          {d.diff ? <DiffBlock diff={d.diff} /> : <p className="muted">No diff recorded.</p>}
        </section>
      ))}
    </article>
  );
}
