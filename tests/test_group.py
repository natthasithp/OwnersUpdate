"""Programs of several containers, tools that work on the data before the start, and data that has to be carried over a new major.
Small invented programs in alpine; the real ones are in test_postgres.py and test_erpnext.py."""
import json
import os
import signal
import subprocess
import sys
import time

import pytest
from conftest import NEW, OLD, Stack, sh
from test_copies import left, started
from test_docker import killed

from ownersupdate import convert, copies, update
from ownersupdate.update import Updater

pytestmark = pytest.mark.docker
BOX = {"image": OLD, "init": True, "restart": "always"}
NUMBER = NEW.rsplit(":", 1)[1]
# it starts only when the data has the format of its own version
SERVE = "want=1; grep -q '^%s' /etc/alpine-release && want=2; grep -qx \"$want\" /data/format || exit 1; %%s sleep 10000" % NUMBER
MIGRATE = "echo 2 > /data/format; echo migrated >> /data/log"


def program(stack, extra="", **settings):
    """web and worker on one image, a job that ran once, and a database with data of its own"""
    web = dict(BOX, command=["sh", "-c", SERVE % ""], volumes=["data:/data"])
    stack.write({"web": web, "worker": dict(web, command=["sh", "-c", SERVE % extra]),
                 "job": {"image": OLD, "command": ["true"]}, "db": dict(BOX, command=["sleep", "10000"], volumes=["db:/db"])},
                {"web": dict({"together": ["worker", "job"], "with": ["db"], "migrate": [MIGRATE], "check": ["grep -qx 2 /data/format || "
                 "! grep -q '^%s' /etc/alpine-release" % NUMBER], "counts": {"lines": "wc -l < /data/log"}}, **settings)}, ("data", "db"))
    r = sh("docker", "run", "--rm", "-v", stack.name + "_data:/data", OLD, "sh", "-c", "echo 1 > /data/format; echo first > /data/log")
    assert r.returncode == 0, r.stderr
    r = sh("docker", "compose", "-f", str(stack.file), "up", "-d")
    assert r.returncode == 0, r.stderr
    stack.run("db", "echo rows > /db/rows")
    return stack.updater()


def images(stack):
    return {line.strip().split("@")[0] for line in stack.file.read_text().splitlines() if line.strip().startswith("image:")}


def old_again(stack, up):
    old = up.p.container("db")["Image"]
    return stack.run("web", "cat /data/format /data/log") == "1\nfirst" and all(up.p.container(n)["Image"] == old for n in ("web", "worker"))


def test_all_change_together_and_go_back_together(stack):
    up = program(stack, trial="auto")
    r = up.update("web", NEW)
    assert r.status == "updated", r
    assert [x["kind"] for x in up.runs("web")] == ["trial", "update"] and not left(stack)
    assert up.p.container("web")["Image"] == up.p.container("worker")["Image"] != up.p.container("db")["Image"]
    assert stack.run("web", "cat /data/log") == "first\nmigrated"            # once: the trial worked on its copy
    assert images(stack) == {"image: " + OLD, "image: " + NEW} and stack.file.read_text().count(NEW + "@") == 3
    r = up.back("web")
    assert r.status == "rolled back" and old_again(stack, up) and NEW not in stack.file.read_text(), r
    assert up.p.container("worker")["HostConfig"]["RestartPolicy"]["Name"] == "always"


def test_a_tool_in_another_image(stack):
    """it runs as the service, with its variables and volumes, in the image named after the new tag"""
    tool = {"image": OLD.rsplit(":", 1)[0] + ":$$OWNERSUPDATE_TAG", "run": "grep -q '^%s' /etc/alpine-release && %s" % (NUMBER, MIGRATE)}
    up = program(stack, migrate=[tool])
    r = up.update("web", NEW)
    assert r.status == "updated" and stack.run("web", "cat /data/log") == "first\nmigrated", r
    assert up.back("web").status == "rolled back" and old_again(stack, up)
    up = program(stack, migrate=[dict(tool, image="alpine:no-such-tag")])
    r = up.update("web", NEW)
    assert r.status == "refused" and "cannot pull alpine:no-such-tag" in r.reason and old_again(stack, up), r


