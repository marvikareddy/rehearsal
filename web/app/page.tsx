"use client";
import Link from "next/link";
import { useEffect, useState } from "react";
import { VerdictLabel } from "@/components/Verdict";
import { api } from "@/lib/api";
import { block } from "@/lib/format";
import type { Row } from "@/lib/types";

export default function Home() {
  const [rows, setRows] = useState<Row[]>();
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    api<Row[]>("/rehearsals").then((r) => { setRows(r); setMore(r.length === 25); }, (e) => setError(e.message));
  }, []);

  async function older() {
    try {
      const next = await api<Row[]>(`/rehearsals?before=${rows!.at(-1)!.id}`);
      setRows([...rows!, ...next]);
      setMore(next.length === 25);
    } catch (e) { setError((e as Error).message); }
  }

  return (
    <div className="stack">
      <div className="row between"><h1>Rehearsals</h1><Link className="button primary" href="/new">Rehearse a migration</Link></div>
      {error && <p className="error" role="alert">{error}</p>}
      {!rows && !error && <p className="muted">Loading…</p>}
      {rows?.length === 0 && <div className="panel stack"><h2>No rehearsals yet</h2><p>Paste a migration to see what it would do to your traffic.</p></div>}
      {!!rows?.length && (
        <div className="scroll"><table>
          <thead><tr><th>Migration</th><th>Verdict</th><th>Longest block</th><th className="hide-small">Safer plan</th><th className="hide-small">Started</th></tr></thead>
          <tbody>{rows.map((r) => (
            <tr key={r.id}>
              <td><Link href={`/rehearsals/${r.id}`}>{r.title}</Link><div className="small muted">{r.environment}</div></td>
              <td>{r.verdict ? <VerdictLabel verdict={r.verdict} /> : r.status === "error" ? <span className="error">Error</span> : <span className="muted">{r.phase}</span>}</td>
              <td className="num">{block(r.max_block_ms)}</td>
              <td className="hide-small">{r.has_safe_plan ? "Verified" : <span className="muted">–</span>}</td>
              <td className="num muted hide-small">{new Date(r.created_at).toLocaleString()}</td>
            </tr>
          ))}</tbody>
        </table></div>
      )}
      {more && <div><button onClick={older}>Show older</button></div>}
    </div>
  );
}
