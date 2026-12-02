"""End-to-end lifecycle of a real VM: launch, log in, verify, list, remove.

This creates a real VM and real volumes on the hypervisor, so it only runs
when CLOUDVM_INTEGRATION=1 (``make integration``). Settings:

- ``LIBVIRT_DEFAULT_URI``: hypervisor to use (default ``qemu:///system``)
- ``CLOUDVM_IT_DISTRO``: distribution to build (default ``ubuntu24.04``)
- ``CLOUDVM_IT_SSH_PROXY``: an ssh ``ProxyCommand`` for reaching the VM, for a
  remote hypervisor whose VM network this machine has no route to, such as
  ``ssh -W %h:%p user@hypervisor``

The pool and network come from launch-vm.ini as usual. The base image is
downloaded if the pool does not have it yet. The VM gets a random
``cloudvm-it-*`` name and is removed afterwards, also when the test fails.

The test logs in over SSH with a key pair generated for the run, so the
proof that cloud-init worked comes from inside the guest: the user and key
exist, the hostname is set, runcmd ran, and the disks have the right sizes.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, TypeVar

import libvirt
import libvirt_qemu
import pytest

from cloudvm.config import load_config
from cloudvm.hypervisor import GIB, Hypervisor, default_uri

from .cleanup import PREFIX, remove_test_vm

REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("CLOUDVM_INTEGRATION") != "1",
        reason="creates a real VM; set CLOUDVM_INTEGRATION=1 or run make integration",
    ),
]

DISTRO = os.environ.get("CLOUDVM_IT_DISTRO", "ubuntu24.04")
# The root disk grows this much beyond the image's min_disk, so the test sees
# growpart extend the root partition.
ROOT_GROWTH_GB = 4
DATA_GB = 1
LAUNCH_TIMEOUT = 30 * 60
AGENT_TIMEOUT = 180
LEASE_TIMEOUT = 120
SSH_TIMEOUT = 120
TEST_USER = "cloudvm-it"

# A user with the run's SSH key, the guest agent, and a runcmd that leaves a
# token to read back; then power off so virt-install continues. Nothing else,
# to keep the run short.
CLOUD_CONFIG = """\
#cloud-config
package_update: true
packages:
  - qemu-guest-agent
users:
  - name: {user}
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    lock_passwd: true
    ssh_authorized_keys:
      - {public_key}
runcmd:
  - [sh, -c, "mkdir -p /var/lib/cloudvm-it && echo {token} > /var/lib/cloudvm-it/token"]
power_state:
  mode: poweroff
  timeout: 30
  condition: true
"""

# FreeBSD's nuageinit has no power_state and runs runcmd as plain shell lines,
# so the run powers itself off from runcmd.
FREEBSD = DISTRO.startswith("freebsd")
FREEBSD_CLOUD_CONFIG = """\
#cloud-config
package_update: true
packages:
  - sudo
  - qemu-guest-agent
users:
  - name: {user}
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys:
      - {public_key}
runcmd:
  - mkdir -p /var/lib/cloudvm-it && echo {token} > /var/lib/cloudvm-it/token
  - sysrc sshd_enable=YES
  - sysrc qemu_guest_agent_enable=YES
  - sysrc -f /boot/loader.conf virtio_console_load=YES
  # Power off only after rc deletes /firstboot at the end of this boot; a
  # shutdown from runcmd itself would keep /firstboot and redo all of this
  # on every later boot.
  - daemon -f sh -c 'while [ -e /firstboot ]; do sleep 1; done; shutdown -p now'
"""


def run_tool(name: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    """Run one of the bin/ entry points the way a user would."""
    return subprocess.run(
        [str(REPO_ROOT / "bin" / name), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


T = TypeVar("T")


def wait_for(what: str, timeout: int, probe: Callable[[], T | None]) -> T:
    """Call ``probe`` until it returns something truthy, or fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(3)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


