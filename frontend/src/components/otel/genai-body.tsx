import type { GenAiMessage, GenAiSection } from "@/lib/otel-rpc/genai";

export function GenAiBody({ sections }: { sections: GenAiSection[] }) {
  if (sections.length === 0) return null;
  return (
    <div className="grid min-w-0 gap-4">
      {sections.map((section) => (
        <section className="grid min-w-0 gap-2" key={section.label}>
          <h3 className="pixel-label text-xs text-muted-foreground">{section.label}</h3>
          {section.messages ? (
            <Chat messages={section.messages} />
          ) : (
            <pre
              className={`max-h-80 overflow-auto rounded-md border border-border bg-code-surface px-3 py-2 text-code-fg ${textClass}`}
            >
              {section.text}
            </pre>
          )}
          {section.reasoning ? (
            <details className="rounded-md border border-border bg-card px-3 py-2">
              <summary className="pixel-label cursor-pointer text-xs text-muted-foreground">
                Reasoning
              </summary>
              <pre className={`mt-2 text-muted-foreground ${textClass}`}>{section.reasoning}</pre>
            </details>
          ) : null}
        </section>
      ))}
    </div>
  );
}

function Chat({ messages }: { messages: GenAiMessage[] }) {
  return (
    <div className="grid min-w-0 gap-3">
      {messages.map((message, index) => (
        <Bubble key={`${message.role}-${index}`} message={message} />
      ))}
    </div>
  );
}

function Bubble({ message }: { message: GenAiMessage }) {
  const role = message.role.toLowerCase();
  const body = <pre className={textClass}>{message.content}</pre>;
  if (role === "system") {
    return (
      <details
        className="min-w-0 overflow-hidden rounded-md border border-dashed border-border bg-card px-3 py-2"
        open={message.content.length < 400}
      >
        <summary className="pixel-label cursor-pointer text-xs text-muted-foreground">
          System
        </summary>
        <div className="mt-2">{body}</div>
      </details>
    );
  }
  const speaker = role === "user" || role === "human";
  const label = role === "tool" ? "Tool" : speaker ? "User" : "Assistant";
  return (
    <div className={speaker ? "flex min-w-0 justify-end" : "flex min-w-0 justify-start"}>
      <div
        className={`grid w-fit max-w-[85%] min-w-0 gap-1 overflow-hidden rounded-md border px-3 py-2 ${
          speaker ? "border-border/70 bg-wash-raised" : "border-border bg-card"
        }`}
      >
        <p className="pixel-label text-xs text-muted-foreground">{label}</p>
        {body}
      </div>
    </div>
  );
}

const textClass =
  "min-w-0 max-w-full font-sans text-sm whitespace-pre-wrap [overflow-wrap:anywhere]";
