import { useCallback, useEffect, useState } from "react";

import type { JsonObject } from "../api/client";
import type { components } from "../api/schema";
import { useOps } from "../context";
import { shownPath } from "../paths";
import { CopyableText } from "./CopyableText";

type SkillOutput = components["schemas"]["SkillOutput"];
type SkillPlace = components["schemas"]["SkillPlace"];

const STATUS: Record<SkillPlace["status"], { text: string; tone: string; action: string | null }> = {
  missing: { text: "Not saved", tone: "", action: "Save" },
  current: { text: "Up to date", tone: "tag-ok", action: null },
  old: { text: "Older version", tone: "tag-warn", action: "Update" },
  edited: { text: "Changed since saved", tone: "tag-warn", action: "Replace" },
};

/** The skill itself, and for each place agents look for it: is it there, and is it current? */
export function SkillView() {
  const ops = useOps();
  const [out, setOut] = useState<SkillOutput | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState<SkillPlace["target"] | null>(null);

  const call = useCallback(
    (input: JsonObject) =>
      ops
        .run("skill", input)
        .then((result) => {
          setOut(result as unknown as SkillOutput);
          setError(null);
        })
        .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err))),
    [ops],
  );
  useEffect(() => {
    void call({});
  }, [call]);

  const save = async (place: SkillPlace) => {
    // The file may hold the user's own changes: ask once before overwriting it.
    if (place.status === "edited" && confirming !== place.target) {
      setConfirming(place.target);
      return;
    }
    setConfirming(null);
    setBusy(true);
    await call({ save_for: place.target, replace: place.status === "edited" });
    setBusy(false);
  };

  return (
    <section className="card skill" aria-label="Agent skill">
      <p>
        With this skill your agent can answer “this used to work, why doesn't it now?” by itself: it finds the change
        without touching your uncommitted work, and fixes the bug.
      </p>
      {error && (
        <p role="alert" className="callout callout-bad">
          {error}
        </p>
      )}
      {out && (
        <>
          <table className="data-table">
            <tbody>
              {out.places.map((p) => {
                const { text, tone, action } = STATUS[p.status];
                return (
                  <tr key={p.target}>
                    <th scope="row">
                      {p.agents}
                      <div className="muted small">
                        <code>{shownPath(p.path)}</code>
                      </div>
                    </th>
                    <td>
                      <span className={`tag ${tone}`}>{text}</span>
                    </td>
                    <td>
                      {action && (
                        <button
                          type="button"
                          className="btn btn-small"
                          disabled={busy}
                          aria-label={`${action} for ${p.agents}`}
                          onClick={() => void save(p)}
                        >
                          {confirming === p.target ? "Overwrite my changes" : action}
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {out.message && (
            <p role="status" className="muted small">
              {out.message}
            </p>
          )}
          <CopyableText text={out.text} />
        </>
      )}
    </section>
  );
}
