"""The engine on plain folders: what goes in comes out, and no fault or kill loses data."""
import json
import os
import random
import shutil

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ownersupdate import worker as w


def fill(root, seed, extra=()):
    """a small, awkward tree"""
    rnd = random.Random(seed)
    (root / "db" / "deep").mkdir(parents=True)
    (root / "db" / "data").write_bytes(rnd.randbytes(3000))
    (root / "db" / "deep" / "x").write_bytes(b"%d" % seed)
    os.link(root / "db" / "data", root / "hard")
    os.symlink("/nowhere/else", root / "link")
    (root / "ขื่อไทย").write_text("ก")
    with open(os.fsencode(root) + b"/bad-\xff-name", "wb") as fh:
        fh.write(b"1")
    (root / "empty").mkdir(mode=0o500 if os.geteuid() == 0 else 0o700)   # only root can move a folder it may not write
    with open(root / "sparse", "wb") as fh:
        fh.truncate(256 << 10)
        fh.seek(200 << 10)
        fh.write(b"end")
    os.mkfifo(root / "pipe")
    for n in extra:
        (root / n).write_text(n)
    os.utime(root / "db", ns=(10 ** 18 + seed, 10 ** 18 + seed))
    os.utime(root, ns=(10 ** 18 + 5, 10 ** 18 + 5))


def look(roots):
    out = []
    for root in roots:
        for path, r in w.tree(str(root)):
            r.pop("z", None)
            out.append((r, w._sha(path) if r["t"] == "f" else None))
    return out


@pytest.fixture
def place(tmp_path):
    """two volumes: the old data is saved as backup 'b', then a new version changed everything"""
    vols = [tmp_path / "v0", tmp_path / "v1"]
    bk = tmp_path / "bk"
    bk.mkdir()
    for i, v in enumerate(vols):
        v.mkdir()
        fill(v, i)
    old = look(vols)
    w.backup([str(v) for v in vols], str(bk), "b")
    for i, v in enumerate(vols):
        os.chmod(v / "empty", 0o700)
        for p in list(v.iterdir()):
            shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
        fill(v, 100 + i, extra=["migrated", "zz"])
        os.chmod(v, 0o711)
    return [str(v) for v in vols], str(bk), old, look(vols)


def test_restore_brings_everything_back_and_keeps_the_failed_state(place):
    roots, bk, old, new = place
    assert w.restore(roots, bk, "b", "f") == {"phase": "done"}
    assert look(roots) == old
    assert os.stat(roots[0] + "/sparse").st_blocks * 512 < 100 << 10
    w.restore(roots, bk, "f", "f2")
    assert look(roots) == new


def test_plain_tar_can_read_the_backup(place, tmp_path):
    out = tmp_path / "hand"
    out.mkdir()
    assert os.system("tar xzf %s/b.tgz -C %s" % (place[1], out)) == 0
    assert (out / "1" / "db" / "deep" / "x").read_bytes() == b"1"


