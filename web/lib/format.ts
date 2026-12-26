export function ms(value: number | null | undefined): string {
  if (value == null) return "–";
  if (value < 10) return `${value.toFixed(1)} ms`;
  if (value < 1000) return `${Math.round(value)} ms`;
  if (value < 60_000) return `${(value / 1000).toFixed(1)} s`;
  return `${Math.floor(value / 60_000)} min ${Math.round((value % 60_000) / 1000)} s`;
}

/** Locks are sampled, so zero means none was seen, not that none happened. */
export const block = (value: number | null | undefined) => (value === 0 ? "none seen" : ms(value));

export const count = (n: number | null | undefined) => (n ?? 0).toLocaleString("en-US");

/** A round axis maximum at or above the value, with three even steps. */
export function ticks(max: number): number[] {
  if (max <= 3) return [0, 1, 2, 3];
  const unit = 10 ** Math.floor(Math.log10(max / 3));
  const step = [1, 2, 5, 10].map((m) => m * unit).find((s) => s * 3 >= max) ?? unit * 10;
  return [0, step, step * 2, step * 3];
}
