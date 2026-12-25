"""Copies data folders into an archive and puts them back. Runs as root inside a helper container; standard library only.

The promise: at every moment at least one complete, checked copy exists.
* A backup counts only once its record (<name>.json) is written, after the archive was read back and compared file by file.
* A restore first proves the archive, then saves the present data the same way, unpacks beside the present data, compares,
  and only then swaps by renaming. Until the swap is complete and compared, the present data is still in the volume.
* Every stage is written down first (<name>.restore.json, and state.json in each volume), so a restore killed anywhere
  can go on (`restore` again) or go back (`undo`).
"""
import base64
import ctypes
import errno
import fcntl
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import zlib

W = ".ownersupdate"            # working folder inside a volume, only there while a restore is unfinished
CHUNK = 1 << 20
HOLE = 1 << 16                 # an empty stretch this long in a sparse file is written back as a hole
KINDS = {"d": tarfile.DIRTYPE, "f": tarfile.REGTYPE, "l": tarfile.SYMTYPE, "h": tarfile.LNKTYPE,
         "c": tarfile.CHRTYPE, "b": tarfile.BLKTYPE, "p": tarfile.FIFOTYPE}


class Bad(Exception):
    """Refused or failed; the message says what is still where."""


# ---------------------------------------------------------------- small durable steps (the kill tests count these)
def _rename(a, b):
    os.rename(a, b)


def _fsync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _flush(path):
    """everything written to the file system of path is on the disk (only that one, not every disk of the machine)"""
    fd = os.open(path, os.O_RDONLY)
    try:
        if ctypes.CDLL(None, use_errno=True).syncfs(fd) != 0:
            raise OSError(ctypes.get_errno(), "syncfs failed", path)
    finally:
        os.close(fd)


