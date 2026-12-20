import { useState } from "react";

import type { components } from "../api/schema";
import { useOps } from "../context";
import { shownPath } from "../paths";

type FoldersOutput = components["schemas"]["FoldersOutput"];

/** The folders sessions are read from; added ones can be removed in place. */
export function FoldersView({ out }: { out: FoldersOutput }) {
  const ops = useOps();
  const [view, setView] = useState(out);
  const [error, setError] = useState<string | null>(null);

  const remove = (path: string) => {
    setError(null);
    ops
      .run("folders", { remove: path })
      .then((next) => {
        setView(next as unknown as FoldersOutput);
        ops.reloadSessions();
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)));
  };

  return (
    <section aria-label="Session folders" className="card table-card">
      {view.message && <p className="callout callout-ok">{view.message}</p>}
      {error && (
        <p role="alert" className="callout callout-bad">
          {error}
        </p>
      )}
      <table className="data-table">
        <thead>
          <tr>
            <th>agent</th>
            <th>folder</th>
            <th>from</th>
            <th className="num">sessions</th>
            <th aria-label="Actions" />
          </tr>
        </thead>
        <tbody>
          {view.folders.map((f) => (
            <tr key={`${f.agent}-${f.path}`}>
              <td>
                <span className={`agent-badge agent-${f.agent}`}>{f.agent}</span>
              </td>
              <td title={f.path}>{shownPath(f.path)}</td>
              <td>{f.source}</td>
              <td className={f.exists ? "num" : "num status-warn"}>{f.exists ? f.logs : "missing"}</td>
              <td>
                {f.source === "added" && (
                  <button type="button" className="btn btn-small" onClick={() => remove(f.path)}>
                    Remove
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="table-foot muted">
        Each agent's folder is found by itself, also when moved with the agent's own setting (CLAUDE_CONFIG_DIR,
        CODEX_HOME, PI_CODING_AGENT_DIR). To read another folder, choose its agent and fill in Add above.
      </p>
    </section>
  );
}
