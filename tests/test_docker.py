"""Whole updates on throw-away stacks. The service migrates its data on start, like real programs do, and the old version
cannot read migrated data: an image-only rollback would leave it broken."""
import os
import signal
import subprocess
import sys
import time

import pytest
from conftest import NEW, OLD, sh

from ownersupdate import Updater, cli, update, worker

pytestmark = pytest.mark.docker

APP = """
new=$(grep -c "%s" /etc/alpine-release)
if [ $new = 1 ]; then echo "format 2" > /data/format; rm -f /data/only-old; echo written-by-new >> /data/log
else grep -q "format 1" /data/format 2>/dev/null || [ ! -e /data/format ] || { echo cannot read; exit 1; }
     echo "format 1" > /data/format; [ -e /data/log ] || { echo first > /data/log; echo x > /data/only-old; }; fi
trap 'exit 0' TERM; touch /tmp/ready; while :; do sleep 0.2; done
""" % NEW.rsplit(":", 1)[1]
HEALTH = {"test": ["CMD", "test", "-e", "/tmp/ready"], "interval": "1s", "timeout": "2s", "retries": 3, "start_interval": "1s",
          "start_period": "10s"}


def app(image=OLD, **kw):
    return dict({"image": image, "command": ["sh", "-c", APP], "volumes": ["data:/data"], "healthcheck": HEALTH,
                 "restart": "always"}, **kw)


def ready(stack, **settings):
    stack.write({"app": app(), "other": {"image": OLD, "command": ["sleep", "10000"]}}, {"app": settings})
    stack.up()
    return stack.updater()


def is_old(stack):
    return stack.run("app", "cat /data/format /data/log /data/only-old").split("\n") == ["format 1", "first", "x"]


def test_update_that_works(stack):
    up = ready(stack)
    r = up.update("app", NEW)
    assert (r.status, r.exit_code) == ("updated", 0), r
    assert stack.run("app", "cat /data/format") == "format 2"
    text = stack.file.read_text()
    assert "image: %s@sha256:" % NEW in text and text.count("# a comment that stays") == 2 and "image: %s\n" % OLD in text
    assert up.p.container("app")["HostConfig"]["RestartPolicy"]["Name"] == "always"
    assert up.update("app").status == "nothing to do"
    r = up.back("app")                                       # a day later: back all the same
    assert r.status == "rolled back" and is_old(stack), r


def test_over_two_majors_with_a_real_database(stack):
    """Redis 6 to 8 by way of 7, each step with its own copy; the keys come along"""
    stack.write({"app": {"image": "redis:6.2-alpine", "command": ["redis-server", "--appendonly", "yes"], "volumes": ["data:/data"]}},
                {"app": {"check": ["redis-cli ping | grep -qx PONG"], "counts": {"keys": "redis-cli dbsize | tr -dc 0-9"}, "policy": "all",
                         "major_wait_days": 0, "tags": "printf '6.2-alpine\\n7.2-alpine\\n7.4-alpine\\n8.6-alpine\\n'"}})
    stack.up()
    stack.run("app", "redis-cli set a 1; redis-cli set b 2")
    up = stack.updater()
    r = up.update("app", "redis:8.6-alpine")
    assert r.status == "updated" and r.old.startswith("redis:6.2-alpine@") and r.new.startswith("redis:8.6-alpine@"), r.reason
    assert [x["new"].split("@")[0] for x in up.runs("app")] == ["redis:7.4-alpine", "redis:8.6-alpine"]
    assert stack.run("app", "redis-cli get b; redis-server --version | grep -c 'v=8.6'") == "2\n1"


def test_failed_check_brings_version_and_data_back(stack):
    up = ready(stack, check=["! grep -q written-by-new /data/log"])
    r = up.update("app", NEW)
    assert (r.status, r.exit_code) == ("rolled back", 1) and "check failed" in r.reason, r
    assert is_old(stack)
    assert "image: %s@sha256:" % OLD in stack.file.read_text()
    assert worker.verify(r.folder, "saved-1")["entries"] == 3        # what the new version had made of it is kept
    assert up.update("app", OLD).status == "nothing to do"


def test_new_version_that_never_starts(stack):
    up = ready(stack)
    stack.file.write_text(stack.file.read_text().replace("touch /tmp/ready", "[ $$new = 1 ] || touch /tmp/ready"))
    stack.up()
    r = up.__class__(stack.updater().p, str(stack.state)).update("app", NEW)
    assert r.status == "rolled back" and "did not start" in r.reason and is_old(stack), r