def _write(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
        fh.flush()
        os.fsync(fh.fileno())
    _own(tmp)
    _rename(tmp, path)
    _fsync(os.path.dirname(path))


def _load(path):
    if not os.path.lexists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except ValueError as e:
        raise Bad("%s is damaged (%s)" % (path, e)) from e


def _own(path):
    """files of the backup folder belong to whoever called, readable by nobody else"""
    who = os.environ.get("OWNERSUPDATE_OWNER", "")
    if re.fullmatch(r"\d+:\d+", who) and os.geteuid() == 0:
        os.chown(path, *map(int, who.split(":")))
    os.chmod(path, 0o600)


def _wipe(path):
    if os.path.lexists(path):
        shutil.rmtree(path)


# ---------------------------------------------------------------- reading a tree
def _xattrs(path):
    try:
        names = os.listxattr(path, follow_symlinks=False)
        return {n: base64.b64encode(os.getxattr(path, n, follow_symlinks=False)).decode()
                for n in sorted(names) if n != "security.selinux"}
    except OSError as e:
        if e.errno in (errno.ENOTSUP, errno.EPERM):
            return {}
        raise


def _record(path, rel, st, seen):
    m = st.st_mode
    r = {"p": rel, "m": stat.S_IMODE(m), "u": st.st_uid, "g": st.st_gid, "s": 0, "n": st.st_mtime_ns, "x": _xattrs(path)}
    if stat.S_ISDIR(m):
        r["t"] = "d"
    elif stat.S_ISLNK(m):
        r.update(t="l", l=os.readlink(path))
    elif st.st_nlink > 1 and seen.setdefault((st.st_dev, st.st_ino), rel) != rel:
        r.update(t="h", l=seen[(st.st_dev, st.st_ino)])
    elif stat.S_ISREG(m):
        r.update(t="f", s=st.st_size)
        if st.st_blocks * 512 < st.st_size:
            r["z"] = 1                                       # has holes: write them back as holes
    elif stat.S_ISFIFO(m):
        r["t"] = "p"
    else:
        r.update(t="c" if stat.S_ISCHR(m) else "b", r=st.st_rdev)
    return r


def tree(root):
    """(path, record) of everything under root, always in the same order; sockets are left out, they hold no data"""
    top = os.lstat(root)
    if not stat.S_ISDIR(top.st_mode):
        raise Bad("%s is not a folder" % root)
    seen = {}
    yield root, _record(root, ".", top, seen)
    stack = [(root, "")]
    while stack:
        folder, rel = stack.pop()
        for name in sorted(os.listdir(folder), key=os.fsencode):
            if not rel and name == W:
                continue
            path, sub = os.path.join(folder, name), rel + name
            st = os.lstat(path)
            if stat.S_ISSOCK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                if st.st_dev != top.st_dev:
                    raise Bad("%s is a separate file system mounted inside the data" % sub)
                stack.append((path, sub + "/"))
            yield path, _record(path, sub, st, seen)


class _Hashing:
    """file object that hashes what passes through"""

    def __init__(self, fh):
        self.fh, self.sha, self.n = fh, hashlib.sha256(), 0

    def read(self, n=-1):
        b = self.fh.read(n)
        self.sha.update(b)
        self.n += len(b)
        return b


def _sha(path):
    with open(path, "rb") as fh:
        h = _Hashing(fh)
        while h.read(CHUNK):
            pass
    return h.sha.hexdigest()


# ---------------------------------------------------------------- backup and proof
def measure(roots, folder):
    """size of the data and free space; the service may still be running, so files may vanish meanwhile"""
    raw = count = 0
    for root in roots:
        if os.path.lexists(os.path.join(root, W)):
            raise Bad("%s holds an unfinished restore (%s)" % (root, W))
        dev = os.lstat(root).st_dev
        for base, dirs, files in os.walk(root):
            for n in dirs + files:
                try:
                    st = os.lstat(os.path.join(base, n))
                except FileNotFoundError:                    # the data is in use while it is measured
                    st = None
                if st is None:
                    continue
                if st.st_dev != dev:
                    raise Bad("%s is a separate file system mounted inside the data" % os.path.join(base, n))
                raw, count = raw + st.st_blocks * 512, count + 1

    def free(p):
        s = os.statvfs(p)
        return s.f_bavail * s.f_frsize
    dev = os.stat(folder).st_dev
    return {"bytes": raw, "entries": count, "free_backup": free(folder), "free_data": min(map(free, roots)),
            "same_disk": any(os.stat(r).st_dev == dev for r in roots)}


def backup(roots, folder, name):
    """archive + list + record; the record is written last, after the archive was read back"""
    base = os.path.join(folder, name)
    for root in roots:
        if os.path.lexists(os.path.join(root, W)):
            raise Bad("%s holds an unfinished restore (%s)" % (root, W))
    if os.path.lexists(base + ".json"):
        raise Bad("backup %s exists already" % name)
    try:
        count = size = 0
        with tarfile.open(base + ".tgz", "w:gz", format=tarfile.PAX_FORMAT, compresslevel=6) as tar, \
                gzip.open(base + ".list.gz", "wt", encoding="utf-8", compresslevel=6) as out:
            for i, root in enumerate(roots):
                for path, r in tree(root):
                    r["i"] = i
                    ti = tarfile.TarInfo("%d/%s" % (i, r["p"]) if r["p"] != "." else str(i))
                    ti.type, ti.mode, ti.uid, ti.gid, ti.size = KINDS[r["t"]], r["m"], r["u"], r["g"], r["s"]
                    ti.mtime = r["n"] // 10 ** 9
                    if "l" in r:
                        ti.linkname = r["l"] if r["t"] == "l" else "%d/%s" % (i, r["l"])
                    if "r" in r:
                        ti.devmajor, ti.devminor = os.major(r["r"]), os.minor(r["r"])
                    if r["t"] == "f":
                        with open(path, "rb") as fh:
                            h = _Hashing(fh)
                            tar.addfile(ti, h)
                            st = os.fstat(fh.fileno())
                        if (st.st_size, st.st_mtime_ns) != (r["s"], r["n"]):
                            raise Bad("%s changed while it was copied: something still writes to the data" % r["p"])
                        r["h"] = h.sha.hexdigest()
                    else:
                        tar.addfile(ti)
                    tar.members = []  # pyright: ignore[reportAttributeAccessIssue]                         # tarfile would keep every entry in memory
                    out.write(json.dumps(r) + "\n")
                    count, size = count + 1, size + r["s"]
        for end in (".tgz", ".list.gz"):
            _own(base + end)
            _fsync(base + end)
        rec = {"v": 1, "roots": len(roots), "entries": count, "bytes": size, "sha256": _sha(base + ".tgz"),
               "list_sha256": _sha(base + ".list.gz")}
        _read(folder, name, rec)
        _write(base + ".json", rec)
    except BaseException as e:
        for end in (".tgz", ".list.gz", ".json.tmp"):
            if os.path.lexists(base + end):
                os.remove(base + end)
        if isinstance(e, OSError):
            raise Bad("no backup made: %s" % e) from e
        raise
    return rec


def _record_of(folder, name):
    rec = _load(os.path.join(folder, name + ".json"))
    if rec is None:
        raise Bad("backup %s was never finished" % name)
    return rec


def verify(folder, name):
    rec = _record_of(folder, name)
    _read(folder, name, rec)
    return rec


def _read(folder, name, rec, dest=None):
    """Read the whole archive and compare every entry with the list; with dest, also write it there. Anything odd raises."""
    base = os.path.join(folder, name)
    dirs = []
    try:
        if _sha(base + ".list.gz") != rec["list_sha256"]:
            raise Bad("the list of backup %s is damaged" % name)
        with open(base + ".tgz", "rb") as raw, gzip.open(base + ".list.gz", "rt", encoding="utf-8") as lines:
            whole = _Hashing(raw)
            gz = gzip.GzipFile(fileobj=whole, mode="rb")  # pyright: ignore[reportCallIssue]
            with gz, tarfile.open(fileobj=gz, mode="r|") as tar:
                n = 0
                for line in lines:
                    n += 1
                    r = json.loads(line)
                    ti = tar.next()
                    want = "%d/%s" % (r["i"], r["p"]) if r["p"] != "." else str(r["i"])
                    if ti is None or ti.name != want or ti.type != KINDS[r["t"]] or ti.size != r["s"]:
                        raise Bad("backup %s does not match its list at %r" % (name, r["p"]))
                    src = _Hashing(tar.extractfile(ti)) if r["t"] == "f" else None
                    if dest:
                        _put(dest[r["i"]], r, src)
                        if r["t"] == "d":
                            dirs.append(r)
                    elif src:
                        while src.read(CHUNK):
                            pass
                    if src and src.sha.hexdigest() != r["h"]:
                        raise Bad("backup %s: the content of %r is damaged" % (name, r["p"]))
                    tar.members = []  # pyright: ignore[reportAttributeAccessIssue]
                if tar.next() is not None or n != rec["entries"]:
                    raise Bad("backup %s does not have the recorded number of entries" % name)
                while gz.read(CHUNK):
                    pass
            while whole.read(CHUNK):
                pass
        if whole.sha.hexdigest() != rec["sha256"]:
            raise Bad("backup %s is damaged" % name)
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile, ValueError, KeyError, FileNotFoundError) as e:
        raise Bad("backup %s cannot be read: %s" % (name, e or type(e).__name__)) from e
    for r in reversed(dirs):
        _dress(_inside(dest[r["i"]], r["p"]), r)