@pytest.mark.parametrize("settings, extra, why", [
    ({"migrate": [MIGRATE, "echo no such app >&2; exit 5"]}, "", "migrate failed: echo no such app"),
    ({}, "[ $want = 1 ] || exit 3;", "worker"),
    ({"check": [{"in": "worker", "run": "! grep -q migrated /data/log"}]}, "", "check failed"),
    ({"migrate": [MIGRATE + "; : > /data/log"]}, "", "less data than before")])
def test_what_fails_brings_everything_back(stack, settings, extra, why):
    up = program(stack, extra, **settings)
    r = up.update("web", NEW)
    assert r.status == "rolled back" and why in r.reason and old_again(stack, up), r
    assert stack.run("db", "cat /db/rows") == "rows" and stack.file.read_text().count(OLD + "@") == 3
    if "no such app" in why:
        assert "(exit code 5)" in r.reason and r.reason.endswith("\nno such app") or r.reason.endswith(" no such app"), r
        assert "no such app" in open(os.path.join(r.folder, "migrate-2.log")).read()
    before = started(up, "web", "worker")
    assert up.update("web", NEW).status == "waiting" and started(up, "web", "worker") == before      # not again every night


def test_the_one_that_did_not_start_is_named(stack, monkeypatch):
    """also when compose only says that something is not healthy; what it says depends on the moment it looks"""
    up = program(stack, "[ $want = 1 ] || exit 3;")
    real, first = up.p.compose, [True]

    def vague(*args, **kw):
        r = real(*args, **kw)
        if first and "--wait" in args:
            first.clear()
            time.sleep(2)                                    # it waited, and saw only that they are not all well
            r.returncode, r.stdout, r.stderr = 1, "", "application not healthy after 30s"
        return r
    monkeypatch.setattr(up.p, "compose", vague)
    r = up.update("web", NEW)
    assert r.status == "rolled back" and "not healthy after 30s" in r.reason and "worker (" in r.reason and old_again(stack, up), r


def test_a_trial_fails_when_the_way_back_does(stack, monkeypatch):
    up = program(stack, trial=True)
    monkeypatch.setattr(Updater, "_put_data", lambda self, run, side: self._save(run, side=side))
    r = up.update("web", NEW)
    assert r.status == "failed" and "way back" in r.reason and not left(stack), r
    monkeypatch.undo()
    assert old_again(stack, up) and up.drill("web", NEW).status == "passed" and old_again(stack, up)


@pytest.mark.parametrize("verb", ["resume", "update"])
def test_cut_off_while_the_tools_work(stack, verb):
    """the tool outlives the kill of the updater; it is stopped, and what it did is taken back"""
    up = program(stack, migrate=[MIGRATE + "; [ ! -e /data/slow ] || sleep 600"])
    stack.run("web", "touch /data/slow")
    p = subprocess.Popen([sys.executable, "-m", "ownersupdate", "-f", str(stack.file), "--state", str(stack.state), "update", "web", "--to", NEW],
                         stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, start_new_session=True)
    once = "ownersupdate-once-%s-web" % stack.name
    for line in p.stderr:
        if ": migrate: " in line:
            break
    for _ in range(200):
        if sh("docker", "exec", once, "grep", "-qx", "2", "/data/format").returncode == 0:
            break
    os.killpg(p.pid, signal.SIGKILL)                         # a power cut takes the docker commands with it, but this container stays
    p.wait(60)
    p.stderr.close()
    up = stack.updater()
    assert up.runs("web")[-1]["phase"] == "preparing" and up.keep("web").status == "refused"
    assert sh("docker", "container", "inspect", once).returncode == 0
    r = getattr(up, verb)("web")
    assert r.status == "rolled back" and "cut off while" in r.reason and old_again(stack, up), r
    assert sh("docker", "container", "inspect", once).returncode
    stack.run("web", "rm /data/slow")
    assert stack.updater().update("web", NEW).status == "updated"            # a cut says nothing against the version