def test_the_database_of_a_service_goes_back_with_it(stack):
    db = {"image": OLD, "command": ["sleep", "10000"], "volumes": ["data:/data"], "init": True}
    code = "grep -q '%s' /etc/alpine-release && echo migrated > /shared/schema; sleep 10000" % NEW.rsplit(":", 1)[1]
    stack.write({"db": db, "app": {"image": OLD, "command": ["sh", "-c", code], "init": True, "volumes": ["data:/shared"]}},
                {"app": {"with": ["db"], "check": ["test ! -e /shared/schema"]}})
    stack.up()
    r = stack.updater().update("app", NEW)
    assert r.status == "rolled back", r
    assert stack.run("db", "ls /data") == ""
    stack.write({"db": db, "app": {"image": OLD, "command": ["sh", "-c", code], "init": True, "volumes": ["data:/shared"]}},
                {"app": {"check": ["true"]}})
    assert "also writes to" in stack.updater().update("app", NEW).reason


@pytest.mark.parametrize("cmd", ["resume", "update"])
def test_a_good_version_cut_off_during_its_checks_keeps_what_people_wrote(stack, cmd):
    up = ready(stack, counts={"lines": "wc -l < /data/log"}, steady=8)
    killed(stack, "switching, started", signal.SIGKILL, "update", "app", "--to", NEW)
    stack.run("app", "echo a new order >> /data/log")
    before = up.p.container("app")
    end = time.monotonic() + 60
    while (r := getattr(stack.updater(), cmd)("app")).status == "refused" and time.monotonic() < end:
        time.sleep(1)                                        # `docker compose up` of the killed run is still at work
    now = up.p.container("app")
    assert (r.status, r.exit_code) == ("updated", 0) and "keeps its data" in r.reason, r
    assert (now["Id"], now["State"]["StartedAt"]) == (before["Id"], before["State"]["StartedAt"])     # never stopped for it
    assert "a new order" in stack.run("app", "cat /data/log")


def test_cut_off_before_the_new_version_was_there(stack, monkeypatch):
    up = ready(stack)

    def cut(run):
        raise KeyboardInterrupt
    monkeypatch.setattr(up, "_up_and_check", cut)
    with pytest.raises(KeyboardInterrupt):
        up.update("app", NEW)
    assert up.runs("app")[-1]["phase"] == "switching"
    assert cli.main(["-f", str(stack.file), "--state", str(stack.state), "continue"]) == 1        # no name: all that were cut off
    assert is_old(stack) and not stack.updater().resume_all() and up.runs("app")[-1]["phase"] == "aborted"
    assert up.p.container("app")["HostConfig"]["RestartPolicy"]["Name"] == "always"


def row(stack):
    stack.run("app", "echo a new order >> /data/log")


def has_row(stack):
    return "a new order" in stack.run("app", "cat /data/log")


def test_new_container_made_but_never_started(stack, monkeypatch):
    """compose was cut off between `create` and `start`"""
    up = ready(stack)

    def cut(run):
        r = sh("docker", "compose", "-f", str(stack.file), "create", "--force-recreate", "app")
        assert r.returncode == 0, r.stderr
        raise KeyboardInterrupt
    monkeypatch.setattr(up, "_up_and_check", cut)
    with pytest.raises(KeyboardInterrupt):
        up.update("app", NEW)
    assert up.p.container("app")["State"]["StartedAt"].startswith("0001")
    r = stack.updater().resume("app")
    assert r.status == "aborted" and is_old(stack), r
    assert up.p.container("app")["HostConfig"]["RestartPolicy"]["Name"] == "always"


def test_what_came_in_after_a_start_that_failed_is_kept(stack, monkeypatch):
    """no backup, and the old version was too slow to come back: later it works again, and takes in data"""
    up = ready(stack)

    def bad(*a, **kw):
        raise update.Broken("made to fail")
    monkeypatch.setattr(up, "_start", bad)
    monkeypatch.setattr(up, "_dump", bad)
    r = up.update("app", NEW)
    assert r.status == "needs you" and "does not start again" in r.reason, r
    stack.up()
    row(stack)
    assert "never ran" in stack.updater().keep("app").reason and "no update" in stack.updater().back("app").reason
    assert [x.status for x in stack.updater().resume_all()] == ["aborted"] and has_row(stack)


