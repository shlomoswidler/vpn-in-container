#!/usr/bin/env python3
"""Check that an Openbox rc.xml keeps the window border off and has no Alt+drag binding.

The firefox service's image writes its Openbox config to /var/run/openbox/rc.xml at start (its
/etc/cont-init.d/10-openbox.sh). That config must keep two settings that this repo once made
with init scripts of its own, so that a future image cannot bring the old behavior back:

- Exactly one theme/keepBorder, with the text `no`. With `yes`, Openbox keeps a 1px top
  border on the maximized, undecorated Firefox window, a strip over which the pointer shows
  Openbox's cursor instead of Firefox's, and Firefox's window starts 1px lower.
- No mouse context named Frame, and no Alt+drag binding in any mouse context. The old Frame
  context bound Alt+Left drag to Move and Alt+Right drag to Resize anywhere on a window: both
  grab the pointer for a move or resize of the maximized window, and Alt+Right drag also
  unmaximizes Firefox.

Openbox reads a context's name as a whitespace-separated list of context names and compares
each without regard to case (checked against the image's Openbox: `frame Root Client` and
`FRAME Root Client` are read without complaint, `Bogus Root Client` is not), so a context named
`frame` or `Client Frame` counts as Frame. A binding is an Alt+drag when its action attribute is
`drag` in any case, with any whitespace around it, and its button attribute, a whitespace-
separated list of buttons, has one whose modifiers (each part before the last `-`) include Alt:
`A`, `Alt` or `Mod1` in any case, alone or with others, as in `C-A-Left`.

This reads the generated rc.xml, not the image's template of it: the template is not valid XML
until 10-openbox.sh substitutes its `%MAIN_APP_WINDOW_MATCH_CRITERIAS%` placeholder. The unit
tests (tests/test_openbox_guard.py) run it on tests/fixtures/openbox-rc.xml, a copy of the
image's generated file, and the e2e suite runs it on the running container's file.

It exits 0 and prints nothing if all of the above holds; otherwise it prints one reason per
line on standard output and exits 1. A file that cannot be read or parsed, or whose root element
is not Openbox's openbox_config, is one reason. Given other than one argument, it prints its
usage on standard error and exits 2.

Usage: python3 -I tests/openbox_guard.py RC_XML
"""

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NAMESPACE = "http://openbox.org/3.4/rc"
NS = {"ob": NAMESPACE}
ROOT_TAG = f"{{{NAMESPACE}}}openbox_config"
ALT_MODIFIERS = frozenset({"a", "alt", "mod1"})


def is_frame_context(name: str) -> bool:
    """Whether a mouse context named NAME (a list of context names) includes Frame."""
    return any(part.lower() == "frame" for part in name.split())


def is_drag(action: str | None) -> bool:
    """Whether a mousebind's action attribute (None if it has none) is a drag."""
    return action is not None and action.strip().lower() == "drag"


def has_alt(button: str | None) -> bool:
    """Whether a mousebind's button attribute (None if it has none) has a button with Alt."""
    if button is None:
        return False
    return any(
        modifier.lower() in ALT_MODIFIERS
        for spec in button.split()
        for modifier in spec.split("-")[:-1]
    )


def describe(bind: ET.Element) -> str:
    """BIND's button and action attributes, and the names of its actions."""
    actions = ", ".join(str(action.get("name")) for action in bind.iterfind("ob:action", NS))
    return f'button="{bind.get("button")}" action="{bind.get("action")}" ({actions})'


def problems(path: Path) -> list[str]:
    """What is wrong with the Openbox config at PATH, one reason each; [] if nothing."""
    try:
        root = ET.parse(path).getroot()
    except OSError as err:
        return [f"cannot read {path}: {err}"]
    except ET.ParseError as err:
        return [f"cannot parse {path}: {err}"]
    if root.tag != ROOT_TAG:
        return [f"the root element of {path} is {root.tag}, not {ROOT_TAG}"]
    found = []
    keep_borders = root.findall("ob:theme/ob:keepBorder", NS)
    if not keep_borders:
        found.append("there is no theme/keepBorder")
    elif len(keep_borders) > 1:
        found.append(f"there are {len(keep_borders)} theme/keepBorder elements, not one")
    else:
        text = (keep_borders[0].text or "").strip()
        if text != "no":
            found.append(f'theme/keepBorder is "{text}", not "no"')
    for context in root.iterfind("ob:mouse/ob:context", NS):
        name = context.get("name", "")
        if is_frame_context(name):
            found.append(f'there is a Frame mouse context: <context name="{name}">')
        for bind in context.iterfind("ob:mousebind", NS):
            if is_drag(bind.get("action")) and has_alt(bind.get("button")):
                found.append(f'mouse context "{name}" has an Alt+drag binding: {describe(bind)}')
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} RC_XML", file=sys.stderr)
        return 2
    found = problems(Path(argv[1]))
    for problem in found:
        print(problem)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
