"use client";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { ImpactChart } from "@/components/ImpactChart";
import { PlanSteps } from "@/components/PlanSteps";
import { VerdictLabel } from "@/components/Verdict";
import { api, liveUrl } from "@/lib/api";
import { block, count, ms } from "@/lib/format";
import type { Metrics, Proposal, Rehearsal, Series } from "@/lib/types";

const PHASES: Record<string, string> = {
  queued: "Waiting for a worker", cloning: "Copying the database", "starting traffic": "Connecting the replayed sessions",
  baseline: "Measuring normal traffic", migrating: "Running the migration", observing: "Watching traffic afterwards",
};
const STATES: Record<Proposal["state"], string> = {
  checking: "Being checked", rejected_policy: "Rejected by the safety policy", not_equivalent: "Rejected: different result",
  unsafe: "Rejected: not safe under traffic", verified: "Verified", approved: "Approved", declined: "Declined",
};

export default function Page() {
  const id = Number(useParams<{ id: string }>().id);
  const [data, setData] = useState<Rehearsal>();
  const [error, setError] = useState("");
  const live = useLive(id, data?.status === "queued" || data?.status === "running");
  const searching = data?.job?.kind === "improve" && ["ready", "leased"].includes(data.job.state);
  const active = data?.status === "queued" || data?.status === "running" || searching;

  const load = useCallback(() => api<Rehearsal>(`/rehearsals/${id}`).then((r) => { setData(r); setError(""); }, (e) => setError(e.message)), [id]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(load, 1500);
    return () => clearInterval(timer);
  }, [active, load]);

  async function act(path: string, body: unknown) {
    try { await api(path, body); await load(); } catch (e) { setError((e as Error).message); }
  }

  if (!data) return error ? <p className="error" role="alert">{error}</p> : <p className="muted">Loading…</p>;
  const m = data.metrics;
  const winner = data.proposals.find((p) => ["verified", "approved", "declined"].includes(p.state));
  const rejected = data.proposals.filter((p) => p !== winner);

  return (
    <>
      <div className="stack">
        <div className="stack" style={{ gap: 4 }}>
          <h1>{data.title}</h1>
          <p className="muted">{data.environment}, replaying {data.workload} ({Math.round(data.workload_stats.per_second)} queries/s over {data.workload_stats.sessions} connections)</p>
        </div>
        {error && <p className="error" role="alert">{error}</p>}
        {data.status === "error" && <div className="callout failed"><h2>The rehearsal could not finish</h2><p>{data.error}</p></div>}
        {(data.status === "queued" || data.status === "running") && (
          <div className="callout neutral" aria-live="polite"><h2>{PHASES[data.phase] ?? data.phase}</h2><p className="muted">This usually takes under a minute. You can leave this page.</p></div>
        )}
        {data.verdict && m && (
          <div className={`callout ${data.verdict}`}>
            <VerdictLabel verdict={data.verdict} />
            {m.reasons.length ? m.reasons.map((r) => <p key={r}>{r}</p>) : <p>No query was blocked past your limit and nothing stopped working, for this traffic and data size.</p>}
          </div>
        )}
      </div>

      {(m || live.length > 1) && (
        <section className="section">
          <h2>{winner?.metrics ? "Before and after" : "Effect on traffic"}</h2>
          {m && winner?.metrics ? <Comparison original={m} safer={winner.metrics} />
            : <div className="panel"><ImpactChart latency={m?.latency_series ?? live} blocked={m?.blocked_series} window={m?.migration_window_ms} /></div>}
        </section>
      )}

      {data.verdict && data.verdict !== "safe" && (
        <section className="section">
          <h2>Safer plan</h2>
          {!winner && !searching && (
            <div className="panel stack">
              <p>{data.proposals.length ? "No plan passed every check. The attempts are listed below."
                : data.job?.kind === "improve" && data.job.state === "dead" ? `The search stopped: ${data.job.last_error}`
                : data.job?.kind === "improve" ? "No automatic rewrite applies to this migration. A model can try harder cases if an admin configures one."
                : "Look for a plan that ends in the same schema and data without blocking traffic. Every candidate is checked and rehearsed."}</p>
              <div><button className="primary" onClick={() => act(`/rehearsals/${id}/improve`, {})}>{data.job?.kind === "improve" ? "Try again" : "Find a safer plan"}</button></div>
            </div>
          )}
          {searching && <div className="callout neutral" aria-live="polite"><h3>Searching</h3><p className="muted">{data.proposals.at(-1)?.candidate_phase ? `Attempt ${data.proposals.at(-1)!.attempt}: ${(PHASES[data.proposals.at(-1)!.candidate_phase!] ?? "finishing").toLowerCase()}` : "Comparing final schema and data"}</p></div>}
          {winner && <Winner proposal={winner} decide={(approve) => act(`/proposals/${winner.id}/decision`, { approve })} />}
          {rejected.length > 0 && !searching && (
            <details><summary>{rejected.length} rejected {rejected.length === 1 ? "attempt" : "attempts"}</summary>
              <div className="stack">{rejected.map((p) => (
                <div className="panel stack" key={p.id}><h3>Attempt {p.attempt}: {STATES[p.state]}</h3><p>{p.detail}</p><PlanSteps plan={p.plan} /></div>
              ))}</div>
            </details>
          )}
        </section>
      )}

      {m && <Evidence m={m} />}

      <section className="section">
        <h2>Migration</h2>
        <div className="panel stack">
          <PlanSteps plan={data.plan} />
          {data.hazards.map((h, i) => <p key={i} className="muted">{h.message}</p>)}
          {data.prediction && m && <p className="small muted">Estimated lock before the run: {ms(data.prediction.ms)} ({ms(data.prediction.low_ms)} to {ms(data.prediction.high_ms)}). Longest block measured: {block(m.max_block_ms)}.</p>}
        </div>
      </section>
      {data.model_usage.calls > 0 && <p className="small muted" style={{ marginTop: 24 }}>Model use: {data.model_usage.calls} calls, {count(data.model_usage.input_tokens)} tokens in, {count(data.model_usage.output_tokens)} out{data.model_usage.cost_usd && `, $${Number(data.model_usage.cost_usd).toFixed(4)}`}.</p>}
    </>
  );
}

