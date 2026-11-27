"""Tests for tests/openbox_guard.py: Openbox keeps the border off and has no Alt+drag binding.

Runs the check on tests/fixtures/openbox-rc.xml and on temporary copies of it with one change
each, through its problems() function and through its command line. Each copy is checked for
the change before the check runs on it, so a test cannot pass on an edit that did not apply.
Run: python3 -m unittest discover -s tests

The fixture is the unmodified /var/run/openbox/rc.xml that the firefox service's image
generates at start (its /etc/cont-init.d/10-openbox.sh). After changing the image in
docker-compose.yml, regenerate it from the repository root:

    IMAGE=$(docker compose --env-file .env.example config --format json | python3 -I -c \\
        'import json, sys; print(json.load(sys.stdin)["services"]["firefox"]["image"])')
    docker run -d --rm --network none --name openbox-rc-capture "$IMAGE"
    until docker logs openbox-rc-capture 2>&1 | grep -q '10-openbox.sh: terminated successfully'
    do sleep 1; done
    docker cp openbox-rc-capture:/var/run/openbox/rc.xml tests/fixtures/openbox-rc.xml
    docker rm -f openbox-rc-capture

(`docker compose config` needs PUID and PGID exported, for example PUID=$(id -u) PGID=$(id -g).)
If the new image's own config then fails test_the_images_own_config_passes, the image brought
back what the check guards against: see tests/openbox_guard.py.
"""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "tests" / "openbox_guard.py"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "openbox-rc.xml"

NS = {"ob": "http://openbox.org/3.4/rc"}


