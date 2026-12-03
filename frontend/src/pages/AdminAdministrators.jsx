import { useCallback, useEffect, useMemo, useState } from "react";
import { toast } from "sonner";
import { Crown, Search } from "lucide-react";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import { ConfirmDialog } from "@/components/admin/ConfirmDialog";
import { PageHeader } from "@/components/admin/PageHeader";
import { useApp } from "@/context/AppContext";
import { useVerifiedRequest } from "@/hooks/useVerifiedRequest";
import { can, roleLabel, verificationErrorMessage } from "@/lib/adminAccess";
import { errMsg } from "@/lib/api";

const STAFF = (user) => user.role && user.role !== "member";

export default function AdminAdministrators() {
  const { api, me } = useApp();
  const verifiedRequest = useVerifiedRequest(api);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [search, setSearch] = useState("");
  const [change, setChange] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data: result } = await api.get("/users");
      setData(result);
      setError("");
    } catch (failure) {
      setError(errMsg(failure));
    } finally {
      setLoading(false);
    }
  }, [api]);
  useEffect(() => { void load(); }, [load]);

  const labels = data?.role_labels;
  const canManage = Boolean(data?.can_manage);
  const staff = useMemo(() => (data?.users || []).filter(STAFF), [data]);
  const matches = useMemo(() => {
    const term = search.trim().toLowerCase();
    if (term.length < 2) return [];
    return (data?.users || []).filter((user) => !STAFF(user) && [user.username, user.display_name]
      .some((value) => String(value || "").toLowerCase().includes(term))).slice(0, 8);
  }, [data, search]);

  const applyChange = async (reason) => {
    try {
      await verifiedRequest({ method: "patch", url: `/users/${encodeURIComponent(change.user.user_id)}/role`,
        data: { role: change.role, reason } });
      toast.success(`${change.user.display_name || change.user.username} is now ${roleLabel(change.role, labels)}`);
      setChange(null);
      setSearch("");
      await load();
    } catch (failure) {
      toast.error(verificationErrorMessage(failure) || errMsg(failure));
    }
  };

  const roleControl = (user) => {
    const owner = data?.owner_user_id && user.user_id === data.owner_user_id;
    if (!canManage || owner || user.user_id === me?.user_id || user.role === "super_admin") {
      return <span className="inline-flex items-center gap-1.5 text-white/80">{user.role === "super_admin" && <Crown size={12} className="text-amber-200" />}{roleLabel(user.role, labels)}</span>;
    }
    return (
      <select value={user.role} onChange={(event) => setChange({ user, role: event.target.value })}
        aria-label={`Role for ${user.username || user.user_id}`} data-testid={`admin-role-select-${user.user_id}`}
        className="rounded-lg border border-white/10 bg-[#0b1a14] px-2 py-1.5 text-white">
        {!data.roles.includes(user.role) && <option value={user.role}>{roleLabel(user.role, labels)}</option>}
        {data.roles.map((role) => <option key={role} value={role}>{roleLabel(role, labels)}</option>)}
      </select>
    );
  };

  if (loading && !data) return <div className="rounded-xl border border-white/10 bg-black/20 p-5 text-sm text-white/55">Loading administrators…</div>;
  if (error && !data) return <div className="rounded-xl border border-rose-300/20 bg-rose-300/5 p-5 text-sm text-rose-100" role="alert">{error}</div>;

  return (
    <div className="space-y-4" data-testid="admin-administrators-page">
      <PageHeader title="Administrators" description="Staff accounts and their roles. Every change is checked by the server, needs a recent sign-in and is written to the audit log." />
      {data?.mode === "legacy" && <p className="rounded-xl border border-amber-200/20 bg-amber-200/5 p-3 text-xs text-amber-100" data-testid="admin-legacy-mode">
        Staff roles are in legacy mode until the owner account is confirmed on the server. The v1.1.0 roles apply.</p>}
      {!canManage && <p className="text-xs text-white/45">Your role can view administrators but not change them.</p>}

      <section className="overflow-hidden rounded-2xl border border-white/10 bg-[#071710]/80">
        <div className="overflow-x-auto">
          <table className="w-full min-w-[520px] text-left text-xs">
            <thead className="text-[9px] uppercase tracking-wider text-white/40"><tr><th className="px-4 py-3">Account</th><th className="px-4 py-3">Status</th><th className="px-4 py-3">Role</th></tr></thead>
            <tbody className="divide-y divide-white/5">
              {staff.map((user) => <tr key={user.user_id} data-testid={`admin-user-${user.user_id}`}>
                <td className="px-4 py-3"><div className="flex items-center gap-2"><PlayerAvatar user={user} size={28} online={user.online} /><span><b className="block text-white">{user.display_name || user.username || "Unregistered player"}</b><span className="text-white/40">{user.username ? `@${user.username}` : "No username"}</span></span></div></td>
                <td className="px-4 py-3 text-white/60">{user.online ? "Online" : "Offline"}</td>
                <td className="px-4 py-3">{roleControl(user)}</td>
              </tr>)}
            </tbody>
          </table>
        </div>
        {!staff.length && <p className="p-5 text-sm text-white/45">No staff accounts.</p>}
      </section>

      {canManage && <section className="rounded-2xl border border-white/10 bg-[#071710]/80 p-4" data-testid="admin-add-staff">
        <h3 className="text-sm font-semibold">Give a player a staff role</h3>
        <label className="mt-3 flex items-center gap-2 rounded-xl border border-white/10 bg-black/20 px-3 py-2">
          <Search size={14} className="text-white/40" />
          <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search by username or display name"
            aria-label="Search players" className="w-full bg-transparent text-sm text-white outline-none" />
        </label>
        {matches.length > 0 && <ul className="mt-3 divide-y divide-white/5">
          {matches.map((user) => <li key={user.user_id} className="flex flex-wrap items-center justify-between gap-2 py-2">
            <span className="flex items-center gap-2"><PlayerAvatar user={user} size={24} online={user.online} /><span className="text-sm">{user.display_name || user.username}</span></span>
            {roleControl(user)}
          </li>)}
        </ul>}
      </section>}

      <ConfirmDialog
        open={Boolean(change)} onOpenChange={(open) => { if (!open) setChange(null); }}
        title="Change staff role"
        description={change ? `${change.user.display_name || change.user.username}: ${roleLabel(change.user.role, labels)} → ${roleLabel(change.role, labels)}. You may be asked to confirm your identity.` : ""}
        confirmLabel="Change role" requireReason tone={change?.role === "member" ? "danger" : "default"}
        onConfirm={applyChange}
      />
    </div>
  );
}
