const TONES = {
  default: "border-white/10 bg-[#071710]/80",
  good: "border-emerald-300/20 bg-emerald-300/[0.04]",
  warning: "border-amber-200/25 bg-amber-200/[0.05]",
  bad: "border-rose-300/25 bg-rose-300/[0.05]",
};

export function StatCard({ label, value, hint, icon: Icon, tone = "default", testId }) {
  return (
    <div className={`rounded-2xl border p-4 ${TONES[tone] || TONES.default}`} data-testid={testId}>
      <div className="flex items-center gap-2 text-[10px] font-semibold uppercase tracking-wider text-white/45">
        {Icon && <Icon size={13} />}<span>{label}</span>
      </div>
      <p className="mt-2 font-display text-2xl text-white">{value ?? "—"}</p>
      {hint && <p className="mt-1 text-[11px] text-white/45">{hint}</p>}
    </div>
  );
}
