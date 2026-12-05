import { WorkshopSwitcher } from "@/components/datasets/workshop-sidebar";
import { Button } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import { Icon } from "@/components/ui/icons";

export function NotebookControls({
  showMinimap,
  onToggleMinimap,
}: {
  showMinimap: boolean;
  onToggleMinimap?: () => void;
}) {
  return (
    <nav
      aria-label="Workshop controls"
      className="pointer-events-none absolute top-16 right-3 z-10"
    >
      <ButtonGroup aria-label="Workshop canvas actions" className="pointer-events-auto">
        <WorkshopSwitcher iconOnly />
        {onToggleMinimap && (
          <Button
            aria-label={showMinimap ? "Hide minimap" : "Show minimap"}
            aria-pressed={showMinimap}
            className={showMinimap ? "bg-accent" : undefined}
            onClick={onToggleMinimap}
            size="icon-sm"
            title={showMinimap ? "Hide minimap" : "Show minimap"}
            variant="ghost"
          >
            <Icon.minimap />
          </Button>
        )}
      </ButtonGroup>
    </nav>
  );
}
