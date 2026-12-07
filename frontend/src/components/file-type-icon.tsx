import { Icon } from "@/components/ui/icons";
import { cn } from "@/lib/utils";

const KINDS = [
  {
    accent: "text-cat-2",
    background: "bg-cat-2/15",
    extensions: ["csv", "tsv", "parquet", "xlsx", "xls"],
    icon: Icon.dataset,
  },
  {
    accent: "text-cat-3",
    background: "bg-cat-3/15",
    extensions: ["json", "jsonl", "ndjson", "js", "ts", "yaml", "yml", "sql"],
    icon: Icon.code,
  },
  {
    accent: "text-cat-5",
    background: "bg-cat-5/15",
    extensions: ["pdf", "docx", "doc"],
    icon: Icon.file,
  },
  { accent: "text-cat-3", background: "bg-cat-3/15", extensions: ["py"], icon: Icon.python },
  {
    accent: "text-cat-4",
    background: "bg-cat-4/15",
    extensions: ["png", "jpg", "jpeg", "webp", "gif", "svg"],
    icon: Icon.file,
  },
  { accent: "text-cat-1", background: "bg-cat-1/15", extensions: ["md", "txt"], icon: Icon.file },
  {
    accent: "text-cat-6",
    background: "bg-cat-6/15",
    extensions: ["gz", "zip", "tar"],
    icon: Icon.files,
  },
];
const OTHER = { accent: "text-muted-foreground", background: "bg-muted", icon: Icon.file };

export function fileTypeAppearance(filename: string) {
  const extension =
    filename
      .replace(/(\.[^.]+)\.gz$/i, "$1")
      .split(".")
      .at(-1)
      ?.toLowerCase() ?? "";
  return KINDS.find((entry) => entry.extensions.includes(extension)) ?? OTHER;
}

/** A file's icon, in the accent of what the file holds. */
export function FileTypeIcon({ className, filename }: { className?: string; filename: string }) {
  const kind = fileTypeAppearance(filename);
  return <kind.icon className={cn("shrink-0", kind.accent, className)} />;
}
