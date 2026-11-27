export type StatusTone = "success" | "warning" | "info" | "error" | "neutral"

export const TONE_CHIP: Record<StatusTone, string> = {
  error: "border-destructive/40 bg-destructive/10 text-destructive",
  info: "border-info/40 bg-info/10 text-info",
  // Tinted from `--muted-foreground`, not `--border`, so the chip edge clears contrast.
  neutral: "border-muted-foreground/50 bg-wash-raised text-muted-foreground",
  success: "border-success/40 bg-success/10 text-success",
  warning: "border-warning/40 bg-warning/10 text-warning",
}

export const TONE_TEXT: Record<StatusTone, string> = {
  error: "text-destructive",
  info: "text-info",
  neutral: "text-muted-foreground",
  success: "text-success",
  warning: "text-warning",
}

export const TONE_FILL: Record<StatusTone, string> = {
  error: "bg-destructive",
  info: "bg-info",
  neutral: "bg-muted-foreground/40",
  success: "bg-success",
  warning: "bg-warning",
}

export const CATEGORICAL_SLOT_COUNT = 6

export const seriesColor = (index: number): string =>
  `var(--cat-${(Math.abs(index) % CATEGORICAL_SLOT_COUNT) + 1})`

export const SERIES_COLORS: string[] = Array.from({ length: CATEGORICAL_SLOT_COUNT }, (_, i) =>
  seriesColor(i),
)

export function serviceColor(name: string): string {
  let hash = 0
  for (const char of name) hash = (hash * 33 + char.charCodeAt(0)) >>> 0
  return seriesColor(hash)
}
