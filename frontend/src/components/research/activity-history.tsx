import { ChangeImpact } from "@/components/ai-components/change-impact";
import { CommitHistory } from "@/components/ai-components/commit-history";
import { badgeVariants } from "@/components/ui/badge";
import type { MonitorEvent } from "./monitor-data";

function InlineEvidence({ text }: { text: string }) {
  const parts = [...text.matchAll(/\b\d+\.\d+\b|\b\d+(?:,\d{3})* (?:steps|examples|rows)\b/g)];
  let end = 0;
  return (
    <>
      {parts.map((match) => {
        const prefix = text.slice(end, match.index);
        end = match.index + match[0].length;
        return (
          <span key={match.index}>
            {prefix}
            <span
              className={badgeVariants({
                className: "inline-flex align-baseline",
                variant: "neutral",
              })}
            >
              {match[0]}
            </span>
          </span>
        );
      })}
      {text.slice(end)}
    </>
  );
}

export function ActivityHistory({
  entries,
  animateEntries = false,
  plainDetails = false,
}: {
  entries: MonitorEvent[];
  animateEntries?: boolean;
  plainDetails?: boolean;
}) {
  return (
    <CommitHistory
      animateEntries={animateEntries}
      branch="Activity"
      className="border-0 bg-transparent p-0"
      classNames={{ header: "hidden" }}
      commits={entries.map((entry) => ({
        commits: [
          {
            content: (
              <div
                className={
                  plainDetails
                    ? "space-y-2 py-1 text-sm leading-relaxed text-muted-foreground"
                    : "space-y-2 rounded-md bg-muted p-3 text-xs leading-relaxed"
                }
                data-slot="experiment-activity-detail"
              >
                <p className="break-words leading-6">
                  {plainDetails ? (
                    entry.reason || "No explanation recorded."
                  ) : (
                    <InlineEvidence text={entry.reason || "No explanation recorded."} />
                  )}
                  {entry.evidence?.length ? (
                    <>
                      {" "}
                      Recorded:{" "}
                      {entry.evidence.map((item) => (
                        <span key={item}>
                          {" "}
                          <span
                            className={badgeVariants({
                              className: "inline-flex max-w-full whitespace-normal align-baseline",
                              variant: "neutral",
                            })}
                          >
                            {item}
                          </span>
                        </span>
                      ))}
                      .
                    </>
                  ) : null}
                </p>
                {entry.metrics?.length ? (
                  <ChangeImpact beforeLabel={entry.comparisonLabel} metrics={entry.metrics} />
                ) : null}
                {entry.details?.map((detail) => (
                  <p className="whitespace-pre-wrap break-words" key={detail}>
                    {detail}
                  </p>
                ))}
              </div>
            ),
            id: `${entry.id}:reason`,
            title: "",
          },
        ],
        id: entry.id,
        tag:
          entry.assessment ??
          (entry.state ? { label: entry.state, tone: "neutral" as const } : undefined),
        timestamp: entry.at || undefined,
        title: entry.node
          ? [
              `${entry.title.replace(/ on .+$/, "")} on `,
              {
                label: entry.title.split(" on ").slice(1).join(" on ") || entry.node,
                path: entry.node,
                type: "file" as const,
              },
            ]
          : entry.title,
      }))}
      defaultExpandedId={plainDetails ? entries[0]?.id : undefined}
      emptyMessage="No recorded activity."
    />
  );
}