# ---------------------------------------------------------------- writing a tree
def _inside(root, rel):
    if rel == ".":
        return root
    if rel.startswith("/") or ".." in rel.split("/"):
        raise Bad("path %r leaves the data folder" % rel)
    return os.path.join(root, rel)


def _dress(path, r):
    """owner, rights, attributes, time; chown first, it clears the others"""
    os.chown(path, r["u"], r["g"], follow_symlinks=False)
    if r["t"] != "l":
        os.chmod(path, r["m"])
    for n in _xattrs(path):
        if n not in r["x"]:
            os.removexattr(path, n, follow_symlinks=False)
    for n, v in r["x"].items():
        os.setxattr(path, n, base64.b64decode(v), follow_symlinks=False)
    os.utime(path, ns=(r["n"], r["n"]), follow_symlinks=False)


def _put(root, r, src):
    path = _inside(root, r["p"])
    if r["p"] == "." and os.path.isdir(path) and not os.listdir(path):
        return                                               # the top of an empty volume is there already
    if r["t"] == "d":
        os.mkdir(path, 0o700)
        return                                               # dressed at the end, when nothing is written into it any more
    if r["t"] == "h":
        os.link(_inside(root, r["l"]), path, follow_symlinks=False)
        return
    if r["t"] == "f":
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as out:
            while True:
                b = src.read(HOLE if r.get("z") else CHUNK)
                if not b:
                    break
                if r.get("z") and not b.strip(b"\0"):
                    out.seek(len(b), io.SEEK_CUR)
                else:
                    out.write(b)
            out.truncate(r["s"])
    elif r["t"] == "l":
        os.symlink(r["l"], path)
    elif r["t"] == "p":
        os.mkfifo(path)
    else:
        os.mknod(path, 0o600 | (stat.S_IFCHR if r["t"] == "c" else stat.S_IFBLK), r["r"])
    _dress(path, r)