@pytest.mark.parametrize("cut", ["not well", "killed"])
def test_after_keep_nothing_goes_back_by_itself(stack, monkeypatch, cut):
    up = ready(stack, check=["! grep -q written-by-new /data/log"])
    real = up._up_and_check
    monkeypatch.setattr(up, "_roll_back", lambda run: up._result(run, "needs you", "stuck"))
    assert up.update("app", NEW).status == "needs you" and up.runs("app")[-1]["phase"] == "rolling back"

    def killed_later(run):
        real(run)
        raise KeyboardInterrupt
    if cut == "killed":
        monkeypatch.setattr(up, "_up_and_check", killed_later)
        with pytest.raises(KeyboardInterrupt):
            up.keep("app")
    else:
        assert up.keep("app").status == "needs you"
    row(stack)
    for r in (stack.updater().resume("app"), stack.updater().resume_all()[0], stack.updater().update("app", NEW)):
        assert r.status == "needs you" and "`keep` it, or go `back`" in r.reason and has_row(stack), r
    assert stack.updater().back("app").status == "rolled back" and is_old(stack)


def test_going_back_that_had_not_begun_asks_first(stack, monkeypatch):
    up = ready(stack, check=["! grep -q written-by-new /data/log"])

    def cut(run):
        raise KeyboardInterrupt
    monkeypatch.setattr(up, "_roll_back", cut)
    with pytest.raises(KeyboardInterrupt):
        up.update("app", NEW)
    assert up.runs("app")[-1]["phase"] == "rolling back"
    row(stack)
    for r in (stack.updater().update("app", NEW), stack.updater().resume("app")):
        assert r.status == "needs you" and "taken in new data" in r.reason and has_row(stack), r
    assert stack.updater().back("app").status == "rolled back" and is_old(stack)


