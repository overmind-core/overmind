import { Icon, type IconName } from "@/components/ui/icons";

export const libraryIcons = [
  ["robot-head", "Robot"],
  ["robot-standing", "Standing robot"],
  ["face-content", "Smile"],
  ["brain-outline", "Brain"],
  ["eye-open-filled", "Eye"],
  ["star-five-filled", "Star"],
  ["four-point-star", "Sparkle"],
  ["target-bullseye-01", "Bullseye"],
  ["crosshair-circle", "Crosshair"],
  ["globe-grid-circle", "Globe"],
  ["potion-bottle-flask", "Flask"],
  ["rocket-missile-diagonal", "Rocket"],
  ["diamond-gem-outline", "Diamond"],
  ["heart-filled-large", "Heart"],
  ["lotus-flower", "Lotus"],
  ["half-moon-crescent", "Moon"],
  ["sun-burst-spiky", "Sun"],
  ["flame-fire", "Flame"],
  ["key-simple", "Key"],
  ["gear-cog-circle", "Cog"],
  ["dice-cube-three", "Dice"],
  ["feather-leaf-filled", "Leaf"],
  ["cloud-lightning-bolt", "Storm"],
  ["shield-leaf-emblem", "Shield"],
] as const;

export const pixelIcons = [
  ["agent", "Agent"],
  ["eval", "Evaluation"],
  ["finetuning", "Training"],
  ["models", "Models"],
  ["dataset", "Dataset"],
  ["code", "Code"],
  ["analytics", "Analytics"],
  ["workshop", "Workshop"],
  ["algorithm", "Algorithm"],
  ["chart", "Chart"],
  ["docs", "Book"],
  ["file", "File"],
  ["folder", "Folder"],
  ["gitBranch", "Branch"],
  ["integrations", "Connections"],
  ["model", "Processor"],
  ["observability", "Observe"],
  ["project", "Box"],
  ["search", "Search"],
  ["server", "Server"],
  ["target", "Target"],
  ["terminal", "Terminal"],
  ["trophy", "Trophy"],
  ["zap", "Lightning"],
] as const satisfies readonly (readonly [IconName, string])[];

export function AgentIdentityIcon({ name, className }: { name?: string; className?: string }) {
  if (name?.startsWith("data:image/png;base64,"))
    return <img alt="" className={className} src={name} />;
  const library = libraryIcons.find(([id]) => name === `library:${id}`);
  if (library) return <img alt="" className={className} src={`/agent-icons/${library[0]}.svg`} />;
  const Glyph = Icon[pixelIcons.find(([value]) => value === name)?.[0] ?? "agent"];
  return <Glyph aria-hidden="true" className={className} />;
}
