import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from vm2mqtt.arcane import ArcaneManager, map_status  # noqa: E402
from vm2mqtt.mqtt import MQTTBridge  # noqa: E402


class FakeArcane(ThreadingHTTPServer):
    """ Mimics the routes and responses of Arcane v3.5.1 """
    daemon_threads = True
    connections = 0

    def process_request(self, request, client_address):
        self.connections += 1
        super().process_request(request, client_address)

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.environments = [{"id": "0", "name": "Local", "enabled": True}]
        self.projects = {"0": [project("p1", "minecraft")]}
        self.offline = set()
        self.calls = []
        self.deploy_error = None
        self.redirect = False
        self.release = threading.Event()  # start/stop calls wait for this
        self.release.set()


def project(project_id, name, status="running", tags=("vm2mqtt",)):
    return {"id": project_id, "name": name, "status": status,
            "tags": [{"name": tag, "color": "blue", "sources": ["ui"]} for tag in tags]}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keeps connections open

    def log_message(self, *args):
        pass

    def reply(self, status, body: bytes):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply_json(self, data, status=200):
        self.reply(status, json.dumps(data).encode())

    def parse(self):
        url = urlparse(self.path)
        return url.path.strip("/").split("/"), {k: v[0] for k, v in parse_qs(url.query).items()}

    def do_GET(self):
        path, query = self.parse()
        if self.headers["X-API-Key"] != "secret":
            return self.reply_json({"error": "unauthorized"}, 401)
        if path == ["api", "agents"]:
            return self.reply_json({"success": True, "data": self.server.environments})
        env_id = path[2]
        if env_id in self.server.offline:
            return self.reply_json({"error": "agent offline"}, 502)
        items = self.server.projects[env_id]
        if query["tags"] != "in,valid":
            items = [p for p in items if query["tags"] in [t["name"] for t in p["tags"]]]
        # Arcane returns 20 items unless told otherwise
        if query.get("limit") != "-1":
            items = items[:20]
        return self.reply_json({"success": True, "data": items})

    def do_POST(self):
        path, query = self.parse()
        if self.server.redirect:
            self.send_response(301)
            self.send_header("Location", self.server.url + "/api/agents")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.server.release.wait(5)
        self.server.calls.append(("/".join(path), query["action"]))
        if path[-1] == "deploy":
            last = {"error": self.server.deploy_error} if self.server.deploy_error else {"done": True}
            return self.reply(200, b'{"type":"activity","activityId":"a"}\n' + json.dumps(last).encode() + b"\n")
        return self.reply_json({"success": True, "data": {"message": "ok"}})


