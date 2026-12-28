"""Trial and drill on real throw-away stacks: the copy tells the truth, has no way out, and leaves nothing behind."""
import os
import signal
import socket

import pytest
from conftest import NEW, OLD, sh
from test_docker import app, is_old, killed, ready

from ownersupdate import copies, update
from ownersupdate.project import docker, inspect

pytestmark = pytest.mark.docker


def started(up, *names):
    return [(up.p.container(n)["Id"], up.p.container(n)["State"]["StartedAt"]) for n in names]


def left(stack):
    """containers, volumes and networks of the copy"""
    name = copies.name_of({"project": stack.name, "service": "app"})
    return sum((docker(*c).split() for c in (
        ("ps", "-aq", "--filter", "label=com.docker.compose.project=" + name), ("volume", "ls", "-q", "--filter", "name=" + name),
        ("network", "ls", "-q", "--filter", "name=" + name))), [])


def test_a_trial_that_passes_changes_nothing(stack):
    up = ready(stack, counts={"lines": "wc -l < /data/log"})
    text, before = stack.file.read_text(), up.p.container("app")
    r = up.trial("app", NEW)
    assert (r.status, r.exit_code) == ("passed", 0), r
    now = up.p.container("app")
    assert now["Id"] == before["Id"] and now["HostConfig"]["RestartPolicy"]["Name"] == "always" and stack.file.read_text() == text
    assert is_old(stack) and not left(stack) and not [n for n in os.listdir(r.folder) if n.startswith(("before", "copy"))]
    assert up.back("app").status == "refused"                # a trial is not an update one could go back from
    assert up.update("app", NEW, trial=True).status == "updated" and not left(stack)
    assert up.back("app").status == "rolled back" and is_old(stack)


def test_a_trial_that_fails_stops_the_update(stack):
    up = ready(stack, trial=True, check=["! grep -q written-by-new /data/log"])
    before = up.p.container("app")["Id"]
    r = up.update("app", NEW)
    assert (r.status, r.exit_code) == ("failed", 1) and "check failed" in r.reason and "on a copy" in r.reason, r
    assert up.p.container("app")["Id"] == before and is_old(stack) and not left(stack)
    assert [x["kind"] for x in up.runs("app")] == ["trial"]


def test_a_copy_is_tried_first_by_default_when_possible(stack):
    up = ready(stack, trial="auto", check=["! grep -q written-by-new /data/log"])
    before = up.p.container("app")["Id"]
    r = up.update("app", NEW)
    assert r.status == "failed" and "trial_with" in r.reason and up.p.container("app")["Id"] == before and is_old(stack), r
    up.forget("app", 1)                                      # tidying up does not forget that
    assert up.update("app", NEW).status == "waiting"         # and not again every night
    stack.write({"app": app(privileged=True)}, {"app": {"trial": "auto"}})
    stack.up()
    r = stack.updater().update("app", NEW)
    assert r.status == "updated" and any("not tried on a copy" in w and "privileged" in w for w in r.warnings), r


def test_a_fault_of_docker_does_not_hold_a_version(stack, monkeypatch):
    up = ready(stack, trial=True)

    def fault(*a):
        raise RuntimeError("docker hiccup")
    monkeypatch.setattr(copies, "trial", fault)
    assert up.update("app", NEW).status == "failed"
    monkeypatch.undo()
    assert up.update("app", NEW).status == "updated"


