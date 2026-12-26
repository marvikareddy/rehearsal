"use client";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { count, ms } from "@/lib/format";
import type { Environment, Hazard, Prediction } from "@/lib/types";

const EXAMPLES: [string, string][] = [
  ["Add a UUID column", "ALTER TABLE orders\n  ADD COLUMN public_id uuid NOT NULL DEFAULT gen_random_uuid();"],
  ["Rename a column", "ALTER TABLE orders RENAME COLUMN total_cents TO amount_cents;"],
  ["Fill and require a column", "UPDATE orders SET status = 'paid';\nALTER TABLE orders ALTER COLUMN status SET NOT NULL;"],
];

export default function New() {
  const router = useRouter();
  const [environments, setEnvironments] = useState<Environment[]>();
  const [envId, setEnvId] = useState(0);
  const [workloadId, setWorkloadId] = useState(0);
  const [title, setTitle] = useState("");
  const [sql, setSql] = useState("");
  const [transaction, setTransaction] = useState(true);
  const [limit, setLimit] = useState(500);
  const [estimate, setEstimate] = useState<{ hazards: Hazard[]; prediction: Prediction | null }>();
  const [sqlError, setSqlError] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const env = environments?.find((e) => e.id === envId);

  useEffect(() => {
    api<Environment[]>("/environments").then((list) => {
      setEnvironments(list);
      setEnvId(list[0]?.id ?? 0);
      setWorkloadId(list[0]?.workloads[0]?.id ?? 0);
    }, (e) => setError(e.message));
  }, []);

  useEffect(() => {
    if (!envId || !sql.trim()) { setEstimate(undefined); setSqlError(""); return; }
    let current = true; // ignore answers that arrive after a newer edit
    const timer = setTimeout(() => {
      api<{ hazards: Hazard[]; prediction: Prediction | null }>("/analyse", { environment_id: envId, sql, transaction })
        .then((r) => { if (current) { setEstimate(r); setSqlError(""); } }, (e) => { if (current) { setEstimate(undefined); setSqlError(e.message); } });
    }, 400);
    return () => { current = false; clearTimeout(timer); };
  }, [envId, sql, transaction]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const made = await api<{ id: number }>("/rehearsals", {
        environment_id: envId, workload_id: workloadId, title: title.trim() || sql.trim().split("\n")[0]!.slice(0, 80),
        sql, transaction, config: { max_block_ms: limit },
      });
      router.push(`/rehearsals/${made.id}`);
    } catch (err) { setError((err as Error).message); setBusy(false); }
  }

  if (environments?.length === 0) return <div className="panel stack"><h1>No databases yet</h1><p>Run <code>rehearsal seed</code> for a demo database, or <code>rehearsal import</code> to copy your own.</p></div>;

  return (
    <form className="stack" onSubmit={submit}>
      <h1>Rehearse a migration</h1>
      <div className="grid2">
        <label>Database copy
          <select value={envId} onChange={(e) => { const id = Number(e.target.value); setEnvId(id); setWorkloadId(environments?.find((x) => x.id === id)?.workloads[0]?.id ?? 0); }}>
            {environments?.map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}
          </select>
        </label>
        <label>Traffic to replay
          <select value={workloadId} onChange={(e) => setWorkloadId(Number(e.target.value))}>
            {env?.workloads.map((w) => <option key={w.id} value={w.id}>{w.name} ({Math.round(w.stats.per_second)} queries/s)</option>)}
          </select>
        </label>
      </div>
      <label>Migration SQL<textarea value={sql} onChange={(e) => setSql(e.target.value)} spellCheck={false} required placeholder="ALTER TABLE …" /></label>
      <div className="row small"><span className="muted">Try an example:</span>
        {EXAMPLES.map(([name, text]) => <button key={name} type="button" className="link" onClick={() => { setSql(text); setTitle(name); }}>{name}</button>)}
      </div>
      <div aria-live="polite">
        {sqlError && <p className="error">{sqlError}</p>}
        {estimate && (
          <div className="callout neutral">
            <h3>{estimate.hazards.length ? "What the SQL suggests" : "No known hazard in the SQL"}</h3>
            {estimate.hazards.map((h, i) => <p key={i}>{h.message}{h.table && h.rows > 0 && <span className="muted"> {h.table} has about {count(h.rows)} rows.</span>}</p>)}
            {estimate.prediction && <p>Estimated lock: <b>{ms(estimate.prediction.ms)}</b> <span className="muted">(likely {ms(estimate.prediction.low_ms)} to {ms(estimate.prediction.high_ms)}{estimate.prediction.extrapolated && "; outside the sizes it was trained on"})</span></p>}
            <p className="small muted">This is a guess from the text. The rehearsal measures it.</p>
          </div>
        )}
      </div>
      <div className="grid2">
        <label>Name<input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={200} placeholder="Optional" /></label>
        <label>Longest acceptable block (ms)<input type="number" min={10} max={60000} value={limit} onChange={(e) => setLimit(Number(e.target.value))} required /></label>
      </div>
      <label className="check"><input type="checkbox" checked={transaction} onChange={(e) => setTransaction(e.target.checked)} />Run in one transaction, as most migration tools do</label>
      {error && <p className="error" role="alert">{error}</p>}
      <div><button className="primary" disabled={busy || !workloadId || !!sqlError || !sql.trim()}>{busy ? "Starting…" : "Start rehearsal"}</button></div>
    </form>
  );
}
