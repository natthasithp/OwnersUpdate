"""The parts that need no container: image lines, policies, Renovate rules, the command line."""
import json
import pathlib
import subprocess

import pytest

from ownersupdate import cli, project, renovate, update
from ownersupdate.project import DEFAULTS, Refused, _replace_image, full, policy_refusal, split_ref, step, way
from ownersupdate.update import Result, Updater, _born


def s(**kw):
    return dict(DEFAULTS, **dict({"policy": "all"}, **kw))


@pytest.mark.parametrize("ref, want", [
    ("nginx", ("nginx", None, None)), ("nginx:1.27", ("nginx", "1.27", None)), ("a.b:5000/x/y", ("a.b:5000/x/y", None, None)),
    ("a.b:5000/x:1@sha256:ab", ("a.b:5000/x", "1", "sha256:ab"))])
def test_split_ref(ref, want):
    assert split_ref(ref) == want


def test_short_names():
    assert full("nginx") == full("docker.io/library/nginx") and full("a/b") == "docker.io/a/b" and full("ghcr.io/a/b") == "ghcr.io/a/b"


@pytest.mark.parametrize("policy, old, new, ok", [
    ("all", "1.2", "2.0", True), ("all", "latest", "latest", True), ("all", "2.0", "1.9", False), ("all", "17", "17.2", True),
    ("minor", "17.2", "17.9", True), ("minor", "17.2", "18.0", False), ("minor", "latest", "latest", False),
    ("patch", "v1.2.3", "v1.2.4", True), ("patch", "1.2.3", "1.3.0", False), ("patch", "17", "17", False),
    ("patch", "8.6-alpine", "8.6.2-alpine", True), ("none", "1", "2", False)])
def test_policy(policy, old, new, ok):
    assert (policy_refusal(s(policy=policy), old, new) is None) == ok


@pytest.mark.parametrize("old, new, want", [
    ("17.2", "18.0", "major"), ("17.2", "17.3", "minor"), ("1.2.3", "v1.2.4", "patch"), ("17", "17.1", "minor"), ("8.6", "8.6.2", "patch"),
    ("latest", "latest", None), ("1.2", "1.2", None), ("latest", "stable", "major"), ("1.2", None, "major"),
    ("8.6-alpine", "8.6-slim", "patch")])
def test_step(old, new, want):
    assert step(old, new) == want


TAGS = "latest 6 6.2 6.2-alpine 6.4-alpine 7 7.2-alpine 7.10-alpine 7.10.1-alpine 7.11-rc1-alpine 8-alpine 8.6-alpine 9.0-alpine v8.9 8.8-slim".split()


@pytest.mark.parametrize("old, new, want", [
    ("6.2-alpine", "9.0-alpine", ["7.10-alpine", "8.6-alpine"]), ("6.2-alpine", "8.6-alpine", ["7.10-alpine"]), ("7", "9.0-alpine", ["8.6-alpine"]),
    ("5", "8", ["6", "7"]), ("7.2-alpine", "8.6-alpine", []), ("5.0.1", "8.0.0", [])])
def test_the_versions_in_between(old, new, want):
    assert way(s(), old, new, TAGS) == want


def test_a_withdrawn_version_is_no_stop():
    assert way(s(withdrawn=["7.10-alpine"]), "6.2-alpine", "8.6-alpine", TAGS) == ["7.2-alpine"]


MINORS = "1.30 1.30.9 1.30.10 1.31.6 1.31.7 1.31.7-rc.1 1.32 1.32.4 1.33.0 2.0.0 2.1.3".split()


@pytest.mark.parametrize("old, new, want", [
    ("1.30.4", "1.33.0", ["1.31.7", "1.32.4"]), ("1.32.4", "1.33.0", []), ("1.30.4", "1.30.10", []), ("1.32.4", "2.1.3", ["1.33.0", "2.0.0"]),
    ("1.29.7", "1.31.7", ["1.30.10"])])
def test_no_minor_version_is_skipped(old, new, want):
    assert way(s(steps="minor"), old, new, MINORS) == want


@pytest.mark.parametrize("old, new, tags, why", [
    ("1.30.4", "1.33.0", "1.31.7 1.33.0", "1.31.7 -> 1.33.0 would skip 1.32"), ("1.28.0", "1.30.0", "1.30.0", "would skip 1.29"),
    ("1", "3", "1 2 3", "needs versions with a minor number")])
