export interface MonitorEvent {
  assessment?: { label: string; tone: "done" | "neutral" | "warn" | "error" };
  id: string;
  title: string;
  at: string | Date;
  actor: string;
  state?: string;
  reason?: string;
  details?: string[];
  comparisonLabel?: string;
  metrics?: {
    id: string;
    label: string;
    current: string;
    previous?: string;
    tone?: "success" | "error" | "neutral";
  }[];
  evidence?: string[];
  node?: string;
  run?: string;
}