function Comparison({ original, safer }: { original: Metrics; safer: Metrics }) {
  const peak = (s: Series) => s.reduce((a, [, v]) => Math.max(a, v), 0);
  const scale = {
    latencyMax: Math.max(peak(original.latency_series), peak(safer.latency_series)),
    blockedMax: Math.max(peak(original.blocked_series), peak(safer.blocked_series)),
  };
  return (
    <div className="compare">
      {([["Original", original], ["Safer plan", safer]] as const).map(([name, m]) => (
        <div className="panel stack" key={name}>
          <div className="row between"><h3>{name}</h3><span>longest block <b className="num">{block(m.max_block_ms)}</b></span></div>
          <ImpactChart latency={m.latency_series} blocked={m.blocked_series} window={m.migration_window_ms} {...scale} width={460} />
        </div>
      ))}
    </div>
  );
}

function Winner({ proposal: p, decide }: { proposal: Proposal; decide: (approve: boolean) => void }) {
  async function download() {
    const text = await api<string>(`/proposals/${p.id}/script`);
    const url = URL.createObjectURL(new Blob([text], { type: "application/sql" }));
    Object.assign(document.createElement("a"), { href: url, download: `plan-${p.id}.sql` }).click();
    URL.revokeObjectURL(url);
  }
  const shape = p.equivalence?.compared_by_shape ?? [];
  return (
    <div className="panel stack">
      <div className="row between">
        <h3>{STATES[p.state]}, {p.origin === "rules" ? "built from known-safe patterns" : "proposed by a model"}</h3>
        {p.state === "verified" && <div className="row"><button onClick={() => decide(false)}>Decline</button><button className="primary" onClick={() => decide(true)}>Approve plan</button></div>}
        {p.state === "approved" && <button className="primary" onClick={download}>Download SQL</button>}
      </div>
      <p>{p.rationale}</p>
      {p.equivalence && <p>Same final schema and data as the original across {p.equivalence.tables} tables and {count(p.equivalence.rows)} rows.
        {shape.length > 0 && ` ${shape.map((c) => c.replace(/^public\./, "")).join(", ")} holds values that change on every run, so its filled and distinct counts were compared instead.`}</p>}
      <PlanSteps plan={p.plan} />
    </div>
  );
}