def test_the_copy_has_no_way_out(stack, monkeypatch):
    stack.write({"app": app(ports=["127.0.0.1::80"], labels={"traefik.enable": "true"}, container_name=stack.name + "-named"),
                 "other": {"image": OLD, "command": ["sleep", "10000"], "init": True}},
                {"app": {"check": ["! ping -c1 -W1 other", "! ip route | grep -q default", "! ping -c1 -W1 1.1.1.1", "true"]}})
    stack.up()
    up, seen, real = stack.updater(), {}, copies.trial

    def look(u, run, source):
        copy, mine = copies.build(u, run, source, "new")
        bad = copy._up_and_check(mine)
        seen.update(copy.p.container("app"), net=inspect(copies.name_of(run) + "_default")[0])
        return bad
    monkeypatch.setattr(copies, "trial", look)
    r = up.trial("app", NEW)
    assert r.status == "passed", r
    assert not seen["HostConfig"]["PortBindings"] and "traefik.enable" not in seen["Config"]["Labels"]
    assert seen["net"]["Internal"] and "isolated" in seen["net"]["Options"].values()
    assert stack.name + "_data" not in [m.get("Name") for m in seen["Mounts"]] and seen["Name"] != "/" + stack.name + "-named"
    gate = seen["net"]["IPAM"]["Config"][0].get("Gateway")
    assert not gate or gate + "/" not in sh("ip", "-4", "addr").stdout       # this machine has no address in that network
    assert real is not look and not left(stack)


def test_the_copy_brings_its_database_under_every_name(stack):
    db = {"image": OLD, "command": ["sleep", "10000"], "init": True, "volumes": ["data:/data"], "container_name": stack.name + "-db"}
    cache = {"image": OLD, "command": ["sleep", "10000"], "init": True, "volumes": ["cache:/cache"]}
    stack.write({"db": db, "cache": cache, "app": {"image": OLD, "command": ["sleep", "10000"], "init": True}},
                {"app": {"with": ["db"], "trial_with": ["cache"], "counts": {"rows": {"in": "db", "run": "wc -l < /data/rows"}},
                         "check": ["ping -c1 -W2 db && ping -c1 -W2 %s-db && ping -c1 -W2 cache" % stack.name]}}, ("data", "cache"))
    stack.up()
    stack.run("db", "echo 1 > /data/rows")
    stack.run("cache", "echo live > /cache/x")
    up = stack.updater()
    r = up.trial("app", NEW)
    assert r.status == "passed", r
    assert up.drill("app").status == "passed"
    assert stack.run("db", "cat /data/rows") == "1" and stack.run("cache", "cat /cache/x") == "live" and not left(stack)


@pytest.mark.parametrize("extra, why", [
    ({"volumes": ["data:/data", "/var/run/docker.sock:/var/run/docker.sock:ro"]}, "socket"),
    ({"volumes": ["data:/data", "/run:/host/run:ro"]}, "folder /run"), ({"volumes": ["data:/data", "/:/host:ro"]}, "folder /"),
    ({"privileged": True}, "privileged"), ({"pid": "host"}, "pid"), ({"cap_add": ["CAP_SYS_ADMIN"]}, "SYS_ADMIN"),
    ({"devices": ["/dev/null:/dev/x"]}, "devices"), ({"network_mode": "service:other"}, "network of another")])
def test_what_cannot_be_cut_off_is_refused_first(stack, extra, why):
    stack.write({"app": app(**extra), "other": {"image": OLD, "command": ["sleep", "10000"], "init": True}})
    stack.up()
    up = stack.updater()
    before = started(up, "app")
    for r in (up.trial("app", NEW), up.drill("app"), up.update("app", NEW, trial=True)):
        assert r.status == "refused" and why in r.reason, r
    assert started(up, "app") == before and is_old(stack)