def test_cut_off_between_the_tools_and_the_start(stack, monkeypatch):
    up = program(stack)

    def cut(run):
        raise KeyboardInterrupt
    monkeypatch.setattr(up, "_up_and_check", cut)
    with pytest.raises(KeyboardInterrupt):
        up.update("web", NEW)
    assert up.runs("web")[-1]["phase"] == "switching"
    r = stack.updater().resume("web")
    assert r.status == "rolled back" and old_again(stack, up), r


def test_a_good_group_cut_off_during_its_checks_stays(stack):
    up = program(stack, steady=20)
    p = subprocess.Popen([sys.executable, "-m", "ownersupdate", "-f", str(stack.file), "--state", str(stack.state), "update", "web", "--to", NEW],
                         stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, start_new_session=True)
    for line in p.stderr:
        if line.strip().endswith("switching"):
            break
    old, end = up.p.container("db")["Image"], time.monotonic() + 15
    while time.monotonic() < end and not all(len(c) == 1 and c[0]["State"]["Status"] == "running" and c[0]["Image"] != old
                                             for c in (up.p.containers("web"), up.p.containers("worker"))):
        time.sleep(0.2)
    time.sleep(2)                                            # `docker compose up` sees it too, and ends
    p.kill()
    p.wait(60)
    p.stderr.close()
    stack.file.write_text(stack.file.read_text().replace('"steady": 20', '"steady": 1'))
    r = stack.updater().resume("web")
    assert r.status == "updated" and "migrated" in stack.run("web", "cat /data/log"), r


def test_the_image_line_in_a_shared_block(stack):
    up = program(stack)
    head = "x-program: &program\n  image: %s   # one line for all\n  restart: always\n" % OLD
    text = stack.file.read_text()
    for n in ("web", "worker"):
        text = text.replace("  %s:   # a comment that stays\n    image: %s\n" % (n, OLD), "  %s:\n    <<: *program\n" % n)
    text = text.replace("  job:   # a comment that stays\n    image: %s\n" % OLD, "  job:\n    <<: *program\n")
    stack.file.write_text(head + text)
    r = stack.updater().update("web", NEW)
    assert r.status == "updated" and stack.file.read_text().count(NEW) == 1 and "# one line for all" in stack.file.read_text(), r
    assert stack.updater().back("web").status == "rolled back" and old_again(stack, up)
    stack.file.write_text(stack.file.read_text() + "  other:\n    <<: *program\n")       # nobody asked to change that one
    r = stack.updater().update("web", NEW, again=True)
    assert r.status == "refused" and "not in `together`" in r.reason, r


def test_volumes_without_a_name_can_start_afresh(stack):
    """what an image keeps in one (built web pages) would be carried over to the next version otherwise"""
    web = dict(BOX, command=["sleep", "10000"], volumes=["/pages"])
    for fresh in (False, True):
        stack.write({"web": web}, {"web": {"skip": ["/pages"], "renew_anonymous": fresh}}, ())
        sh("docker", "compose", "-f", str(stack.file), "down", "-v", "-t", "0")
        stack.up()
        stack.run("web", "echo old > /pages/x")
        assert stack.updater().update("web", NEW).status == "updated"
        assert (stack.run("web", "ls /pages") == "") == fresh


