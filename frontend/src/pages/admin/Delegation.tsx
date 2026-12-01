import { Fragment, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil } from "lucide-react";
import { api } from "../../api/client";
import type { ApprovalLevel, ExpenseHead, HeadLimit, HeadLimitMode } from "../../api/types";
import { Select } from "../../components/Select";
import { Empty, ErrorAlert, Field, Modal, PageHead, Skeleton, useToast } from "../../components/ui";
import { cellText, sortHeads } from "../../lib/delegation";

const MODES: { value: HeadLimitMode; label: string }[] = [
  { value: "LIMIT", label: "Up to an amount (left out above it)" },
  { value: "ACTUAL", label: "Actual (any amount, then next level)" },
  { value: "POLICY", label: "As per policy (final)" },
  { value: "NIL", label: "NIL (not on the route)" },
  { value: "NA", label: "NA (not on the route)" },
];

const TONE: Record<HeadLimitMode, string> = {
  LIMIT: "", ACTUAL: "pill pill-green", POLICY: "pill pill-blue", NIL: "muted", NA: "muted",
};

/** Expense heads and how far HOD / CFO / MD may approve each (the company's delegation sheet). */
export function Delegation() {
  const [q, setQ] = useState("");
  const [editing, setEditing] = useState<ExpenseHead | null>(null);
  const heads = useQuery({ queryKey: ["delegation"],
    queryFn: () => api.get<ExpenseHead[]>("/masters/expense-types", { is_active: true,
      page_size: 200, sort: "sort_order", order: "asc" }) });
  const allLevels = useQuery({ queryKey: ["levels"],
    queryFn: () => api.get<ApprovalLevel[]>("/masters/approval-levels") });

  // Columns: the levels the matrix uses (HOD, CFO, MD), in rank order.
  const levels = useMemo(() => {
    const used = new Map<number, ApprovalLevel>();
    for (const h of heads.data ?? []) for (const c of h.limits) used.set(c.level_id, c.level);
    return [...used.values()].sort((a, b) => a.rank - b.rank);
  }, [heads.data]);

  const groups = useMemo(() => {
    const words = q.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const shown = sortHeads(heads.data).filter((h) =>
      words.every((w) => `${h.name} ${h.code} ${h.head_group ?? ""}`.toLowerCase().includes(w)));
    const out: { group: string; rows: ExpenseHead[] }[] = [];
    for (const h of shown) {
      const group = h.head_group || "Without a section";
      const last = out[out.length - 1];
      if (last && last.group === group) last.rows.push(h); else out.push({ group, rows: [h] });
    }
    return out;
  }, [heads.data, q]);

  return (
    <>
      <PageHead title="Delegation matrix"
        subtitle={"Who approves each expense head, by amount. The first level always sees the "
          + "claim; then it goes to the level whose limit covers it (levels whose limit it is "
          + "above are left out) or to an 'As per policy' level; 'Actual' approves any amount and "
          + "passes it on; NIL / NA levels are left out. The approver at "
          + "each level is the claim department's own (Approval policies)."} />
      <div className="card">
        <div className="filters">
          <input className="input" placeholder="Search expense heads" value={q}
            onChange={(e) => setQ(e.target.value)} aria-label="Search expense heads" />
        </div>
        {heads.isLoading ? <Skeleton /> : groups.length === 0 ? (
          <Empty title="No expense heads" text="Import the delegation sheet (app.cli import-delegation)." />
        ) : (
          <div className="table-wrap"><table className="tbl">
            <thead><tr><th>Expense head</th>
              {levels.map((l) => <th key={l.id}>{l.name}</th>)}<th /></tr></thead>
            <tbody>{groups.map((g) => (
              <Fragment key={g.group}>
                <tr className="group-row"><td colSpan={levels.length + 2}><strong>{g.group}</strong></td></tr>
                {g.rows.map((h) => {
                  const by = new Map(h.limits.map((c) => [c.level_id, c]));
                  return (
                    <tr key={h.id}>
                      <td className="cell-main">{h.name}<div className="cell-sub">{h.code}</div></td>
                      {levels.map((l) => {
                        const c = by.get(l.id);
                        return <td key={l.id}>{c ? <span className={TONE[c.mode]}>{cellText(c)}</span>
                          : <span className="muted">Not set</span>}</td>;
                      })}
                      <td className="num"><button className="btn btn-sm btn-ghost" title="Edit"
                        aria-label={`Edit ${h.name}`} onClick={() => setEditing(h)}>
                        <Pencil size={14} /></button></td>
                    </tr>);
                })}
              </Fragment>))}</tbody>
          </table></div>
        )}
      </div>
      {editing && <EditHead head={editing}
        levels={levels.length ? levels : allLevels.data ?? []}
        onClose={() => setEditing(null)} />}
    </>
  );
}

type Draft = { mode: HeadLimitMode; amount: string; basis: string };

function EditHead({ head, levels, onClose }: {
  head: ExpenseHead; levels: ApprovalLevel[]; onClose: () => void;
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [draft, setDraft] = useState<Record<number, Draft>>(() => Object.fromEntries(levels.map((l) => {
    const c: HeadLimit | undefined = head.limits.find((x) => x.level_id === l.id);
    return [l.id, { mode: c?.mode ?? "NIL", amount: c?.limit_amount ?? "", basis: c?.basis_text ?? "" }];
  })));
  const set = (id: number, patch: Partial<Draft>) =>
    setDraft((d) => ({ ...d, [id]: { ...d[id]!, ...patch } }));

  async function save() {
    setBusy(true);
    setError(null);
    try {
      await api.put(`/masters/expense-types/${head.id}/delegation`, {
        limits: levels.map((l) => {
          const d = draft[l.id]!;
          return { level_id: l.id, mode: d.mode,
            limit_amount: d.mode === "LIMIT" ? d.amount.replace(/,/g, "").trim() || null : null,
            basis_text: d.mode === "POLICY" ? d.basis.trim() || null : null };
        }) });
      qc.invalidateQueries({ queryKey: ["delegation"] });
      qc.invalidateQueries({ queryKey: ["master", "expense-types"] });
      toast("Delegation saved");
      onClose();
    } catch (e) { setError(e); } finally { setBusy(false); }
  }

  return (
    <Modal title={head.name} subtitle={head.head_group ?? undefined} onClose={onClose} wide footer={<>
      <button className="btn" onClick={onClose}>Cancel</button>
      <button className="btn btn-primary" disabled={busy} onClick={save}>Save</button></>}>
      <div className="form-grid">
        <div className="full"><ErrorAlert error={error} /></div>
        {levels.map((l) => {
          const d = draft[l.id]!;
          return (
            <Fragment key={l.id}>
              <Field label={l.name}>
                <Select className="select" value={d.mode}
                  onChange={(e) => set(l.id, { mode: e.target.value as HeadLimitMode })}>
                  {MODES.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
                </Select>
              </Field>
              {d.mode === "LIMIT" ? (
                <Field label="Up to (₹, inclusive)">
                  <input className="input num" inputMode="decimal" value={d.amount}
                    onChange={(e) => set(l.id, { amount: e.target.value })} /></Field>
              ) : d.mode === "POLICY" ? (
                <Field label="Policy wording">
                  <input className="input" maxLength={100} value={d.basis} placeholder="As per Policy"
                    onChange={(e) => set(l.id, { basis: e.target.value })} /></Field>
              ) : <div aria-hidden />}
            </Fragment>);
        })}
      </div>
      <p className="small muted" style={{ marginBottom: 0 }}>Claims already submitted keep their
        route. Every change is kept in the audit log; the old cell is never overwritten.</p>
    </Modal>
  );
}