def test_a_minor_version_that_is_not_there_is_not_jumped_over(old, new, tags, why):
    with pytest.raises(Refused, match=why):
        way(s(steps="minor"), old, new, tags.split())


@pytest.mark.parametrize("fails, tags, status, old, tried", [
    (None, "echo 6.9 7.9 8.9 | tr ' ' '\\n'", "updated", "x:5.0", ["x:6.9", "x:7.9", "x:8.0"]),
    ("x:7.9", "echo 6.9 7.9 8.9 | tr ' ' '\\n'", "rolled back", "x:6.9", ["x:6.9", "x:7.9"]),
    (None, None, "updated", "x:5.0", ["x:8.0"]), (None, "exit 1", "refused", "", []), (None, "true", "refused", "", [])])
def test_a_jump_over_several_majors_goes_step_by_step(monkeypatch, tmp_path, fails, tags, status, old, tried):
    now, seen = ["x:5.0"], []

    class P:
        name, files = "p", [str(tmp_path / "compose.yaml")]

        def settings(self, service):
            return s(tags=tags)

        def service(self, service):
            return {"image": now[0]}

        def container(self, service):
            return {"Config": {"Image": now[0]}}

    def one(self, service, to, **kw):
        seen.append(to)
        was = now[0]
        if to != fails:
            now[0] = to
        return Result("rolled back" if to == fails else "updated", service, was, to, "check failed" if to == fails else "")
    monkeypatch.setattr(Updater, "_update", one)
    monkeypatch.setattr(Updater, "runs", lambda self, service: [])
    r = Updater(P(), str(tmp_path)).update("app", "x:8.0")
    assert (r.status, r.old, seen) == (status, old, tried), r
    assert fails is None or r.reason == "on the way to x:8.0, x:7.9: check failed"


@pytest.mark.parametrize("text, known", [
    ("2026-12-01T10:00:00.123456789Z", True), ("2026-12-01T10:00:00+07:00", True), ("1970-01-01T00:00:00Z", False),
    ("1980-01-01T00:00:01Z", False), ("", False), (None, False), ("0001-01-01T00:00:00Z", False), ("yesterday", False)])
def test_when_an_image_was_built(text, known):
    assert (_born(text) is not None) == known


def test_a_new_major_must_be_asked_for():
    assert "does not allow" in policy_refusal(dict(DEFAULTS), "17.2", "18.0")
    assert "name the version" in policy_refusal(dict(DEFAULTS), "latest", "latest")
    assert policy_refusal(dict(DEFAULTS), "17.2", "17.3") is None


def test_withdrawn():
    w = s(withdrawn=["1.3.1"])
    assert policy_refusal(w, "1.3.0", "v1.3.1") and policy_refusal(w, "1.3.0", "1.3.1-alpine") and not policy_refusal(w, "1.3.0", "1.3.10")


COMPOSE = """x-image: &x
  image: no
services:
    # image: comment
    web-2:
        image: "a:1"
    web:
        depends_on:
            db: {condition: service_started}
        labels:
            image: label
        image: 'a:1'   # why
        volumes: []
    db:
        image: b:1\r
volumes:
  web:
    image: no
"""


def test_only_the_right_line_changes():
    out = _replace_image(COMPOSE, "web", "a:2@sha256:c")
    assert out == COMPOSE.replace("'a:1'   # why", "'a:2@sha256:c'   # why")
    assert _replace_image(COMPOSE, "db", "b:2") == COMPOSE.replace("image: b:1\r", "image: b:2\r")
    assert _replace_image(COMPOSE, "nothing", "x") is None and _replace_image("a: 1\n", "web", "x") is None


# ---------------------------------------------------------------- Renovate
def by_text(rules):
    return {r["description"]: r for r in rules}


