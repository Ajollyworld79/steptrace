import type { components } from "../api/schema";
import { useOps } from "../context";
import { shownPath } from "../paths";

type DemoOutput = components["schemas"]["DemoOutput"];

export function DemoView({ out }: { out: DemoOutput }) {
  const ops = useOps();
  return (
    <section aria-label="Demo" className="card demo">
      <p className="callout callout-ok">
        <strong>Demo ready:</strong> a {out.steps}-step Claude Code session in{" "}
        <code className="selectable">{shownPath(out.repo)}</code>
      </p>
      <p>
        The user asked the agent to stop float drift in an invoicing tool. The agent said the tests pass. They
        don&apos;t. Open the timeline and press <strong>Bisect</strong>: the test command is already suggested.
      </p>
      <div className="form-actions">
        <button
          type="button"
          className="btn"
          onClick={() => ops.navigate("bisect", { run: "demo", test: out.test })}
        >
          Bisect straight away
        </button>
        <button type="button" className="btn btn-primary" onClick={() => ops.navigate("show", { run: "demo" })}>
          Open the timeline
        </button>
      </div>
    </section>
  );
}
