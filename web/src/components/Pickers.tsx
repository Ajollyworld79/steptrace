import { useEffect, useMemo, useRef, useState } from "react";

import type { components } from "../api/schema";
import { useOps } from "../context";
import { formatDateTime } from "../format";
import { baseName, shownPath } from "../paths";
import { Combobox, type Option } from "./Combobox";

type RunSummary = components["schemas"]["RunSummary"];
type TestsOutput = components["schemas"]["TestsOutput"];

interface PickerProps {
  id?: string;
  ariaLabel?: string;
  value: string;
  onChange: (value: string) => void;
  required?: boolean;
}

export function sessionDetail(r: RunSummary): string {
  const project = r.cwd ? baseName(r.cwd) : undefined;
  return [project, formatDateTime(r.ended_at ?? r.started_at), r.short_id ?? r.session_id.slice(0, 8)]
    .filter(Boolean)
    .join(" · ");
}

/** Picks a session by title, project, agent or id instead of typing an id. */
export function SessionPicker({ allowEmpty, ...props }: PickerProps & { allowEmpty?: boolean }) {
  const ops = useOps();
  const [runs, setRuns] = useState<RunSummary[] | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let live = true;
    ops
      .sessions()
      .then((r) => live && setRuns(r))
      .catch(() => live && setFailed(true));
    return () => {
      live = false;
    };
  }, [ops]);

  const options = useMemo<Option[]>(() => {
    const list: Option[] = allowEmpty ? [{ value: "", label: "All sessions" }] : [];
    if (runs?.[0]) list.push({ value: "latest", label: "Latest session", detail: runs[0].title ?? undefined });
    for (const r of runs ?? []) {
      list.push({
        value: r.id,
        label: r.title ?? r.short_id ?? r.session_id,
        detail: sessionDetail(r),
        badge: r.thread_source ?? r.agent,
      });
    }
    return list;
  }, [runs, allowEmpty]);

  return (
    <Combobox
      {...props}
      mode="select"
      options={options}
      loading={runs === null && !failed}
      placeholder="Search sessions by title, project or id"
    />
  );
}

/** Suggests the folders sessions ran in, latest first; any path is allowed. */
export function FolderPicker(props: PickerProps) {
  const ops = useOps();
  const [folders, setFolders] = useState<string[] | null>(null);

  useEffect(() => {
    let live = true;
    ops
      .sessions()
      .then((runs) => live && setFolders([...new Set(runs.flatMap((r) => (r.cwd ? [r.cwd] : [])))]))
      .catch(() => live && setFolders([]));
    return () => {
      live = false;
    };
  }, [ops]);

  const options = useMemo<Option[]>(
    () => (folders ?? []).map((f) => ({ value: f, label: baseName(f), detail: shownPath(f) })),
    [folders],
  );
  return (
    <Combobox
      {...props}
      mode="free"
      options={options}
      loading={folders === null}
      placeholder="The project's folder"
    />
  );
}

/** Suggests test commands for a session (the agent's own first); any text is allowed. */
export function CommandPicker({ run, ...props }: PickerProps & { run: string }) {
  const ops = useOps();
  const [loaded, setLoaded] = useState<{ run: string; commands: TestsOutput["commands"] } | null>(null);
  const { value, onChange } = props;
  const available = ops.has("tests");
  const suggestions = loaded?.run === run ? loaded.commands : null;

  useEffect(() => {
    if (!available || !run) return;
    let live = true;
    ops
      .run("tests", { run })
      .then((out) => live && setLoaded({ run, commands: (out as unknown as TestsOutput).commands }))
      .catch(() => live && setLoaded({ run, commands: [] }));
    return () => {
      live = false;
    };
  }, [ops, run, available]);

  // Start from the best guess rather than an empty box, and replace that guess (never what
  // the user typed) when another session is picked.
  const guess = useRef("");
  useEffect(() => {
    if (!suggestions || (value && value !== guess.current)) return;
    guess.current = suggestions[0]?.command ?? "";
    if (guess.current !== value) onChange(guess.current);
    // Only when suggestions arrive; clearing the box later must stay possible.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loaded, run]);

  const options = useMemo<Option[]>(
    () => (suggestions ?? []).map((c) => ({ value: c.command, label: c.command, detail: c.source })),
    [suggestions],
  );
  return (
    <Combobox
      {...props}
      mode="free"
      options={options}
      loading={available && !!run && suggestions === null}
      placeholder="Test command, e.g. uv run pytest -x"
    />
  );
}
