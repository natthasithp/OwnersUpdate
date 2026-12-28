"""What is asked of a registry before anything is pulled. A registry of our own, with small images whose build dates we choose."""
import json
import time
import uuid

import pytest
from conftest import OLD, sh

from ownersupdate import cli

pytestmark = pytest.mark.docker
DAY = 86400
NOW = int(time.time())


def ok(*a):
    r = sh(*a)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture
def shop():
    """-> publish(tag, days old, name): a new image in the registry, and not on this machine"""
    name = "ou-test-registry-" + uuid.uuid4().hex[:8]
    ok("docker", "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::5000", "registry:2")
    base, made = "localhost:" + ok("docker", "port", name, "5000").splitlines()[0].rsplit(":", 1)[1], []
    for _ in range(50):
        if sh("docker", "exec", name, "wget", "-qO-", "http://localhost:5000/v2/").returncode == 0:
            break
        time.sleep(0.2)

    def publish(tag, days, image="app", keep=False):
        ref = "%s/%s:%s" % (base, image, tag)
        ok("sh", "-c", "printf 'FROM %s\\nRUN echo %s > /version\\n' | docker build -q --provenance=false --build-arg SOURCE_DATE_EPOCH=%d -t %s -" % (
            OLD, uuid.uuid4().hex + " " + tag, NOW - days * DAY, ref))
        ok("docker", "push", "-q", ref)
        if not keep:
            ok("docker", "image", "rm", ref)
        made.append(ref)
        return ref
    publish.base, publish.name = base, name
    yield publish
    sh("docker", "rm", "-f", name)
    for ref in made:
        sh("docker", "image", "rm", "-f", *sh("docker", "image", "ls", "-q", ref.rpartition(":")[0]).stdout.split())


def start(stack, image, **settings):
    box = {"image": image, "init": True, "restart": "always", "command": ["sleep", "10000"]}
    stack.write({"app": box, **{n: dict(box, image=i) for n, i in settings.pop("others", {}).items()}},
                {"app": dict({"follow": True, "check": ["true"]}, **settings)}, ())
    stack.up()
    return stack.updater()


def here(ref):
    return sh("docker", "image", "inspect", ref).returncode == 0


def tags(*names):
    return "echo " + " ".join(names)


def test_the_age_is_asked_before_the_download(shop, stack, monkeypatch):
    old, fix, young = shop("1.30.4", 90, keep=True), shop("1.30.9", 10), shop("1.31.0", 1)
    up = start(stack, old, tags=tags("1.30.4", "1.30.9", "1.31.0"))
    p = up.plan("app")
    assert p["next"] == fix and "1.31.0 is 1.0 days old" in p["waiting"] and not here(fix) and not here(young), p
    assert not list(stack.state.rglob("*.json"))                             # `plan` writes nothing down
    r = up.update("app")                                                     # the fix for this minor, while the next minor waits
    assert r.status == "updated" and fix in r.new and "also: " in r.reason and not here(young), r
    asked, real = [], up._registry
    monkeypatch.setattr(up, "_registry", lambda *a: asked.append(a) or real(*a))
    p = up.plan("app")
    assert p["next"] is None and p["status"] == "waiting" and "1.31.0" in p["waiting"], p
    asked.clear()
    r = up.update("app")
    assert r.status == "waiting" and not here(young) and [a for a in asked if "1.31.0" in a[0]] == [], r       # its date is known
    r = up.update("app", security=True)
    assert r.status == "updated" and young in r.new, r


def test_plan_says_what_comes_next(shop, stack, capsys):
    old = shop("1.0", 90, keep=True)
    up = start(stack, old, tags=tags("1.0"))
    args = ["-f", str(stack.file), "--state", str(stack.state)]
    assert up.plan("app")["status"] == "nothing to do"
    shop("1.1", 20)
    start_again(stack, up, tags("1.0", "1.1"))
    assert cli.main(args + ["plan", "app"]) == 0 and "app: next: %s/app:1.1\n" % shop.base in capsys.readouterr().out
    assert cli.main(args + ["--json", "plan", "app"]) == 0 and json.loads(capsys.readouterr().out)["next"].endswith(":1.1")
    p = up.plan("app", shop("1.2", 0))
    assert p["next"] is None and p["new"].endswith(":1.2") and "0.0 days old" in p["waiting"], p


