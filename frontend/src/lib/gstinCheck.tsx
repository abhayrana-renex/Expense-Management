import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { CheckCircle2, XCircle } from "lucide-react";
import { api } from "../api/client";

/** Server check: is the bill's GSTIN one of the vendor's GSTINs in the vendor master?
 *  (GET /bills/gstin-check - the same check warns at submit.) */
export interface GstinCheck {
  status: "match" | "other_vendor" | "not_in_master" | "registered_to" | "invalid" | "no_gstin";
  message: string;
  gstin: string | null;
  owner_id: number | null;
  owner_name: string | null;
  vendor_gstins: string[] | null;
}

const GSTIN_RE = /^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$/;

/** The check for this GSTIN + vendor (debounced while typing; cached per pair). */
export function useGstinCheck(gstin: string | null | undefined, vendorId: string | number | null | undefined) {
  const value = (gstin ?? "").trim().toUpperCase();
  const [key, setKey] = useState({ value, vendor: String(vendorId ?? "") });
  useEffect(() => {
    const t = setTimeout(() => setKey({ value, vendor: String(vendorId ?? "") }), 300);
    return () => clearTimeout(t);
  }, [value, vendorId]);
  return useQuery({
    queryKey: ["gstin-check", key.value, key.vendor],
    enabled: GSTIN_RE.test(key.value),
    staleTime: 60_000,
    queryFn: () => api.get<GstinCheck>("/bills/gstin-check",
      { gstin: key.value, ...(key.vendor ? { vendor_id: key.vendor } : {}) }),
  }).data;
}

export const isMismatch = (c?: GstinCheck) =>
  !!c && ["other_vendor", "not_in_master", "registered_to", "invalid"].includes(c.status);

/** One short line: green tick when the GSTIN matches the vendor master, red cross otherwise.
 *  `compact` (tables): a small badge; the full sentence shows on hover. */
export function GstinMasterNote({ check, compact = false }: { check?: GstinCheck; compact?: boolean }) {
  if (!check || check.status === "no_gstin") return null;
  const ok = check.status === "match";
  if (compact) {
    return (
      <span className={`gstin-badge ${ok ? "ok" : "bad"}`} title={check.message} role="status">
        {ok ? <CheckCircle2 size={12} /> : <XCircle size={12} />}
        {ok ? "GSTIN verified" : "GSTIN not matched"}
      </span>
    );
  }
  return (
    <span className={`gstin-note ${ok ? "ok" : "bad"}`} role="status">
      {ok ? <CheckCircle2 size={13} /> : <XCircle size={13} />}{check.message}
    </span>
  );
}