def load_module():
    spec = importlib.util.spec_from_file_location("openbox_guard", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load_module()

# The mouse context of the image's config before v26.11.3 (jlesage/firefox v26.11.1), which
# this repo's init scripts removed: Alt+Left drag to Move, Alt+Right drag to Resize. Copied
# exactly from that image's generated rc.xml, the trailing space after one </mousebind> included.
FRAME_CONTEXT = (
    '  <context name="Frame">\n'
    '    <mousebind button="A-Left" action="Press">\n'
    '      <action name="Focus"/>\n'
    '      <action name="Raise"/>\n'
    "    </mousebind>\n"
    '    <mousebind button="A-Left" action="Click">\n'
    '      <action name="Unshade"/>\n'
    "    </mousebind>\n"
    '    <mousebind button="A-Left" action="Drag">\n'
    '      <action name="Move"/>\n'
    "    </mousebind>\n"
    "\n"
    '    <mousebind button="A-Right" action="Press">\n'
    '      <action name="Focus"/>\n'
    '      <action name="Raise"/>\n'
    '      <action name="Unshade"/>\n'
    "    </mousebind>\n"
    '    <mousebind button="A-Right" action="Drag">\n'
    '      <action name="Resize"/>\n'
    "    </mousebind> \n"
    "\n"
    '    <mousebind button="A-Middle" action="Press">\n'
    '      <action name="Lower"/>\n'
    '      <action name="FocusToBottom"/>\n'
    '      <action name="Unfocus"/>\n'
    "    </mousebind>\n"
    "  </context>\n"
)
# Where that context was, just before the Titlebar context.
TITLEBAR_CONTEXT = '  <context name="Titlebar">\n'
KEEP_BORDER = "  <keepBorder>no</keepBorder>\n"


def mouse_contexts(root: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in root.iterfind("ob:mouse/ob:context", NS) if c.get("name") == name]


def bindings(context: ET.Element) -> set[tuple[str, str, tuple[str, ...]]]:
    """(button, action, (action names...)) for each mousebind in a context."""
    return {
        (bind.get("button"), bind.get("action"),
         tuple(a.get("name") for a in bind.iterfind("ob:action", NS)))
        for bind in context.iterfind("ob:mousebind", NS)
    }  # fmt: skip


def alt_drag(context_name: str, button: str, action: str, actions: str) -> str:
    """The guard's reason for an Alt+drag binding: BUTTON, ACTION, ACTIONS (their names)."""
    binding = f'button="{button}" action="{action}" ({actions})'
    return f'mouse context "{context_name}" has an Alt+drag binding: {binding}'


class OpenboxGuardTests(unittest.TestCase):
    def setUp(self):
        self.original = FIXTURE.read_text()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rc = Path(tmp.name) / "rc.xml"

    def replaced(self, old: str, new: str) -> str:
        """The fixture with its one OLD replaced by NEW."""
        self.assertEqual(self.original.count(old), 1, old)
        return self.original.replace(old, new)

    def check(self, rc_text: str) -> list[str]:
        """The guard's problems with RC_TEXT, written to a temporary rc.xml."""
        self.rc.write_text(rc_text)
        return guard.problems(self.rc)

    def run_guard(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            capture_output=True, text=True, timeout=30, check=False,
        )  # fmt: skip

    def with_bind(self, context_name: str, button: str, action: str) -> str:
        """The fixture with one more binding in its CONTEXT_NAME context: BUTTON, ACTION, Move."""
        start = f'  <context name="{context_name}">\n'
        bind = (
            f'    <mousebind button="{button}" action="{action}">\n'
            '      <action name="Move"/>\n'
            "    </mousebind>\n"
        )
        text = self.replaced(start, start + bind)
        # Where Openbox would read it: a binding of that context.
        (context,) = mouse_contexts(ET.fromstring(text), context_name)
        self.assertIn((button, action, ("Move",)), bindings(context))
        return text

    # The fixture must be the image's config with what the guard checks, or the tests prove
    # nothing.
    def test_fixture_has_the_settings_the_guard_checks(self):
        root = ET.fromstring(self.original)
        self.assertEqual(self.original.count(KEEP_BORDER), 1)
        self.assertEqual([e.text for e in root.iterfind("ob:theme/ob:keepBorder", NS)], ["no"])
        self.assertEqual(mouse_contexts(root, "Frame"), [])
        for name in ("Client", "Root", "Titlebar"):
            with self.subTest(context=name):
                self.assertEqual(len(mouse_contexts(root, name)), 1)

    def test_the_images_own_config_passes(self):
        self.assertEqual(guard.problems(FIXTURE), [])

    def test_fails_when_keepborder_is_yes(self):
        found = self.check(self.replaced(KEEP_BORDER, "  <keepBorder>yes</keepBorder>\n"))
        self.assertEqual(found, ['theme/keepBorder is "yes", not "no"'])

    def test_fails_when_keepborder_is_missing(self):
        found = self.check(self.replaced(KEEP_BORDER, ""))
        self.assertEqual(found, ["there is no theme/keepBorder"])

    def test_fails_when_there_are_two_keepborder_elements(self):
        # Both say no, but the guard does not choose between them.
        found = self.check(self.replaced(KEEP_BORDER, KEEP_BORDER + KEEP_BORDER))
        self.assertEqual(found, ["there are 2 theme/keepBorder elements, not one"])

    def test_fails_when_the_old_frame_context_is_put_back(self):
        text = self.replaced(TITLEBAR_CONTEXT, FRAME_CONTEXT + "\n" + TITLEBAR_CONTEXT)
        (frame,) = mouse_contexts(ET.fromstring(text), "Frame")
        self.assertLessEqual(
            {("A-Left", "Drag", ("Move",)), ("A-Right", "Drag", ("Resize",))}, bindings(frame)
        )
        self.assertEqual(
            self.check(text),
            [
                'there is a Frame mouse context: <context name="Frame">',
                alt_drag("Frame", "A-Left", "Drag", "Move"),
                alt_drag("Frame", "A-Right", "Drag", "Resize"),
            ],
        )

    def test_fails_for_a_frame_context_however_openbox_would_read_it(self):
        # Openbox reads a context's name as a list of names and compares each without regard
        # to case. An empty Frame context binds nothing, but is not the image's config either.
        for name in ("frame", "FRAME", "Client Frame", " Frame "):
            with self.subTest(name=name):
                text = self.replaced(
                    TITLEBAR_CONTEXT,
                    f'  <context name="{name}">\n  </context>\n' + TITLEBAR_CONTEXT,
                )
                self.assertEqual(
                    self.check(text), [f'there is a Frame mouse context: <context name="{name}">']
                )

    def test_a_context_name_that_only_contains_frame_is_not_frame(self):
        text = self.replaced(
            TITLEBAR_CONTEXT, '  <context name="Frames">\n  </context>\n' + TITLEBAR_CONTEXT
        )
        self.assertEqual(self.check(text), [])

    def test_fails_for_every_way_openbox_reads_an_alt_drag(self):
        # Openbox compares the action and each modifier without regard to case, reads a
        # button attribute as a space-separated list, and takes A, Alt or Mod1 for Alt.
        for button, action in (
            ("A-Left", "Drag"),
            ("a-left", "drag"),
            ("Alt-Right", "Drag"),
            ("Mod1-Middle", "DRAG"),
            ("C-A-Left", "Drag"),
            ("A-S-Button8", "Drag"),
            ("W-Left A-Left", "Drag"),
            ("A-Left", " Drag "),
        ):
            with self.subTest(button=button, action=action):
                found = self.check(self.with_bind("Client", button, action))
                self.assertEqual(found, [alt_drag("Client", button, action, "Move")])

    def test_fails_for_an_alt_drag_in_any_context(self):
        for context_name in ("Root", "Titlebar", "TRCorner BRCorner TLCorner BLCorner"):
            with self.subTest(context=context_name):
                found = self.check(self.with_bind(context_name, "A-Left", "Drag"))
                self.assertEqual(found, [alt_drag(context_name, "A-Left", "Drag", "Move")])

    def test_passes_drags_without_alt_and_alt_bindings_that_are_not_drags(self):
        for button, action in (
            ("W-Left", "Drag"),
            ("S-Left", "Drag"),
            ("Left", "Drag"),
            ("A-Left", "Press"),
            ("A-Left", "Click"),
            ("A-Left", "DoubleClick"),
        ):
            with self.subTest(button=button, action=action):
                self.assertEqual(self.check(self.with_bind("Client", button, action)), [])

    def test_fails_on_a_missing_file(self):
        found = guard.problems(self.rc)
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].startswith(f"cannot read {self.rc}: "), found)

    def test_fails_on_a_file_that_is_not_xml(self):
        # The image's template, before 10-openbox.sh substitutes its placeholder, is such a
        # file; here, the fixture cut off in the middle.
        found = self.check(self.original[: len(self.original) // 2])
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].startswith(f"cannot parse {self.rc}: "), found)

    def test_fails_on_xml_that_is_not_an_openbox_config(self):
        found = self.check("<openbox_config/>\n")
        expected = "{http://openbox.org/3.4/rc}openbox_config"
        self.assertEqual(
            found, [f"the root element of {self.rc} is openbox_config, not {expected}"]
        )

    def test_command_line_passes_the_fixture_silently(self):
        result = self.run_guard(str(FIXTURE))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_command_line_prints_each_reason_and_exits_1(self):
        self.rc.write_text(
            self.replaced(KEEP_BORDER, "  <keepBorder>yes</keepBorder>\n").replace(
                TITLEBAR_CONTEXT, FRAME_CONTEXT + "\n" + TITLEBAR_CONTEXT
            )
        )
        result = self.run_guard(str(self.rc))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout,
            'theme/keepBorder is "yes", not "no"\n'
            'there is a Frame mouse context: <context name="Frame">\n'
            f"{alt_drag('Frame', 'A-Left', 'Drag', 'Move')}\n"
            f"{alt_drag('Frame', 'A-Right', 'Drag', 'Resize')}\n",
        )

    def test_command_line_exits_1_on_a_missing_file(self):
        result = self.run_guard(str(self.rc))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertTrue(result.stdout.startswith(f"cannot read {self.rc}: "), result.stdout)
        self.assertEqual(result.stdout.count("\n"), 1, result.stdout)

    def test_command_line_exits_2_on_wrong_arguments(self):
        for args in ((), (str(FIXTURE), str(FIXTURE))):
            with self.subTest(args=args):
                result = self.run_guard(*args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, f"usage: {SCRIPT} RC_XML\n")


if __name__ == "__main__":
    unittest.main()
