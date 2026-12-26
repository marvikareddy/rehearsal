import { count } from "@/lib/format";
import type { Plan } from "@/lib/types";

export function PlanSteps({ plan }: { plan: Plan }) {
  return (
    <ol className="steps">
      {plan.steps.map((step, i) => (
        <li key={i}>
          <span className="small muted">
            Step {i + 1}: {step.kind === "backfill" ? `batched update, ${count(step.batch_size)} rows at a time`
              : step.transaction ? "one transaction" : "no transaction"}
            {step.kind === "sql" && step.lock_timeout_ms != null && `, waits at most ${step.lock_timeout_ms} ms for a lock, then retries`}
          </span>
          <pre>{step.kind === "sql" ? step.statements.map((s) => `${s};`).join("\n")
            : `UPDATE ${step.table}\nSET ${step.assignments}${step.where ? `\nWHERE ${step.where}` : ""};`}</pre>
        </li>
      ))}
    </ol>
  );
}
