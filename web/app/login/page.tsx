"use client";
import { useState } from "react";
import { api } from "@/lib/api";

export default function Login() {
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    setBusy(true);
    setError("");
    try {
      await api(`/auth/${creating ? "register" : "login"}`, { email: form.get("email"), password: form.get("password") });
      const next = new URLSearchParams(window.location.search).get("next");
      // Only local paths: "//host" would leave the site.
      window.location.assign(next && /^\/(?![/\\])/.test(next) ? next : "/");
    } catch (err) {
      setError((err as Error).message);
      setBusy(false);
    }
  }

  return (
    <div className="grid2" style={{ gap: 56, alignItems: "start", paddingTop: 24 }}>
      <div className="stack">
        <h1>Find out what a migration does to live traffic, before it does it.</h1>
        <p className="muted">Rehearsal replays your captured queries against a copy of your database while the migration runs. You see which queries were blocked and for how long, then get a safer plan that has been tested the same way.</p>
      </div>
      <form className="panel stack" onSubmit={submit}>
        <h2>{creating ? "Create an account" : "Sign in"}</h2>
        <label>Email<input name="email" type="email" autoComplete="email" required /></label>
        <label>Password<input name="password" type="password" minLength={10} autoComplete={creating ? "new-password" : "current-password"} required /></label>
        {creating && <p className="small muted">At least 10 characters. New accounts can view results. An admin can let you run rehearsals.</p>}
        {error && <p className="error" role="alert">{error}</p>}
        <div className="row between">
          <button className="primary" disabled={busy}>{creating ? "Create account" : "Sign in"}</button>
          <button type="button" className="link" onClick={() => { setCreating(!creating); setError(""); }}>{creating ? "I have an account" : "Create an account"}</button>
        </div>
      </form>
    </div>
  );
}