def test_drill_on_a_fresh_and_on_a_kept_copy(stack):
    up = ready(stack, counts={"lines": "wc -l < /data/log"}, check=["test -s /data/format"])
    assert up.plan("app", NEW)["last_drill"] == "never"
    r = up.drill("app")
    assert (r.status, r.exit_code) == ("passed", 0) and is_old(stack) and not left(stack), r
    assert up.drill("app", NEW).status == "passed" and "passed" in up.plan("app", NEW)["last_drill"]
    assert "no kept copy" in up.drill("app", copy="last").reason
    assert up.update("app", NEW).status == "updated"
    before = started(up, "app")
    r = up.drill("app", copy="last")
    assert r.status == "passed" and started(up, "app") == before and not left(stack), r
    kept = [x for x in up.runs("app") if x["kind"] == "update"][0]
    assert "before.tgz" in os.listdir(kept["folder"]) and stack.run("app", "cat /data/format") == "format 2"
    path = os.path.join(kept["folder"], "before.tgz")        # a kept copy that went bad is found by the drill
    raw = bytearray(open(path, "rb").read())
    raw[len(raw) // 2] ^= 0xFF
    open(path, "wb").write(raw)
    r = up.drill("app", copy=kept["id"])
    assert r.status == "failed" and "backup before" in r.reason and started(up, "app") == before and not left(stack), r
    assert up.back("app").status == "needs you"


def test_a_drill_finds_a_way_back_that_does_not_work(stack, monkeypatch):
    up = ready(stack)
    monkeypatch.setattr(update.Updater, "_put_data", lambda self, run, side: self._save(run, side=side))
    r = up.drill("app")
    assert r.status == "failed" and "still there after going back" in r.reason, r
    monkeypatch.undo()
    monkeypatch.setattr(update.Updater, "_roll_back", lambda self, run: self._result(run, "needs you", "stuck"))
    r = up.drill("app")
    assert r.status == "failed" and "stuck" in r.reason and is_old(stack) and not left(stack), r


@pytest.mark.parametrize("cmd", ["trial", "drill"])
@pytest.mark.parametrize("where", ["app: stopping", "app: trying", "copy of app: stopping"])
def test_a_cut_off_trial_or_drill_is_cleaned_up(stack, cmd, where):
    if cmd == "trial" and where.startswith("copy"):
        pytest.skip("a trial does not update its copy")
    up = ready(stack)
    killed(stack, where, signal.SIGKILL, cmd, "app", "--to", NEW)
    up = stack.updater()
    assert "cut off" in up.back("app").reason and "never ran" in up.keep("app").reason
    r = up.resume("app")
    assert r.status == "aborted" and is_old(stack) and not left(stack), r
    assert up.p.container("app")["HostConfig"]["RestartPolicy"]["Name"] == "always"
    assert not [n for n in os.listdir(r.folder) if n.startswith(("before", "copy"))]


# ---------------------------------------------------------------- counts, age, room, the way back
def test_less_data_than_before_goes_back(stack):
    up = ready(stack, counts={"files": "ls /data | wc -l"})     # the new version removes one of three files
    r = up.update("app", NEW)
    assert r.status == "rolled back" and "files 3 -> 2" in r.reason and is_old(stack), r
    stack.write({"app": app(up.p.service("app")["image"])}, {"app": {"counts": {"files": "ls /data | wc -l"}, "count_drop": 40}})
    r = stack.updater().update("app", NEW)
    assert r.status == "updated", r


def test_a_count_without_a_number_is_refused_first(stack):
    up = ready(stack, counts={"x": "echo many"})
    before = started(up, "app")
    r = up.update("app", NEW)
    assert r.status == "refused" and "no number" in r.reason and started(up, "app") == before, r


def test_a_young_release_waits_and_a_security_fix_does_not(stack, monkeypatch):
    up = ready(stack)
    before = started(up, "app")
    monkeypatch.setattr(update, "_born", lambda created: update.time.time() - 86400)
    r = up.update("app", NEW)
    assert (r.status, r.exit_code) == ("waiting", 0) and "1.0 days old" in r.reason and started(up, "app") == before, r
    (stack.state / stack.name / "app.waits.json").unlink()              # the date it was told; it is not asked for again meanwhile
    monkeypatch.setattr(update, "_born", lambda created: None)          # an image that does not say: its age counts from now on
    assert up.update("app", NEW).status == "waiting"
    monkeypatch.setattr(update.time, "time", lambda now=update.time.time: now() + 4 * 86400)
    assert up._young({"service": "app", "old": OLD}, up._pull(NEW)[0], up.p.settings("app")) is None
    monkeypatch.undo()
    monkeypatch.setattr(update, "_born", lambda created: update.time.time())
    stack.write({"app": app()}, {"app": {"security": "test \"$${OWNERSUPDATE_NEW%%@*}\" = no"}})
    assert stack.updater().update("app", NEW).status == "waiting"
    stack.write({"app": app()}, {"app": {"security": "test \"$${OWNERSUPDATE_NEW%%@*}\" = " + NEW}})
    assert stack.updater().update("app", NEW).status == "updated"


def test_no_room_for_the_image_is_noticed_before_the_pull(stack, monkeypatch):
    up = ready(stack)
    pulled = []
    monkeypatch.setattr(up, "_pull", lambda ref: pulled.append(ref))
    monkeypatch.setattr(update, "inspect", lambda *a: [dict(x, Size=10 ** 15) for x in inspect(*a)])
    r = up.update("app", NEW)
    assert r.status == "refused" and "not enough room to pull" in r.reason and not pulled, r


def test_the_way_back_must_be_open_before_the_stop(stack, monkeypatch):
    (stack.dir / "secret").write_text("x")
    up = ready(stack)
    text = stack.file.read_text().replace("services:", "secrets: {k: {file: ./secret}}\nservices:", 1).replace(
        "    restart:", "    secrets: [k]\n    restart:")
    stack.file.write_text(text)
    stack.up()
    up = stack.updater()
    before = started(up, "app")
    (stack.dir / "secret").rename(stack.dir / "gone")
    r = up.update("app", NEW)
    assert r.status == "refused" and "way back is not open" in r.reason and "secret" in r.reason, r
    (stack.dir / "gone").rename(stack.dir / "secret")
    real = update.sh
    monkeypatch.setattr(update, "sh", lambda cmd, **kw: real(cmd[:-1] + ["nothing:here"], **kw)
                        if "{{.Id}}" in cmd else real(cmd, **kw))
    r = up.update("app", NEW)
    assert r.status == "refused" and "old image" in r.reason and started(up, "app") == before, r


def test_a_drill_covers_data_that_shares_its_path_with_something_else(stack):
    """app has an unrelated volume at /data, where its database keeps its data"""
    box = {"image": OLD, "command": ["sleep", "10000"], "init": True}
    stack.write({"db": dict(box, volumes=["data:/data"]), "app": dict(box, volumes=["shared:/data:ro"])},
                {"app": {"with": ["db"], "check": ["true"]}}, ("data", "shared"))
    stack.up()
    stack.run("db", "echo precious > /data/log")
    up, seen, real = stack.updater(), [], copies.plant
    copies.plant = lambda mounts: seen.append([m["source"] for m in mounts]) or real(mounts)
    try:
        r = up.drill("app")
    finally:
        copies.plant = real
    assert r.status == "passed" and len(seen) == 1 and len(seen[0]) == 1 and not left(stack), (r, seen)
    assert stack.run("db", "cat /data/log") == "precious" and "ownersupdate-drill" not in stack.run("db", "ls /data")


def test_a_drill_that_left_data_out_does_not_pass(stack, monkeypatch):
    up, real = ready(stack), copies.build

    def one_more(*args):
        copy, mine = real(*args)
        copy.only = copy.only | {"forgotten"}
        return copy, mine
    monkeypatch.setattr(copies, "build", one_more)
    r = up.drill("app")
    assert r.status == "failed" and "forgotten was never changed" in r.reason and not left(stack), r


def test_a_socket_in_a_read_only_folder_is_a_way_out(stack):
    ipc = stack.dir / "ipc" / "deep"
    ipc.mkdir(parents=True)
    with socket.socket(socket.AF_UNIX) as s:
        here = os.getcwd()
        os.chdir(ipc)                                        # the name of a socket has room for about 100 letters
        try:
            s.bind("s.sock")
        finally:
            os.chdir(here)
    mine = app()
    mine["volumes"] = mine["volumes"] + ["./ipc:/ipc:ro"]
    stack.write({"app": mine}, {"app": {"check": ["true"]}})
    stack.up()
    up = stack.updater()
    before = started(up, "app")
    for r in (up.trial("app", NEW), up.drill("app")):
        assert r.status == "refused" and "deep/s.sock" in r.reason and started(up, "app") == before, r
    stack.write({"app": mine}, {"app": {"check": ["test -z \"$$(ls /ipc)\""], "skip": ["/ipc"]}})
    assert stack.updater().trial("app", NEW).status == "passed" and not left(stack)
