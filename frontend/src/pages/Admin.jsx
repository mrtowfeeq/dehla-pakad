import { Navigate, NavLink, useLocation } from "react-router-dom";
import { Activity, HeartPulse, LayoutDashboard, ScrollText, ShieldCheck, Swords, Users, UserCog, Wrench } from "lucide-react";
import { useApp } from "@/context/AppContext";
import { can, isStaff, roleLabel, staffRoleOf } from "@/lib/adminAccess";
import AdminOverview from "@/pages/AdminOverview";
import AdminLobbies from "@/pages/AdminLobbies";
import AdminAdministrators from "@/pages/AdminAdministrators";
import AdminAuditLogs from "@/pages/AdminAuditLogs";
import AdminSystemHealth from "@/pages/AdminSystemHealth";
import AdminPlayers from "@/pages/AdminPlayers";
import AdminPlayerDetail from "@/pages/AdminPlayerDetail";
import AdminLiveMatches from "@/pages/AdminLiveMatches";
import AdminMaintenance from "@/pages/AdminMaintenance";
import AdminMatchInspect from "@/pages/AdminMatchInspect";

// Sidebar groups. Each item is shown only with its permission; the server checks again on every request.
const SECTIONS = [
  { title: "Operations", items: [
    { to: "/admin", end: true, label: "Overview", icon: LayoutDashboard, permission: "admin:overview:read", id: "overview" },
    { to: "/admin/lobbies", label: "Live lobbies", icon: Activity, permission: "admin:lobbies:read", id: "lobbies" },
    { to: "/admin/live-matches", label: "Live matches", icon: Swords, permission: "admin:lobbies:read", id: "live-matches" },
    { to: "/admin/maintenance", label: "Maintenance", icon: Wrench, permission: "admin:overview:read", id: "maintenance" },
  ] },
  { title: "Players", items: [
    { to: "/admin/players", label: "Players", icon: Users, permission: "player:read", id: "players" },
  ] },
  { title: "Security", items: [
    { to: "/admin/administrators", label: "Administrators", icon: UserCog, permission: "admin:administrators:read", id: "administrators" },
    { to: "/admin/audit-logs", label: "Audit logs", icon: ScrollText, permission: "admin:audit:read", id: "audit-logs" },
  ] },
  { title: "System", items: [
    { to: "/admin/system-health", label: "System health", icon: HeartPulse, permission: "admin:system-health:read", id: "system-health" },
  ] },
];

const PAGES = [
  { match: (path) => path === "/admin/lobbies", permission: "admin:lobbies:read", render: () => <AdminLobbies /> },
  { match: (path) => path === "/admin/live-matches", permission: "admin:lobbies:read", render: () => <AdminLiveMatches /> },
  { match: (path) => /^\/admin\/live-matches\/[^/]+$/.test(path), permission: "admin:spectate",
    render: (path) => <AdminMatchInspect gameId={decodeURIComponent(path.split("/")[3])} /> },
  { match: (path) => path === "/admin/maintenance", permission: "admin:overview:read", render: () => <AdminMaintenance /> },
  { match: (path) => path === "/admin/players", permission: "player:read", render: () => <AdminPlayers /> },
  { match: (path) => /^\/admin\/players\/[^/]+$/.test(path), permission: "player:read",
    render: (path) => <AdminPlayerDetail playerId={decodeURIComponent(path.split("/")[3])} /> },
  { match: (path) => path === "/admin/administrators", permission: "admin:administrators:read", render: () => <AdminAdministrators /> },
  { match: (path) => path === "/admin/audit-logs", permission: "admin:audit:read", render: () => <AdminAuditLogs /> },
  { match: (path) => path === "/admin/system-health", permission: "admin:system-health:read", render: () => <AdminSystemHealth /> },
];

const linkClass = ({ isActive }) => `inline-flex shrink-0 items-center gap-2 rounded-xl px-3 py-2.5 text-xs font-semibold ${isActive ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-secondary/70 hover:text-foreground"}`;

export default function Admin() {
  const { me } = useApp();
  const { pathname } = useLocation();
  if (!isStaff(me)) return <Navigate to="/home" replace />;

  const path = pathname.replace(/\/+$/, "") || "/admin";
  // The page was renamed in v1.2.0; old bookmarks keep working.
  if (path === "/admin/access") return <Navigate to="/admin/administrators" replace />;
  const page = PAGES.find((entry) => entry.match(path));
  if (page && !can(me, page.permission)) return <Navigate to="/admin" replace />;
  const sections = SECTIONS
    .map((section) => ({ ...section, items: section.items.filter((item) => can(me, item.permission)) }))
    .filter((section) => section.items.length);

  return (
    <div className="space-y-6" data-testid="admin-page">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div><p className="eyebrow">Secure operations</p><h1 className="mt-2 font-display text-3xl sm:text-4xl">Admin Control Centre</h1><p className="mt-2 text-sm text-muted-foreground">Live operations, players and platform security.</p></div>
        <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-200/20 bg-amber-200/5 px-3 py-1.5 text-[10px] font-bold uppercase tracking-wider text-amber-100" data-testid="admin-role"><ShieldCheck size={12} /> {roleLabel(staffRoleOf(me))}</span>
      </header>
      <div className="grid min-w-0 gap-5 lg:grid-cols-[210px_minmax(0,1fr)] lg:gap-6">
        <nav className="flex gap-2 overflow-x-auto rounded-2xl border border-border bg-card/50 p-2 lg:sticky lg:top-24 lg:h-fit lg:flex-col lg:gap-3" aria-label="Admin sections" data-testid="admin-navigation">
          {sections.map((section) => (
            <div key={section.title} className="flex shrink-0 gap-1 lg:flex-col">
              <p className="hidden px-3 pt-1 text-[9px] font-bold uppercase tracking-wider text-muted-foreground/70 lg:block">{section.title}</p>
              {section.items.map((item) => (
                <NavLink key={item.id} end={item.end} to={item.to} className={linkClass} data-testid={`admin-nav-${item.id}`}>
                  <item.icon size={14} /> {item.label}
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
        <section className="min-w-0">{page ? page.render(path) : <AdminOverview />}</section>
      </div>
    </div>
  );
}
