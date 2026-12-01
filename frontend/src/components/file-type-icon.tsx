import { Icon } from "@/components/ui/icons";
import { cn } from "@/lib/utils";

const KINDS = [
  { cat: "cat-2", extensions: ["csv", "tsv", "parquet", "xlsx", "xls"], icon: Icon.dataset },
  {
    cat: "cat-3",
    extensions: ["json", "jsonl", "ndjson", "js", "ts", "yaml", "yml", "sql"],
    icon: Icon.code,
  },
  { cat: "cat-3", extensions: ["py"], icon: Icon.python },
  { cat: "cat-5", extensions: ["pdf", "docx", "doc"], icon: Icon.file },
  { cat: "cat-4", extensions: ["png", "jpg", "jpeg", "webp", "gif", "svg"], icon: Icon.file },
  { cat: "cat-1", extensions: ["md", "txt"], icon: Icon.file },
  { cat: "cat-6", extensions: ["gz", "zip", "tar"], icon: Icon.files },
];

// Full class names, so Tailwind sees each one.
const TONE: Record<string, { accent: string; background: string }> = {
  "cat-1": { accent: "text-cat-1", background: "bg-cat-1/15" },
  "cat-2": { accent: "text-cat-2", background: "bg-cat-2/15" },
  "cat-3": { accent: "text-cat-3", background: "bg-cat-3/15" },
  "cat-4": { accent: "text-cat-4", background: "bg-cat-4/15" },
  "cat-5": { accent: "text-cat-5", background: "bg-cat-5/15" },
  "cat-6": { accent: "text-cat-6", background: "bg-cat-6/15" },
};
const OTHER = { accent: "text-muted-foreground", background: "bg-muted", icon: Icon.file };

/** Icon and tones for what a file holds; `x.csv.gz` reads as csv. */
export function fileTypeAppearance(filename: string) {
  const extension =
    filename
      .replace(/(\.[^.]+)\.gz$/i, "$1")
      .split(".")
      .at(-1)
      ?.toLowerCase() ?? "";
  const kind = KINDS.find((entry) => entry.extensions.includes(extension));
  return kind ? { ...TONE[kind.cat], icon: kind.icon } : OTHER;
}

/** A file's icon, in the accent of what the file holds. */
export function FileTypeIcon({ className, filename }: { className?: string; filename: string }) {
  const kind = fileTypeAppearance(filename);
  return <kind.icon className={cn("shrink-0", kind.accent, className)} />;
}
