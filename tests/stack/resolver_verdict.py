#!/usr/bin/env python3
"""Decide which resolver the outside world sees through Gluetun's DNS.

Akamai's whoami.ds.akahelp.net answers with the resolver that asked ("ns") and
the client subnet it passed on ("ecs"). Through 127.0.0.1 that resolver must
belong to the DNS over TLS provider, and must differ from what the host's own
resolver shows.

Usage: resolver_verdict.py ASNS VPN_WHOAMI VPN_ASN VPN_ASN_ERROR HOST_WHOAMI
                           HOST_ASN HOST_IP VPN_IP PROVIDERS

ASNS is the provider's autonomous system numbers, space separated. VPN_ASN and
HOST_ASN are those of the two resolvers, empty when the lookup found none;
VPN_ASN_ERROR then says why. Prints "OK <description>" and exits 0, or exits
with a "FAIL ..." message ("FAIL inconclusive: ..." when the test could not
tell).
"""

import ipaddress
import sys


def parse(whoami: str) -> tuple[str, str]:
    """The resolver address and the client subnet (address/prefix) of a whoami answer."""
    fields = dict(line.split(" ", 1) for line in whoami.splitlines() if " " in line)
    ecs = fields.get("ecs", "")
    return fields.get("ns", ""), "/".join(ecs.split("/")[:2]) if ecs else ""


def in_subnet(address: str, subnet: str) -> bool:
    return bool(address and subnet) and ipaddress.ip_address(address) in ipaddress.ip_network(
        subnet, strict=False
    )


def verdict(
    asns: str,
    vpn_whoami: str,
    vpn_asn: str,
    vpn_asn_error: str,
    host_whoami: str,
    host_asn: str,
    host_ip: str,
    vpn_ip: str,
    providers: str,
) -> str:
    """'OK ...' when the resolver checks out, otherwise the 'FAIL ...' message."""
    vpn_ns, vpn_ecs = parse(vpn_whoami)
    host_ns, host_ecs = parse(host_whoami)
    if not vpn_ns:
        return f"FAIL no whoami answer through 127.0.0.1: {vpn_whoami!r}"
    # An empty number means the lookup told nothing about the resolver: that is
    # not a resolver of another operator.
    if not vpn_asn:
        return (
            f"FAIL inconclusive: the resolver seen through 127.0.0.1 is {vpn_ns}, "
            f"but its autonomous system could not be looked up ({vpn_asn_error or 'no reason given'})"
        )
    if vpn_asn not in asns.split():
        return f"FAIL the resolver seen through 127.0.0.1 is {vpn_ns} (AS{vpn_asn}), not {providers} (AS{asns.strip()})"
    if in_subnet(host_ip, vpn_ecs):
        return f"FAIL the resolver passed on the host network {vpn_ecs}"
    if not host_ns:
        return f"FAIL inconclusive: no whoami answer through the host resolver: {host_whoami!r}"
    # The client subnet tells the two paths apart when both pass one on;
    # without one, only resolvers of different operators do.
    if vpn_ecs and host_ecs:
        if vpn_ecs == host_ecs:
            return f"FAIL through 127.0.0.1 the resolver passed on the host resolver client subnet {vpn_ecs}"
    elif not vpn_ecs and not host_ecs and (not host_asn or host_asn == vpn_asn):
        return f"FAIL inconclusive: no client subnet on either path, host resolver AS {host_asn!r}"
    subnet = ""
    if vpn_ecs:
        subnet = f", client subnet {vpn_ecs}" + (
            " (the VPN exit network)" if in_subnet(vpn_ip, vpn_ecs) else ""
        )
    return f"OK {vpn_ns} (AS{vpn_asn}, {providers}){subnet}"


def main(argv: list[str]) -> int:
    if len(argv) != 9:
        print(__doc__, file=sys.stderr)
        return 2
    result = verdict(*argv)
    print(result)
    return 0 if result.startswith("OK") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
