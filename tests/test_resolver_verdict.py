"""Tests for the stack suite's resolver identity check.

tests/stack/resolver_verdict.py decides the verdict from the whoami answers and the resolvers'
autonomous system numbers; lookup_asn in tests/stack/run.sh finds those numbers, asking again
when a lookup finds none (5 tries, 2, 4, 8 and 16 s apart). The function is taken out of
run.sh as it is and run in bash with a stand-in for asn_of (the DNS lookup) and for sleep (which
records the waits instead), so these tests run the suite's own code without a network.

The addresses are the ones seen on 2026-11-28: Cloudflare's resolver 2400:cb00:601:1024::ac47:ddae
(announced in 2400:cb00:601::/48 by AS13335), the VPN exit 185.98.170.2 and its client subnet
185.98.170.0/24.
Run: python3 -m unittest discover -s tests
"""

import importlib.util
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

STACK = Path(__file__).resolve().parent / "stack"
VERDICT = STACK / "resolver_verdict.py"
RUN_SH = STACK / "run.sh"

spec = importlib.util.spec_from_file_location("resolver_verdict", VERDICT)
assert spec is not None and spec.loader is not None
resolver_verdict = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver_verdict)

CLOUDFLARE_NS = "2400:cb00:601:1024::ac47:ddae"
VPN_WHOAMI = f"ecs 185.98.170.0/24/24\nip 185.98.170.37\nns {CLOUDFLARE_NS}"
HOST_WHOAMI = "ecs 192.0.2.0/24/24\nip 192.0.2.10\nns 198.51.100.53"
HOST_IP = "192.0.2.10"
VPN_IP = "185.98.170.2"


def verdict(**overrides: str) -> str:
    args = {
        "asns": " 13335",
        "vpn_whoami": VPN_WHOAMI,
        "vpn_asn": "13335",
        "vpn_asn_error": "",
        "host_whoami": HOST_WHOAMI,
        "host_asn": "64500",
        "host_ip": HOST_IP,
        "vpn_ip": VPN_IP,
        "providers": "cloudflare",
    }
    args.update(overrides)
    return resolver_verdict.verdict(**args)


class VerdictTest(unittest.TestCase):
    def test_provider_resolver_with_the_vpn_subnet_passes(self):
        self.assertEqual(
            verdict(),
            f"OK {CLOUDFLARE_NS} (AS13335, cloudflare), client subnet 185.98.170.0/24 (the VPN exit network)",
        )

    def test_a_lookup_that_found_no_number_is_inconclusive(self):
        # The failure seen on 2026-11-28: the resolver was Cloudflare's, but the lookup of its
        # autonomous system came back empty. That says nothing about the resolver.
        result = verdict(vpn_asn="", vpn_asn_error="5 tries; the last failed: timed out")
        self.assertTrue(result.startswith("FAIL inconclusive: "), result)
        self.assertIn(CLOUDFLARE_NS, result)
        self.assertIn("5 tries; the last failed: timed out", result)
        self.assertNotIn("not cloudflare", result)

    def test_an_empty_number_without_a_reason_is_still_inconclusive(self):
        result = verdict(vpn_asn="", vpn_asn_error="")
        self.assertTrue(result.startswith("FAIL inconclusive: "), result)
        self.assertIn("no reason given", result)

    def test_a_resolver_of_another_operator_fails(self):
        result = verdict(vpn_asn="64501")
        self.assertEqual(
            result,
            f"FAIL the resolver seen through 127.0.0.1 is {CLOUDFLARE_NS} (AS64501), not cloudflare (AS13335)",
        )

    def test_no_whoami_answer_through_the_vpn_fails(self):
        self.assertEqual(verdict(vpn_whoami=""), "FAIL no whoami answer through 127.0.0.1: ''")

    def test_the_host_network_passed_on_fails(self):
        whoami = f"ecs 192.0.2.0/24/24\nns {CLOUDFLARE_NS}"
        self.assertEqual(
            verdict(vpn_whoami=whoami), "FAIL the resolver passed on the host network 192.0.2.0/24"
        )

    def test_the_same_client_subnet_on_both_paths_fails(self):
        host = "ecs 185.98.170.0/24/24\nns 198.51.100.53"
        self.assertEqual(
            verdict(host_whoami=host, host_ip="203.0.113.7"),
            "FAIL through 127.0.0.1 the resolver passed on the host resolver client subnet 185.98.170.0/24",
        )

    def test_no_host_answer_is_inconclusive(self):
        self.assertEqual(
            verdict(host_whoami=""),
            "FAIL inconclusive: no whoami answer through the host resolver: ''",
        )

    def test_no_subnets_and_the_same_operator_is_inconclusive(self):
        vpn = f"ns {CLOUDFLARE_NS}"
        host = "ns 2400:cb00:2049:1::a29f:1"
        self.assertEqual(
            verdict(vpn_whoami=vpn, host_whoami=host, host_asn="13335"),
            "FAIL inconclusive: no client subnet on either path, host resolver AS '13335'",
        )

    def test_no_subnets_and_another_operator_passes(self):
        vpn = f"ns {CLOUDFLARE_NS}"
        host = "ns 198.51.100.53"
        self.assertEqual(
            verdict(vpn_whoami=vpn, host_whoami=host, host_asn="64500"),
            f"OK {CLOUDFLARE_NS} (AS13335, cloudflare)",
        )


