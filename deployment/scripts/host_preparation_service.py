#!/usr/bin/env python3
"""Prepare and validate the target operating system and container runtime before deployment."""

import json
import re
import os
from pathlib import Path
import subprocess

from ansible_runner import ALL_HOSTS, run_ad_hoc, run_playbook, run_shell
from models import TARGET_CLOUD, CommandResult, ExecutionContext

PLAYBOOK = Path(__file__).resolve().parent.parent / "config" / "ansible" / "playbooks" / "host_preparation.yml"
MINIMUM_SUPPORTED_OS_VERSIONS = {"Ubuntu": (20, 4)}
CONNECTION_TIMEOUT_SECONDS = 300           # Cloud hosts may still be booting
ON_PREMISE_CONNECTION_TIMEOUT_SECONDS = 60  # On-premise hosts are expected to be up already
PLAYBOOK_TIMEOUT_SECONDS = 1800
# Succeeds only when every item the host preparation playbook provisions is already in place.
DEPENDENCY_CHECK = (
    "command -v docker >/dev/null && docker compose version >/dev/null 2>&1 "
    "&& systemctl is-active --quiet docker "
    "&& { [ \"$(id -u)\" = 0 ] || id -nG | tr ' ' '\\n' | grep -qx docker; } "
    "&& for d in /opt/telematics/upload /opt/telematics/logs /opt/grafana/logs /opt/grafana/data "
    "/opt/grafana/provisioning /opt/apache2 /opt/influxdb2/data; do [ -d \"$d\" ] || exit 1; done "
    "&& [ -f /opt/apache2/grafana_htpasswd ]"
)


def is_supported_operating_system(name: str, version: str) -> bool:
    """Return whether a distribution meets its configured minimum version."""
    minimum = MINIMUM_SUPPORTED_OS_VERSIONS.get(name)
    if minimum is None:
        return False
    try:
        release = tuple(int(part) for part in version.split(".")[:2])
    except ValueError:
        return False
    return len(release) == 2 and release >= minimum


class HostPreparationService:
    """Verifies the OS against the compatibility matrix and installs the container toolchain."""

    def __init__(self, context: ExecutionContext):
        """Bind the service to the shared execution context.

        Args:
            context: Immutable execution context providing the inventory reference.
        """
        self.context = context
        self.inventory = context.inventory.inventory_file_path
        is_cloud = any(profile.target == TARGET_CLOUD for profile in context.target_profiles)
        self.connection_timeout = CONNECTION_TIMEOUT_SECONDS if is_cloud else ON_PREMISE_CONNECTION_TIMEOUT_SECONDS

    def verify_operating_system(self) -> CommandResult:
        """Gather facts through Ansible and confirm every host runs a supported distribution.

        Runs before any state-changing step. Waits for SSH on freshly provisioned hosts first.

        Returns:
            CommandResult that is successful when all hosts meet the supported OS minimums;
            stdout lists each host's distribution, stderr names unsupported or unparsable hosts.
        """
        step = "Verify operating system"
        wait = run_ad_hoc(self.inventory, ALL_HOSTS, "ansible.builtin.wait_for_connection",
                          {"timeout": self.connection_timeout}, step,
                          timeout=self.connection_timeout + 60)
        if not wait.success:
            return wait
        facts = run_ad_hoc(self.inventory, ALL_HOSTS, "ansible.builtin.setup",
                           {"filter": "ansible_distribution*"}, step, timeout=120)
        if not facts.success:
            return facts
        hosts = self._parse_ad_hoc_results(facts.stdout)
        if not hosts:
            return CommandResult(step, False, 1, facts.stdout, "Could not parse the gathered system facts.")

        problems, summary = [], []
        for host, result in hosts.items():
            host_facts = result.get("ansible_facts", {})
            name = host_facts.get("ansible_distribution", "unknown")
            version = host_facts.get("ansible_distribution_version", "unknown")
            summary.append(f"{host}: {name} {version}")
            if not is_supported_operating_system(name, version):
                problems.append(f"{host}: {name} {version}")
        if problems:
            supported = ", ".join(f"{name} {version[0]}.{version[1]:02d} or later"
                                  for name, version in MINIMUM_SUPPORTED_OS_VERSIONS.items())
            return CommandResult(step, False, 1, "\n".join(summary),
                                 f"Unsupported operating system ({supported} required): " + "; ".join(problems))
        return CommandResult(step, True, 0, "\n".join(summary))

    @staticmethod
    def _parse_ad_hoc_results(output: str) -> dict:
        """Parse the default ad-hoc output ("host | SUCCESS => {json}") into a host -> result mapping.

        This avoids a JSON stdout callback, which newer ansible-core releases no longer ship.
        """
        decoder, hosts = json.JSONDecoder(), {}
        for match in re.finditer(r"^(\S+) \| \w+ => ", output, re.MULTILINE):
            try:
                hosts[match.group(1)], _ = decoder.raw_decode(output, match.end())
            except ValueError:
                return {}
        return hosts

    def install_system_dependencies(self) -> CommandResult:
        """Install docker.io, the Compose plugin, and transport libraries, and add the deployment user to the docker group.

        A read-only check runs first; the playbook (and sudo) is skipped when everything is already present.

        Returns:
            CommandResult of sudo authentication or the host preparation playbook run.
        """
        step = "Install system dependencies"
        if run_shell(self.inventory, ALL_HOSTS, DEPENDENCY_CHECK, step,
                     timeout=self.connection_timeout).success:
            return CommandResult(step, True, 0, "System dependencies already installed; skipping.")

        if any(profile.is_local for profile in self.context.target_profiles) and os.geteuid() != 0:
            try:
                authentication = subprocess.run(["sudo", "-v"], check=False, timeout=300)
            except subprocess.TimeoutExpired:
                return CommandResult(step, False, 124, "", "Timed out waiting for sudo authentication.")
            except OSError:
                return CommandResult(step, False, 126, "", "Could not execute sudo for localhost provisioning.")
            if authentication.returncode:
                return CommandResult(
                    step, False, authentication.returncode, "",
                    "Sudo authentication failed; authenticate successfully or run as root.",
                )
        return run_playbook(self.inventory, PLAYBOOK, "Install system dependencies",
                            timeout=PLAYBOOK_TIMEOUT_SECONDS)