def compare(roots, folder, name, content=True):
    """the folders hold exactly what the list says"""
    def clean(r):
        return {k: v for k, v in r.items() if k not in ("z", "i") and not (k == "h" and not content)
                and not (k == "n" and r["p"] == ".")}
    with gzip.open(os.path.join(folder, name + ".list.gz"), "rt", encoding="utf-8") as lines:
        for i, root in enumerate(roots):
            for path, r in tree(root):
                if content and r["t"] == "f":
                    r["h"] = _sha(path)
                line = lines.readline()
                want = json.loads(line) if line else {"p": None}
                if want.pop("i", None) != i or clean(want) != clean(r):
                    raise Bad("%s: %r is not as in backup %s" % (root, r["p"], name))
        if lines.readline():
            raise Bad("entries of backup %s are missing in the data" % name)


# ---------------------------------------------------------------- restore, resumable in both directions
def _state(root, s):
    _write(os.path.join(root, W, "state.json"), {"s": s})


def _move(src, dst, skip=None):
    for name in sorted(os.listdir(src)):
        if name == skip:
            continue
        if os.path.lexists(os.path.join(dst, name)):
            raise Bad("%s appeared in %s during the swap: something else writes to the data" % (name, dst))
        _rename(os.path.join(src, name), os.path.join(dst, name))
    _fsync(src)
    _fsync(dst)


def _swap(root):
    new, old = os.path.join(root, W, "new"), os.path.join(root, W, "old")
    st = _load(os.path.join(root, W, "state.json"))
    s = st["s"] if st else None
    if s is None:
        os.makedirs(old, exist_ok=True)
        _state(root, "out")
    if s in (None, "out"):
        _move(root, old, W)
        _state(root, "in")
        s = "in"
    if s == "in":
        _move(new, root)
        _state(root, "swapped")
    elif s != "swapped":
        raise Bad("%s is being taken back; finish that first" % root)


def _swap_back(root):
    new, old = os.path.join(root, W, "new"), os.path.join(root, W, "old")
    st = _load(os.path.join(root, W, "state.json"))
    s = st["s"] if st else "back"
    if s == "back":
        return
    if s in ("in", "swapped"):
        _state(root, "undo")
        s = "undo"
    if s == "undo":
        _move(root, new, W)
    _state(root, "return")
    _move(old, root)
    _state(root, "back")


def _journal(folder, failed):
    return os.path.join(folder, failed + ".restore.json")


def _phase(folder, failed, phase, tops):
    """tops: what the data folders themselves looked like (owner, rights, time) before the restore"""
    _write(_journal(folder, failed), {"phase": phase, "tops": tops})


def _tops(folder, name):
    with gzip.open(os.path.join(folder, name + ".list.gz"), "rt", encoding="utf-8") as lines:
        return [r for r in map(json.loads, lines) if r["p"] == "."]


def _finish(roots, folder, failed, phase, j, dress):
    for root, top in zip(roots, dress):
        _wipe(os.path.join(root, W))
        _dress(root, top)
        _flush(root)
    _phase(folder, failed, phase, j["tops"])