class CommandLineTest(unittest.TestCase):
    def run_verdict(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(VERDICT), *args], capture_output=True, text=True, check=False
        )

    def test_ok_exits_0(self):
        result = self.run_verdict(
            " 13335", VPN_WHOAMI, "13335", "", HOST_WHOAMI, "64500", HOST_IP, VPN_IP, "cloudflare"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("OK "), result.stdout)

    def test_fail_exits_1(self):
        result = self.run_verdict(
            " 13335", VPN_WHOAMI, "", "x", HOST_WHOAMI, "64500", HOST_IP, VPN_IP, "cloudflare"
        )
        self.assertEqual(result.returncode, 1)
        self.assertTrue(result.stdout.startswith("FAIL inconclusive: "), result.stdout)

    def test_wrong_argument_count_exits_2(self):
        result = self.run_verdict("only-one")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Usage:", result.stderr)


def lookup_asn_source() -> str:
    """lookup_asn() as run.sh defines it."""
    match = re.search(r"^lookup_asn\(\) \{\n.*?^\}\n", RUN_SH.read_text(), re.MULTILINE | re.DOTALL)
    assert match is not None, "lookup_asn() not found in tests/stack/run.sh"
    return match.group(0)


class LookupAsnTest(unittest.TestCase):
    """lookup_asn with asn_of replaced: each try takes the next line of a script of outcomes."""

    def run_lookup(self, outcomes: list[str]) -> tuple[str, str, int, int, list[str]]:
        """Outcomes: 'ok:<number>', 'empty' (no record) or 'fail:<error>'.

        Returns asn_result, asn_error, the status, the number of tries and the waits asked of
        sleep (which does not wait here).
        """
        with tempfile.TemporaryDirectory() as work:
            Path(work, "outcomes").write_text("\n".join(outcomes) + "\n")
            script = (
                "set -euo pipefail\n"
                f"WORK={work}\n"
                'sleep() { echo "$1" >>"$WORK/sleeps"; }\n'
                # The stand-in for the DNS lookup: the try's outcome, from the script's next line.
                'asn_of() { local n line; n=$(cat "$WORK/tries" 2>/dev/null || echo 0); n=$((n + 1));'
                ' echo "$n" >"$WORK/tries"; line=$(sed -n "${n}p" "$WORK/outcomes");'
                ' case "$line" in ok:*) echo "${line#ok:}" ;; empty) ;;'
                ' fail:*) echo "Traceback (most recent call last):" >&2; echo "${line#fail:}" >&2; return 1 ;; esac; }\n'
                + lookup_asn_source()
                + "status=0; lookup_asn vpn 2400:cb00:601:1024::ac47:ddae || status=$?\n"
                'printf "%s\\n%s\\n%s\\n%s\\n%s\\n" "$asn_result" "$asn_error" "$status" "$(cat "$WORK/tries")"'
                ' "$(cat "$WORK/sleeps" 2>/dev/null | tr "\\n" " ")"\n'
            )
            result = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True, check=False
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        asn, error, status, tries, sleeps = result.stdout.split("\n")[:5]
        return asn, error, int(status), int(tries), sleeps.split()

    def test_first_answer_is_taken(self):
        self.assertEqual(self.run_lookup(["ok:13335"]), ("13335", "", 0, 1, []))

    def test_an_empty_answer_is_asked_again(self):
        self.assertEqual(self.run_lookup(["empty", "ok:13335"]), ("13335", "", 0, 2, ["2"]))

    def test_a_servfail_lasting_three_tries_is_outlasted(self):
        # The run of 2026-11-28 that failed with 3 tries: SERVFAIL on each, 2 and 4 s apart.
        servfail = "fail:bad answer: id 4099, rcode 2"
        self.assertEqual(
            self.run_lookup([servfail, servfail, servfail, "ok:13335"]),
            ("13335", "", 0, 4, ["2", "4", "8"]),
        )

    def test_five_failures_give_the_last_error_line(self):
        asn, error, status, tries, sleeps = self.run_lookup(
            [
                "empty",
                "fail:bad answer: id 1, rcode 2",
                "empty",
                "fail:bad answer: id 2, rcode 2",
                "fail:TimeoutError: timed out",
            ]
        )
        self.assertEqual((asn, status, tries, sleeps), ("", 1, 5, ["2", "4", "8", "16"]))
        self.assertEqual(error, "5 tries; the last failed: TimeoutError: timed out")

    def test_five_empty_answers_say_no_record(self):
        asn, error, status, tries, _ = self.run_lookup(["empty"] * 5)
        self.assertEqual((asn, status, tries), ("", 1, 5))
        self.assertEqual(
            error, "5 tries; the last found no origin record for 2400:cb00:601:1024::ac47:ddae"
        )


if __name__ == "__main__":
    unittest.main()
