export function clipboardShortcut(
  key: string,
  ctrlKey: boolean,
  metaKey: boolean,
  altKey: boolean,
): "copy" | "paste" | null;
export function pasteKeySequence(
  controlHeld: boolean,
  heldMetaCodes?: string[],
): Array<{ keysym: number; code: string; down: boolean }>;
export function isMacPlatform(platform?: string, userAgent?: string): boolean;
export function isLocalImeSwitchKey(
  event: Pick<KeyboardEvent, "key" | "code" | "ctrlKey" | "altKey" | "metaKey">,
  isMac?: boolean,
): boolean;
export function isModifierOnlyKey(event: Pick<KeyboardEvent, "code">): boolean;
export function shouldDeferToTextSurface(
  event: Pick<KeyboardEvent, "type" | "key" | "code" | "keyCode" | "isComposing" | "ctrlKey" | "altKey" | "metaKey">,
  surfaceId: string,
  heldHasCode?: boolean,
): boolean;
export function macShortcutAction(
  event: Pick<KeyboardEvent, "type" | "key" | "code" | "ctrlKey" | "altKey" | "metaKey" | "shiftKey">,
):
  | { kind: "ignore" }
  | { kind: "nav"; action: "reload" | "close" | "back" | "forward" }
  | { kind: "keys"; events: Array<{ keysym: number; code: string; down: boolean }> }
  | null;
export function keysymForKey(key: string, code?: string): number | null;