# ---------------------------------------------------------------- a database that others use too, in the copy as well
def test_a_dump_that_a_trial_can_load(stack):
    db = dict(BOX, command=["sh", "-c", "mkdir -p /db; sleep 10000"])        # no volume: an empty one starts without anything
    web = dict(BOX, command=["sh", "-c", "grep -q '^%s' /etc/alpine-release && echo new > /data/x; sleep 10000" % NUMBER], volumes=["data:/data"])
    stack.write({"db": db, "web": web}, {"web": {"trial": True, "trial_back": True, "check": ["test -e /data"], "counts": {"n": "echo 1"}, "dumps": {"shop": {
        "in": "db", "save": "cat /db/shop", "check": "grep -q .", "load": "test -e /db/users && cat > /db/shop", "list": "cat /db/shop",
        "copy": {"save": "cat /db/users", "load": "cat > /db/users"}}}}})
    stack.up()
    stack.run("db", "echo rows > /db/shop; echo users > /db/users")
    up = stack.updater()
    before = started(up, "db")
    r = up.update("web", NEW)
    assert r.status == "updated" and [x["kind"] for x in up.runs("web")] == ["trial", "update"] and not left(stack), r
    stack.run("db", "echo changed > /db/shop")
    assert up.back("web").status == "rolled back" and stack.run("db", "cat /db/shop") == "rows" and started(up, "db") == before
    assert up.drill("web", copy="last").status == "passed" and started(up, "db") == before


# ---------------------------------------------------------------- a new major that cannot read the old files
def database(stack, run="cp /ownersupdate-old/all /data/v2", **settings):
    """version 1 keeps its data in /data/v1, version 2 in /data/v2; the old one answers in the folder /sock"""
    code = ("v=1; grep -q '^%s' /etc/alpine-release && v=2; [ $v = 1 ] || [ ! -e /data/v1 ] || exit 1; touch /data/v$v; cp /data/v$v /sock/all; "
            "touch /tmp/ready; sleep 10000" % NUMBER)
    how = {"share": "/sock", "ready": "test -e /tmp/ready", "run": run, "compare": "echo start; cat /data/v[12]"}
    stack.write({"app": dict(BOX, command=["sh", "-c", code], volumes=["data:/data", "/sock"])},
                {"app": dict({"convert": how, "skip": ["/sock"], "policy": "all", "check": ["cat /data/v[12]"], "major_wait_days": 0,
                              "version": "grep -q '^%s' /etc/alpine-release && echo 2.1 || echo 1.9" % NUMBER}, **settings)})
    stack.up()
    stack.run("app", "printf 'a\\nb\\n' >> /data/v1")
    return stack.updater()


def staged():
    return sh("docker", "ps", "-aq", "--filter", "name=ou-stage").stdout + sh("docker", "volume", "ls", "-q", "--filter", "name=ou-stage").stdout


def test_data_is_carried_over_a_major(stack):
    up = database(stack, trial=True)
    r = up.update("app", NEW)
    assert r.status == "updated" and stack.run("app", "ls /data; cat /data/v2") == "v2\na\nb" and not left(stack), r
    assert not [n for n in os.listdir(r.folder) if n.startswith(("converted", "stage"))]
    stack.run("app", "echo c >> /data/v2")
    r = up.back("app")
    assert r.status == "rolled back" and stack.run("app", "ls /data; cat /data/v1") == "v1\na\nb", r
    assert up.drill("app", NEW).status == "passed"


@pytest.mark.parametrize("run, why", [
    ("head -n 1 /ownersupdate-old/all > /data/v2", "missing: b"), ("cp /ownersupdate-old/all /tmp/v2", "missing: a"),
    ("echo cannot >&2; exit 4", "exit code 4"), ("cp /ownersupdate-old/all /data/v2; echo x >> /data/v2", "not there before: x")])
def test_a_conversion_that_loses_something_changes_nothing(stack, run, why):
    up = database(stack, run)
    r = up.update("app", NEW)
    assert r.status == "rolled back" and why in r.reason and stack.run("app", "ls /data; cat /data/v1") == "v1\na\nb", r
    assert not up.runs("app")[-1]["attempts"]                # the data folder was never touched
    assert up.update("app", NEW).status == "waiting"


