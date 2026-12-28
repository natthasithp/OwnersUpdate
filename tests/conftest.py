"""Throw-away compose projects for the tests marked `docker`. Everything is named ou-test-* and removed afterwards."""
import json
import os
import subprocess
import uuid

import pytest

from ownersupdate import Project, Updater

# two real versions of small public images; any pair works
OLD = os.environ.get("OU_TEST_OLD", "alpine:3.21")
NEW = os.environ.get("OU_TEST_NEW", "alpine:3.22")


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True, timeout=300)


def pytest_configure(config):
    config.addinivalue_line("markers", "docker: needs a Docker engine on this machine")
    config.addinivalue_line("markers", "real: real upgrades of real programs; needs Docker, some GB and minutes")


def pytest_collection_modifyitems(items):
    for i in items:
        if "real" in i.keywords and os.environ.get("OU_REAL") != "1":
            i.add_marker(pytest.mark.skip(reason="set OU_REAL=1 to run the real upgrades of PostgreSQL and ERPNext"))
    if os.environ.get("OU_DOCKER") == "1":
        return
    for i in items:
        if "docker" in i.keywords:
            i.add_marker(pytest.mark.skip(reason="set OU_DOCKER=1 to run the tests that start containers"))


class Stack:
    def __init__(self, folder):
        self.dir, self.name = folder, "ou-test-" + uuid.uuid4().hex[:8]
        self.file, self.state = folder / "compose.yaml", folder / "state"

    def write(self, services, settings=None, volumes=("data",)):
        doc = {"name": self.name, "services": services, "volumes": {v: {} for v in volumes},
               "x-ownersupdate": {"defaults": {"steady": 1, "health_wait": 30, "stop_wait": 1, "reserve_gb": 0, "trial": False},
                                  "services": settings or {}}}
        lines = ["name: " + self.name, "x-ownersupdate: " + json.dumps(doc["x-ownersupdate"]),
                 "volumes: " + json.dumps(doc["volumes"]), "services:"]
        for n, s in services.items():
            lines.append("  %s:   # a comment that stays" % n)
            lines += ["    %s: %s" % (k, v if k == "image" else json.dumps(v).replace("$", "$$")) for k, v in s.items()]
        self.file.write_text("\n".join(lines) + "\n")

    def up(self):
        r = sh("docker", "compose", "-f", str(self.file), "up", "-d", "--wait")
        assert r.returncode == 0, r.stderr

    def updater(self, log=lambda text: None, **kw):
        return Updater(Project([str(self.file)], **kw), str(self.state), log=log)

    def run(self, service, cmd):
        r = sh("docker", "compose", "-f", str(self.file), "exec", "-T", service, "sh", "-c", cmd)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def down(self):
        sh("docker", "rm", "-f", "ownersupdate-%s-app" % self.name)
        sh("docker", "compose", "-f", str(self.file), "down", "-v", "-t", "0", "--remove-orphans")


@pytest.fixture
def stack(tmp_path):
    s = Stack(tmp_path)
    yield s
    s.down()
    sh("docker", "run", "--rm", "-v", "%s:/x" % tmp_path, OLD, "sh", "-c", "rm -rf /x/*")