function Evidence({ m }: { m: Metrics }) {
  return (
    <section className="section">
      <h2>Evidence</h2>
      <div className="panel stack">
        <div className="scroll"><table>
          <thead><tr><th>Period</th><th>Queries</th><th>Errors</th><th>Median</th><th>99th percentile</th><th>Slowest</th></tr></thead>
          <tbody>{([["Before", m.before], ["During", m.during], ["After", m.after]] as const).map(([name, w]) => (
            <tr key={name}><td>{name}</td><td className="num">{count(w.count)}</td><td className="num">{count(w.errors)}</td><td className="num">{ms(w.p50_ms)}</td><td className="num">{ms(w.p99_ms)}</td><td className="num">{ms(w.max_ms)}</td></tr>
          ))}</tbody>
        </table></div>
        {m.broken.length > 0 && <><h3>Queries that stopped working</h3><div className="scroll"><table>
          <thead><tr><th>Query</th><th>Failed</th><th>Error</th></tr></thead>
          <tbody>{m.broken.map((b) => <tr key={b.sql}><td><code>{b.sql}</code></td><td className="num">{b.failed} of {b.attempted}</td><td className="num">{b.sqlstate}</td></tr>)}</tbody>
        </table></div></>}
        {m.locks_held.length > 0 && <details><summary>Locks the migration held</summary><div className="scroll"><table>
          <thead><tr><th>Table</th><th>Lock</th><th>For about</th></tr></thead>
          <tbody>{m.locks_held.map((l, i) => <tr key={i}><td>{l.table}</td><td>{l.mode}{!l.granted && " (waiting)"}</td><td className="num">{ms(l.ms)}</td></tr>)}</tbody>
        </table></div></details>}
        {m.worst_queries.length > 0 && <details><summary>Queries that waited longest</summary><div className="scroll"><table>
          <thead><tr><th>Query</th><th>Waited</th></tr></thead>
          <tbody>{m.worst_queries.map((q, i) => <tr key={i}><td><code>{q.sql}</code></td><td className="num">{ms(q.max_ms)}</td></tr>)}</tbody>
        </table></div></details>}
        <p className="small muted">Locks were sampled every {ms(m.sampler.mean_interval_ms)}, so shorter blocks can be missed.</p>
      </div>
    </section>
  );
}

/** Live latency, resuming from the last event after a dropped connection. */
function useLive(id: number, on: boolean): Series {
  const [points, setPoints] = useState<Series>([]);
  const last = useRef(0);
  useEffect(() => {
    if (!on) return;
    let socket: WebSocket, timer: ReturnType<typeof setTimeout>, closed = false;
    const open = () => {
      socket = new WebSocket(liveUrl(id, last.current));
      socket.onmessage = (e) => {
        const event = JSON.parse(e.data) as { seq: number; kind: string; data: { t_ms: number; max_ms: number } };
        last.current = event.seq;
        if (event.kind === "window") setPoints((p) => [...p, [event.data.t_ms, event.data.max_ms]]);
      };
      socket.onclose = () => { if (!closed) timer = setTimeout(open, 1500); };
    };
    open();
    return () => { closed = true; clearTimeout(timer); socket.close(); };
  }, [id, on]);
  return points;
}