def test_rules():
    r = by_text(renovate.rules([
        ("web", "nginx:1", s()), ("db", "postgres:17.2@sha256:a", s(policy="patch")), ("cache", "redis:8.6", s(policy="minor")),
        ("mail", "m:1.2", s(withdrawn=["1.3.0", "1.3.1"])), ("git", "g:15", s(versions="/^(11|15)\\./")), ("off", "o:1", s(policy="none"))]))  # noqa: E501
    assert r["ownersupdate: only images with a policy are updated"]["enabled"] is False
    assert r["web: a new major waits 7 days"]["minimumReleaseAge"] == "7 days"
    assert r["db: no major or minor"] == {"description": "db: no major or minor", "matchManagers": ["docker-compose"],
                                          "matchDepNames": ["postgres"], "matchUpdateTypes": ["major", "minor"], "enabled": False}
    assert r["cache: no major"]["matchUpdateTypes"] == ["major"]
    assert r["mail: withdrawn versions"]["allowedVersions"] == "!/^v?(1\\.3\\.0|1\\.3\\.1)(-|$)/"
    assert r["git: allowed versions"]["allowedVersions"] == "/^(11|15)\\./"
    assert not any("off" in d for d in r)


def test_the_stricter_policy_wins_for_one_image():
    r = by_text(renovate.rules([("a", "x:1.1", s()), ("b", "x:1.2", s(policy="patch"))]))
    assert "a, b: patch" in r and "a, b: a new major waits 7 days" not in r
    with pytest.raises(Refused):
        renovate.rules([("a", "x:1", s(versions="/1/")), ("b", "x:1", s(versions="/2/"))])
    with pytest.raises(Refused):
        renovate.rules([("a", "x:1", s(versions="/1/", withdrawn=["1"]))])


def test_renovate_command(tmp_path, monkeypatch, capsys):
    class Fake:
        def __init__(self, *_a):
            self.managed, self.service, self.settings = lambda: ["web"], lambda n: {"image": "nginx:1"}, lambda n: s()
    monkeypatch.setattr(cli, "Project", Fake)
    base, out = tmp_path / "base.json", tmp_path / "renovate.json"
    base.write_text('{"labels": ["x"], "packageRules": [{"description": "mine"}]}')
    args = ["-f", "c.yaml", "renovate", str(out), "--base", str(base)]
    assert cli.main(args + ["--check"]) == 1 and not out.exists()
    assert cli.main(args) == 0 and cli.main(args + ["--check"]) == 0
    got = json.loads(out.read_text())
    assert got["labels"] == ["x"] and got["packageRules"][-1] == {"description": "mine"}
    out.write_text(out.read_text().replace("7 days", "0 days"))
    assert cli.main(args + ["--check"]) == 1


def test_going_back_needs_a_yes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Project", lambda *a: None)
    monkeypatch.setattr(cli, "Updater", lambda *a, **k: None)
    assert cli.main(["back", "web"]) == 2
    assert "--yes" in capsys.readouterr().out


def test_a_new_minor_can_wait_too():
    r = by_text(renovate.rules([("db", "postgres:17", s(minor_wait_days=5)), ("c", "redis:8", s(policy="patch", minor_wait_days=5))]))
    assert r["db: a new minor waits 5 days"]["matchUpdateTypes"] == ["minor"] and "db: a new major waits 7 days" in r
    assert "c: a new minor waits 5 days" not in r
    assert r["c: a new patch waits 3 days"]["minimumReleaseAge"] == "3 days"


def test_a_container_that_ends_while_we_look_is_no_error(monkeypatch):
    def answer(err, code=1):
        def sh(cmd, **kw):
            if cmd[1] == "ps":
                return subprocess.CompletedProcess(cmd, 0, "a b\n", "")
            return subprocess.CompletedProcess(cmd, code, '[{"Id": "a"}]', err)
        monkeypatch.setattr(project, "sh", sh)
        return project.running()
    assert answer("Error: No such object: b\n") == [{"Id": "a"}] == answer("", 0)
    for err in ("", "Cannot connect to the Docker daemon", "Error: No such object: b\npermission denied"):
        with pytest.raises(RuntimeError):
            answer(err)


def test_a_dollar_in_the_compose_file_reaches_the_command_once(monkeypatch):
    """what `docker compose config` prints for a `$$` in the file is `$$` again"""
    mine = {"services": {"a": {"check": ["t $${A}"], "counts": {"n": "echo $$(x)"}}}}
    monkeypatch.setattr(project.Project, "read", lambda self: {"name": "p", "services": {}, "x-ownersupdate": mine})
    s = project.Project(["compose.yaml"]).settings("a")
    assert s["check"] == ["t ${A}"] and s["counts"] == {"n": "echo $(x)"}
    s = project.Project(["compose.yaml"], settings=mine).settings("a")          # given from Python: as it is
    assert s["check"] == ["t $${A}"]