def test_one_service_in_trouble_does_not_stop_the_others(stack, monkeypatch):
    up = ready(stack)
    monkeypatch.setattr(up, "_up_and_check", lambda run: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        up.update("app", NEW)
    new = stack.updater()
    monkeypatch.setattr(new.p, "containers", lambda name: (_ for _ in ()).throw(RuntimeError("docker is not there yet")))
    r = new.resume_all()
    assert [x.status for x in r] == ["needs you"] and "not there yet" in r[0].reason
    assert up.runs("app")[-1]["phase"] == "switching"        # nothing decided meanwhile
    assert [x.status for x in stack.updater().resume_all()] == ["aborted"] and is_old(stack)


def test_a_container_that_docker_cannot_change_for_a_moment(stack, monkeypatch):
    """seen for real with a new version that crashed and restarted all the time: "Cannot update container" """
    up, real, said = ready(stack, check=["! grep -q written-by-new /data/log"]), update.docker, []

    def docker_(*a, **kw):
        if a[:2] == ("update", "--restart=no") and up.runs("app")[-1]["phase"] == "rolling back" and len(said) < 2:
            said.append(a)
            raise RuntimeError("Cannot update container: runc did not terminate successfully")
        return real(*a, **kw)
    monkeypatch.setattr(update, "docker", docker_)
    r = up.update("app", NEW)
    assert r.status == "rolled back" and len(said) == 2 and is_old(stack), r


def test_a_version_that_failed_is_not_tried_every_night(stack):
    up = ready(stack, check=["! grep -q written-by-new /data/log"])
    assert up.update("app", NEW).status == "rolled back"
    before = up.p.container("app")["Id"]
    r = up.update("app", NEW)
    assert (r.status, r.exit_code) == ("waiting", 0) and "failed here" in r.reason and "--again" in r.reason, r
    assert up.p.container("app")["Id"] == before
    assert up.update("app", NEW, again=True).status == "rolled back"
    text = stack.file.read_text()                            # another check: a reason to look again
    stack.file.write_text(text.replace("! grep -q written-by-new /data/log", "true"))
    assert stack.updater().update("app", NEW).status == "updated"


def test_no_counts_is_said_loudly(stack, capsys):
    ready(stack)
    base = ["-f", str(stack.file), "--state", str(stack.state)]
    cli.main(base + ["plan", "app"])
    assert "WARNING: app keeps data but has no `counts`" in capsys.readouterr().out
    cli.main(base + ["update", "app", "--to", NEW])
    assert "WARNING: app keeps data but has no `counts`" in capsys.readouterr().out
    text = stack.file.read_text()
    stack.file.write_text(text.replace('"services": {"app": {', '"services": {"app": {"counts": {"lines": "wc -l < /data/log"}', 1))
    assert not stack.updater().plan("app", NEW)["warnings"]


def tables(stack, load, **more):
    d = stack.dir / "db"
    d.mkdir()
    (d / "orders").write_text("one\n")
    dump = {"save": "tar -cC %s ." % d, "check": "tar -t | grep -q orders", "load": load % {"d": d}, "list": "ls %s" % d}
    dump.update(more)
    stack.write({"app": {"image": OLD, "command": ["sleep", "10000"], "init": True}},
                {"app": {"check_host": ["[ -e %s/tried ] || { touch %s/tags %s/tried; false; }" % (d, d, stack.dir)],
                         "dumps": {"db": {k: v for k, v in dump.items() if v}}}}, ())
    stack.file.write_text(stack.file.read_text().replace("%s/tried ]" % d, "%s/tried ]" % stack.dir))
    stack.up()
    return d


def test_what_a_dump_leaves_behind_is_seen(stack):
    d = tables(stack, "tar -xC %(d)s")
    r = stack.updater().update("app", NEW)
    assert r.status == "needs you" and "left behind: tags" in r.reason and (d / "tags").exists(), r
    assert stack.updater().runs("app")[-1]["phase"] == "rolled back"
    assert any("left behind: tags" in w for w in stack.updater().plan("app", NEW)["warnings"])         # said until the next update


def test_a_dump_that_puts_back_exactly(stack):
    d = tables(stack, "rm -rf %(d)s/*; tar -xC %(d)s")
    r = stack.updater().update("app", NEW)
    assert r.status == "rolled back" and os.listdir(d) == ["orders"], r


def test_a_dump_without_list_is_warned_of_and_a_damaged_one_is_not_loaded(stack):
    d = tables(stack, "rm -rf %(d)s/*; tar -xC %(d)s", list=None)
    (stack.dir / "tried").touch()
    r = stack.updater().update("app", NEW)
    assert r.status == "updated" and any("has no `list`" in w for w in r.warnings) and any("counts" in w for w in r.warnings), r
    (d / "orders").write_text("one\ntwo\n")
    with open(os.path.join(r.folder, "db.before.dump"), "ab") as fh:
        fh.write(b"x")
    r = stack.updater().back("app")
    assert r.status == "needs you" and "damaged" in r.reason and (d / "orders").read_text() == "one\ntwo\n", r


def test_dumps_of_a_database_that_keeps_running(stack):
    d = stack.dir / "db.txt"
    d.write_text("one\n")
    stack.write({"app": {"image": OLD, "command": ["sleep", "10000"], "init": True}},
                {"app": {"check_host": ["echo two >> %s; false" % d],
                         "dumps": {"db": {"save": "cat %s" % d, "check": "grep -q one", "load": "cat > %s" % d}}}}, ())
    stack.up()
    r = stack.updater().update("app", NEW)
    assert r.status == "needs you", r                        # the check also fails for the old version, and says so
    assert (stack.state / stack.name / "app" / os.path.basename(r.folder) / "db.failed.dump").read_text() == "one\ntwo\n"


# ---------------------------------------------------------------- refused before anything is touched
def test_refusals(stack, tmp_path):
    up = ready(stack)
    before = up.p.container("app")["Id"]

    def why(to=NEW, **kw):
        stack.write({"app": app(), "other": {"image": OLD, "command": ["sleep", "10000"]}}, {"app": kw})
        r = stack.updater().update("app", to)
        assert r.status == "refused", r
        return r.reason
    assert "policy patch does not allow" in why(policy="patch")
    assert "withdrawn" in why(withdrawn=[NEW.rsplit(":", 1)[1]])
    assert "another image" in why("busybox:1")
    assert "not enough room" in why(reserve_gb=10 ** 6)
    assert "cannot pull" in why(OLD.rsplit(":", 1)[0] + ":3.99.99")
    assert "unknown setting" in why(skips=[])
    why("busybox:1")                                             # the settings are in order again
    stack.file.write_text(stack.file.read_text().replace("restart:", "environment: {A: '1'}\n    restart:"))
    assert "environment A" in stack.updater().update("app", NEW).reason
    stack.file.write_text(stack.file.read_text().replace("data:/data", "/etc:/data"))
    assert "volume /data" in stack.updater().update("app", NEW).reason
    with up.lock():
        assert "another ownersupdate" in why()
    assert up.p.container("app")["Id"] == before and is_old(stack)
    assert not os.path.isdir(stack.state / stack.name) or not up.runs("app")


def test_folders_outside_the_project_are_refused_and_inside_go_back(stack):
    (stack.dir / "mine").mkdir()
    a = app(volumes=["./mine:/data"])
    stack.write({"app": a}, {"app": {"check": ["false"]}})
    stack.up()
    r = stack.updater().update("app", NEW)
    assert r.status == "needs you" and "old version and data are back" in r.reason, r
    assert is_old(stack)


# ---------------------------------------------------------------- planted faults in the running tool
def test_broken_archive_is_noticed_before_the_data_is_touched(stack, monkeypatch):
    up = ready(stack, check=["! grep -q written-by-new /data/log"])
    real = up._up_and_check

    def spoil(run):
        out = real(run)
        path = os.path.join(run["folder"], "before.tgz")
        raw = bytearray(open(path, "rb").read())
        if raw[60] != 0xAA:
            raw[60] = 0xAA
            open(path, "wb").write(raw)
        return out
    monkeypatch.setattr(up, "_up_and_check", spoil)
    good = {}
    monkeypatch.setattr(up, "_stopped", lambda run, f=up._stopped: (f(run), good.setdefault("n", 0)))
    r = up.update("app", NEW)
    assert r.status == "needs you" and "backup before" in r.reason and "Nothing is lost" in r.reason, r
    assert sh("docker", "run", "--rm", "-v", stack.name + "_data:/d", OLD, "cat", "/d/format").stdout == "format 2\n"
    r = stack.updater().keep("app")                          # the check says no to the new version, the data is still its own
    assert r.status == "needs you" and stack.run("app", "cat /data/format") == "format 2", r


def killed(stack, where, sig, *cmd):
    """the real command line, cut off when run.json reaches a phase; then its helper is killed as well.
    "switching, started": once the new version has written its first data"""
    p = subprocess.Popen([sys.executable, "-m", "ownersupdate", "-f", str(stack.file), "--state", str(stack.state), *cmd],
                         stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, start_new_session=True)
    for line in p.stderr:
        if line.strip().endswith(where.split(",")[0]):
            break
    else:
        raise AssertionError("never reached " + where)
    if where == "switching, started":
        end = time.monotonic() + 40
        while time.monotonic() < end and sh("docker", "compose", "-f", str(stack.file), "exec", "-T", "app", "grep", "-q",
                                            "written-by-new", "/data/log").returncode:
            time.sleep(0.05)
    if where == "rolling back":
        end = time.monotonic() + 40
        box = "ownersupdate-%s-app" % stack.name
        while sh("docker", "container", "inspect", box).returncode and time.monotonic() < end:
            time.sleep(0.02)
        p.send_signal(sig)
        sh("docker", "kill", box)
    else:
        p.send_signal(sig)
    p.wait(60)
    p.stderr.close()


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM])
@pytest.mark.parametrize("where, verb, want", [
    ("stopping", "resume", "aborted"), ("rolling back", "resume", "rolled back"), ("switching", "back", "rolled back"),
    ("switching, started", "resume", "needs you"), ("switching", "keep", "needs you"), ("rolling back", "keep", "needs you")])
