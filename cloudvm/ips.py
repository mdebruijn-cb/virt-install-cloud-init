"""List VMs that are not shut off, with their IP addresses (bin/list-vm-ips)."""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import libvirt

from cloudvm import CloudVMError, __version__, cli
from cloudvm.config import Settings, load_config
from cloudvm.hypervisor import Hypervisor, default_uri

_FORMAT = "{:<20} {:<10} {:<26} {}"


@dataclass(frozen=True)
class Row:
    """One line of the table."""

    name: str
    state: str
    hostname: str
    addresses: list[str]


def collect(hypervisor: Hypervisor, settings: Settings) -> list[Row]:
    """Return a row for every VM that is not shut off.

    Addresses come from DHCP leases on the primary network, matched to the VM
    by MAC address. A VM that is removed while the table is being built is
    left out instead of failing the whole listing.
    """
    rows: list[Row] = []
    for domain in hypervisor.domains():
        name = domain.name()
        try:
            state = hypervisor.state(domain)
            if state == "shut off":
                continue
            addresses = hypervisor.addresses(domain, settings.network)
        except (CloudVMError, libvirt.libvirtError):
            if hypervisor.domain(name) is None:
                continue
            raise
        rows.append(Row(name, state, f"{name}.{settings.domain}", addresses))
    return rows


def render(rows: list[Row]) -> str:
    """Format the rows as the table the Bash version printed."""
    lines = [
        _FORMAT.format("VM", "State", "Hostname", "IP Addresses"),
        _FORMAT.format("-" * 20, "-" * 10, "-" * 26, "-" * 30),
    ]
    lines += [
        _FORMAT.format(row.name, row.state, row.hostname, ",".join(row.addresses) or "pending")
        for row in rows
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    """Entry point for bin/list-vm-ips."""
    env = os.environ if environ is None else environ

    def run() -> None:
        parser = argparse.ArgumentParser(
            prog="list-vm-ips",
            description="List VMs that are not shut off, with their IP addresses.",
        )
        parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
        parser.parse_args(argv)
        settings = load_config(env).settings
        with Hypervisor.connect(default_uri(env)) as hypervisor:
            print(render(collect(hypervisor, settings)))

    return cli.run(run)
