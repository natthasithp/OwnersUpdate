"""Temporal itself: real upgrades over several minor versions, none of them skipped, and real failures. Its two databases are on a
PostgreSQL server that others use too. Only with OU_REAL=1; in GitHub Actions each test is a job of its own (.github/workflows/real.yml)."""
import json
import os
import pathlib
import shutil
import subprocess

import pytest
from conftest import Stack

pytestmark = pytest.mark.real
HERE = pathlib.Path(__file__).parent / "temporal"
VERSIONS = os.environ.get("OU_TEMPORAL", "1.30.10 1.31.7 1.32.4 1.33.0").split()        # the newest of each minor, one after the other
IMAGE = "temporalio/server:%s"
FAST = "steady: 5, stop_wait: 20, minor_wait_days: 0, patch_wait_days: 0"


class Flows(Stack):
    """a namespace with five open workflows, one of them signalled, and a finished one"""
    def make(self, more="", change=lambda text: text):
        text = (HERE / "compose.yaml").read_text().replace("OLD", VERSIONS[0]).replace("{reserve_gb: 1}", "{reserve_gb: 1, %s}" % FAST)
        text = text.replace('"crane ls temporalio/server"', '"echo %s | tr \' \' \'\\\\n\'"' % " ".join(VERSIONS)).replace("      steps: minor\n", "      steps: minor\n" + more)
        self.file.write_text("name: %s\n" % self.name + change(text))
        shutil.copy(HERE / "dynamicconfig.yaml", self.dir)
        self.compose("up", "-d", "--wait", "db")
        self.sql("postgres", "create role temporal login password 'invented-pw'")
        for name in ("temporal", "temporal_visibility"):
            self.sql("postgres", "create database %s owner temporal" % name)
        self.sql("postgres", "create database others")
        self.sql("others", "create table t (x int); insert into t values (1)")
        self.compose("up", "-d", "tools")
        self.compose("exec", "-T", "tools", "sh", script="setup.sh")
        self.compose("up", "-d")
        self.compose("exec", "-T", "tools", "sh", script="seed.sh")
        self.schema = self.schemas()

    def compose(self, *args, script=None):
        with open(HERE / script if script else os.devnull) as fh:
            r = subprocess.run(["docker", "compose", "-f", str(self.file), *args], stdin=fh, capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, "%s\n%s\n%s" % (args, r.stdout[-3000:], r.stderr[-3000:])
        return r.stdout.strip()

    def sql(self, database, text):
        return self.compose("exec", "-T", "db", "psql", "-U", "postgres", "-d", database, "-Atc", text)

    def schemas(self):
        return [self.sql(d, "select curr_version from schema_version") for d in ("temporal", "temporal_visibility")]

    def flows(self):
        out = self.run("tools", "temporal workflow list -n shop -o json")
        return {w["execution"]["workflowId"]: w["status"].rsplit("_", 1)[-1] for w in json.loads(out)}

    def is_whole(self, version, more=()):
        """this version runs, and every workflow is there, with its history"""
        assert "temporalio/server:%s" % version in self.updater().p.container("temporal")["Config"]["Image"]
        assert version in self.run("temporal", "temporal-server --version")
        assert self.flows() == dict({"order-%d" % i: "RUNNING" for i in range(1, 6)}, **{"order-0": "TERMINATED"}, **{n: "RUNNING" for n in more})
        assert "EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED" in self.run("tools", "temporal workflow show -n shop -w order-1 -o json")

    def start(self, name):
        """a new workflow, and a signal to one from before the update"""
        self.run("tools", "temporal workflow start -n shop --task-queue q --type Order --workflow-id %s && temporal workflow signal -n shop -w order-2 "
                 "--name paid && for i in $(seq 60); do temporal workflow list -n shop | grep -q %s && exit; sleep 1; done; exit 1" % (name, name))


@pytest.fixture
def flows(tmp_path):
    s = Flows(tmp_path)
    yield s
    s.down()


def test_every_minor_version_and_back(flows):
    """each step is an update of its own, tried on a copy first, with the schema changed before the new server starts"""
    flows.make()
    up = flows.updater(log=print)
    db = up.p.container("db")["State"]["StartedAt"]
    r = up.update("temporal", IMAGE % VERSIONS[-1])
    assert r.status == "updated" and VERSIONS[0] in r.old, r
    assert [(x["kind"], x["phase"], x["from"], x["to"]) for x in up.runs("temporal")] == [
        (kind, phase, a, b) for a, b in zip(VERSIONS, VERSIONS[1:]) for kind, phase in (("trial", "passed"), ("update", "ok"))]
    flows.is_whole(VERSIONS[-1])
    new = flows.schemas()
    assert new != flows.schema
    flows.start("order-new")
    flows.is_whole(VERSIONS[-1], ["order-new"])
    flows.sql("others", "insert into t values (2)")
    r = up.back("temporal")                                  # one step, to the minor version before
    assert r.status == "rolled back" and not r.warnings, r
    flows.is_whole(VERSIONS[-2])
    flows.start("order-later")
    assert flows.sql("others", "select count(*) from t") == "2" and up.p.container("db")["State"]["StartedAt"] == db


def test_failures_on_the_server_itself(flows):
    """no trial, so that each failure hits the real server"""
    flows.make("      trial: false\n")
    text, first, second = flows.file.read_text(), VERSIONS[1], VERSIONS[2]
    started = flows.updater().p.container("temporal")["State"]["StartedAt"]

    # a minor version that is not to be had is not jumped over, and nothing was stopped
    flows.file.write_text(text.replace(" %s " % second, " "))
    r = flows.updater(log=print).update("temporal", IMAGE % VERSIONS[-1])
    assert r.status == "refused" and "would skip %s" % ".".join(second.split(".")[:2]) in r.reason, r
    assert flows.updater().p.container("temporal")["State"]["StartedAt"] == started

    # the schema was changed, and then a step fails
    flows.file.write_text(text.replace("      check:\n", "        - \"echo no such thing >&2; exit 5\"\n      check:\n", 1))
    r = flows.updater(log=print).update("temporal", IMAGE % first)
    assert r.status == "rolled back" and "no such thing" in r.reason, r
    flows.is_whole(VERSIONS[0])
    assert flows.schemas() == flows.schema

    # without the schema step the new server does not start: that is why it comes before
    a, b = text.index("      migrate:\n"), text.index("      check:\n")
    flows.file.write_text(text[:a] + text[b:])
    r = flows.updater(log=print).update("temporal", IMAGE % first)
    print(r)
    assert r.status == "rolled back", r
    flows.is_whole(VERSIONS[0])
    assert flows.schemas() == flows.schema

    # on the way over several versions the second one fails: it stays on the first, which was well
    flows.file.write_text(text.replace("      check:\n", "      check:\n        - \"! temporal-server --version | grep -qF %s\"\n" % second, 1))
    up = flows.updater(log=print)
    r = up.update("temporal", IMAGE % VERSIONS[-1], again=True)
    assert r.status == "rolled back" and "on the way to" in r.reason and "check failed" in r.reason, r
    flows.is_whole(first)
    flows.start("order-new")
    assert up.update("temporal", IMAGE % second).status == "waiting"       # not again every night