@pytest.mark.parametrize("cmd,status,code", [("back", "rolled back", 0), ("back", "needs you", 3), ("continue", "rolled back", 1)])
def test_going_back_on_request_is_no_failure(cmd, status, code, monkeypatch):
    up = type("Up", (), {"back": lambda s, n: Result(status, n), "resume": lambda s, n: Result(status, n), "keep": None})
    monkeypatch.setattr(cli, "Project", lambda *a: None)
    monkeypatch.setattr(cli, "Updater", lambda *a, **k: up())
    assert cli.main([cmd, "web"] + (["--yes"] if cmd == "back" else [])) == code


# ---------------------------------------------------------------- finding versions, and settings that belong together
@pytest.mark.parametrize("old, tags, more, want", [
    ("17.6", "17.7 17.10 18.0 18.1 18 19.0 19beta1 latest 18.2-alpine", {}, ["18.1", "17.10"]),
    ("17.6", "17.7 18.0", {"major_from": 1}, ["17.7"]), ("17.6", "18.1 17.6", {"policy": "minor"}, ["17.6"]),
    ("v15.9.1", "v14.99.0 v15.10.0 v16.0.0 v16.1.0-rc.1 v16.1.0 v17.2.0", {"major_from": 1}, ["v16.1.0", "v15.10.0"]),
    ("17.6-alpine", "17.7 17.7-alpine 18.1", {}, ["17.7-alpine"]), ("17.6", "16.1", {}, []),
    ("17.6", "18.1 18.2", {"withdrawn": ["18.2"]}, ["18.1"]),
    ("2026.12.25-06c57d66c", "2026.12.24-aaaaaaa11 2026.12.25-06c57d66c 2026.12.25-f37dc91c1 2026.12.26-b034a411c latest 2026.12.27", {},
     ["2026.12.26-b034a411c"]),
    ("2026.12.25-06c57d66c", "2026.12.25-06c57d66c 2026.12.25-f37dc91c1", {}, ["2026.12.25-06c57d66c"]),
    ("2026.12.31-06c57d66c", "2027.1.2-f37dc91c1", {"policy": "minor"}, []),
    ("1.30.4", "1.30.4 1.30.9 1.31.0 1.31.2 2.0.1", {}, ["2.0.1", "1.31.2", "1.30.9"]),              # the last one: while the others wait
    ("1.30.4", "1.30.9 1.32.1 1.34.0 2.1.0", {"steps": "listed"}, ["1.32.1", "1.30.9"]),
    ("release-1.2.3", "release-1.2.4 1.2.5 beta-1.2.6 release-1.10.0", {}, ["release-1.10.0", "release-1.2.4"]),
    ("RELEASE.2026-09-07T16-13-09Z", "RELEASE.2026-09-07T16-13-09Z RELEASE.2026-10-01T01-02-03Z RELEASE.2026-10-01T01-02-04Z latest", {"policy": "minor"},
     ["RELEASE.2026-10-01T01-02-04Z", "RELEASE.2026-09-07T16-13-09Z"])])
def test_the_versions_to_try_by_themselves(old, tags, more, want):
    assert project.candidates(s(**more), old, tags.split(), old) == want


def test_an_early_major_is_not_taken():
    w = s(major_from=1)
    assert project.too_early(w, "18.3", "19.0") and project.too_early(w, "18", "19") and project.too_early(w, "v15.2.0", "v16.0.4")
    assert not (project.too_early(w, "18.3", "19.1") or project.too_early(w, "18.0", "18.0") or project.too_early(s(), "18.3", "19.0"))
    r = by_text(renovate.rules([("db", "postgres:18.3", w)]))
    assert r["db: early or withdrawn versions"]["allowedVersions"] == "!/^v?\\d+\\.(0)([.-]|$)/"
    r = by_text(renovate.rules([("db", "postgres:18.3", s(major_from=1, withdrawn=["18.9"]))]))
    assert r["db: early or withdrawn versions"]["allowedVersions"] == "!/^v?((18\\.9)(-|$)|\\d+\\.(0)([.-]|$))/"


