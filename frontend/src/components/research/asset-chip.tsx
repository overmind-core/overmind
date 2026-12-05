export function FactChips({ facts }: { facts: [string, string][] }) {
  if (!facts.length) return null;
  return (
    <dl className="flex flex-wrap gap-1.5">
      {facts.map(([label, value]) => (
        <div
          className="inline-flex min-w-0 max-w-full items-center divide-x divide-border/70 overflow-hidden rounded-sm border border-border bg-wash-subtle text-xs"
          key={label}
        >
          <dt className="shrink-0 px-2 py-1 text-muted-foreground">{label}</dt>
          <dd className="min-w-0 break-words px-2 py-1 font-mono tabular-nums">{value}</dd>
        </div>
      ))}
    </dl>
  );
}
