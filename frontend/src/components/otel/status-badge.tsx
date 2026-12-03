import { Badge } from "@/components/ui/badge";

export function StatusBadge({ code }: { code: number }) {
  if (code === 2) return <Badge variant="error">Error</Badge>;
  if (code === 1) return <Badge variant="success">OK</Badge>;
  return <Badge variant="neutral">Unset</Badge>;
}
