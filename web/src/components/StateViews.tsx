import type { components } from "../api/schema";
import { shownPath } from "../paths";

type Schemas = components["schemas"];

export function VerifyView({ out }: { out: Schemas["VerifyOutput"] }) {
  const s = out.summary;
  const issues = out.steps.filter((st) => st.status === "mismatch" || st.status === "uncertain");
  const clean = s.failed_checks === 0 && s.unknown_files === 0;
  return (
    <section className="card verify" aria-label="Verification">
      <p className={`callout ${clean ? "callout-ok" : s.failed_checks ? "callout-bad" : "callout-warn"}`}>
        <strong>
          {clean
            ? `All ${s.checks} checks passed; ${s.files} files rebuilt.`
            : `${s.failed_checks} of ${s.checks} checks failed; ${s.unknown_files} of ${s.files} files unknown.`}
        </strong>
      </p>
      <dl className="kv">
        <dt>Repository</dt>
        <dd>
          <code>{shownPath(out.repo)}</code> <span className="muted">({out.located_by})</span>
        </dd>
        <dt>Base</dt>
        <dd>{out.base_note}</dd>
      </dl>
      {issues.length > 0 && (
        <table className="data-table compact">
          <tbody>
            {issues.map((st) => (
              <tr key={st.index}>
                <th scope="row">#{st.index}</th>
                <td>
                  <span className={`tag fid fid-${st.status}`}>{st.status}</span>
                </td>
                <td>{(st.reasons ?? []).join("; ")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {(out.outside_repo ?? []).length > 0 && (
        <p className="muted">Outside the repository (ignored): {out.outside_repo.join(", ")}</p>
      )}
    </section>
  );
}

export function CheckoutView({ out }: { out: Schemas["CheckoutOutput"] }) {
  const attention = out.attention ?? [];
  return (
    <section className="checkout callout callout-ok" aria-label="Checkout">
      <p>
        <strong>Checkout ready:</strong> <code className="selectable">{shownPath(out.dir)}</code>
      </p>
      <p>
        {shownPath(out.repo)} at {out.base_commit.slice(0, 10)} + the agent&apos;s changes through step {out.at}:{" "}
        {out.written.length} written, {out.deleted.length} deleted, {out.unknown.length} unknown.{" "}
        <span className="muted">
          Run <code>git diff</code> there to see what the agent changed.
        </span>
      </p>
      {out.unknown.length > 0 && (
        <p className="status-warn">Unknown (left as in base): {out.unknown.join(", ")}</p>
      )}
      {attention.length > 0 && (
        <p className="status-warn">
          Needs attention up to here: {attention.map((s) => `#${s.index} ${s.status}`).join(", ")}
        </p>
      )}
      {out.opaque_steps > 0 && (
        <p className="muted">{out.opaque_steps} opaque step(s) up to here could have changed files.</p>
      )}
    </section>
  );
}

export function DoctorView({ out }: { out: Schemas["DoctorOutput"] }) {
  return (
    <section aria-label="Doctor" className="card table-card">
      <table className="data-table">
        <thead>
          <tr>
            {["id", "agent", "version", "steps", "edits", "drift", "warnings", "rebuild"].map((h) => (
              <th key={h}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {out.rows.map((r) => {
            const drift = r.unknown_entry_types + r.unknown_fields + r.unparsable_lines;
            return (
              <tr key={r.id}>
                <td>{r.id}</td>
                <td>{r.agent}</td>
                <td className={r.version_tested ? "" : "status-warn"}>{r.version ?? "?"}</td>
                <td className="num">{r.steps}</td>
                <td className="num">{r.file_changes}</td>
                <td className={drift ? "status-warn num" : "num"}>{drift}</td>
                <td className="num">{r.warnings}</td>
                <td className={r.rebuild ? `fid fid-${r.rebuild.replace(" ", "-")}` : ""}>
                  {r.rebuild ?? "-"}
                  {r.failed_checks ? ` (${r.failed_checks} failed)` : ""}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {out.drift.map((d) => (
        <p key={`${d.agent}-${d.version}`} className="status-warn">
          Drift in {d.agent} {d.version}: types {d.entry_types.join(", ") || "-"}
          {Object.entries(d.fields).map(([k, v]) => `; ${k}: ${v.join(", ")}`)}
        </p>
      ))}
      <p className="table-foot muted">
        The JSON output has no titles, paths or content, so it can go in a bug report.
      </p>
    </section>
  );
}
