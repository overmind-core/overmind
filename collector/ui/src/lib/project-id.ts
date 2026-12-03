const ULID_PATTERN = /^[0-9A-HJKMNP-TV-Z]{26}$/i

export function canonicalProjectId(value: string): string | null {
  const trimmed = value.trim()
  if (!ULID_PATTERN.test(trimmed)) return null
  return trimmed.toUpperCase()
}

/** Puts `projectId` in the first path segment, replacing an existing project segment. */
export function pathForProject(pathname: string, projectId: string): string {
  const segments = pathname.split("/").filter(Boolean)
  const tail = segments[0] && canonicalProjectId(segments[0]) ? segments.slice(1) : segments
  return `/${[projectId, ...tail].join("/")}`
}
