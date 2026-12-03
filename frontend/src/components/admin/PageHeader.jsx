export function PageHeader({ title, description, actions, testId }) {
  return (
    <header className="flex flex-wrap items-end justify-between gap-3" data-testid={testId}>
      <div className="min-w-0">
        <h2 className="font-display text-xl sm:text-2xl">{title}</h2>
        {description && <p className="mt-1 text-xs text-white/50">{description}</p>}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </header>
  );
}
