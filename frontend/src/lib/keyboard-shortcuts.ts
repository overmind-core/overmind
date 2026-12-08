export const navigationKeys: Record<string, string> = {
  "/": "b",
  "/agent": "a",
  "/datasets": "d",
  "/evaluations": "e",
  "/inference": "i",
  "/integrations": "j",
  "/observability": "o",
  "/projects": "p",
  "/settings": "s",
  "/telemetry/graph": "g",
  "/telemetry/reporting": "r",
  "/training": "u",
};

export function isTypingTarget(target: EventTarget | null) {
  return (
    target instanceof HTMLElement &&
    !!target.closest(
      'input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"], .monaco-editor, .cm-editor'
    )
  );
}

export function isCommand(event: KeyboardEvent, key: string) {
  const mac = /Mac|iPhone|iPad/.test(navigator.platform);
  return (
    !event.defaultPrevented &&
    !event.repeat &&
    !event.isComposing &&
    (mac ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey) &&
    !event.altKey &&
    !event.shiftKey &&
    event.key.toLowerCase() === key
  );
}
