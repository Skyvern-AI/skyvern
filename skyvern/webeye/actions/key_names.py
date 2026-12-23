ENTER_KEY_ALIASES = ("enter", "return")

_KEY_ALIASES = {
    "space": " ",
    "ctrl": "Control",
    "backspace": "Backspace",
    "pagedown": "PageDown",
    "pageup": "PageUp",
    "tab": "Tab",
    "shift": "Shift",
    "arrowleft": "ArrowLeft",
    "left": "ArrowLeft",
    "arrowright": "ArrowRight",
    "right": "ArrowRight",
    "arrowup": "ArrowUp",
    "up": "ArrowUp",
    "arrowdown": "ArrowDown",
    "down": "ArrowDown",
    "home": "Home",
    "end": "End",
    "delete": "Delete",
    "esc": "Escape",
    "alt": "Alt",
}

# What a log keeps of a key press that typed a character: that it typed one, not which one.
TYPED_CHARACTER = "a character"

# Lower case: clients also send spellings that the browser refuses, and a refused "cmd+v" stays readable in a log.
_SHORTCUT_MODIFIERS = frozenset(
    {
        "control",
        "controlleft",
        "controlright",
        "meta",
        "metaleft",
        "metaright",
        "cmd",
        "command",
        "controlormeta",
    }
)

# Alt types characters of its own: Option+a on macOS, and Control+Alt is AltGr on many keyboard layouts.
_ALT_KEYS = frozenset({"alt", "altleft", "altright", "altgraph", "option"})

# Only the keys that type nothing are listed, so an unknown name counts as a character.
NON_TYPING_KEYS = _SHORTCUT_MODIFIERS | {
    *_ALT_KEYS,
    "enter",
    "numpadenter",
    "tab",
    "escape",
    "backspace",
    "delete",
    "insert",
    "home",
    "end",
    "pageup",
    "pagedown",
    "arrowup",
    "arrowdown",
    "arrowleft",
    "arrowright",
    "shift",
    "shiftleft",
    "shiftright",
    "capslock",
    "numlock",
    "scrolllock",
    "printscreen",
    "pause",
    "contextmenu",
    "audiovolumemute",
    "audiovolumedown",
    "audiovolumeup",
    "mediatracknext",
    "mediatrackprevious",
    "mediaplaypause",
    *(f"f{number}" for number in range(1, 25)),
}


def normalize_key_name(key: str) -> str:
    """Map a loosely written key name (any case, common short forms) to the name Playwright accepts."""
    key_lower_case = key.lower()
    if key_lower_case in ENTER_KEY_ALIASES:
        return "Enter"
    if key_lower_case in _KEY_ALIASES:
        return _KEY_ALIASES[key_lower_case]
    if key_lower_case.startswith("f") and key_lower_case[1:].isdigit():
        return key_lower_case.upper()
    return key


def split_key_chord(chord: str) -> list[str]:
    # "+" joins a chord's keys and is also a key itself, so "Control++" is Control then "+".
    if chord == "+":
        return ["+"]
    if chord.endswith("++"):
        return chord[:-2].split("+") + ["+"]
    return chord.split("+")


def normalize_key_chord(chord: str) -> str:
    return "+".join(normalize_key_name(part) for part in split_key_chord(chord))


def key_writes_character(chord: str) -> bool:
    names = [normalize_key_name(part).lower() for part in split_key_chord(chord)]
    for name in names:
        if name in _SHORTCUT_MODIFIERS and _ALT_KEYS.isdisjoint(names):
            # Without Alt, the browser types nothing while one of these is held; Shift alone still types.
            return False
        if name not in NON_TYPING_KEYS:
            return True
    return False
