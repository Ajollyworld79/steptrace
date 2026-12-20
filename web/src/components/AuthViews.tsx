import { useEffect, useState, type FormEvent } from "react";

import { ApiError, authStatus, logIn, logOut, setPassword, type AuthStatus } from "../api/client";

const MIN_PASSWORD = 8;

function message(err: unknown): string {
  return err instanceof ApiError ? err.message : "Could not reach the steptrace server.";
}

/** Shown to a browser that is not logged in. */
export function LoginView({ status, onLoggedIn }: { status: AuthStatus; onLoggedIn: () => void }) {
  const [user, setUser] = useState("");
  const [password, setPasswordValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    logIn(user, password)
      .then(onLoggedIn)
      .catch((err: unknown) => {
        setError(message(err));
        setBusy(false);
      });
  };

  return (
    <main className="login">
      <div className="card login-card">
        <h1 className="brand">steptrace</h1>
        {status.password_set ? (
          <form onSubmit={submit} aria-label="Log in">
            <div className="field">
              <label htmlFor="login-user">User name</label>
              <input
                id="login-user"
                autoComplete="username"
                value={user}
                onChange={(e) => setUser(e.target.value)}
                required
              />
            </div>
            <div className="field">
              <label htmlFor="login-password">Password</label>
              <input
                id="login-password"
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPasswordValue(e.target.value)}
                required
              />
            </div>
            {error && (
              <p role="alert" className="callout callout-bad">
                {error}
              </p>
            )}
            <button type="submit" className="btn btn-primary" disabled={busy}>
              Log in
            </button>
          </form>
        ) : (
          <p role="alert">
            This browser is not logged in yet. Open the link <code>steptrace ui</code> printed (it opens by itself when
            you start it); after that this address works on its own. To log in with a password instead, set one with{" "}
            <code>steptrace password</code>.
          </p>
        )}
      </div>
    </main>
  );
}

/** Sets or changes the login, and logs out. */
export function AccountView({ token }: { token: string | null }) {
  const [status, setStatus] = useState<AuthStatus | null>(null);
  const [user, setUser] = useState("");
  const [current, setCurrent] = useState("");
  const [password, setPasswordValue] = useState("");
  const [repeat, setRepeat] = useState("");
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    authStatus(token)
      .then((s) => {
        setStatus(s);
        setUser(s.user ?? "");
      })
      .catch((err: unknown) => setResult({ ok: false, text: message(err) }));
  }, [token]);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (password !== repeat) {
      setResult({ ok: false, text: "The two passwords differ." });
      return;
    }
    setBusy(true);
    setResult(null);
    setPassword(token, { user, password, ...(status?.password_set ? { current } : {}) })
      .then(() => {
        setStatus({ logged_in: true, password_set: true, user });
        setCurrent("");
        setPasswordValue("");
        setRepeat("");
        setResult({ ok: true, text: "Password saved. Every other browser has to log in again." });
      })
      .catch((err: unknown) => setResult({ ok: false, text: message(err) }))
      .finally(() => setBusy(false));
  };

  if (!status) return result ? <p className="callout callout-bad">{result.text}</p> : <p>Loading…</p>;
  return (
    <div className="card account">
      <p>
        {status.password_set ? (
          <>
            Logged in as <strong>{status.user}</strong>. Change the password here, or with{" "}
            <code>steptrace password</code>.
          </>
        ) : (
          <>
            No password yet: this browser got in through the link <code>steptrace ui</code> printed. Choose one to log in
            from other browsers, or to serve the UI to your network (<code>steptrace ui --host</code>).
          </>
        )}
      </p>
      <form onSubmit={submit} aria-label="Password" className="field-grid">
        <div className="field">
          <label htmlFor="account-user">User name</label>
          <input
            id="account-user"
            autoComplete="username"
            value={user}
            onChange={(e) => setUser(e.target.value)}
            required
          />
        </div>
        {status.password_set && (
          <div className="field">
            <label htmlFor="account-current">Current password</label>
            <input
              id="account-current"
              type="password"
              autoComplete="current-password"
              value={current}
              onChange={(e) => setCurrent(e.target.value)}
              required
            />
          </div>
        )}
        <div className="field">
          <label htmlFor="account-new">New password</label>
          <input
            id="account-new"
            type="password"
            autoComplete="new-password"
            minLength={MIN_PASSWORD}
            value={password}
            onChange={(e) => setPasswordValue(e.target.value)}
            required
          />
          <small>At least {MIN_PASSWORD} characters.</small>
        </div>
        <div className="field">
          <label htmlFor="account-repeat">Repeat it</label>
          <input
            id="account-repeat"
            type="password"
            autoComplete="new-password"
            value={repeat}
            onChange={(e) => setRepeat(e.target.value)}
            required
          />
        </div>
        <div className="form-actions field-wide">
          <button
            type="button"
            className="btn"
            onClick={() => {
              void logOut().finally(() => window.location.reload());
            }}
          >
            Log out
          </button>
          <button type="submit" className="btn btn-primary" disabled={busy}>
            {status.password_set ? "Change password" : "Set password"}
          </button>
        </div>
      </form>
      {result && (
        <p role={result.ok ? "status" : "alert"} className={`callout ${result.ok ? "callout-ok" : "callout-bad"}`}>
          {result.text}
        </p>
      )}
    </div>
  );
}
