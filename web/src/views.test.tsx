import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";

import type { JsonObject, OperationInfo } from "./api/client";
import type { components } from "./api/schema";
import { App } from "./App";
import { fieldsFromSchema } from "./components/OperationForm";
import { CommandPicker } from "./components/Pickers";
import { SkillView } from "./components/SkillView";
import { OpsContext, type OpsContextValue } from "./context";

type Schemas = components["schemas"];

const runId = "claude-code:1111";

const lsOp: OperationInfo = {
  name: "ls",
  summary: "List sessions.",
  input_schema: {
    $defs: { Agent: { enum: ["claude-code", "codex"], type: "string" } },
    properties: {
      agent: { anyOf: [{ $ref: "#/$defs/Agent" }, { type: "null" }], default: null },
      limit: { type: "integer", default: 20 },
    },
    type: "object",
  },
  output_schema: {},
  long_running: false,
};

const showOp: OperationInfo = {
  name: "show",
  summary: "Show a session.",
  input_schema: {
    properties: { run: { type: "string", default: "latest" }, edits_only: { type: "boolean", default: false } },
    type: "object",
  },
  output_schema: {},
  long_running: false,
};

const stepOp: OperationInfo = {
  name: "step",
  summary: "One step.",
  input_schema: {
    properties: { run: { type: "string" }, index: { type: "integer" } },
    required: ["run", "index"],
    type: "object",
  },
  output_schema: {},
  long_running: false,
};

function step(index: number, overrides: Partial<Schemas["Step"]> = {}): Schemas["Step"] {
  return {
    index,
    kind: "assistant",
    summary: `message ${index}`,
    side_effects: "none",
    effects: [],
    sidechain: false,
    sources: [],
    timestamp: "2026-12-01T09:00:00Z",
    ...overrides,
  };
}

const run: Schemas["Run"] = {
  id: runId,
  agent: "claude-code",
  session_id: "1111",
  source_path: "/x.jsonl",
  size_bytes: 10,
  title: "Parser fix",
  steps: [
    step(0, { kind: "user", summary: "Fix the parser" }),
    step(1, { kind: "reasoning", summary: "thinking hard" }),
    step(2, {
      kind: "tool",
      tool: "Edit",
      summary: "/tmp/demo/parser.py",
      side_effects: "files",
      status: "ok",
      effects: [
        { path: "/tmp/demo/parser.py", op: "update", added: 2, removed: 1, before_known: true, after_known: true },
      ],
    }),
    step(3, { kind: "tool", tool: "Bash", summary: "pytest", side_effects: "opaque" }),
    ...Array.from({ length: 2496 }, (_, i) => step(i + 4)),
  ],
  counts: { steps: 2500, tool_calls: 2, file_changes: 1, files_touched: 1, opaque_steps: 1, errors: 0 },
  diagnostics: {
    adapter_spec: "claude_code",
    version_tested: true,
    unknown_entry_types: { "brand-new-type": 1 },
    unknown_fields: {},
    missing_fields: {},
    unparsable_lines: 0,
    abandoned_entries: 0,
    warnings: [],
  },
};

const detail: Schemas["StepDetail"] = {
  step: run.steps[2]!,
  input: { file_path: "/tmp/demo/parser.py" },
  result: "Edited",
  diffs: [{ path: "/tmp/demo/parser.py", op: "update", diff: "--- a\n+++ b\n@@ -1 +1 @@\n-b\n+c" }],
  raw: [],
};

const bisectResult = {
  run_id: runId,
  test: "pytest",
  setup: null,
  repo: "/r",
  base_commit: "abc",
  workdir: "/home/.steptrace/bisect/1111",
  result: "found",
  first_bad_step: 2,
  last_good_step: null,
  candidates: [],
  transitions: [],
  probes: [
    { state: 0, step: null, verdict: "pass", outcomes: ["pass"], flaky: false, seconds: 1, cached: false, output: "" },
    { state: 1, step: 2, verdict: "fail", outcomes: ["fail"], flaky: false, seconds: 1, cached: true, output: "" },
  ],
  context: [{ index: 0, kind: "user", text: "Fix the parser" }],
  warnings: ["1 opaque step(s) ran in between (#3)"],
  report: "# Step #2 broke the test\n",
  culprit: detail,
};