@pytest.mark.parametrize("where", ["takes the data over", "helper", "swap"])
def test_cut_off_while_the_data_is_carried_over(stack, monkeypatch, where):
    up, real = database(stack), Updater._helper

    def cut(self, run, what, *names):
        if where == "helper" and what == "backup" and names[0] == "converted":
            raise KeyboardInterrupt
        out = real(self, run, what, *names)
        if where == "swap" and what == "restore":            # the new data is in place, but nobody wrote that down
            raise KeyboardInterrupt
        return out
    if where == "takes the data over":
        killed(stack, where, signal.SIGKILL, "update", "app", "--to", NEW)
    else:
        monkeypatch.setattr(Updater, "_helper", cut)
        monkeypatch.setattr(copies, "sweep", lambda *a: None) if where == "helper" else None
        with pytest.raises(KeyboardInterrupt):
            up.update("app", NEW)
        monkeypatch.undo()
    up = stack.updater()
    assert up.runs("app")[-1]["phase"] == "preparing"
    r = up.resume("app")
    assert r.status == "rolled back" and stack.run("app", "ls /data; cat /data/v1") == "v1\na\nb", r
    assert convert.scratch(up.runs("app")[-1]) not in staged()
    assert up.update("app", NEW).status == "updated"


def test_a_minor_step_is_not_converted(stack):
    up = database(stack, "exit 9", version="echo 1.9")
    stack.file.write_text(stack.file.read_text().replace("] || exit 1; touch /data/v", "]; v=1; touch /data/v"))
    stack.up()
    r = stack.updater().update("app", NEW)
    assert r.status == "updated" and stack.run("app", "cat /data/v1") == "a\nb", (r, up)


def test_no_room_to_convert(stack, monkeypatch):
    up = database(stack)
    before = started(up, "app")
    real = update.shutil.disk_usage
    monkeypatch.setattr(update.shutil, "disk_usage", lambda p: real(p)._replace(free=10))
    r = up.update("app", NEW)
    assert r.status == "refused" and "not enough room" in r.reason and started(up, "app") == before, r


# ---------------------------------------------------------------- by itself: finding, building, waiting
def test_new_versions_are_found_built_and_tried_by_themselves(stack, monkeypatch, request):
    """an image built here follows the tags of its base: patches at once, a major after its days and never an x.0"""
    name = stack.name + "-own"
    request.addfinalizer(lambda: [sh("docker", "image", "rm", "-f", x) for x in sh("docker", "images", "-q", name).stdout.split()])
    (stack.dir / "Dockerfile").write_text("FROM %s\nARG V\nRUN echo program $V > /version\nCMD [\"sleep\", \"10000\"]\n" % OLD)
    build = "docker build -q --build-arg V=$OWNERSUPDATE_TAG -t $OWNERSUPDATE_IMAGE %s" % stack.dir

    def night(tags, days=0):
        (stack.dir / "tags").write_text("\n".join(tags))
        monkeypatch.setattr(update.time, "time", lambda now=TIME: now() + days * 86400)
        r = stack.updater().update("app")
        return r, stack.run("app", "cat /version")
    TIME = update.time.time
    assert sh("env", "OWNERSUPDATE_TAG=1.1", "OWNERSUPDATE_IMAGE=%s:1.1" % name, "sh", "-c", build).returncode == 0
    stack.write({"app": {"image": name + ":1.1", "init": True, "volumes": ["data:/data"]}}, {"app": {
        "local_image": True, "version": "cat /version", "build": build.replace("$", "$$"), "tags": "cat %s/tags" % stack.dir, "follow": True, "policy": "all",
        "major_from": 1, "major_wait_days": 7, "minor_wait_days": 2, "check": ["! grep -q ' 2.1$' /version"], "counts": {"x": "echo 1"}}})
    stack.up()
    assert night(["1.1", "2.0", "2.1-rc1"])[0].status == "nothing to do"
    r, v = night(["1.1", "1.2", "2.0"])
    assert r.status == "waiting" and "new minor waits" in r.reason and v == "program 1.1", r
    r, v = night(["1.1", "1.2", "2.0", "2.1"], 3)            # the major is seen for the first time; the minor is old enough
    assert r.status == "updated" and "major 2 was first seen here 0.0 days ago" in r.reason and v == "program 1.2", r
    r, v = night(["1.2", "2.1"], 9)
    assert r.status == "waiting" and "waits 7 days" in r.reason and v == "program 1.2", r
    assert night(["1.2", "2.1"], 11)[0].status == "waiting"  # old enough as a major; now the release itself is seen for the first time
    r, v = night(["1.2", "2.1", "3.1"], 14)
    assert r.status == "rolled back" and r.new.split(":")[1].startswith("ownersupdate-") and v == "program 1.2", r
    r, v = night(["1.2", "1.3", "2.1", "3.1"], 15)           # the failed one is not tried again, and holds nothing else up
    assert r.status == "waiting" and "2.1 failed here" in r.reason and "1.3 is 0.0 days old" in r.reason, r
    r, v = night(["1.2", "1.3", "2.1", "3.1"], 18)
    assert r.status == "updated" and v == "program 1.3", r
    night(["1.3", "2.2"], 19)
    r, v = night(["1.3", "2.2"], 22)
    assert r.status == "updated" and v == "program 2.2", r
    assert json.loads((stack.state / stack.name / "app.seen.json").read_text())["major 2"]


