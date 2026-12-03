#!/usr/bin/env python3
"""Manage container images, manifests, and runtime services on the prepared host."""

import grp
import json
import os
import pwd
import shlex
import time
from pathlib import PurePosixPath
from typing import Callable, List, Optional, Tuple

import yaml

from ansible_runner import ALL_HOSTS, run_ad_hoc, run_shell
from models import CommandResult, ExecutionContext, LogTrace, ROLE_ALL, ROLE_DATABASE, ROLE_PROCESSING, ROLE_UI

MAX_UPDATE_ATTEMPTS = 10
STABILITY_SECONDS = 10
COMPOSE_PROJECT = "deployment"
ENV_RUNTIME_FILE = ".env"
# Compose secrets the web server writes at runtime (Grafana logins). Created empty when missing and
# never copied over, so logins already on the host survive a redeploy.
RUNTIME_SECRET_FILES = ("secrets/grafana_htpasswd",)
# Cross-node settings: variable -> (role of the node running the service, value template).
# {ip} is the role node's private IP (or address). Services default to this host in .env, so a
# variable is rewritten only on nodes that do not run the service themselves.
SERVICE_ENDPOINTS = {
    "CLIENT_LOCAL_URL": (ROLE_UI, "http://{ip}:8082/"),
    "GRAFANA_LOCAL_URL": (ROLE_UI, "http://{ip}:3000/"),
    "UISERVICE_LOCAL_URL": (ROLE_UI, "http://{ip}:9010/"),
    "UISERVICE_LOCAL_UPLOAD_URL": (ROLE_UI, "http://{ip}:9011/"),
    "TOPICSERVICE_LOCAL_URL": (ROLE_PROCESSING, "http://{ip}:8080/"),
    # Port stays tied to rsu_server_port, defined earlier in the same .env.
    "RSU_MANAGEMENT_SERVICE_URL": (ROLE_PROCESSING, "http://{ip}:${{rsu_server_port}}"),
    "NATS_IP": (ROLE_PROCESSING, "{ip}"),
    "MYSQL_HOST": (ROLE_DATABASE, "{ip}"),
    "INFLUXDB_HOST": (ROLE_DATABASE, "{ip}"),
    "INFLUXDB3_IP": (ROLE_DATABASE, "{ip}"),
}
PULL_TIMEOUT_SECONDS = 1800
# A dropped connection (for example a registry CDN reset) fails `docker compose pull` part way.
# Layers already downloaded are kept, so a later attempt only fetches what is missing.
PULL_ATTEMPTS = 3
PULL_RETRY_DELAYS_SECONDS = (10, 30)  # wait before attempt 2, attempt 3
STEP_TIMEOUT_SECONDS = 300
DOCKER_GROUP = "docker"
ROLE_SERVICES = {
    ROLE_DATABASE: ("mysqldb", "influxdb", "influxdb3-core"),
    ROLE_PROCESSING: ("nats", "rosbag2_processing_service", "messaging_server", "rsu_management_service"),
    ROLE_UI: ("web_server", "web_client", "apache2", "grafana"),
}


def pending_docker_group_user() -> Optional[str]:
    """Return this user's name if they joined the docker group after this process started.

    The host preparation playbook adds the deployment user to the docker group, but a process
    keeps the groups it started with, so on a machine prepared during this run the Docker commands
    that follow would be refused the Docker socket until the user logs in again. `sudo -u <user>`
    starts the command with the user's current groups instead. (Ansible's become cannot do this:
    it skips sudo when the become user is the connection user.)

    Returns:
        The user name when /etc/group lists the user in the docker group but this process is not in
        it; None when running as root, when the process already has the group, or when the user is
        not in it.
    """
    if os.geteuid() == 0:
        return None
    try:
        group = grp.getgrnam(DOCKER_GROUP)
    except KeyError:
        return None
    if group.gr_gid == os.getegid() or group.gr_gid in os.getgroups():
        return None
    user = pwd.getpwuid(os.getuid())
    if user.pw_name in group.gr_mem or user.pw_gid == group.gr_gid:
        return user.pw_name
    return None