def test_killed_and_continued(stack, where, verb, want, sig):
    up = ready(stack, check=["! grep -q written-by-new /data/log"])
    killed(stack, where, sig, "update", "app", "--to", NEW)
    r = getattr(stack.updater(), verb)("app")
    assert r.status == want, r
    if want == "needs you":                                  # kept: the new version with its own data
        assert stack.run("app", "cat /data/format") == "format 2"
        r = stack.updater().back("app")
        assert r.status == "rolled back", r
    assert is_old(stack)
    assert up.p.container("app")["HostConfig"]["RestartPolicy"]["Name"] == "always"
    assert sh("docker", "run", "--rm", "-v", stack.name + "_data:/d", OLD, "ls", "-A", "/d").stdout.split() == [
        "format", "log", "only-old"]


def test_cut_off_after_the_swap_and_then_the_other_way(stack, monkeypatch):
    """`back` was killed after its restore was complete and before that was noted"""
    up = ready(stack)
    assert up.update("app", NEW).status == "updated"
    real = up._helper

    def cut(run, what, *a):
        real(run, what, *a)
        if what == "restore":
            raise KeyboardInterrupt
    monkeypatch.setattr(up, "_helper", cut)
    with pytest.raises(KeyboardInterrupt):
        up.back("app")
    r = stack.updater().keep("app")
    assert r.status == "updated" and stack.run("app", "cat /data/format") == "format 2", r


