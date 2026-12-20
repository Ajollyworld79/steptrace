import type { components } from "../api/schema";
import { useOps } from "../context";
import { formatBytes, formatDateTime } from "../format";
import { baseName } from "../paths";

type LsOutput = components["schemas"]["LsOutput"];

export function RunList({ output }: { output: LsOutput }) {
  const { navigate } = useOps();
  if (output.runs.length === 0) {
    return (
      <div className="card empty-state">
        <p>No sessions found.</p>
        <p className="muted">
          Try <strong>Demo</strong> in the sidebar for a sample session.
        </p>
      </div>
    );
  }
  return (
    <div className="card table-card">
      <table className="data-table run-list">
        <thead>
          <tr>
            <th>Session</th>
            <th>Agent</th>
            <th>Project</th>
            <th>Last activity</th>
            <th className="num">Size</th>
          </tr>
        </thead>
        <tbody>
          {output.runs.map((r) => (
            <tr key={r.id} className="clickable" onClick={() => navigate("show", { run: r.id })}>
              <td className="title-cell">
                <button
                  type="button"
                  className="link row-link"
                  onClick={(e) => {
                    e.stopPropagation();
                    navigate("show", { run: r.id });
                  }}
                  aria-label={`Open ${r.title ?? r.id}`}
                >
                  {r.title ?? "(untitled)"}
                </button>
                <span className="row-sub">
                  {r.thread_source && <span className="tag">{r.thread_source}</span>}
                  <code>{r.short_id ?? r.session_id}</code>
                </span>
              </td>
              <td>
                <span className={`agent-badge agent-${r.agent}`}>{r.agent}</span>
              </td>
              <td title={r.cwd ?? ""}>{r.cwd ? baseName(r.cwd) : "-"}</td>
              <td className="nowrap">{formatDateTime(r.ended_at ?? r.started_at)}</td>
              <td className="num nowrap">{formatBytes(r.size_bytes)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {output.total > output.runs.length && (
        <p className="table-foot muted">
          Showing {output.runs.length} of {output.total} sessions. Raise <em>Limit</em> to see more.
        </p>
      )}
    </div>
  );
}