class ContainerOrchestrator:
    """Synchronizes manifests to the relative telematic_system directory and drives docker compose."""

    def __init__(self, context: ExecutionContext):
        """Bind the orchestrator to the shared execution context.

        Args:
            context: Immutable execution context providing the inventory, remote workspace,
                manifest reference, registry endpoints, startup timeout, and log tail length.
        """
        self.context = context
        self.reporter: Callable[[str, int], None] = lambda message, depth: None
        self.inventory = context.inventory.inventory_file_path
        self.local_target = bool(context.target_profiles) and all(
            profile.is_local for profile in context.target_profiles
        )
        self.distributed = any(profile.role != ROLE_ALL for profile in context.target_profiles)
        self.workspace = (
            str(context.repo_root / context.remote_workspace)
            if self.local_target else context.remote_workspace
        )
        self._compose = (
            f"docker compose --project-name {COMPOSE_PROJECT} --env-file {ENV_RUNTIME_FILE}"
        )

    def _docker_shell(self, command_line: str, step: str, timeout: int, pattern: str = ALL_HOSTS) -> CommandResult:
        """Run a Docker command line on every host, with the docker group on a just-prepared localhost.

        Args:
            command_line: Command executed through ansible.builtin.shell.
            step: Pipeline step name recorded in the result.
            timeout: Maximum runtime in seconds.
            pattern: Ansible host pattern to run against.

        Returns:
            CommandResult of the ansible invocation. On localhost, when this process does not have the
            docker group yet (see pending_docker_group_user), the command runs through
            `sudo -u <user>`, which needs no password because the target user is the invoking user.
        """
        user = pending_docker_group_user() if self.local_target else None
        if user:
            command_line = f"sudo -u {shlex.quote(user)} -- /bin/sh -c {shlex.quote(command_line)}"
        return run_shell(self.inventory, pattern, command_line, step, timeout=timeout)

    def _role_command(self, role: str, command: str) -> str:
        """Select enabled services belonging to a role, then run a Compose command on them."""
        filters = " ".join(f"-e {shlex.quote(service)}" for service in ROLE_SERVICES[role])
        return (
            f"cd {self._workspace_command_path()} && "
            f"enabled=$({self._compose} config --services) && "
            f"{{ services=$(printf '%s\\n' \"$enabled\" | grep -Fx {filters}) || "
            f"{{ echo 'No enabled services found for {role}' >&2; exit 1; }}; }} && "
            f"{self._compose} {command} $services"
        )

    def _workspace_command_path(self) -> str:
        """Return the shell-safe workspace path for the local or remote target."""
        if self.local_target:
            return shlex.quote(self.workspace)
        return f'"$HOME"/{shlex.quote(self.workspace)}'

    def verify_registry_connectivity(self) -> CommandResult:
        """Check from the target that each image registry is reachable (HTTP 200, or 401 for an auth challenge).

        Returns:
            Successful CommandResult, or the first failure naming the unreachable registry.
        """
        for endpoint in self.context.registry_endpoints:
            result = run_ad_hoc(
                self.inventory, ALL_HOSTS, "ansible.builtin.uri",
                {"url": endpoint, "status_code": [200, 401], "timeout": 30},
                "Verify registry connectivity", timeout=STEP_TIMEOUT_SECONDS,
            )
            if not result.success:
                return CommandResult(result.step, False, result.exit_code, result.stdout,
                                     f"Registry {endpoint} is not reachable from the target.\n{result.stderr}")
        return CommandResult("Verify registry connectivity", True)

    def synchronize_service_manifests(self) -> CommandResult:
        """Create the relative telematic_system directory, copy .env, and transfer compose files and secrets.

        Returns:
            Successful CommandResult with the number of files synchronized, or the first failure
            (including a missing or unparsable manifest file).
        """
        step = "Synchronize service manifests"
        try:
            transfers = self._manifest_transfers()
        except (OSError, ValueError, yaml.YAMLError) as error:
            return CommandResult(step, False, 1, "", f"Could not resolve the manifest files: {error}")
        if self.local_target:
            # The checkout already holds every file in place; never create or copy a second workspace.
            return CommandResult(step, True, 0, f"Using existing files in {self.workspace}")

        for directory in sorted({self.workspace, *(f"{self.workspace}/{PurePosixPath(dest).parent}".removesuffix("/.")
                                                   for _, dest, _ in transfers)}):
            created = run_ad_hoc(self.inventory, ALL_HOSTS, "ansible.builtin.file",
                                 {"path": directory, "state": "directory", "mode": "0755"}, step,
                                 timeout=STEP_TIMEOUT_SECONDS)
            if not created.success:
                return created
        # A bind mount whose source was missing makes Docker create a root-owned directory in its place;
        # clear any such directory so the file can be copied there.
        paths = " ".join(shlex.quote(f"{self.workspace}/{destination}") for _, destination, _ in transfers)
        cleared = run_shell(self.inventory, ALL_HOSTS,
                            f'for path in {paths}; do [ ! -d "$path" ] || sudo -n rm -rf "$path"; done',
                            step, timeout=STEP_TIMEOUT_SECONDS)
        if not cleared.success:
            return cleared
        for source, destination, mode in transfers:
            copied = run_ad_hoc(self.inventory, ALL_HOSTS, "ansible.builtin.copy",
                                {"src": str(source), "dest": f"{self.workspace}/{destination}", "mode": mode},
                                step, timeout=STEP_TIMEOUT_SECONDS)
            if not copied.success:
                return copied
        for secret in RUNTIME_SECRET_FILES:
            path = shlex.quote(f"{self.workspace}/{secret}")
            # A missing source makes Docker fail the mount, or create a root-owned directory in its place.
            created = run_shell(self.inventory, ALL_HOSTS,
                                f"{{ [ ! -d {path} ] || sudo -n rm -rf {path}; }} && "
                                f"{{ [ -f {path} ] || install -m 0644 /dev/null {path}; }}",
                                step, timeout=STEP_TIMEOUT_SECONDS)
            if not created.success:
                return created
        for host, overrides in self._service_endpoint_overrides().items():
            for variable, value in overrides.items():
                configured = run_ad_hoc(
                    self.inventory, host, "ansible.builtin.lineinfile",
                    {"path": f"{self.workspace}/{ENV_RUNTIME_FILE}", "line": f"{variable}={value}",
                     "regexp": f"^{variable}="}, step, timeout=STEP_TIMEOUT_SECONDS)
                if not configured.success:
                    return configured
        return CommandResult(step, True, 0, f"Synchronized {len(transfers)} files to {self.workspace}")

    def _service_endpoint_overrides(self) -> dict:
        """Return, per host, the .env settings that must point at another node's service.

        In a centralized deployment (role "all") every host runs every service, so nothing is
        overridden and the localhost defaults stay. In a distributed deployment a host that is not in
        a service's role group addresses the first node of that group by private IP (or address).

        Returns:
            Dict of inventory host to {variable: value}; hosts with no overrides are omitted.
        """
        groups = self.context.inventory.target_groups
        host_vars = self.context.inventory.host_variables
        hosts = sorted({host for members in groups.values() for host in members})
        result = {}
        for host in hosts:
            overrides = {}
            for variable, (role, template) in SERVICE_ENDPOINTS.items():
                members = groups.get(role, [])
                if members and host not in members:
                    ip = host_vars.get(members[0], {}).get("private_ip") or members[0]
                    overrides[variable] = template.format(ip=ip)
            if overrides:
                result[host] = overrides
        return result

    def pull_managed_images(self) -> CommandResult:
        """Pre-fetch the latest images so startup does not time out on downloads.

        A failed pull is retried up to PULL_ATTEMPTS times in total, waiting
        PULL_RETRY_DELAYS_SECONDS between attempts, so a brief network interruption does not fail
        the deployment.

        Returns:
            CommandResult of the last docker compose pull on every host.
        """
        if self.distributed:
            missing = [role for role in ROLE_SERVICES if not self.context.inventory.target_groups.get(role)]
            if missing:
                return CommandResult("Pull container images", False, 1, "",
                                     "Missing distributed inventory groups: " + ", ".join(missing))
            for role in ROLE_SERVICES:
                result = self._pull_with_retries(self._role_command(role, "pull"), role)
                if not result.success:
                    return result
            return result
        command_line = f"cd {self._workspace_command_path()} && {self._compose} pull"
        return self._pull_with_retries(command_line)

    def _pull_with_retries(self, command_line: str, pattern: str = ALL_HOSTS) -> CommandResult:
        attempt = 1
        while True:
            result = self._docker_shell(command_line, "Pull container images", timeout=PULL_TIMEOUT_SECONDS,
                                        pattern=pattern)
            if result.success or attempt >= PULL_ATTEMPTS:
                return result
            delay = PULL_RETRY_DELAYS_SECONDS[min(attempt, len(PULL_RETRY_DELAYS_SECONDS)) - 1]
            reason = (result.stderr or result.stdout).strip().splitlines()
            self.log(f"Pull failed{': ' + reason[-1][-200:] if reason else ''}")
            attempt += 1
            self.log(f"Retrying in {delay} s (attempt {attempt} of {PULL_ATTEMPTS})")
            time.sleep(delay)

    def log(self, message: str, depth: int = 1) -> None:
        """Report a progress message to the pipeline output as it happens.

        Args:
            message: Text to show.
            depth: 1 for a bullet under the running step, 2 for a nested bullet.
        """
        self.reporter(message, depth)

    def deploy_service(self) -> CommandResult:
        """Bring down any running stack, start it on the latest images, and retry until every container is up.

        Each phase is a separate remote command and is reported through self.log as it happens.
        If containers are restarting or unhealthy, images are pulled and the stack is started again,
        at most MAX_UPDATE_ATTEMPTS times.

        Returns:
            CommandResult containing the Compose container status table, or the failure of a phase.
        """
        step = "Deploy services"
        timeout = self.context.startup_timeout_seconds
        workspace = self._workspace_command_path()
        up = f"{self._compose} up -d --pull always --wait --wait-timeout {timeout} --remove-orphans"

        if self.context.prune_volumes:
            # Volumes are removed even when nothing is running, so every deployment starts with fresh data.
            self.log("Removing existing services and Docker volumes")
            reset = f"{self._compose} down --volumes --remove-orphans"
        else:
            # Bring down any running stack first so containers restart on the freshly pulled images.
            self.log("Bringing down any running services")
            reset = f"{self._compose} down --remove-orphans"
        result = self._docker_shell(f"cd {workspace} && {reset}", step, timeout=STEP_TIMEOUT_SECONDS)
        if not result.success:
            return result

        if self.distributed:
            self.log("Uploads on the UI instance are not automatically available on the processing instance.")
            return self._deploy_distributed(step, timeout, workspace)

        self.log("Starting services")
        result = self._docker_shell(f"cd {workspace} && {up} --force-recreate", step, timeout=timeout + 300)
        self._log_compose_output(result)
        if not result.success and self._container_count() == 0:
            # Nothing was created (for example a missing bind-mount source), so pulling and retrying cannot help.
            return CommandResult(step, False, result.exit_code or 1, result.stdout,
                                 "docker compose up started no containers:\n" + (result.stderr or result.stdout).strip())

        attempt = 0
        while True:
            problems = self._not_running()
            if not problems:
                time.sleep(STABILITY_SECONDS)  # catches containers that crash right after starting
                problems = self._not_running()
            if not problems:
                self.log("All services are up and running")
                break
            self.log(f"Services not up yet (update attempt {attempt} of {MAX_UPDATE_ATTEMPTS})")
            for problem in problems:
                self.log(problem, depth=2)
            if attempt >= MAX_UPDATE_ATTEMPTS:
                status = self._docker_shell(f"cd {workspace} && {self._compose} ps -a",
                                            step, timeout=STEP_TIMEOUT_SECONDS)
                return CommandResult(step, False, 1, status.stdout,
                                     "Services still not up after the maximum update attempts:\n" + "\n".join(problems))
            attempt += 1
            self.log(f"Pulling updates and restarting (attempt {attempt} of {MAX_UPDATE_ATTEMPTS})")
            self._docker_shell(f"cd {workspace} && {self._compose} pull --ignore-pull-failures",
                               step, timeout=PULL_TIMEOUT_SECONDS)
            result = self._docker_shell(f"cd {workspace} && {up}", step, timeout=timeout + 300)
            self._log_compose_output(result)
            time.sleep(5)

        status = self._docker_shell(f"cd {workspace} && {self._compose} ps", step, timeout=STEP_TIMEOUT_SECONDS)
        if not status.success:
            return CommandResult(step, False, status.exit_code or 1, status.stdout, status.stderr or status.stdout)
        return CommandResult(step, True, 0, status.stdout, status.stderr)

    def _deploy_distributed(self, step: str, timeout: int, workspace: str) -> CommandResult:
        """Start databases, processing, then UI without starting cross-host Compose dependencies."""
        for role in ROLE_SERVICES:
            self.log(f"Starting {role} services")
            command = self._role_command(
                role, f"up -d --no-deps --pull always --wait --wait-timeout {timeout} --force-recreate",
            )
            for attempt in range(MAX_UPDATE_ATTEMPTS + 1):
                result = self._docker_shell(command, step, timeout=timeout + 300, pattern=role)
                self._log_compose_output(result)
                if result.success:
                    break
                if attempt == MAX_UPDATE_ATTEMPTS:
                    return result
                self.log(f"Retrying {role} services (attempt {attempt + 1} of {MAX_UPDATE_ATTEMPTS})")
                time.sleep(5)

        time.sleep(STABILITY_SECONDS)
        problems = self._not_running()
        if problems:
            return CommandResult(step, False, 1, "", "Services not running:\n" + "\n".join(problems))
        status = self._docker_shell(f"cd {workspace} && {self._compose} ps", step, timeout=STEP_TIMEOUT_SECONDS)
        if not status.success:
            return CommandResult(step, False, status.exit_code or 1, status.stdout, status.stderr or status.stdout)
        return CommandResult(step, True, 0, status.stdout, status.stderr)

    def _log_compose_output(self, result: CommandResult) -> None:
        """Report the container lifecycle lines of a Compose run, or its error when it failed."""
        text = result.stdout if result.success else (result.stderr or result.stdout)
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith(("[WARNING]", "[DEPRECATION")):
                continue
            if result.success and "|" in line and ">>" in line:
                continue  # Ansible host banner
            self.log(line, depth=2)

    def _project_containers(self) -> Tuple[CommandResult, List[Tuple[str, dict]]]:
        """List every container of the project on every host.

        Returns:
            The docker ps CommandResult and one (host, container) pair per container found.
        """
        # `--format json` avoids Jinja-style braces, which Ansible would try to template.
        result = self._docker_shell(
            f"docker ps -a --filter label=com.docker.compose.project={COMPOSE_PROJECT} --format json",
            "Check container status", timeout=STEP_TIMEOUT_SECONDS,
        )
        containers, host = [], ""
        for line in result.stdout.splitlines():
            line = line.strip()
            if "|" in line and ">>" in line:
                host = line.split("|")[0].strip()
            elif line.startswith("{"):
                try:
                    containers.append((host, json.loads(line)))
                except ValueError:
                    continue
        return result, containers

    def _container_count(self) -> int:
        """Return how many containers of the project exist on all hosts together."""
        return len(self._project_containers()[1])

    def _not_running(self) -> List[str]:
        """List containers of the project that are not running, restarting, or not healthy.

        Returns:
            One "host: container: status" entry per problem container, or one entry if the project has
            no containers at all; empty when all are up.
        """
        result, containers = self._project_containers()
        problems = []
        for host, container in containers:
            status = container.get("Status", "")
            if container.get("State") != "running" or "unhealthy" in status or "health: starting" in status:
                problems.append(f"{host}: {container.get('Names', '?')}: {status}")
        if result.success and not containers:
            problems.append(f"No containers of the {COMPOSE_PROJECT} project exist.")
        if not result.success:
            problems.append(f"Could not read container status: {(result.stderr or result.stdout).strip()[-200:]}")
        return problems

    def tear_down_stack(self) -> CommandResult:
        """Stop and remove the stack so a failed deployment leaves no containers running.

        Returns:
            CommandResult of docker compose down; its stdout is a one-line summary.
        """
        result = self._docker_shell(
            f"cd {self._workspace_command_path()} && {self._compose} down --remove-orphans",
            "Tear down failed deployment", timeout=STEP_TIMEOUT_SECONDS,
        )
        outcome = "Failed deployment torn down." if result.success else "Could not tear down the failed deployment."
        return CommandResult(result.step, result.success, result.exit_code, outcome, result.stderr)

    def stop_services(self) -> CommandResult:
        """Stop and remove every container of the deployed stack, and its Docker volumes when pruning.

        Uses the workspace's .env and compose files when they exist. Without them (for example a
        workspace that was deleted by hand), Compose finds the containers by project name instead.

        Returns:
            CommandResult of docker compose down on every host.
        """
        step = "Stop services"
        workspace = self._workspace_command_path()
        flags = "--remove-orphans --volumes" if self.context.prune_volumes else "--remove-orphans"
        if self.context.prune_volumes:
            self.log("Stopping services and removing their Docker volumes (stored data is deleted)")
        else:
            self.log("Stopping services; Docker volumes and their data are kept")
        command_line = (
            f"if [ -f {workspace}/{ENV_RUNTIME_FILE} ]; then cd {workspace} && {self._compose} down {flags}; "
            f"else docker compose --project-name {COMPOSE_PROJECT} down {flags}; fi"
        )
        result = self._docker_shell(command_line, step, timeout=STEP_TIMEOUT_SECONDS)
        self._log_compose_output(result)
        return result

    def verify_services_stopped(self) -> CommandResult:
        """Confirm that no container of the deployment project is left on any host.

        Returns:
            Successful CommandResult, or a failure listing every remaining container.
        """
        step = "Verify services stopped"
        result, containers = self._project_containers()
        if not result.success:
            return CommandResult(step, False, result.exit_code or 1, result.stdout,
                                 "Could not read container status:\n" + (result.stderr or result.stdout).strip())
        if containers:
            remaining = [f"{host}: {container.get('Names', '?')}: {container.get('Status', '')}"
                         for host, container in containers]
            return CommandResult(step, False, 1, "",
                                 "Containers of the deployment are still present:\n" + "\n".join(remaining))
        return CommandResult(step, True, 0, f"No containers of the {COMPOSE_PROJECT} project remain.")

    def capture_error_logs(self) -> LogTrace:
        """Capture the last N log lines from every stopped or unhealthy container.

        Returns:
            LogTrace stamped with the UTC capture time whose payload is the collected logs, or a
            note that no failing containers were found.
        """
        lines = int(self.context.log_tail_lines)
        label = f"label=com.docker.compose.project={COMPOSE_PROJECT}"
        script = (
            f"cd {self._workspace_command_path()} && {self._compose} ps -a; "
            f'for c in $(docker ps -aq --filter {label} --filter status=exited --filter status=dead '
            f'--filter status=restarting) $(docker ps -aq --filter {label} --filter health=unhealthy '
            f'--filter health=starting); do '
            f'echo "=== container $c"; docker logs --tail {lines} --timestamps "$c" 2>&1; done'
        )
        result = self._docker_shell(script, "Capture error logs", timeout=STEP_TIMEOUT_SECONDS)
        body = result.stdout.strip() or result.stderr.strip() or "No failing containers were found."
        return LogTrace.from_text("containers", body)

    def terminate_orphaned_workloads(self) -> CommandResult:
        """Remove stopped containers left by earlier deployment runs.

        Returns:
            CommandResult of docker container prune for the deployment project.
        """
        return self._docker_shell(
            f"docker container prune --force --filter label=com.docker.compose.project={COMPOSE_PROJECT}",
            "Remove orphaned containers", timeout=STEP_TIMEOUT_SECONDS,
        )

    def _manifest_transfers(self) -> List[Tuple]:
        """List (local source, relative destination, mode) for .env, compose files, and secrets.

        Returns:
            List of (local source path, destination relative to the workspace, file mode) tuples.

        Raises:
            OSError: If a manifest cannot be read.
            ValueError: If an include entry is unsupported or a source file is missing.
            yaml.YAMLError: If a compose manifest is not valid YAML.
        """
        root = self.context.repo_root
        reference = self.context.manifest_reference
        runtime_env = root / reference["runtime_env_path"]
        transfers = [(runtime_env, ENV_RUNTIME_FILE, "0600")]

        manifests = [root / path for path in reference["compose_manifest_paths"]]
        workspace_root = manifests[0].parent
        parsed = []
        for manifest in manifests:
            transfers.append((manifest, manifest.name, "0644"))
            document = yaml.safe_load(manifest.read_text()) or {}
            parsed.append((manifest, document))
            for entry in document.get("include", []):
                path = entry.get("path") if isinstance(entry, dict) else entry
                if not isinstance(path, str):
                    raise ValueError(f"Unsupported include entry in {manifest.name}")
                included = manifest.parent / path
                transfers.append((included, path, "0644"))
                parsed.append((included, yaml.safe_load(included.read_text()) or {}))

        # Compose resolves ./secrets/*.txt relative to the manifest directory.
        for secret in sorted((manifests[0].parent / "secrets").glob("*.txt")):
            transfers.append((secret, f"secrets/{secret.name}", "0644"))

        # Files that compose bind-mounts from the workspace (./...); they must exist on the target host.
        for manifest, document in parsed:
            for source in _relative_bind_mounts(document):
                local = (manifest.parent / source).resolve()
                if local.is_file():
                    mode = "0755" if local.suffix == ".sh" or os.access(local, os.X_OK) else "0644"
                    transfers.append((local, str(local.relative_to(workspace_root.resolve())), mode))

        for source, _, _ in transfers:
            if not source.is_file():
                raise ValueError(f"Missing file {source}; run the configuration step first")
        return transfers


def _relative_bind_mounts(document: dict) -> List[str]:
    """Return the relative (./ or ../) bind-mount sources of every service in a compose document.

    Args:
        document: A parsed compose manifest.

    Returns:
        Source paths as written in the manifest, relative to its directory.
    """
    sources = []
    for service in (document.get("services") or {}).values():
        for volume in (service or {}).get("volumes") or []:
            if isinstance(volume, dict):
                source = volume.get("source") if volume.get("type") == "bind" else None
            else:
                source = str(volume).split(":", 1)[0]
            if isinstance(source, str) and source.startswith(("./", "../")):
                sources.append(source)
    return sources