def test_a_version_the_image_says_itself_is_held_to_the_policy(stack):
    up = database(stack, policy="minor")
    before = started(up, "app")
    r = up.update("app", NEW)
    assert r.status == "refused" and "does not allow 1.9 -> 2.1" in r.reason and started(up, "app") == before, r
    up = database(stack, major_from=2)
    r = up.update("app", NEW)
    assert r.status == "waiting" and "first one taken is 2.2" in r.reason, r


# ---------------------------------------------------------------- a database of another compose project
@pytest.fixture
def other(tmp_path):
    """a database that several projects share: its own project, on a network that others may join"""
    s = Stack(tmp_path / "other")
    s.dir.mkdir()
    db = dict(BOX, command=["sh", "-c", "cp /run/secrets/pw /db/pw; exec sleep 10000"], volumes=["db:/db"], environment={"MODE": "shared"},
              healthcheck={"test": ["CMD", "test", "-e", "/db/pw"], "interval": "1s"}, secrets=["pw"], networks={"shared": {"aliases": ["store"]}})
    s.write({"db": db}, volumes=("db",))
    (s.dir / "pw").write_text("invented")
    s.file.write_text(s.file.read_text() + "secrets: {pw: {file: ./pw}}\nnetworks: {shared: {name: %s-shared}}\n" % s.name)
    s.up()
    s.run("db", "echo rows > /db/shop")
    yield s
    s.down()


def client(stack, other, **settings):
    dump = {"in": {"project": other.name, "service": "db"}, "save": "cat /db/shop", "check": "grep -q .", "load": "cat > /db/shop", "list": "cat /db/shop"}
    stack.write({"app": dict(BOX, command=["sleep", "10000"], networks=["shared"])}, {"app": dict(
        {"dumps": {"shop": dump}, "check": ["ping -c1 -W2 store && ping -c1 -W2 db"], "trial": True}, **settings)}, ())
    stack.file.write_text(stack.file.read_text() + "networks: {shared: {name: %s-shared, external: true}}\n" % other.name)
    stack.up()
    return stack.updater()


