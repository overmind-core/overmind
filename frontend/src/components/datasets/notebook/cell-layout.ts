export function workshopCellWidth(canvasWidth: number, compact: boolean) {
  return Math.max(1, Math.min(1280, canvasWidth) - 40 - (compact ? 8 : 16));
}
