import type { ComponentType, SVGProps } from "react";
export type IconSvgElement = ComponentType<SVGProps<SVGSVGElement>>;
export function ComponentIcon({
  icon: Glyph,
  strokeWidth: _,
  ...props
}: SVGProps<SVGSVGElement> & { icon: IconSvgElement }) {
  return <Glyph {...props} />;
}
