/** A single stroke can have at most one action, including during IME conversion. */
export function cleanKey(e: KeyboardEvent, shifted = false, primary = false) {
  return !(
    e.defaultPrevented ||
    e.isComposing ||
    e.keyCode === 229 ||
    e.repeat ||
    (e.ctrlKey && e.metaKey) ||
    (!primary && (e.ctrlKey || e.metaKey)) ||
    e.altKey ||
    (!shifted && e.shiftKey)
  );
}

/** Scope document shortcuts to the active, unobstructed workspace. */
export function allowsShortcut(
  e: KeyboardEvent,
  shifted = false,
  primary = false,
) {
  if (!cleanKey(e, shifted, primary)) return false;
  if (
    document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]')
  )
    return false;
  if (
    e.target instanceof Element &&
    e.target.closest(
      "input,textarea,select,button,[contenteditable=true],summary,a[href],[role=button]",
    )
  )
    return false;
  return true;
}

export function viewCommand(e: KeyboardEvent) {
  if (!allowsShortcut(e, true)) return null;
  if (e.key === "?") return "help";
  if (e.shiftKey && (e.code === "KeyZ" || e.key.toLowerCase() === "z"))
    return "concentrate";
  if (e.shiftKey && (e.code === "Digit9" || e.key === "9")) return "object";
  if (!e.shiftKey && e.key.toLowerCase() === "v") return "original";
  return null;
}
