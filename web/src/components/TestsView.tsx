import type { components } from "../api/schema";
import { useOps } from "../context";
import { shownPath } from "../paths";

type TestsOutput = components["schemas"]["TestsOutput"];

export function TestsView({ out }: { out: TestsOutput }) {
  const { navigate } = useOps();
  if (out.commands.length === 0) {
    return (
      <div className="card empty-state">
        <p>No test commands found for this session.</p>
        <p className="muted">Open Bisect and type your own.</p>
      </div>
    );
  }
  return (
    <div className="card table-card">
      <table className="data-table">
        <thead>
          <tr>
            <th>Command</th>
            <th>Why</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {out.commands.map((c) => (
            <tr key={c.command}>
              <td>
                <code className="selectable wrap">{c.command}</code>
              </td>
              <td className="muted">{c.source}</td>
              <td className="nowrap">
                <button
                  type="button"
                  className="btn btn-small"
                  onClick={() => navigate("bisect", { run: out.run_id, test: c.command })}
                >
                  Bisect with this
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {out.cwd && (
        <p className="table-foot muted">
          Repository: <code>{shownPath(out.cwd)}</code>
        </p>
      )}
    </div>
  );
}
