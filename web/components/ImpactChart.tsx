"use client";
import { useMemo, useState } from "react";
import { count, ms, ticks } from "@/lib/format";
import type { Series } from "@/lib/types";

const LEFT = 58, RIGHT = 8, PANEL = 120, GAP = 44, TOP = 24;

type Props = {
  latency: Series; blocked?: Series; window?: [number, number];
  /** Shared maxima let two charts be compared by eye. */
  latencyMax?: number; blockedMax?: number;
  /** Drawing width in px. Use about the rendered width so text keeps its size. */
  width?: number;
};

/** Two stacked panels on one time axis: different units never share a scale. */
export function ImpactChart({ latency, blocked, window: band, latencyMax, blockedMax, width: W = 960 }: Props) {
  const [hover, setHover] = useState<number | null>(null);
  const end = Math.max(latency.at(-1)?.[0] ?? 0, band?.[1] ?? 0, 1000);
  const x = (t: number) => LEFT + (t / end) * (W - LEFT - RIGHT);
  const panels = useMemo(() => {
    const max = (s: Series) => s.reduce((m, [, v]) => Math.max(m, v), 0);
    const list = [{ title: "Slowest query", data: latency, axis: ticks(Math.max(latencyMax ?? 0, max(latency), 10)), color: "var(--s1)", format: ms }];
    if (blocked) list.push({ title: "Queries blocked by the migration", data: blocked, axis: ticks(Math.max(blockedMax ?? 0, max(blocked))), color: "var(--s2)", format: count });
    return list;
  }, [latency, blocked, latencyMax, blockedMax]);
  const height = TOP + panels.length * PANEL + (panels.length - 1) * GAP + 28;
  const at = (s: Series, t: number) => s.reduce<[number, number] | null>((b, p) => (!b || Math.abs(p[0] - t) < Math.abs(b[0] - t) ? p : b), null);
  const point = hover == null ? null : at(latency, hover);

  function move(e: React.PointerEvent<SVGSVGElement>) {
    const box = e.currentTarget.getBoundingClientRect();
    const px = ((e.clientX - box.left) / box.width) * W;
    setHover(Math.min(end, Math.max(0, ((px - LEFT) / (W - LEFT - RIGHT)) * end)));
  }
  function key(e: React.KeyboardEvent) {
    const step = e.key === "ArrowRight" ? 200 : e.key === "ArrowLeft" ? -200 : 0;
    if (step) { e.preventDefault(); setHover((h) => Math.min(end, Math.max(0, (h ?? band?.[0] ?? 0) + step))); }
  }

  return (
    <div className="chart">
      <svg viewBox={`0 0 ${W} ${height}`} role="img" tabIndex={0} onPointerMove={move} onPointerLeave={() => setHover(null)}
        onKeyDown={key} onBlur={() => setHover(null)}
        aria-label="Slowest query and blocked queries over time. Use the arrow keys to read values.">
        {panels.map((p, i) => {
          const top = TOP + i * (PANEL + GAP), max = p.axis.at(-1)!;
          const y = (v: number) => top + PANEL - (v / max) * PANEL;
          const line = p.data.map(([t, v]) => `${x(t).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
          return (
            <g key={p.title}>
              {band && <rect x={x(band[0])} width={Math.max(2, x(band[1]) - x(band[0]))} y={top} height={PANEL} fill="var(--band)" />}
              <text x={0} y={top - 10} style={{ fill: "var(--ink)", fontWeight: 500 }}>{p.title}</text>
              {p.axis.map((v) => (
                <g key={v}>
                  <line x1={LEFT} x2={W - RIGHT} y1={y(v)} y2={y(v)} stroke={v ? "var(--line)" : "var(--axis)"} />
                  <text x={LEFT - 8} y={y(v) + 4} textAnchor="end">{v === 0 ? "0" : p.format(v)}</text>
                </g>
              ))}
              {p.data.length > 1 && <polyline points={line} fill="none" stroke={p.color} strokeWidth={2} strokeLinejoin="round" />}
              {point && at(p.data, point[0]) && (
                <circle cx={x(at(p.data, point[0])![0])} cy={y(at(p.data, point[0])![1])} r={4} fill={p.color} stroke="var(--surface)" strokeWidth={2} />
              )}
            </g>
          );
        })}
        {band && <text x={Math.min(x(band[0]) + 2, W - 150)} y={height - 22 + 18} style={{ fill: "var(--ink)" }}>Migration, {ms(band[1] - band[0])}</text>}
        <text x={LEFT} y={height - 4} textAnchor="middle" opacity={band && x(band[0]) < LEFT + 40 ? 0 : 1}>0 s</text>
        <text x={W - RIGHT} y={height - 4} textAnchor="end" opacity={band && x(band[0]) > W - 220 ? 0 : 1}>{(end / 1000).toFixed(0)} s</text>
        {point && <line x1={x(point[0])} x2={x(point[0])} y1={TOP} y2={height - 28} stroke="var(--muted)" />}
      </svg>
      {point && (
        <div className="tip" style={x(point[0]) > W / 2 ? { right: `${100 - (x(point[0]) / W) * 100 + 2}%` } : { left: `${(x(point[0]) / W) * 100 + 2}%` }}>
          <div className="muted">{(point[0] / 1000).toFixed(1)} s</div>
          {panels.map((p) => (
            <div key={p.title}><span className="key" style={{ background: p.color }} /><b>{p.format(at(p.data, point[0])?.[1] ?? 0)}</b> <span className="muted">{p.title.toLowerCase()}</span></div>
          ))}
        </div>
      )}
    </div>
  );
}
