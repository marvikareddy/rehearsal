import type { Verdict } from "@/lib/types";

const LOOK: Record<Verdict, [string, string]> = {
  safe: ["✓", "Safe"], risky: ["!", "Risky"], unsafe: ["✕", "Unsafe"], failed: ["✕", "Failed"],
};

export function VerdictLabel({ verdict }: { verdict: Verdict }) {
  const [icon, text] = LOOK[verdict];
  return <span className={`verdict ${verdict}`}><span aria-hidden>{icon}</span>{text}</span>;
}