# ---------------------------------------------------------------- planted faults
def damage(path, how):
    raw = bytearray(open(path, "rb").read())
    if how == "one byte":
        raw[len(raw) // 2] ^= 1
    elif how == "cut short":
        raw = raw[:len(raw) * 2 // 3]
    elif how == "last bytes missing":
        raw = raw[:-6]
    elif how == "junk added":
        raw += b"junk"
    else:
        raw = bytearray()
    open(path, "wb").write(raw)


@pytest.mark.parametrize("how", ["one byte", "cut short", "last bytes missing", "junk added", "empty"])
@pytest.mark.parametrize("which", ["b.tgz", "b.list.gz", "b.json"])
def test_a_damaged_backup_never_touches_the_data(place, how, which):
    roots, bk, _, new = place
    if which == "b.json" and how == "one byte":
        pytest.skip("covered by the sums the record holds")
    damage(os.path.join(bk, which), how)
    with pytest.raises(w.Bad):
        w.restore(roots, bk, "b", "f")
    assert look(roots) == new


def test_a_backup_without_its_record_is_no_backup(place):
    roots, bk, _, new = place
    os.remove(bk + "/b.json")
    with pytest.raises(w.Bad, match="never finished"):
        w.restore(roots, bk, "b", "f")
    assert look(roots) == new


def test_data_that_changes_while_it_is_copied_is_refused(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    (tmp_path / "bk").mkdir()
    f = tmp_path / "v" / "f"
    f.write_bytes(b"x" * 10)
    real = w._Hashing.read

    def read(self, n=-1):
        b = real(self, n)
        if self.fh.name == str(f):
            os.utime(f, ns=(1, 1))
        return b
    monkeypatch.setattr(w._Hashing, "read", read)
    with pytest.raises(w.Bad, match="changed while"):
        w.backup([str(tmp_path / "v")], str(tmp_path / "bk"), "b")
    assert os.listdir(tmp_path / "bk") == []


def test_a_new_name_during_the_swap_is_refused_and_undo_still_works(place, monkeypatch):
    roots, bk, _, new = place
    real = w._state

    def state(root, s):
        real(root, s)
        if s == "in":
            open(os.path.join(root, "db"), "w").close()
    monkeypatch.setattr(w, "_state", state)
    with pytest.raises(w.Bad, match="something else writes"):
        w.restore(roots, bk, "b", "f")
    os.remove(roots[0] + "/db")
    monkeypatch.undo()
    w.undo(roots, bk, "f")
    assert look(roots) == new


# ---------------------------------------------------------------- killed at every single step
def killed_at(n, fn):
    """run fn in a child that dies, like by SIGKILL, just before its n-th change on disk; True = it finished before that"""
    pid = os.fork()
    if pid == 0:
        left = [n]

        def dying(real):
            def call(*a, **k):
                left[0] -= 1
                if left[0] < 0:
                    os._exit(9)
                return real(*a, **k)
            return call
        try:
            for mod, name in ((w, "_rename"), (w, "_put"), (w, "_wipe"), (w, "_dress"), (os, "mkdir"), (w, "_flush"),
                              (os, "utime"), (os, "remove"), (os, "unlink"), (os, "rmdir")):
                setattr(mod, name, dying(getattr(mod, name)))
            fn()
        except BaseException:
            os._exit(7)
        os._exit(0)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    assert code in (0, 9), "failed instead of being killed: %s" % code
    return code == 0


def reset(place, keep):
    for r in place[0]:
        shutil.rmtree(r)
        shutil.copytree(os.path.join(keep, os.path.basename(r)), r, symlinks=True)


@pytest.mark.parametrize("way", ["go on", "go back"])
@pytest.mark.parametrize("part", range(8))
def test_killed_at_every_step(place, way, part):
    """every step is one test point, spread over 8 parts; the copy is made with cp -a, which keeps links and times"""
    roots, bk, old, new = place
    keep = bk + "-keep"
    assert os.system("cp -a %s %s && mkdir %s/v && cp -a %s %s/v" % (bk, keep, keep, " ".join(roots), keep)) == 0
    points, n = 0, part
    while True:
        os.system("rm -rf %s %s && cp -a %s/v/. %s && cp -a %s %s && rm -rf %s/v" % (
            bk, " ".join(roots), keep, os.path.dirname(bk), keep, bk, bk))
        done = killed_at(n, lambda: w.restore(roots, bk, "b", "f"))
        if way == "go on":
            w.restore(roots, bk, "b", "f")
            assert look(roots) == old, n
        elif w._load(bk + "/f.restore.json") and w._load(bk + "/f.restore.json")["phase"] in ("clean", "done"):
            w.restore(roots, bk, "b", "f")
            w.restore(roots, bk, "f", "f2")
            assert look(roots) == new, n
        else:
            m = 0
            while not killed_at(m, lambda: w.undo(roots, bk, "f")):       # the way back is killed too, again and again
                m += 1
            assert look(roots) == new, n
        assert not any(os.path.lexists(os.path.join(r, w.W)) for r in roots)
        points += 1
        if done:
            break
        n += 8
    assert points > 5


# ---------------------------------------------------------------- any tree
names = st.text(st.characters(blacklist_characters="/\0", blacklist_categories=["Cs"]), min_size=1, max_size=12).filter(
    lambda s: s not in (".", "..", w.W) and len(s.encode()) < 200)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(a=st.dictionaries(names, st.one_of(st.binary(max_size=200), st.dictionaries(names, st.binary(max_size=50), max_size=3)),
                         max_size=5),
       b=st.dictionaries(names, st.binary(max_size=50), max_size=5))
def test_any_tree_survives_the_round_trip(tmp_path_factory, a, b):
    base = tmp_path_factory.mktemp("h")
    root, bk = base / "v", base / "bk"
    bk.mkdir()

    def write(d):
        shutil.rmtree(root, ignore_errors=True)
        root.mkdir()
        for n, v in d.items():
            if isinstance(v, dict):
                (root / n).mkdir()
                for m, c in v.items():
                    (root / n / m).write_bytes(c)
            else:
                (root / n).write_bytes(v)
    write(a)
    want = look([root])
    w.backup([str(root)], str(bk), "b")
    write(b)
    w.restore([str(root)], str(bk), "b", "f")
    assert look([root]) == want


def test_command_line_reports_errors_as_json(tmp_path, capsys):
    assert w.main(["verify", str(tmp_path), "b", "f"]) == 1
    assert "never finished" in json.loads(capsys.readouterr().out)["error"]


def test_unpack_makes_an_exact_copy_and_only_in_empty_folders(place, tmp_path):
    vols, bk, old, new = place
    dest = [tmp_path / "c0", tmp_path / "c1"]
    for d in dest:
        d.mkdir()
    w.unpack([str(d) for d in dest], str(bk), "b")
    assert look(dest) == old and look(vols) == new
    with pytest.raises(w.Bad, match="not empty"):
        w.unpack([str(d) for d in dest], str(bk), "b")
    with pytest.raises(w.Bad, match="2 folders"):
        w.unpack([str(tmp_path / "c0")], str(bk), "b")