def restore(roots, folder, name, failed):
    """Put backup `name` back; the present data is saved as backup `failed` first. Call again after an interruption.
    `failed` also names this attempt, so a new attempt needs a new name."""
    j = _load(_journal(folder, failed))
    phase = j["phase"] if j else "start"
    if phase in ("undo", "undone"):
        raise Bad("this restore is being taken back or was taken back")
    if phase == "done":
        return {"phase": "done"}
    if phase in ("start", "unpack"):
        rec = verify(folder, name)
        if rec["roots"] != len(roots):
            raise Bad("backup %s holds %d folders, not %d" % (name, rec["roots"], len(roots)))
        for root in roots:
            if os.path.lexists(os.path.join(root, W, "state.json")):
                raise Bad("%s holds a half-done swap this backup folder knows nothing of" % root)
            if os.path.lexists(os.path.join(root, W)):
                _wipe(os.path.join(root, W))
                _dress(root, j["tops"][roots.index(root)] if j else _record(root, ".", os.lstat(root), {}))
        if _load(os.path.join(folder, failed + ".json")) is None:
            backup(roots, folder, failed)
        else:
            verify(folder, failed)
            compare(roots, folder, failed)                   # the saved copy must be of the data as it is now
        j = j or {"tops": [_record(r, ".", os.lstat(r), {}) for r in roots]}
        _phase(folder, failed, "unpack", j["tops"])
        dest = [os.path.join(root, W, "new") for root in roots]
        try:
            for root in roots:
                os.mkdir(os.path.join(root, W), 0o700)
            _read(folder, name, rec, dest)
            compare(dest, folder, name)
        except BaseException as e:
            for root, top in zip(roots, j["tops"]):          # nothing was swapped: free the space, the data is untouched
                _wipe(os.path.join(root, W))
                _dress(root, top)
            if isinstance(e, OSError):
                raise Bad("not restored, the data is as it was: %s" % e) from e
            raise
        for root in roots:
            _flush(root)
        _phase(folder, failed, "swap", j["tops"])
        phase = "swap"
    if phase == "swap":
        for root in roots:
            _swap(root)
        for root, top in zip(roots, _tops(folder, name)):
            _dress(root, top)
        compare(roots, folder, name, content=False)
        for root in roots:
            _flush(root)
        _phase(folder, failed, "clean", j["tops"])
    _finish(roots, folder, failed, "done", j, _tops(folder, name))
    return {"phase": "done"}


def unpack(roots, folder, name):
    """Put backup `name` into empty folders, for a copy of the service. Nothing that exists is changed."""
    rec = _record_of(folder, name)
    if rec["roots"] != len(roots):
        raise Bad("backup %s holds %d folders, not %d" % (name, rec["roots"], len(roots)))
    for root in roots:
        if os.listdir(root):
            raise Bad("%s is not empty" % root)
    _read(folder, name, rec, roots)
    compare(roots, folder, name)
    return rec


def undo(roots, folder, failed):
    """Take an unfinished restore back: the data is again as it was before it"""
    j = _load(_journal(folder, failed))
    phase = j["phase"] if j else "start"
    if phase in ("clean", "done"):
        raise Bad("this restore is complete, there is nothing to take back")
    if phase == "undone":
        return {"phase": "undone"}
    if phase == "start":
        return {"phase": "undone"}
    if phase == "swap":
        _phase(folder, failed, "undo", j["tops"])
        phase = "undo"
    if phase == "undo":
        for root in roots:
            _swap_back(root)
    _finish(roots, folder, failed, "undone", j, j["tops"])
    return {"phase": "undone"}


def main(argv):
    """worker.py <measure|backup|verify|unpack|restore|undo> <backup folder> <name> <failed name> <data folder>..."""
    what, folder, name, failed, roots = argv[0], argv[1], argv[2], argv[3], argv[4:]
    try:
        with open(os.path.join(folder, ".helper.lock"), "a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                raise Bad("another helper is still working on this folder") from e
            _own(lock.name)
            out = {"measure": lambda: measure(roots, folder), "backup": lambda: backup(roots, folder, name),
                   "verify": lambda: verify(folder, name), "unpack": lambda: unpack(roots, folder, name),
                   "undo": lambda: undo(roots, folder, failed),
                   "restore": lambda: restore(roots, folder, name, failed)}[what]()
    except (Bad, OSError) as e:
        print(json.dumps({"error": str(e) or type(e).__name__}))
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