def agent(domain: libvirt.virDomain, command: str) -> dict[str, Any] | None:
    try:
        reply = libvirt_qemu.qemuAgentCommand(domain, json.dumps({"execute": command}), 5, 0)
    except libvirt.libvirtError:
        return None
    return json.loads(reply)["return"]


class Guest:
    """Run commands in the VM over SSH, ignoring the user's own SSH configuration."""

    def __init__(self, address: str, key: Path) -> None:
        self.command = [
            shutil.which("ssh") or "ssh", "-F", "/dev/null", "-i", str(key),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR",
        ]  # fmt: skip
        proxy = os.environ.get("CLOUDVM_IT_SSH_PROXY")
        if proxy:
            self.command += ["-o", f"ProxyCommand={proxy}"]
        self.command.append(f"{TEST_USER}@{address}")

    def run(self, remote: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self.command, remote], capture_output=True, text=True, timeout=timeout, check=False
        )

    def output(self, remote: str) -> str:
        result = self.run(remote)
        assert result.returncode == 0, f"{remote!r} failed: {result.stderr}"
        return result.stdout.strip()


MAX_UNALLOCATED = 16 * 1024 * 1024


def check_linux_guest(guest: Guest, root_gb: int) -> None:
    status = guest.run("cloud-init status --wait --long", timeout=300)
    assert status.returncode == 0, f"cloud-init reported problems:\n{status.stdout}{status.stderr}"
    assert "status: done" in status.stdout
    assert guest.output("systemctl is-active qemu-guest-agent") == "active"
    assert int(guest.output("lsblk -bdno SIZE /dev/vdb")) == DATA_GB * GIB
    # The root disk has the resized capacity, and growpart moved the root
    # partition's end to the end of the disk. The image keeps its /boot and
    # EFI partitions, so the file system itself is smaller than the disk.
    assert int(guest.output("lsblk -bdno SIZE /dev/vda")) == root_gb * GIB
    layout = guest.output("lsblk -bno NAME,SIZE,MOUNTPOINTS /dev/vda; df -B1 /")
    disk, *partitions = (int(size) for size in guest.output("lsblk -bnlo SIZE /dev/vda").split())
    assert disk - sum(partitions) < MAX_UNALLOCATED, f"growpart left space unused:\n{layout}"


def check_freebsd_guest(guest: Guest, root_gb: int) -> None:
    """Check what nuageinit was asked to do: it has no status command."""
    guest.output("sudo -n service qemu-guest-agent status")
    # diskinfo prints: name, sector size, media size in bytes, ...
    assert int(guest.output("sudo -n diskinfo vtbd1").split()[2]) == DATA_GB * GIB
    assert int(guest.output("sudo -n diskinfo vtbd0").split()[2]) == root_gb * GIB
    # growfs grew the root partition at first boot: no large free block left.
    layout = guest.output("sudo -n gpart show -p vtbd0")
    sector = int(guest.output("sudo -n diskinfo vtbd0").split()[1])
    free = [int(line.split()[1]) * sector for line in layout.splitlines() if "- free -" in line]
    assert all(size < MAX_UNALLOCATED for size in free), f"growfs left space unused:\n{layout}"


@pytest.fixture
def ssh_key(tmp_path: Path) -> Path:
    keygen = shutil.which("ssh-keygen")
    if shutil.which("ssh") is None or keygen is None:
        pytest.skip("ssh and ssh-keygen are needed to log in to the VM")
    key = tmp_path / "id_ed25519"
    subprocess.run(
        [keygen, "-q", "-t", "ed25519", "-N", "", "-C", TEST_USER, "-f", str(key)],
        check=True,
    )
    return key


@pytest.fixture
def hv() -> Generator[Hypervisor, None, None]:
    with Hypervisor.connect(default_uri(os.environ)) as hypervisor:
        yield hypervisor


@pytest.fixture
def vm_name(hv: Hypervisor) -> Generator[str, None, None]:
    name = f"{PREFIX}{secrets.token_hex(3)}"
    yield name
    # Clean up whatever the test left behind, even after a failure. A run that
    # is killed skips this; `make integration-clean` sweeps those leftovers.
    problems = remove_test_vm(hv, load_config(os.environ).settings.pool, name)
    assert not problems, f"cleanup of {name} incomplete: {problems}"