class ArcaneTest(unittest.TestCase):
    def setUp(self):
        self.server = FakeArcane()
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.manager = self.connect()

    def connect(self, **kwargs):
        manager = ArcaneManager()
        manager.connect(self.server.url + "/", kwargs.pop("token", "secret"), **kwargs)
        return manager

    def bridge(self):
        bridge = MQTTBridge()
        bridge._client = MagicMock()
        bridge.hook_manager(self.manager)
        return bridge

    def wait_idle(self):
        deadline = time.time() + 5
        while self.manager._pending:
            self.assertLess(time.time(), deadline, "start/stop did not finish")
            time.sleep(0.01)

    def listed(self, manager=None):
        return [(s.vm.name, s.status) for s in (manager or self.manager).list_vms()]

    def test_status_mapping(self):
        for status in ("running", "partially running", "deploying", "restarting"):
            self.assertTrue(map_status(status), status)
        for status in ("stopped", "stopping", "unknown"):
            self.assertFalse(map_status(status), status)

    def test_lists_only_tagged_projects(self):
        self.server.projects["0"].append(project("p2", "mosquitto", tags=("infra",)))
        self.assertEqual([("minecraft", True)], self.listed())
        self.assertEqual([("mosquitto", True)], self.listed(self.connect(tag="Infra")))

    def test_exposes_nothing_if_arcane_ignores_the_tag(self):
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual([], self.listed(self.connect(tag="in,valid")))
        self.assertIn("in,valid", logs.output[0])

    def test_warns_if_the_key_cannot_see_environments(self):
        self.server.environments = []
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual([], self.listed())
        self.assertIn("environments:list", logs.output[0])

    def test_lists_more_than_one_page(self):
        self.server.projects["0"] = [project(f"p{i}", f"n{i}") for i in range(30)]
        self.assertEqual(30, len(self.listed()))

    def test_polling_reuses_the_connection(self):
        for _ in range(3):
            self.listed()
        self.assertEqual(1, self.server.connections)

    def test_environments(self):
        self.server.environments += [{"id": "e2", "name": "NAS", "enabled": True},
                                     {"id": "e3", "name": "Old", "enabled": False}]
        self.server.projects["e2"] = [project("p1", "minecraft", "stopped")]
        self.assertEqual([("minecraft (Local)", True), ("minecraft (NAS)", False)], self.listed())
        self.assertEqual(2, len({s.vm.unique_id() for s in self.manager.list_vms()}))

    def test_offline_environment_keeps_its_switches(self):
        bridge = self.bridge()
        self.server.offline.add("0")
        with self.assertLogs(level="ERROR"):
            bridge.refresh()
        self.assertEqual(1, len(bridge._vm_status))

    def test_failing_manager_does_not_stop_the_bridge(self):
        self.manager = self.connect(token="wrong")
        with self.assertLogs(level="ERROR") as logs:
            bridge = self.bridge()
        self.assertIn("401", logs.output[0])
        self.manager._token = "secret"
        bridge.refresh()
        self.assertEqual(1, len(bridge._vm_status))

    def test_renamed_project_is_the_same_switch(self):
        bridge = self.bridge()
        self.server.projects["0"][0]["name"] = "minecraft2"
        self.server.projects["0"][0]["status"] = "stopped"
        bridge.refresh()
        self.assertEqual([False], list(bridge._vm_status.values()))

    def test_untagged_project_is_removed_and_can_return(self):
        bridge = self.bridge()
        vm = next(iter(bridge._vm_status))
        discovery, command = bridge.discovery_topic(vm), bridge.command_topic(vm)
        self.server.projects["0"][0]["tags"] = []
        bridge.refresh()
        self.assertEqual({}, bridge._vm_status)
        bridge._client.publish.assert_called_with(discovery, "", retain=False)
        bridge._client.unsubscribe.assert_called_with(command)
        self.assertNotIn(command, bridge._subscriptions)
        self.server.projects["0"] = [project("p1", "minecraft")]
        bridge.refresh()
        self.assertEqual(1, len(bridge._vm_status))

    def test_switching_does_not_block_and_calls_arcane(self):
        bridge = self.bridge()
        uid = next(iter(bridge._vm_status)).unique_id()
        self.server.release.clear()
        bridge.start_stop_vm("OFF", uid)  # would hang here if it waited for Arcane
        bridge.refresh()  # Arcane still says running, the switch should not jump back
        self.assertEqual([False], list(bridge._vm_status.values()))
        self.server.release.set()
        self.wait_idle()
        bridge.start_stop_vm("ON", uid)
        self.wait_idle()
        self.assertEqual([("api/agents/0/projects/p1", "down"), ("api/agents/0/projects/p1/deploy", "up")],
                         self.server.calls)

    def test_failed_deploy_is_logged_and_reverted(self):
        self.server.projects["0"][0]["status"] = "stopped"
        self.server.deploy_error = "pull access denied"
        bridge = self.bridge()
        with self.assertLogs(level="ERROR") as logs:
            bridge.start_stop_vm("ON", next(iter(bridge._vm_status)).unique_id())
            self.wait_idle()
        self.assertIn("pull access denied", logs.output[0])
        bridge.refresh()
        self.assertEqual([False], list(bridge._vm_status.values()))

    def test_redirect_is_an_error(self):
        self.server.redirect = True
        vm = self.manager.list_vms()[0].vm
        with self.assertLogs(level="ERROR") as logs:
            self.manager.shutdown(vm)
            self.wait_idle()
        self.assertIn("301", logs.output[0])


if __name__ == "__main__":
    unittest.main()
