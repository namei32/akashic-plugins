const NAMED_KEYSYMS = Object.freeze({
  Backspace: 0xff08,
  Tab: 0xff09,
  Enter: 0xff0d,
  Escape: 0xff1b,
  Home: 0xff50,
  ArrowLeft: 0xff51,
  ArrowUp: 0xff52,
  ArrowRight: 0xff53,
  ArrowDown: 0xff54,
  PageUp: 0xff55,
  PageDown: 0xff56,
  End: 0xff57,
  Insert: 0xff63,
  Delete: 0xffff,
  CapsLock: 0xffe5,
  NumLock: 0xff7f,
});

const CODE_KEYSYMS = Object.freeze({
  ShiftLeft: 0xffe1,
  ShiftRight: 0xffe2,
  ControlLeft: 0xffe3,
  ControlRight: 0xffe4,
  AltLeft: 0xffe9,
  AltRight: 0xffea,
  MetaLeft: 0xffeb,
  MetaRight: 0xffec,
});

/** Identify the two clipboard shortcuts that cross the browser boundary. */
export function clipboardShortcut(key, ctrlKey, metaKey, altKey) {
  if (altKey || (!ctrlKey && !metaKey)) return null;
  const value = key.toLowerCase();
  if (value === "c") return "copy";
  if (value === "v") return "paste";
  return null;
}

/** Build a Linux paste chord without leaving a host Meta key pressed remotely. */
export function pasteKeySequence(controlHeld, heldMetaCodes = []) {
  const control = keysymForKey("Control", "ControlLeft");
  const key = keysymForKey("v", "KeyV");
  if (control === null || key === null) throw new Error("paste key mapping is missing");
  const events = heldMetaCodes.map((code) => ({
    keysym: keysymForKey("Meta", code), code, down: false,
  }));
  if (events.some((event) => event.keysym === null)) {
    throw new Error("Meta key mapping is missing");
  }
  if (!controlHeld) events.push({ keysym: control, code: "ControlLeft", down: true });
  events.push(
    { keysym: key, code: "KeyV", down: true },
    { keysym: key, code: "KeyV", down: false },
  );
  if (!controlHeld) events.push({ keysym: control, code: "ControlLeft", down: false });
  for (const code of heldMetaCodes) {
    events.push({ keysym: keysymForKey("Meta", code), code, down: true });
  }
  return events;
}

const CONTROL_KEYS = new Set([
  "Backspace", "Tab", "Enter", "Escape", "Home", "ArrowLeft", "ArrowUp",
  "ArrowRight", "ArrowDown", "PageUp", "PageDown", "End", "Insert", "Delete",
  "CapsLock", "NumLock",
]);

const MAC_CTRL_LETTERS = new Set(["a", "c", "x", "z", "y", "f", "s", "p", "k", "b", "i", "u"]);

const IME_SWITCH_KEYS = new Set([
  "Lang1", "Lang2", "Eisu", "KanaMode", "Alphanumeric",
  "HangulMode", "HanjaMode", "Zenkaku", "Hankaku", "ZenkakuHankaku",
]);

const MODIFIER_CODES = new Set([
  "ShiftLeft", "ShiftRight", "ControlLeft", "ControlRight",
  "AltLeft", "AltRight", "MetaLeft", "MetaRight",
]);

/** Detect macOS / iOS / iPadOS where Command (Meta) plays the role of Linux Control. */
export function isMacPlatform(platform = "", userAgent = "") {
  return /mac|iphone|ipad|ipod/i.test(`${platform} ${userAgent}`);
}

/** Keys used by the host OS / IME to toggle English <-> Chinese; never preventDefault or forward remotely. */
export function isLocalImeSwitchKey(event, isMac = false) {
  const key = event.key || "";
  const code = event.code || "";
  if (IME_SWITCH_KEYS.has(key) || IME_SWITCH_KEYS.has(code)) return true;
  // On macOS, CapsLock is the primary Chinese/English toggle key; forwarding it toggles Linux CapsLock instead.
  if (isMac && (key === "CapsLock" || code === "CapsLock")) return true;
  // Ctrl+Space (macOS & Windows IME switch) and Mac Cmd+Space (input source / Spotlight).
  const isSpace = code === "Space" || key === " ";
  if (isSpace && event.ctrlKey && !event.metaKey) return true;
  if (isMac && isSpace && event.metaKey && !event.ctrlKey) return true;
  return false;
}

/** Pure modifier keys never need preventDefault(); letting them pass preserves Shift/Ctrl+Shift IME toggles. */
export function isModifierOnlyKey(event) {
  return MODIFIER_CODES.has(event.code || "");
}

