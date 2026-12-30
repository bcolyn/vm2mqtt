import json
import logging
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable, List

import mmh3
import requests

from vm2mqtt import VirtualMachine, VMManager, VMStatus

LIST_TIMEOUT = (10, 30)
# Deploys can be silent for a while: image pulls, waiting for health checks, slow container shutdowns
ACTION_TIMEOUT = (10, 900)

ON_STATUSES = {"running", "partially running", "deploying", "restarting"}


class ArcaneError(Exception):
    pass


@dataclass(frozen=True)
class Project(VirtualMachine):
    # Projects can be renamed in Arcane, so the name can't be part of their identity
    name: str = field(compare=False)
    environment_id: str

    def unique_id(self) -> str:
        return f"{self.manager.uid}/{self.environment_id}/project/{self.vmid}"


def map_status(status: str) -> bool:
    return status in ON_STATUSES


class ArcaneManager(VMManager):
    """ Exposes tagged Arcane projects. Requires Arcane v3, earlier versions use different routes. """
    remove_missing = True

    _url: str
    _token: str
    _tag: str
    _verify_ssl: bool

    def __init__(self):
        super().__init__()
        self.name = "Arcane"
        self._session = requests.Session()
        self._last_known: dict[str, List[VMStatus]] = {}
        # Requested state of projects with a start/stop still in progress
        self._pending: dict[Project, bool] = {}
        self._locks: dict[Project, threading.Lock] = defaultdict(threading.Lock)

    def connect(self, url: str, token: str, tag: str = "vm2mqtt", verify_ssl: bool = True):
        self._url = url.rstrip("/")
        self._token = token
        self._tag = tag.strip().lower()
        self._verify_ssl = verify_ssl
        self.uid = f"arcane-{mmh3.hash(self._url)}"

    def _request(self, method: str, rel_url: str, params=None, timeout=LIST_TIMEOUT, stream=False):
        # Polling reuses its connection. Commands get a new one: they aren't retried if the server just closed an idle one.
        send = self._session.request if method == "GET" else requests.request
        # Redirects are refused: following one would turn a POST into a GET, which does nothing but looks successful
        response = send(method, f"{self._url}/api{rel_url}", headers={"X-API-Key": self._token},
                        params=params, verify=self._verify_ssl, timeout=timeout, stream=stream,
                        allow_redirects=False)
        if response.status_code != 200:
            with response:
                raise ArcaneError(f"{method} {rel_url}: {response.status_code} - {response.text[:500]}")
        return response

    def _list(self, rel_url: str, **params) -> List[dict]:
        # limit=-1 disables paging
        return self._request("GET", rel_url, params={"limit": -1, **params}).json()["data"] or []

    def list_vms(self) -> List[VMStatus]:
        environments = [env for env in self._list("/agents")
                        if env["enabled"] and env.get("localDockerEnabled") is not False]
        if not environments:
            # Arcane does not report missing permissions here, it just returns an empty list
            logging.warning("Arcane returned no usable environments, "
                            "check that the API key has the environments:list permission")
        known = {}
        for env in environments:
            env_id = env["id"]
            try:
                known[env_id] = self._list_projects(env, show_environment=len(environments) > 1)
            except (requests.RequestException, ArcaneError) as ex:
                logging.error(f"Could not list projects of Arcane environment {env['name']}: {ex}")
                known[env_id] = self._last_known.get(env_id, [])
        if environments and not any(known.values()):
            logging.warning(f"No Arcane projects with tag '{self._tag}' found")
        self._last_known = known
        return [VMStatus(vm_status.vm, self._pending.get(vm_status.vm, vm_status.status))
                for vm_statuses in known.values() for vm_status in vm_statuses]

    def _list_projects(self, env: dict, show_environment: bool) -> List[VMStatus]:
        def from_json(project: dict) -> VMStatus:
            name = f"{project['name']} ({env['name']})" if show_environment else project["name"]
            return VMStatus(Project(project["id"], name, self, env["id"]), map_status(project["status"]))

        # Arcane ignores the filter and returns all projects if it considers the tag invalid, so check the tags here too
        return [from_json(project) for project in self._list(f"/agents/{env['id']}/projects", tags=self._tag)
                if self._tag in (tag["name"].lower() for tag in project.get("tags") or [])]

    def start(self, vm: Project):
        self._run_in_background(vm, True, self._up)

    def shutdown(self, vm: Project):
        self._run_in_background(vm, False, self._down)

    def _run_in_background(self, vm: Project, target: bool, action: Callable[[Project], None]):
        """ These calls only return once Arcane is done, which would block the MQTT thread for too long """
        self._pending[vm] = target

        def run():
            with self._locks[vm]:
                if self._pending.get(vm) != target:
                    return  # overtaken by a newer command
                try:
                    action(vm)
                    logging.info(f"Arcane project {vm.name} is now {'up' if target else 'down'}")
                except Exception as ex:
                    logging.error(f"Could not {'start' if target else 'stop'} Arcane project {vm.name}: {ex}")
                finally:
                    if self._pending.get(vm) == target:
                        del self._pending[vm]

        threading.Thread(target=run, name=f"arcane-{vm.vmid}", daemon=True).start()

    def _up(self, vm: Project):
        # The response is a stream of JSON lines. The status is always 200, failures are reported in the stream.
        with self._request("POST", f"/agents/{vm.environment_id}/projects/{vm.vmid}/deploy",
                           params={"action": "up"}, timeout=ACTION_TIMEOUT, stream=True) as response:
            for line in response.iter_lines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("error"):
                    raise ArcaneError(event["error"])
                if event.get("done"):
                    return
        raise ArcaneError("deployment stream ended without completing")

    def _down(self, vm: Project):
        self._request("POST", f"/agents/{vm.environment_id}/projects/{vm.vmid}",
                      params={"action": "down"}, timeout=ACTION_TIMEOUT)