def test_a_trial_with_the_database_of_another_project(stack, other):
    up = client(stack, other)
    box = up._box(up.p.settings("app")["dumps"]["shop"])
    seen, real = [], copies.build

    def build(u, run, source, side):
        copy, mine = real(u, run, source, side)
        seen.append(sh("docker", "exec", copy.p.container("other-%s-db" % other.name)["Id"], "cat", "/db/shop", "/db/pw").stdout)
        return copy, mine
    copies.build = build
    try:
        r = up.update("app", NEW)
    finally:
        copies.build = real
    assert r.status == "updated" and [x["kind"] for x in up.runs("app")] == ["trial", "update"], r
    assert seen == ["rows\ninvented"] and not left(stack)
    assert up._box(up.p.settings("app")["dumps"]["shop"])["State"]["StartedAt"] == box["State"]["StartedAt"]        # the real one ran on
    assert up.drill("app").status == "passed"
    other.run("db", "echo more >> /db/shop")
    assert up.back("app").status == "rolled back" and other.run("db", "cat /db/shop") == "rows"


def test_a_database_that_cannot_be_set_up_again_is_refused(stack, other):
    up = client(stack, other)
    text = other.file.read_text()
    other.file.write_text(text.replace("\"MODE\": \"shared\"", "\"MODE\": \"changed\""))
    r = up.update("app", NEW)
    assert r.status == "refused" and "environment MODE" in r.reason, r
    other.file.rename(other.dir / "gone")
    r = up.update("app", NEW)
    (other.dir / "gone").rename(other.file)
    other.file.write_text(text)
    assert r.status == "refused" and "is not here" in r.reason and up.p.container("app")["Config"]["Image"] == OLD, r


# ---------------------------------------------------------------- a check from outside
def web(stack, check, **settings):
    """a service that says its version to whoever connects"""
    serve = "while :; do nc -l -p 8080 < /etc/alpine-release; done"
    stack.write({"app": dict(BOX, command=["sh", "-c", serve])}, {"app": dict({"check": check}, **settings)}, ())
    stack.up()
    return stack.updater()


def test_a_check_from_outside_works_on_a_copy(stack):
    """it sees the copy, not the real service: by the name of the service and by $OWNERSUPDATE_HOST"""
    look = "nc -w 3 %%s 8080 < /dev/null | grep -q '^%s'" % NUMBER
    up = web(stack, [{"image": OLD, "run": look % "app"}, {"image": OLD, "run": "sleep 1; " + look % "$$OWNERSUPDATE_HOST"}], trial=True)
    r = up.update("app", NEW)
    assert r.status == "updated" and [x["kind"] for x in up.runs("app")] == ["trial", "update"], r
    assert not sh("docker", "ps", "-aq", "--filter", "name=ownersupdate-check-" + stack.name).stdout


def test_a_check_from_outside_that_fails_or_hangs(stack):
    up = web(stack, [{"image": OLD, "run": "! nc -w 3 app 8080 < /dev/null | grep -q '^%s'" % NUMBER}], trial=True)
    before = up.p.container("app")["Id"]
    r = up.update("app", NEW)
    assert r.status == "failed" and "check failed" in r.reason and up.p.container("app")["Id"] == before, r       # only the copy saw it
    up = web(stack, [{"image": OLD, "run": "! nc -w 1 app 8080 < /dev/null | grep -q '^%s' || sleep 1000" % NUMBER}], check_timeout=3)
    r = up.update("app", NEW)
    assert r.status == "rolled back" and "sleep 1000" in r.reason and "no answer within 3 s" in r.reason and not sh("docker", "ps", "-aq", "--filter", "name=ownersupdate-check-" + stack.name).stdout, r
    up = web(stack, [{"image": "alpine:no-such-tag", "run": "true"}])
    r = up.update("app", NEW)
    assert r.status == "refused" and "no-such-tag" in r.reason, r


def test_a_check_from_outside_on_the_network_of_the_machine(stack):
    stack.write({"app": dict(BOX, command=["sleep", "10000"], network_mode="host")}, {"app": {"check": [
        {"image": OLD, "run": "[ $$OWNERSUPDATE_HOST = 127.0.0.1 ]"}]}}, ())
    stack.up()
    r = stack.updater().update("app", NEW)
    assert r.status == "updated", r