@pytest.mark.parametrize("bad, why", [
    ({"together": ["b"], "with": ["b"]}, "only once"), ({"convert": "oracle"}, "must be `postgres`"), ({"convert": {"run": "x"}}, "or have"),
    ({"convert": "postgres", "with": ["b"]}, "cannot go with"), ({"follow": True}, "needs `tags`"), ({"steps": "minor"}, "needs `tags`"), ({"steps": "patch"}, "major, minor or listed"), ({"steps": "listed", "local_image": True}, "needs `tags`"),
    ({"migrate": [{"run": "x"}]}, "`migrate` of"), ({"build": "x"}, "`build` needs"),
    ({"dumps": {"d": {"save": "x", "check": "x", "load": "x", "in": "gone"}}}, "another service"),
    ({"dumps": {"d": {"save": "x", "check": "x", "load": "x", "copy": {"save": "x", "load": "x"}}}}, "`copy` needs `in`"),
    ({"check": [{"in": "gone", "run": "x"}]}, "a check of a"), ({"check": [{"image": "x"}]}, "a check of a"),
    ({"dumps": {"d": {"save": "x", "check": "x", "load": "x", "in": {"project": "p"}}}}, "another compose project"), ({"trial_back": 3}, "true, false or auto"), ({"together": "b"}, "must be a list")])
def test_settings_that_do_not_fit(monkeypatch, bad, why):
    monkeypatch.setattr(project.Project, "read", lambda self: {"name": "p", "services": {"a": {}, "b": {}}})
    with pytest.raises(Refused, match=why.replace("(", "\\(")):
        project.Project(["compose.yaml"], settings={"services": {"a": bad}}).settings("a")


def test_what_a_conversion_may_change():
    from collections import Counter

    from ownersupdate.convert import _odd
    was = Counter(["a 1", "x: at least: rows t 5", "b", "b"])
    assert not _odd(was, Counter(["b", "x: at least: rows t 6", "a 1", "b"]))
    assert _odd(was, Counter(["a 2", "b"])) == ["missing: a 1", "missing: b", "not there before: a 2", "less than before: x: at least: rows t 5 -> 0"]


def test_the_erpnext_settings_of_the_readme_are_the_ones_tested():
    here = pathlib.Path(__file__).parent
    block = (here / "erpnext" / "compose.yaml").read_text().split("from here\n")[1].split("      # --- to here")[0]
    assert block.count("\n") > 15 and block in (here.parent / "README.md").read_text()


# ---------------------------------------------------------------- what tags say
@pytest.mark.parametrize("tag, want", [
    ("release-1.2.3", (1, 2, 3)), ("version-v17.2", (17, 2)), ("pg17", (17,)), ("RELEASE.2026-12-01T10-20-30Z", (2026, 12, 1, 10, 20, 30)),
    ("2026-12-01", (2026, 12, 1)), ("v1.2.3-alpine3.20", (1, 2, 3)), ("16beta1", (16,)), ("2024.10", (2024, 10)), ("17-2026-12-01", (17,)),
    # these say no version of the program
    ("latest", None), ("alpine3.20", None), ("sha-06c57d6", None), ("sha-1234567", None), ("main-1234", None), ("b034a411c", None),
    ("latest-pg17", None), ("stable-bookworm-12", None), ("", None), (None, None)])
def test_the_version_a_tag_names(tag, want):
    assert project.numbers(tag) == want


@pytest.mark.parametrize("tag, old, new, want", [
    ("1.2", "1.2", "1.3", "1.3"), ("v1.2.0-gpu", "v1.2.0", "v1.3.1", "v1.3.1-gpu"), ("1.2", "v1.2", "v1.3", "1.3"), ("1.2-gpu", "1.2", "1.2", "1.2-gpu"),
    ("1.1", "1.2", "1.3", None), ("latest", "1.2", "1.3", None), ("1.2", "1.2", "latest", "latest"),
    ("x-2026.1.2-06c57d6", "2026.1.2-06c57d6", "2026.1.3-06c57d7", None)])
def test_the_tag_of_another_image_of_the_same_program(tag, old, new, want):
    assert project.tag_like(tag, old, new) == want


