import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { OperationInfo } from "./api/client";
import { App } from "./App";

const versionOp: OperationInfo = {
  name: "version",
  summary: "Show the steptrace version.",
  input_schema: { properties: {}, title: "VersionInput", type: "object" },
  output_schema: {},
  long_running: false,
};

// An operation the UI has no custom code for: it must still be fully usable.
const echoOp: OperationInfo = {
  name: "echo",
  summary: "Echo text.",
  input_schema: {
    type: "object",
    required: ["text"],
    properties: {
      text: { type: "string", description: "Text to echo." },
      times: { type: "integer", default: 1 },
      shout: { type: "boolean", default: false },
      suffix: { anyOf: [{ type: "string" }, { type: "null" }], default: null },
    },
  },
  output_schema: {},
  long_running: false,
};

function mockApi(results: Record<string, { status: number; body: unknown }>) {
  const fetchMock = vi.fn(async (path: string) => {
    const hit = path === "/api/ops" ? { status: 200, body: [versionOp, echoOp] } : results[path];
    if (!hit) throw new Error(`unexpected request ${path}`);
    return new Response(JSON.stringify(hit.body), { status: hit.status });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("App", () => {
  it("relies on the login cookie when opened without a token", async () => {
    const fetchMock = mockApi({});
    render(<App token={null} />);
    expect(await screen.findByRole("button", { name: "Run" })).toBeInTheDocument();
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.headers).not.toHaveProperty("Authorization");
  });

  it("shows the user guide, with working anchors for its own links", async () => {
    mockApi({});
    render(<App token={null} />);
    await userEvent.click(await screen.findByRole("button", { name: "Guide" }));
    expect(await screen.findByRole("heading", { name: "steptrace user guide" })).toBeInTheDocument();
    expect(document.getElementById("the-web-ui-and-logging-in")).not.toBeNull();
    const link = screen.getAllByRole("link").find((a) => a.getAttribute("href")?.startsWith("#"));
    expect(document.getElementById(link!.getAttribute("href")!.slice(1))).not.toBeNull();
  });

  it("explains how to get in when no password is set", async () => {
    const auth = { logged_in: false, password_set: false, user: null };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (path: string) =>
        path === "/api/auth"
          ? new Response(JSON.stringify(auth), { status: 200 })
          : new Response(JSON.stringify({ detail: "missing or invalid token" }), { status: 401 }),
      ),
    );
    render(<App token={null} />);
    expect(await screen.findByText(/not logged in yet/)).toBeInTheDocument();
    expect(screen.queryByRole("form", { name: "Log in" })).not.toBeInTheDocument();
  });

  it("logs in with the password, then loads the app", async () => {
    let loggedIn = false;
    const fetchMock = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/auth") {
        return new Response(JSON.stringify({ logged_in: loggedIn, password_set: true, user: null }));
      }
      if (path === "/api/login") {
        const body = JSON.parse(String(init?.body)) as { user: string; password: string };
        loggedIn = body.user === "ann" && body.password === "correct horse";
        return new Response(loggedIn ? null : JSON.stringify({ detail: "Wrong user name or password." }), {
          status: loggedIn ? 204 : 401,
        });
      }
      if (path === "/api/ops" && loggedIn) return new Response(JSON.stringify([versionOp, echoOp]));
      return new Response(JSON.stringify({ detail: "missing or invalid token" }), { status: 401 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<App token={null} />);

    await userEvent.type(await screen.findByLabelText("User name"), "ann");
    await userEvent.type(screen.getByLabelText("Password"), "guess");
    await userEvent.click(screen.getByRole("button", { name: "Log in" }));
    expect(await screen.findByText("Wrong user name or password.")).toBeInTheDocument();

    await userEvent.clear(screen.getByLabelText("Password"));
    await userEvent.type(screen.getByLabelText("Password"), "correct horse");
    await userEvent.click(screen.getByRole("button", { name: "Log in" }));
    expect(await screen.findByRole("button", { name: "Run" })).toBeInTheDocument();
  });

  it("sets a password from the account page", async () => {
    const sent: unknown[] = [];
    const replies: Record<string, unknown> = {
      "/api/ops": [echoOp],
      "/api/auth": { logged_in: true, password_set: false, user: null },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (path: string, init?: RequestInit) => {
        if (path === "/api/password") {
          sent.push(JSON.parse(String(init?.body)));
          return new Response(null, { status: 204 });
        }
        return new Response(JSON.stringify(replies[path]));
      }),
    );
    render(<App token={null} />);
    await userEvent.click(await screen.findByRole("button", { name: "Account" }));

    await userEvent.type(await screen.findByLabelText("User name"), "ann");
    await userEvent.type(screen.getByLabelText("New password"), "correct horse");
    await userEvent.type(screen.getByLabelText("Repeat it"), "correct horsf");
    await userEvent.click(screen.getByRole("button", { name: "Set password" }));
    expect(await screen.findByText("The two passwords differ.")).toBeInTheDocument();
    expect(sent).toEqual([]);

    await userEvent.clear(screen.getByLabelText("Repeat it"));
    await userEvent.type(screen.getByLabelText("Repeat it"), "correct horse");
    await userEvent.click(screen.getByRole("button", { name: "Set password" }));
    expect(await screen.findByText(/Password saved/)).toBeInTheDocument();
    expect(sent).toEqual([{ user: "ann", password: "correct horse" }]);
  });

  it("shows the version at the foot of the sidebar, not as a page", async () => {
    const fetchMock = mockApi({
      "/api/ops/version": {
        status: 200,
        body: { name: "steptrace", version: "0.1.0", python: "3.14.11" },
      },
    });
    render(<App token="tok" />);

    expect(await screen.findByText("steptrace 0.1.0")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "version" })).not.toBeInTheDocument();
    const [, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer tok");
  });

  it("renders a form for an operation it has no custom code for and sends typed input", async () => {
    const fetchMock = mockApi({
      "/api/ops/echo": { status: 200, body: { result: "HI HI" } },
    });
    render(<App token="tok" />);

    await userEvent.click(await screen.findByRole("button", { name: "echo" }));
    await userEvent.type(screen.getByLabelText(/^Text/), "hi");
    const times = screen.getByLabelText("Times");
    await userEvent.clear(times);
    await userEvent.type(times, "2");
    await userEvent.click(screen.getByLabelText("Shout"));
    await userEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(await screen.findByText("HI HI")).toBeInTheDocument();
    const [path, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(path).toBe("/api/ops/echo");
    expect(JSON.parse(init.body as string)).toEqual({ text: "hi", times: 2, shout: true });
  });

  it("shows server errors", async () => {
    mockApi({
      "/api/ops/echo": { status: 400, body: { detail: "something broke" } },
    });
    render(<App token="tok" />);

    await userEvent.type(await screen.findByLabelText(/text/i), "hi");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("something broke");
  });
});