@pytest.mark.parametrize("how", ["merged", "extends"])
def test_an_image_line_that_cannot_be_changed_is_refused_first(stack, how):
    up = ready(stack)
    text = stack.file.read_text()
    line = "    image: %s\n" % OLD
    if how == "merged":
        text = text.replace("services:", "x-base: &base {image: '%s'}\nservices:" % OLD, 1).replace(line, "    <<: *base\n", 1)
    else:
        (stack.dir / "base.yaml").write_text("services: {b: {image: '%s'}}\n" % OLD)
        text = text.replace(line, "    extends: {file: base.yaml, service: b}\n", 1)
    stack.file.write_text(text)
    before = up.p.container("app")["Id"]
    r = stack.updater().update("app", NEW)
    assert r.status == "refused" and "image line" in r.reason and stack.file.read_text() == text, r
    assert up.p.container("app")["Id"] == before and is_old(stack)


def test_a_volume_without_a_name_is_refused(stack):
    stack.write({"app": app(volumes=["/data"])})
    stack.up()
    r = stack.updater().update("app", NEW)
    assert r.status == "refused" and "no name" in r.reason and is_old(stack), r


def test_two_state_folders_do_not_run_at_once_and_no_docker_is_a_refusal(stack, tmp_path, monkeypatch):
    up = ready(stack)
    other = Updater(up.p, str(tmp_path / "elsewhere"))
    with up.lock():
        assert "another ownersupdate" in other.update("app", NEW).reason
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    assert up.update("app", NEW).exit_code == 2
    assert cli.main(["-f", str(stack.file), "--state", str(stack.state), "plan", "app"]) == 2


def test_an_image_built_here(stack):
    """`latest` moves with the next build; the old version must still come back, and nothing is pulled"""
    repo = stack.name
    ids = {}
    try:
        for tag, base in (("latest", OLD), ("next", NEW)):
            assert sh("docker", "tag", base, "%s:%s" % (repo, tag)).returncode == 0
            ids[tag] = sh("docker", "image", "inspect", "-f", "{{.Id}}", base).stdout.strip()
        stack.write({"app": app("%s:latest" % repo)}, {"app": {}})
        stack.up()
        r = stack.updater().update("app", "%s:next" % repo)
        assert r.status == "refused", r                      # says what to set when it is refused
        stack.write({"app": app("%s:latest" % repo)}, {"app": {"local_image": True}})
        up = stack.updater()
        assert up.update("app", "%s:none" % repo).status == "refused"
        assert up.drill("app").status == "passed"
        r = up.update("app", "%s:next" % repo, trial=True)
        assert r.status == "updated" and up.p.container("app")["Image"] == ids["next"], r
        assert "image: %s:ownersupdate-" % repo in stack.file.read_text()
        for tag in ("latest", "next"):                       # the next build took the names away
            sh("docker", "image", "rm", "--no-prune", "%s:%s" % (repo, tag))
        r = up.back("app")
        assert r.status == "rolled back" and up.p.container("app")["Image"] == ids["latest"] and is_old(stack), r
        up.forget("app", 0)
        names = sh("docker", "image", "ls", "--format", "{{.Tag}}", repo).stdout.split()
        assert len(names) == 1, names                        # only the one that runs
        sh("docker", "rm", "-f", up.p.container("app")["Id"])
        sh("docker", "image", "rm", "--no-prune", "%s:%s" % (repo, names[0]))
        with pytest.raises(Exception, match="built here"):
            up._there("%s:%s" % (repo, names[0]))
    finally:
        for n in sh("docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}", repo).stdout.split():
            sh("docker", "image", "rm", "-f", "--no-prune", n)


def test_a_slow_check(stack):
    up = ready(stack, check=["sleep 3"], check_timeout=1)
    r = up.update("app", NEW)
    assert r.status in ("needs you", "rolled back") and "no answer within 1" in r.reason, r


def test_a_container_that_goes_away_between_the_list_and_the_look(stack, monkeypatch):
    """a short job of somebody else ends just then: it is left out, and the update is none the worse for it"""
    from ownersupdate import project
    up = ready(stack)
    real = project.docker

    def docker(*a, **kw):
        out = real(*a, **kw)
        return out + "\n0123456789ab" if a[0] == "ps" and {"-q", "-aq"} & set(a) else out
    monkeypatch.setattr(project, "docker", docker)
    assert len(up.p.containers("app")) == 1 and up._snapshot("project")
    r = up.update("app", NEW)
    assert r.status == "updated", r