def test_vm_lifecycle(
    hv: Hypervisor, vm_name: str, ssh_key: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(os.environ)
    settings = config.settings
    min_disk = config.distribution(DISTRO).min_disk
    assert min_disk, f"[{DISTRO}] needs min_disk to size the test's root disk"
    root_gb = min_disk + ROOT_GROWTH_GB
    token = secrets.token_hex(8)
    public_key = ssh_key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    cloud_config = tmp_path / "cloud-config.yml"
    template = FREEBSD_CLOUD_CONFIG if FREEBSD else CLOUD_CONFIG
    cloud_config.write_text(
        template.format(user=TEST_USER, public_key=public_key, token=token), encoding="utf-8"
    )
    monkeypatch.setenv("CLOUD_CONFIG", str(cloud_config))

    # 1. Launch: clone, resize, extra disk, cloud-init, power-off, restart.
    started = time.monotonic()
    launch = run_tool(
        "launch-vm", "-d", DISTRO, "-n", vm_name, "-s", str(root_gb), "-a", str(DATA_GB),
        timeout=LAUNCH_TIMEOUT,
    )  # fmt: skip
    print(launch.stdout, file=sys.stderr)
    assert launch.returncode == 0, launch.stderr
    print(f"launch took {time.monotonic() - started:.0f}s", file=sys.stderr)

    # 2. The VM is running again after its first-boot power-off, with its disks.
    domain = hv.domain(vm_name)
    assert domain is not None
    assert hv.state(domain) == "running"
    root = hv.volume(settings.pool, f"vm-{vm_name}.qcow2")
    data = hv.volume(settings.pool, f"vm-{vm_name}-data.qcow2")
    assert root is not None
    assert data is not None
    assert hv.capacity(root) == root_gb * GIB
    assert hv.capacity(data) == DATA_GB * GIB

    # 3. cloud-init ran inside the guest: the agent it installed answers and
    #    reports the hostname from our meta-data. Some images (Fedora, CentOS
    #    Stream) set the fully qualified name, so compare the first label.
    host = wait_for("the guest agent", AGENT_TIMEOUT, lambda: agent(domain, "guest-get-host-name"))
    assert host["host-name"].split(".")[0] == vm_name

    # 4. list-vm-ips shows the VM with its DHCP address on the primary network.
    def listed_address() -> str | None:
        listing = run_tool("list-vm-ips")
        assert listing.returncode == 0, listing.stderr
        for line in listing.stdout.splitlines():
            fields = line.split()
            if fields and fields[0] == vm_name and fields[-1] != "pending":
                return fields[-1]
        return None

    address = wait_for("a DHCP lease", LEASE_TIMEOUT, listed_address)
    assert address in hv.addresses(domain, settings.network)

    # 5. Log in with the key cloud-init installed and check from inside.
    guest = Guest(address, ssh_key)
    wait_for("SSH login", SSH_TIMEOUT, lambda: guest.run("true", timeout=15).returncode == 0)
    # uname, because Arch Linux images ship without the hostname command.
    assert guest.output("uname -n").split(".")[0] == vm_name
    assert guest.output("sudo -n cat /var/lib/cloudvm-it/token") == token
    if FREEBSD:
        check_freebsd_guest(guest, root_gb)
    else:
        check_linux_guest(guest, root_gb)

    # 6. A second launch with the same name is refused.
    again = run_tool("launch-vm", "-d", DISTRO, "-n", vm_name)
    assert again.returncode == 1
    assert "already exists" in again.stderr

    # 7. remove-vm deletes the domain and both volumes.
    removal = run_tool("remove-vm", "-d", vm_name)
    assert removal.returncode == 0, removal.stderr
    assert hv.domain(vm_name) is None
    assert hv.volume(settings.pool, f"vm-{vm_name}.qcow2") is None
    assert hv.volume(settings.pool, f"vm-{vm_name}-data.qcow2") is None
