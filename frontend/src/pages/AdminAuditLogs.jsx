import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { Link2, Link2Off, RefreshCw, ShieldCheck } from "lucide-react";
import { PageHeader } from "@/components/admin/PageHeader";
import { StatCard } from "@/components/admin/StatCard";
import { useApp } from "@/context/AppContext";
import { errMsg } from "@/lib/api";

const dateTime = (value) => {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString();
};
const show = (value) => (value === undefined || value === null ? null
  : typeof value === "object" ? JSON.stringify(value) : String(value));

export default function AdminAuditLogs() {
  const { api } = useApp();
  const [entries, setEntries] = useState([]);
  const [next, setNext] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [filters, setFilters] = useState({ action: "", outcome: "" });
  const [actionDraft, setActionDraft] = useState("");
  const [verification, setVerification] = useState(null);
  const [verifying, setVerifying] = useState(false);
  const version = useRef(0);

  const load = useCallback(async (before) => {
    const current = ++version.current;
    setLoading(true);
    const params = { limit: 50 };
    if (before) params.before = before;
    if (filters.action.trim()) params.action = filters.action.trim();
    if (filters.outcome) params.success = filters.outcome === "success";
    try {
      const { data } = await api.get("/admin/audit-logs", { params });
      if (current !== version.current) return;
      setEntries((previous) => (before ? [...previous, ...data.entries] : data.entries));
      setNext(data.next_before);
      setError("");
    } catch (failure) {
      if (current === version.current) setError(errMsg(failure));
    } finally {
      if (current === version.current) setLoading(false);
    }
  }, [api, filters]);
  useEffect(() => { void load(); }, [load]);

  const verify = async () => {
    setVerifying(true);
    try {
      const { data } = await api.post("/admin/audit-logs/verify");
      setVerification(data);
    } catch (failure) {
      toast.error(errMsg(failure));
    } finally {
      setVerifying(false);
    }
  };

  const inputClass = "rounded-xl border border-white/10 bg-black/20 px-3 py-2 text-xs text-white outline-none focus:border-amber-200/40";
  return (
    <div className="space-y-4" data-testid="admin-audit-page">
      <PageHeader title="Audit logs" description="Administrative actions, newest first. Records are linked in a hash chain, so changed or missing records can be detected."
        actions={<>
          <button type="button" onClick={() => load()} className="inline-flex items-center gap-1.5 rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/70"><RefreshCw size={13} /> Refresh</button>
          <button type="button" onClick={verify} disabled={verifying} data-testid="admin-audit-verify" className="inline-flex items-center gap-1.5 rounded-xl border border-amber-200/20 bg-amber-200/10 px-3 py-2 text-xs font-semibold text-amber-100 disabled:opacity-40"><ShieldCheck size={13} /> {verifying ? "Checking…" : "Verify chain"}</button>
        </>} />

      {verification && <div className="grid gap-3 sm:grid-cols-3" data-testid="admin-audit-verification">
        <StatCard label="Chain" value={verification.status === "ok" ? "Intact" : "Broken"} tone={verification.status === "ok" ? "good" : "bad"}
          hint={verification.window_complete ? "Checked from the first record"
            : `Only the newest ${verification.limit} are checked; older records are not covered`} />
        <StatCard label="Records checked" value={`${verification.checked} of ${verification.total_chained ?? verification.checked}`} hint={verification.first_seq ? `#${verification.first_seq} to #${verification.last_seq}` : "No chained records yet"} />
        <StatCard label="Unchained records" value={verification.unchained_records} hint="Written before v1.2.0 or by an older release" />
        {verification.problems?.length > 0 && <ul className="sm:col-span-3 space-y-1 rounded-xl border border-rose-300/20 bg-rose-300/5 p-3 text-xs text-rose-100">
          {verification.problems.map((problem) => <li key={`${problem.seq}-${problem.problem}`}>Record #{problem.seq}: {problem.problem}</li>)}
          {verification.problems_truncated && <li>Checking stopped after 50 problems.</li>}
        </ul>}
      </div>}

      <form className="flex flex-wrap gap-2" onSubmit={(event) => { event.preventDefault(); setFilters((f) => ({ ...f, action: actionDraft })); }}>
        <input value={actionDraft} onChange={(event) => setActionDraft(event.target.value)}
          onBlur={() => setFilters((f) => (f.action === actionDraft ? f : { ...f, action: actionDraft }))}
          placeholder="Action, e.g. role_changed" aria-label="Filter by action" className={inputClass} />
        <select value={filters.outcome} onChange={(event) => setFilters((f) => ({ ...f, outcome: event.target.value }))}
          aria-label="Filter by outcome" className={inputClass}>
          <option value="">All outcomes</option><option value="success">Succeeded</option><option value="denied">Denied or failed</option>
        </select>
      </form>

      {error && <p role="alert" className="rounded-xl border border-rose-300/20 bg-rose-300/5 p-3 text-sm text-rose-100">{error}</p>}
      <section className="overflow-hidden rounded-2xl border border-white/10 bg-[#071710]/80">
        <div className="overflow-x-auto">
          <table className="w-full min-w-[760px] text-left text-xs">
            <thead className="text-[9px] uppercase tracking-wider text-white/40"><tr>
              <th className="px-3 py-3">Time</th><th className="px-3 py-3">Actor</th><th className="px-3 py-3">Action</th>
              <th className="px-3 py-3">Target</th><th className="px-3 py-3">Details</th><th className="px-3 py-3">Chain</th>
            </tr></thead>
            <tbody className="divide-y divide-white/5">
              {entries.map((entry, index) => <tr key={entry.seq ?? `${entry.timestamp}-${index}`} data-testid="admin-audit-row" className={entry.success === false ? "bg-rose-300/[0.03]" : ""}>
                <td className="whitespace-nowrap px-3 py-2 text-white/60">{dateTime(entry.timestamp)}</td>
                <td className="px-3 py-2 text-white/85">{entry.actor_name || entry.admin_id || "Unknown"}</td>
                <td className="px-3 py-2"><span className={entry.success === false ? "text-rose-200" : "text-white"}>{String(entry.action || "").replaceAll("_", " ")}</span></td>
                <td className="px-3 py-2 text-white/60">{entry.target_name || show(entry.target_id) || "—"}</td>
                <td className="max-w-[260px] px-3 py-2 text-white/55">
                  {entry.reason && <p className="break-words">{entry.reason}</p>}
                  {(entry.previous_value !== undefined || entry.new_value !== undefined) && <p className="break-words font-mono text-[10px] text-white/45">{show(entry.previous_value) ?? "—"} → {show(entry.new_value) ?? "—"}</p>}
                  {entry.request_id && <p className="font-mono text-[9px] text-white/30" title="Request ID">{entry.request_id.slice(0, 12)}</p>}
                </td>
                <td className="px-3 py-2 text-white/45">{entry.chained ? <span className="inline-flex items-center gap-1"><Link2 size={12} /> #{entry.seq}</span> : <span className="inline-flex items-center gap-1" title="Written before the audit chain existed"><Link2Off size={12} /> —</span>}</td>
              </tr>)}
            </tbody>
          </table>
        </div>
        {!entries.length && !loading && <p className="p-5 text-sm text-white/45">No audit records match.</p>}
        {loading && <p className="p-4 text-xs text-white/45">Loading…</p>}
        {next && !loading && <div className="border-t border-white/5 p-3 text-center"><button type="button" onClick={() => load(next)} className="rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/70">Load older records</button></div>}
      </section>
    </div>
  );
}
