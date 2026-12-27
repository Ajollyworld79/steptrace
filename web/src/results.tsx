import type { ReactNode } from "react";

import type { JsonObject } from "./api/client";
import type { components } from "./api/schema";
import { BisectView } from "./components/BisectView";
import { DemoView } from "./components/DemoView";
import { FoldersView } from "./components/FoldersView";
import { HistoryView } from "./components/HistoryView";
import { RunList } from "./components/RunList";
import { CheckoutView, DoctorView, VerifyView } from "./components/StateViews";
import { StepDetailView } from "./components/StepDetailView";
import { TestsView } from "./components/TestsView";
import { Timeline } from "./components/Timeline";
import { WhyView } from "./components/WhyView";

type Schemas = components["schemas"];

/** Custom result views per operation; anything else falls back to a field table. */
const renderers: Record<string, (out: JsonObject) => ReactNode> = {
  ls: (out) => <RunList output={out as unknown as Schemas["LsOutput"]} />,
  show: (out) => <Timeline run={out as unknown as Schemas["Run"]} />,
  step: (out) => (
    <div className="card">
      <StepDetailView detail={out as unknown as Schemas["StepDetail"]} />
    </div>
  ),
  tests: (out) => <TestsView out={out as unknown as Schemas["TestsOutput"]} />,
  verify: (out) => <VerifyView out={out as unknown as Schemas["VerifyOutput"]} />,
  checkout: (out) => <CheckoutView out={out as unknown as Schemas["CheckoutOutput"]} />,
  doctor: (out) => <DoctorView out={out as unknown as Schemas["DoctorOutput"]} />,
  why: (out) => <WhyView out={out as unknown as Schemas["WhyOutput"]} />,
  bisect: (out) => <BisectView out={out as unknown as Schemas["BisectOutput"]} />,
  history: (out) => <HistoryView out={out as unknown as Schemas["HistoryOutput"]} />,
  demo: (out) => <DemoView out={out as unknown as Schemas["DemoOutput"]} />,
  folders: (out) => <FoldersView out={out as unknown as Schemas["FoldersOutput"]} />,
};

export function Result({ operation, output }: { operation: string; output: JsonObject }) {
  const render = renderers[operation];
  if (render) return <>{render(output)}</>;
  return (
    <div className="card table-card">
      <table className="data-table">
        <tbody>
          {Object.entries(output).map(([key, value]) => (
            <tr key={key}>
              <th scope="row">{key}</th>
              <td>{typeof value === "string" ? value : JSON.stringify(value)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