/** Decide whether a keyboard event on Selkies' editable surfaces belongs to IME / mobile soft keyboard. */
export function shouldDeferToTextSurface(event, surfaceId, heldHasCode = false) {
  if (surfaceId !== "keyboard-input-assist" && surfaceId !== "overlayInput") return false;
  if (event.ctrlKey || event.altKey || event.metaKey) return false;
  const key = event.key || "";
  const isControl = CONTROL_KEYS.has(key) || /^F([1-9]|1[0-2])$/.test(key)
    || Object.hasOwn(CODE_KEYSYMS, event.code || "");
  if (surfaceId === "keyboard-input-assist") {
    if (isControl) return false;
    return event.type === "keydown" || !heldHasCode;
  }
  const isIme = Boolean(event.isComposing) || event.keyCode === 229
    || key === "Process" || key === "Unidentified";
  if (!isIme) return false;
  if (event.type === "keydown") return !isControl;
  return !heldHasCode;
}

/** Translate macOS Command / Option editing shortcuts into Linux X11 sequences or panel navigation. */
export function macShortcutAction(event) {
  const code = event.code || "";
  if (code === "MetaLeft" || code === "MetaRight") return { kind: "ignore" };
  const key = event.key || "";
  const lower = key.toLowerCase();

  if (event.altKey && !event.ctrlKey && !event.metaKey && key === "Backspace") {
    if (event.type !== "keydown") return { kind: "ignore" };
    return {
      kind: "keys",
      events: [
        { keysym: CODE_KEYSYMS.ControlLeft, code: "ControlLeft", down: true },
        { keysym: NAMED_KEYSYMS.Backspace, code: "Backspace", down: true },
        { keysym: NAMED_KEYSYMS.Backspace, code: "Backspace", down: false },
        { keysym: CODE_KEYSYMS.ControlLeft, code: "ControlLeft", down: false },
      ],
    };
  }

  if (!event.metaKey || event.ctrlKey || event.altKey) return null;
  if (event.type !== "keydown") return { kind: "ignore" };

  if (lower === "r") return { kind: "nav", action: "reload" };
  if (lower === "w") return { kind: "nav", action: "close" };
  if (key === "[") return { kind: "nav", action: "back" };
  if (key === "]") return { kind: "nav", action: "forward" };

  if (MAC_CTRL_LETTERS.has(lower)) {
    const sym = keysymForKey(lower, code);
    if (sym === null) return { kind: "ignore" };
    const seq = [{ keysym: CODE_KEYSYMS.ControlLeft, code: "ControlLeft", down: true }];
    if (event.shiftKey) seq.push({ keysym: CODE_KEYSYMS.ShiftLeft, code: "ShiftLeft", down: true });
    seq.push({ keysym: sym, code, down: true }, { keysym: sym, code, down: false });
    if (event.shiftKey) seq.push({ keysym: CODE_KEYSYMS.ShiftLeft, code: "ShiftLeft", down: false });
    seq.push({ keysym: CODE_KEYSYMS.ControlLeft, code: "ControlLeft", down: false });
    return { kind: "keys", events: seq };
  }

  if (key === "ArrowLeft" || key === "ArrowRight") {
    const navKey = key === "ArrowLeft" ? "Home" : "End";
    const navSym = NAMED_KEYSYMS[navKey];
    const seq = [];
    if (event.shiftKey) seq.push({ keysym: CODE_KEYSYMS.ShiftLeft, code: "ShiftLeft", down: true });
    seq.push({ keysym: navSym, code: navKey, down: true }, { keysym: navSym, code: navKey, down: false });
    if (event.shiftKey) seq.push({ keysym: CODE_KEYSYMS.ShiftLeft, code: "ShiftLeft", down: false });
    return { kind: "keys", events: seq };
  }

  if (key === "Backspace") {
    return {
      kind: "keys",
      events: [
        { keysym: CODE_KEYSYMS.ShiftLeft, code: "ShiftLeft", down: true },
        { keysym: NAMED_KEYSYMS.Home, code: "Home", down: true },
        { keysym: NAMED_KEYSYMS.Home, code: "Home", down: false },
        { keysym: CODE_KEYSYMS.ShiftLeft, code: "ShiftLeft", down: false },
        { keysym: NAMED_KEYSYMS.Backspace, code: "Backspace", down: true },
        { keysym: NAMED_KEYSYMS.Backspace, code: "Backspace", down: false },
      ],
    };
  }

  return null;
}

/** Map one browser keyboard event to the X11 keysym carried by RFB. */
export function keysymForKey(key, code = "") {
  if (Object.hasOwn(CODE_KEYSYMS, code)) return CODE_KEYSYMS[code];
  if (Object.hasOwn(NAMED_KEYSYMS, key)) return NAMED_KEYSYMS[key];
  const functionKey = /^F([1-9]|1[0-2])$/.exec(key);
  if (functionKey) return 0xffbe + Number(functionKey[1]) - 1;
  const points = [...key];
  if (points.length !== 1) return null;
  const value = points[0].codePointAt(0);
  if (value === undefined) return null;
  return value <= 0xff ? value : 0x01000000 | value;
}