def test_without_an_answer_it_is_as_before(shop, stack, monkeypatch):
    """no buildx, or a registry that does not say it: the image is pulled and its own date counts"""
    old, new = shop("1.0", 90, keep=True), shop("1.1", 1)
    up = start(stack, old, tags=tags("1.0", "1.1"))
    monkeypatch.setattr(up, "_registry", lambda *a: {})
    assert "after the download" in up.plan("app")["waiting"]
    r = up.update("app")
    assert r.status == "waiting" and here(new) and "1.0 days old" in r.reason, r


def test_of_several_builds_of_a_day_the_last_one(shop, stack):
    none = {"minor_wait_days": 0, "patch_wait_days": 0}
    old = shop("2026.12.25-06c57d66c", 9, keep=True)
    names = ["2026.12.25-06c57d66c", "2026.12.26-b034a411c", "2026.12.26-34c191342", "2026.12.26-f1111111a"]
    shop(names[1], 7), shop(names[3], 6)
    last = shop(names[2], 5)
    up = start(stack, old, tags=tags(*names), **none)
    assert up.plan("app")["next"] == last
    r = up.update("app")
    assert r.status == "updated" and last in r.new, r
    assert up.update("app").status == "nothing to do"                       # and not to and fro between them
    newer = shop("2026.12.26-0aaaaaaa1", 4)
    up = start_again(stack, up, tags(*names, "2026.12.26-0aaaaaaa1"))
    r = up.update("app")
    assert r.status == "updated" and newer in r.new, r


def start_again(stack, up, command):
    text = stack.file.read_text()
    old = up.p.settings("app")["tags"]
    assert old in text
    stack.file.write_text(text.replace(old, command))
    return stack.updater()


def test_together_with_another_image(shop, stack):
    old, side = shop("1.0", 90, keep=True), shop("1.0-ml", 90, "helper", keep=True)
    new, side_new = shop("1.1", 20), shop("1.1-ml", 20, "helper")
    up = start(stack, old, tags=tags("1.0", "1.1"), together=["ml"], others={"ml": side}, trial="auto")
    r = up.update("app")
    assert r.status == "updated", r
    assert [x["kind"] for x in up.runs("app")] == ["trial", "update"]
    assert stack.run("app", "cat /version").endswith(" 1.1") and stack.run("ml", "cat /version").endswith(" 1.1-ml")
    text = stack.file.read_text()
    assert new + "@sha256:" in text and side_new + "@sha256:" in text
    assert up.update("app").status == "nothing to do" and up.plan("app")["status"] == "nothing to do"
    r = up.back("app")
    assert r.status == "rolled back" and stack.run("app", "cat /version").endswith(" 1.0") and stack.run("ml", "cat /version").endswith(" 1.0-ml"), r
    assert side + "@sha256:" in stack.file.read_text() and up.drill("app").status == "passed"


def test_another_image_that_fails_or_does_not_fit(shop, stack):
    old, side = shop("1.0", 90, keep=True), shop("1.0", 90, "helper", keep=True)
    shop("1.1", 20), shop("1.1", 20, "helper")
    up = start(stack, old, tags=tags("1.0", "1.1"), together=["ml"], others={"ml": side}, check=[{"in": "ml", "run": "! grep -q ' 1.1' /version"}])
    r = up.update("app")
    assert r.status == "rolled back" and stack.run("ml", "cat /version").endswith(" 1.0") and stack.run("app", "cat /version").endswith(" 1.0"), r
    assert up.update("app").status == "waiting"                              # not every night
    other = shop("0.9", 90, "helper", keep=True)
    stack.down()
    up = start(stack, old, tags=tags("1.0", "1.1"), together=["ml"], others={"ml": other})
    r = up.update("app")
    assert r.status == "refused" and "same version" in r.reason, r
