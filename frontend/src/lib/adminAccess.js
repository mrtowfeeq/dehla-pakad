// Admin access in the browser only decides what to show. Every request is checked again by the server.

export const can = (me, permission) => Array.isArray(me?.permissions) && me.permissions.includes(permission);

export const isStaff = (me) => can(me, "admin:overview:read");

const ROLE_LABELS = {
  super_admin: "Super Admin", platform_admin: "Platform Admin", wallet_admin: "Wallet Admin",
  moderator: "Moderator", support: "Support", read_only: "Read-only", member: "Player",
  admin: "Admin",
};

export const roleLabel = (role, labels) => (labels && labels[role]) || ROLE_LABELS[role] || String(role || "").replaceAll("_", " ");

export const staffRoleOf = (me) => me?.staff_role || me?.role;

// The server's "confirm it's you" answer (Clerk's reverification hint) from a failed axios request.
export function reverificationHint(error) {
  const body = error?.response?.data;
  return error?.response?.status === 403 && body?.clerk_error?.reason === "reverification-error" ? body : null;
}

export function verificationErrorMessage(error) {
  if (error?.code === "reverification_cancelled") return "Identity confirmation was cancelled. Nothing was changed.";
  return null;
}
