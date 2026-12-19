import { describe, expect, it } from "vitest";
import { allowsShortcut, viewCommand } from "./shortcuts";

describe("workspace keyboard routing", () => {
  it("reserves modified commands without firing their unmodified actions", () => {
    const key = new KeyboardEvent("keydown", {
      shiftKey: true,
      key: "Z",
      code: "KeyZ",
    });
    expect(viewCommand(key)).toBe("concentrate");
    expect(allowsShortcut(key)).toBe(false);
    expect(
      viewCommand(
        new KeyboardEvent("keydown", {
          shiftKey: true,
          key: "(",
          code: "Digit9",
        }),
      ),
    ).toBe("object");
    expect(
      viewCommand(new KeyboardEvent("keydown", { key: "Tab" })),
    ).toBeNull();
    expect(viewCommand(new KeyboardEvent("keydown", { key: "f" }))).toBeNull();
  });
  it("does not react when typing, composing, repeating or when another dialog is open", () => {
    for (const opts of [
      { isComposing: true },
      { repeat: true },
      { metaKey: true },
      { ctrlKey: true },
      { altKey: true },
    ])
      expect(
        viewCommand(new KeyboardEvent("keydown", { key: "v", ...opts })),
      ).toBeNull();
    const button = document.createElement("button");
    const event = new KeyboardEvent("keydown", { key: "v" });
    button.dispatchEvent(event);
    expect(viewCommand(event)).toBeNull();
    const modal = document.body.appendChild(document.createElement("dialog"));
    modal.open = true;
    try {
      expect(
        viewCommand(new KeyboardEvent("keydown", { key: "v" })),
      ).toBeNull();
    } finally {
      modal.remove();
    }
  });
});