def test_steps_that_were_never_published_are_no_gap():
    w, tags = s(steps="listed", tags="x"), "1.30.9 1.32.0 1.32.1 1.34.0".split()
    assert project.way(w, "1.30.4", "1.34.0", tags) == ["1.32.1"] and project.skipped(w, "1.30.4", "1.34.0") is None
    with pytest.raises(Refused, match="would skip 1.31"):
        project.way(dict(w, steps="minor"), "1.30.4", "1.34.0", tags)


def test_builds_of_one_day():
    tags = "2026.12.26-34c191342 2026.12.26-b034a411c 2026.12.26 2026.12.27-aaaaaaa11 2026.12.26-b034a411c-arm".split()
    assert project.builds(s(), "2026.12.25-06c57d66c", tags[1], tags) == [tags[1], tags[0]]
    assert project.builds(s(withdrawn=[tags[0]]), "2026.12.25-06c57d66c", tags[1], tags) == [tags[1]]
    assert project.builds(s(), "1.2", "1.3", ["1.3", "1.3.0"]) == ["1.3"]


def test_the_digest_is_the_one_just_pulled(monkeypatch, tmp_path):
    """one image can have several digests of one repository, and Docker does not say in which order"""
    a, b = "sha256:" + "a" * 64, "sha256:" + "b" * 64

    def run(cmd, **kw):
        if cmd[1] == "pull":
            return subprocess.CompletedProcess(cmd, 0, "1.2: Pulling from x\nDigest: %s\nStatus: Image is up to date for x:1.2\n" % b, "")
        return subprocess.CompletedProcess(cmd, 1, "", "no")
    asked = []
    monkeypatch.setattr(update, "sh", run)
    monkeypatch.setattr(update, "inspect", lambda ref: asked.append(ref) or [{"Id": "id", "RepoDigests": ["x@" + a, "x@" + b]}])
    assert update.Updater(type("P", (), {})(), str(tmp_path))._pull("x:1.2") == ("x:1.2@" + b, "id") and asked == ["x@" + b]


@pytest.mark.parametrize("trial, one_disk, ratio, enough", [
    (False, True, 1.0, 31), (False, True, 0.25, 22.5 + 1), (False, False, 1.0, 21), (True, True, 1.0, 51), (True, False, 0.25, 31)])
def test_room_for_a_conversion(monkeypatch, tmp_path, trial, one_disk, ratio, enough):
    """10 GB of data: what lies on the disk at the fullest moment, and not one GB less"""
    free, folder = [0], tmp_path / "run"
    folder.mkdir()
    monkeypatch.setattr(update.copies, "docker_root", lambda: "/")
    monkeypatch.setattr(update.os, "stat", lambda p, **kw: type("S", (), {"st_dev": 1 if one_disk else len(str(p))})())
    monkeypatch.setattr(update.shutil, "disk_usage", lambda p: type("D", (), {"free": free[0] * 1e9})())
    m = {"bytes": 10e9, "free_backup": 1e15, "free_data": 1e15, "same_disk": one_disk}
    for gb, ok in ((enough + 0.1, True), (enough - 0.1, False)):
        free[0] = gb
        try:
            update.Updater._room_to_convert({"folder": str(folder)}, {"reserve_gb": 0}, m, ratio, trial)
            assert ok
        except Refused as e:
            assert not ok and "to convert the data" in str(e)


def test_the_names_from_before_0_6_0_still_work(tmp_path, monkeypatch):
    """scripts and checks of people who use 0.5.0 call these from Python"""
    assert project.stops("6.2-alpine", "8.6-alpine", TAGS) == way(s(), "6.2-alpine", "8.6-alpine", TAGS)
    assert project.stops("6.2-alpine", "8.6-alpine", TAGS, ["7.10-alpine"]) == ["7.2-alpine"]
    asked = []
    monkeypatch.setattr(project.Project, "set_images", lambda self, refs, write=True: asked.append((refs, write)))
    p = object.__new__(project.Project)
    p.set_image("web", "nginx:1.31")
    p.set_image("web", "nginx:1.31", write=False)
    p.set_image("web", "nginx:1.31", False, ["worker"])
    assert asked == [({"web": "nginx:1.31"}, True), ({"web": "nginx:1.31"}, False), ({"web": "nginx:1.31", "worker": "nginx:1.31"}, False)]