function mockApi(): Mock {
  const fetchMock = vi.fn(async (path: string, init?: RequestInit) => {
    const body = init?.body ? JSON.parse(init.body as string) : null;
    const respond = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
    if (path === "/api/ops") return respond([lsOp, showOp, stepOp]);
    if (path === "/api/ops/ls") {
      return respond({
        total: 1,
        runs: [{ id: runId, agent: "claude-code", session_id: "1111", source_path: "/x", size_bytes: 2048, title: "Parser fix", cwd: "/tmp/demo" }],
      });
    }
    if (path === "/api/ops/show") return respond(run);
    if (path === "/api/ops/step" && body?.index === 2) return respond(detail);
    if (path === "/api/ops/verify") {
      if (body?.repo !== "/moved/proj") {
        return new Response(JSON.stringify({ detail: "Could not find the git repository" }), { status: 400 });
      }
      return respond({
        run_id: runId,
        repo: "/moved/proj",
        located_by: "given with --repo",
        base_commit: "abc1234567",
        base_note: "last commit on main",
        summary: { checks: 2, failed_checks: 1, files: 1, unknown_files: 0, steps: { mismatch: 1, opaque: 1 } },
        checks: [],
        steps: [
          { index: 2, status: "mismatch", reasons: ["parser.py: hunk does not match"] },
          { index: 3, status: "opaque", reasons: [] },
        ],
        outside_repo: [],
      });
    }
    if (path === "/api/jobs/bisect") return respond({ id: "job1" });
    if (path === "/api/jobs/job1/events") {
      const sse = (event: string, data: unknown) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
      const body = [
        sse("progress", { message: "Rebuilding files from the log", data: null }),
        ": keep-alive\n\n",
        sse("progress", { message: "base commit: pass", data: { step: null, verdict: "pass", phase: "tested" } }),
        sse("progress", { message: "Testing state after step #3", data: { step: 3, phase: "testing" } }),
        sse("progress", { message: "step #3: fail", data: { step: 3, verdict: "fail", phase: "tested" } }),
        sse("result", bisectResult),
      ].join("");
      // Split mid-event to exercise buffering across chunks.
      const cut = body.length - 40;
      const stream = new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(body.slice(0, cut)));
          controller.enqueue(new TextEncoder().encode(body.slice(cut)));
          controller.close();
        },
      });
      return new Response(stream, { status: 200 });
    }
    if (path === "/api/ops/checkout") {
      return respond({
        dir: "/home/.steptrace/checkouts/1111-2",
        repo: "/moved/proj",
        base_commit: "abc1234567",
        at: body?.at,
        written: ["parser.py"],
        deleted: [],
        unknown: [],
        outside_repo: [],
        attention: [{ index: 2, status: "mismatch", reasons: [] }],
        opaque_steps: 1,
      });
    }
    throw new Error(`unexpected ${path} ${JSON.stringify(body)}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

beforeEach(() => {
  // jsdom has no layout; give the timeline's scroll box a browser-like size so the
  // virtualizer renders a window of rows.
  // virtual-core measures the scroll box with clientWidth/clientHeight.
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(900);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("session views", () => {
  it("renders enum inputs from $defs as a select", () => {
    const [agent] = fieldsFromSchema(lsOp.input_schema);
    expect(agent).toMatchObject({ kind: "enum", options: ["claude-code", "codex"], required: false });
  });

  it("opens a session from the list and runs show with its id", async () => {
    const fetchMock = mockApi();
    render(<App token="tok" />);

    await userEvent.selectOptions(await screen.findByRole("combobox"), "claude-code");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const lsInit = fetchMock.mock.calls.at(-1)![1] as RequestInit;
    expect(JSON.parse(lsInit.body as string)).toEqual({ agent: "claude-code", limit: 20 });

    await userEvent.click(await screen.findByRole("button", { name: "Open Parser fix" }));

    expect(await screen.findByRole("heading", { name: "Parser fix" })).toBeInTheDocument();
    const [showPath, showInit] = fetchMock.mock.calls.at(-1)! as [string, RequestInit];
    expect(showPath).toBe("/api/ops/show");
    expect(JSON.parse(showInit.body as string)).toEqual({ run: runId, edits_only: false });
    expect(screen.getByLabelText("Diagnostics")).toHaveTextContent("brand-new-type");
  });

  it("picks a session and a suggested test command instead of typing them", async () => {
    const bisectOp: OperationInfo = {
      name: "bisect",
      summary: "Bisect.",
      input_schema: {
        type: "object",
        required: ["test"],
        properties: {
          run: { type: "string", default: "latest", ui_choices: "runs" },
          test: { type: "string", ui_choices: "tests" },
        },
      },
      output_schema: {},
      long_running: false,
    };
    const testsOp: OperationInfo = { ...bisectOp, name: "tests", summary: "Suggest.", input_schema: {} };
    const sessions = [
      { id: "codex:2222", agent: "codex", session_id: "2222", source_path: "/y", size_bytes: 1, title: "Feature work" },
      { id: runId, agent: "claude-code", session_id: "1111", source_path: "/x", size_bytes: 1, title: "Parser fix", cwd: "/tmp/demo" },
    ];
    const fetchMock = vi.fn(async (path: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(init.body as string) : null;
      const respond = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
      if (path === "/api/ops") return respond([bisectOp, testsOp]);
      if (path === "/api/ops/ls") return respond({ total: 2, runs: sessions });
      if (path === "/api/ops/tests") {
        return respond({
          run_id: body.run,
          cwd: "/tmp/demo",
          commands: [
            { command: "uv run pytest -x", source: "the agent ran it 3 times (last at #9)" },
            { command: "npm test", source: "package.json" },
          ],
        });
      }
      if (path === "/api/ops/bisect") return respond(bisectResult);
      throw new Error(`unexpected ${path}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<App token="tok" />);

    const session = await screen.findByRole("combobox", { name: "Run" });
    await userEvent.click(session);
    await userEvent.type(session, "parser");
    const listbox = screen.getByRole("listbox");
    expect(within(listbox).getAllByRole("option")).toHaveLength(1); // the search narrowed the list
    await userEvent.click(within(listbox).getByRole("option", { name: /Parser fix/ }));
    expect(session).toHaveValue("Parser fix");

    // The agent's own test command is filled in; the others are a click away.
    const test = screen.getByRole("combobox", { name: /^Test/ });
    expect(test).toHaveValue("uv run pytest -x");
    await userEvent.click(test);
    expect(screen.getByRole("option", { name: /package\.json/ })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(await screen.findByLabelText("Bisect result")).toHaveTextContent("First bad step: #2");
    const [path, init] = fetchMock.mock.calls.at(-1)! as [string, RequestInit];
    expect(path).toBe("/api/ops/bisect");
    expect(JSON.parse(init.body as string)).toEqual({ run: runId, test: "uv run pytest -x" });
    const asked = fetchMock.mock.calls.filter(([p]) => p === "/api/ops/tests").map(([, i]) => JSON.parse(i!.body as string));
    expect(asked.at(-1)).toEqual({ run: runId });
  });

  it("shows the skill at once and saves it, asking before it overwrites changes", async () => {
    const place = (target: string, agents: string, status: string) => ({ target, agents, status, path: `/h/${target}` });
    const output = (first: string) => ({
      text: "# steptrace skill",
      places: [place("claude-code", "Claude Code", first), place("other-agents", "Codex", "edited")],
      message: null,
    });
    const run = vi.fn(async (_: string, input: JsonObject) =>
      output(input.save_for === "claude-code" ? "current" : "old"),
    );
    const ops = { run, has: () => true } as unknown as OpsContextValue;
    render(
      <OpsContext.Provider value={ops}>
        <SkillView />
      </OpsContext.Provider>,
    );
    expect(await screen.findByText("# steptrace skill")).toBeInTheDocument();
    expect(screen.getByText("Older version")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Update for Claude Code" }));
    expect(run).toHaveBeenLastCalledWith("skill", { save_for: "claude-code", replace: false });
    expect(await screen.findByText("Up to date")).toBeInTheDocument();

    const replace = screen.getByRole("button", { name: "Replace for Codex" });
    await userEvent.click(replace);
    expect(run).toHaveBeenCalledTimes(2);
    expect(replace).toHaveTextContent("Overwrite my changes");
    await userEvent.click(replace);
    expect(run).toHaveBeenLastCalledWith("skill", { save_for: "other-agents", replace: true });
  });

  it("ignores a result that arrives after its page was left", async () => {
    const api = mockApi();
    let finish!: (response: Response) => void;
    const list = new Promise<Response>((resolve) => {
      finish = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn((path: string, init?: RequestInit) =>
        path === "/api/ops/ls" ? list : api(path, init),
      ),
    );
    render(<App token="tok" />);
    await userEvent.click(await screen.findByRole("button", { name: "Timeline" }));
    // The session list the landing page asked for; the timeline cannot render it.
    await act(async () => finish(new Response(JSON.stringify({ total: 0, runs: [] }), { status: 200 })));
    expect(screen.getByRole("heading", { name: "Timeline" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
  });

  it("replaces a suggested test command, but not a typed one, when the session changes", async () => {
    const run = vi.fn(async (_: string, input: JsonObject) => ({
      commands: input.run === "none" ? [] : [{ command: `test ${String(input.run)}`, source: "" }],
    }));
    const ops = { run, has: () => true } as unknown as OpsContextValue;
    function Picker({ session }: { session: string }) {
      const [value, setValue] = useState("");
      return (
        <OpsContext.Provider value={ops}>
          <CommandPicker id="t" value={value} onChange={setValue} run={session} />
        </OpsContext.Provider>
      );
    }
    const { rerender } = render(<Picker session="a" />);
    const box = screen.getByRole("combobox");
    await waitFor(() => expect(box).toHaveValue("test a"));
    rerender(<Picker session="b" />);
    await waitFor(() => expect(box).toHaveValue("test b"));
    rerender(<Picker session="none" />);
    await waitFor(() => expect(box).toHaveValue(""));
    await userEvent.type(box, "mine");
    rerender(<Picker session="a" />);
    await waitFor(() => expect(run).toHaveBeenLastCalledWith("tests", { run: "a" }));
    await act(async () => {});
    expect(box).toHaveValue("mine");
  });

  it("virtualizes a long timeline, filters it and loads step details", async () => {
    mockApi();
    render(<App token="tok" />);
    await userEvent.click(await screen.findByRole("button", { name: "Timeline" }));
    await userEvent.click(screen.getByRole("button", { name: "Run" }));

    const list = await screen.findByRole("list", { name: "Steps" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows.length).toBeLessThan(100); // 2,499 visible steps, only a window rendered
    expect(list).not.toHaveTextContent("thinking hard"); // reasoning hidden by default

    await userEvent.type(screen.getByLabelText("Filter steps"), "parser.py");
    const [editRow] = within(list).getAllByRole("listitem");
    expect(within(list).getAllByRole("listitem")).toHaveLength(1);
    expect(editRow).toHaveTextContent("+2/-1");

    await userEvent.click(editRow!);
    const panel = await screen.findByRole("article", { name: "Step 2" });
    expect(panel).toHaveTextContent("Edited");
    expect(within(panel).getByText("+c")).toHaveClass("add");
  });

  it("verifies files, marks steps and restores a checkout", async () => {
    const fetchMock = mockApi();
    render(<App token="tok" />);
    await userEvent.click(await screen.findByRole("button", { name: "Timeline" }));
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const list = await screen.findByRole("list", { name: "Steps" });

    await userEvent.click(screen.getByRole("button", { name: "Verify files" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not find the git repository");

    await userEvent.type(screen.getByLabelText("Repository path"), "/moved/proj");
    await userEvent.click(screen.getByRole("button", { name: "Verify files" }));
    expect(await screen.findByLabelText("Verification")).toHaveTextContent("1 of 2 checks failed");
    const editRow = within(list).getAllByRole("listitem").find((r) => r.textContent?.includes("Edit"))!;
    expect(editRow).toHaveClass("fid-mismatch");
    expect(editRow).toHaveAttribute("title", expect.stringContaining("hunk does not match"));

    await userEvent.click(editRow);
    await userEvent.click(await screen.findByRole("button", { name: "Restore files to after step 2" }));
    expect(await screen.findByLabelText("Checkout")).toHaveTextContent("/home/.steptrace/checkouts/1111-2");
    const [, init] = fetchMock.mock.calls.at(-1)! as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ run: runId, at: 2, repo: "/moved/proj" });
  });

  it("bisects from the timeline, colouring tested steps live and marking the culprit", async () => {
    const fetchMock = mockApi();
    render(<App token="tok" />);
    await userEvent.click(await screen.findByRole("button", { name: "Timeline" }));
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const list = await screen.findByRole("list", { name: "Steps" });

    await userEvent.type(screen.getByLabelText("Test command"), "pytest");
    await userEvent.click(screen.getByRole("button", { name: "Bisect" }));

    const result = await screen.findByLabelText("Bisect result");
    expect(result).toHaveTextContent("First bad step: #2 (last good: base)");
    expect(result).toHaveTextContent("1 opaque step(s) ran in between");
    expect(result).toHaveTextContent("Fix the parser");
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", Object.assign(Object.create(navigator), { clipboard: { writeText } }));
    await userEvent.click(within(result).getByText("Report for an issue or your agent"));
    await userEvent.click(within(result).getByRole("button", { name: "Copy as Markdown" }));
    expect(await within(result).findByText("Copied")).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith("# Step #2 broke the test\n");
    const rows = within(list).getAllByRole("listitem");
    expect(rows.find((r) => r.textContent?.includes("Edit"))).toHaveClass("bisect-culprit");
    expect(rows.find((r) => r.textContent?.includes("Bash"))).toHaveClass("bisect-fail");
    const start = fetchMock.mock.calls.find(([p]) => p === "/api/jobs/bisect")!;
    expect(JSON.parse((start[1] as RequestInit).body as string)).toEqual({ run: runId, test: "pytest" });
  });

  it("edits-only keeps file changes and opaque steps", async () => {
    mockApi();
    render(<App token="tok" />);
    await userEvent.click(await screen.findByRole("button", { name: "Timeline" }));
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const list = await screen.findByRole("list", { name: "Steps" });

    await userEvent.click(screen.getByRole("checkbox", { name: "edits only" }));

    const rows = within(list).getAllByRole("listitem");
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringContaining("Edit"),
      expect.stringContaining("opaque"),
    ]);
  });
});
