import type { ExpenseHead, HeadLimit } from "../api/types";
import { inr } from "./format";

/** One matrix cell in the sheet's words: "Up to ₹25,000", "Actual", "As per Policy", "NIL". */
export function cellText(c: HeadLimit | undefined): string {
  if (!c) return "-";
  if (c.mode === "LIMIT") return `Up to ${inr(c.limit_amount).replace(/\.00$/, "")}`;
  if (c.mode === "ACTUAL") return "Actual";
  if (c.mode === "POLICY") return c.basis_text || "As per policy";
  return c.mode;
}

/** Expense heads in the order of the delegation sheet (section, then S No), then by name. */
export function sortHeads<T extends ExpenseHead>(rows: T[] | undefined): T[] {
  return (rows ?? []).slice().sort((a, b) =>
    (a.sort_order ?? 1e9) - (b.sort_order ?? 1e9) || a.name.localeCompare(b.name));
}

/** "HOD up to ₹25,000 · CFO up to ₹50,000 · MD & CEO: Actual" (levels not on the route left out). */
export function matrixLine(head: ExpenseHead | undefined): string {
  const on = (head?.limits ?? []).filter((c) => c.mode !== "NIL" && c.mode !== "NA");
  return on.map((c) => `${c.level.name}: ${cellText(c)}`).join(" · ");
}
