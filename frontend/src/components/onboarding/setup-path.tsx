import { CodeCopyButton } from "@/components/ai-components/file-code";
import { TerminalOutput } from "@/components/ai-components/terminal-result";
import { Icon } from "@/components/ui/icons";
import { PageHeader } from "@/components/ui/page-header";
import styles from "./primitives.module.css";

const install = "pip install overmind";
const prompt = "\u001b[32m$\u001b[0m";
const help = [
  `${prompt} overmind --help`,
  "Usage: overmind [OPTIONS] COMMAND",
  "",
  "\u001b[36mCommands\u001b[0m",
  "  init       Set up a project",
  "  sync       Sync project settings",
  "  dataset    Manage datasets",
];

export function TerminalDemo({ compact = false }: { compact?: boolean }) {
  const lines = compact
    ? help
    : [
        `${prompt} ${install}`,
        "Collecting overmind",
        "Installing collected packages: overmind",
        "\u001b[32mSuccessfully installed overmind\u001b[0m",
        "",
        ...help,
        "  model      Download checkpoints",
        "  skills     List available skills",
        "",
        `${prompt} overmind init --ide codex`,
      ];
  return (
    <div aria-label="CLI example preview" className={styles.demo} role="region">
      <div className={styles.demoViewport} inert>
        <div className={`${styles.demoCanvas} ${styles.terminal}`}>
          <div className="flex h-11 shrink-0 items-center gap-2 border-b border-border px-4">
            <Icon.terminal className="size-4" />
            Terminal
            <span className="text-muted-foreground">~/support-agent</span>
          </div>
          <div className="p-3 [&_[data-slot=terminal-result-body]>div]:max-h-none">
            <TerminalOutput output={lines.join("\n")} status="success" />
          </div>
        </div>
      </div>
    </div>
  );
}

function ChatDemo() {
  return (
    <div className={styles.demo}>
      <div className={styles.demoViewport} inert>
        <div className={`${styles.demoCanvas} ${styles.terminal}`}>
          <div className="flex h-11 shrink-0 items-center gap-2 border-b border-border px-4">
            <img alt="" className="size-4" src="/favicon.png" /> Overmind
          </div>
          <div className="flex flex-col gap-4 p-4 pr-8 text-sm">
            <div className="self-end rounded-md bg-muted px-3 py-2">
              Compare my latest evaluations.
            </div>
            <div className="flex items-center gap-2 text-muted-foreground">
              <Icon.evaluations className="size-4" /> Reviewing scores
            </div>
            <div className="flex items-center justify-between rounded-md border border-border bg-card p-3 text-muted-foreground">
              Send a follow-up… <Icon.send className="size-4" />
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

export function SetupPath({
  disabled,
  onChoose,
}: {
  disabled: boolean;
  onChoose: (step: "integrations" | "cli") => void;
}) {
  return (
    <>
      <PageHeader className={styles.heading} title="How would you like to use Overmind?" />
      <div className="grid gap-4 min-[761px]:grid-cols-2">
        {(
          [
            ["Chat UI", "Work with agents in the Console.", "integrations"],
            ["CLI", "Work from your terminal.", "cli"],
          ] as const
        ).map(([title, description, step]) => (
          <div
            className="relative min-w-0 overflow-hidden rounded-md border border-auth-border bg-background outline-1 outline-offset-2 outline-transparent transition-colors hover:outline-auth-text-label focus-within:outline-auth-text"
            key={step}
          >
            <div aria-hidden className={styles.pathPreview}>
              {step === "cli" ? <TerminalDemo compact /> : <ChatDemo />}
            </div>
            <div className="space-y-1 border-t border-auth-border p-4">
              <button
                className="flex w-full cursor-pointer items-center justify-between text-left text-base outline-none after:absolute after:inset-0 disabled:cursor-wait"
                disabled={disabled}
                onClick={() => onChoose(step)}
                type="button"
              >
                {title}
                <Icon.forward aria-hidden className="size-4 text-muted-foreground" />
              </button>
              <p className="text-sm text-muted-foreground">{description}</p>
            </div>
          </div>
        ))}
      </div>
    </>
  );
}

export function CliInstall() {
  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2 rounded-md border border-auth-border bg-background p-3 text-sm">
        <span aria-hidden className="text-muted-foreground">
          $
        </span>
        <code className="min-w-0 flex-1 break-words">{install}</code>
        <CodeCopyButton label="install command" source={install} />
      </div>
      <p className="text-sm text-muted-foreground">
        Run <code className="text-foreground">overmind --help</code> to check the installation.
      </p>
    </div>
  );
}
