import type { components } from "../api/schema";
import { useOps } from "../context";
import { formatDateTime } from "../format";

export function HistoryView({ out }: { out: components["schemas"]["HistoryOutput"] }) {
  const ops = useOps();
  return (
    <section className="card table-card" aria-label="File history">
      <table className="data-table">
        <thead>
          <tr>
            <th scope="col">When</th>
            <th scope="col">Lines</th>
            <th scope="col">Why</th>
            <th scope="col">By</th>
          </tr>
        </thead>
        <tbody>
          {out.changes.map((c) => (
            <tr key={c.commit ?? `${c.run_id}-${c.steps?.[0]}`}>
              <td>{formatDateTime(c.at)}</td>
              <td>
                +{c.added}/−{c.removed}
              </td>
              <td>{c.text}</td>
              <td>
                {c.commit ? (
                  <span className="muted">commit {c.commit.slice(0, 8)}</span>
                ) : (
                  <button
                    type="button"
                    className="btn btn-small"
                    title={c.title ?? undefined}
                    onClick={() => ops.navigate("step", { run: c.run_id!, index: c.steps!.at(-1)! })}
                  >
                    {c.agent} #{c.steps?.at(-1)}
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {out.total > out.changes.length && (
        <p className="muted small">{out.total - out.changes.length} older changes; raise the limit to see them.</p>
      )}
    </section>
  );
}
