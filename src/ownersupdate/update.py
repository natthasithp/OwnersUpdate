"""Update one service, check it, and put version and data back when the check fails.

Each run has a folder with run.json, which is written before every step:
  stopping      the service is stopped and its data copied; version and data are still the old ones
  switching     the new version was started; the checked copy of the old data is in the folder
  rolling back  the old version and the old data are being put back
and at the end: ok, aborted (nothing changed), rolled back, or needs you.
"""
import contextlib
import fcntl
import json
import os
import shutil
import stat
import subprocess
import time
from dataclasses import asdict, dataclass

from . import worker
from .project import NEVER, Refused, docker, full, inspect, policy_refusal, running, sh, split_ref, tail

HELPER = os.environ.get("OWNERSUPDATE_HELPER") or (
    "python:3-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd")
OPEN = ("stopping", "switching", "rolling back", "needs you")
EXIT = {"updated": 0, "nothing to do": 0, "aborted": 1, "rolled back": 1, "refused": 2, "needs you": 3}


class Broken(Exception):
    """A step failed after something was changed; the caller goes back or asks the person."""


@dataclass
class Result:
    status: str                  # a key of EXIT
    service: str
    old: str = ""
    new: str = ""
    reason: str = ""
    folder: str = ""

    @property
    def exit_code(self):
        return EXIT[self.status]

    def asdict(self):
        return asdict(self)


def state_dir():
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "ownersupdate")


def _policy(container):
    """the restart policy as `docker update --restart` wants it"""
    p = container["HostConfig"].get("RestartPolicy") or {}
    n = p.get("MaximumRetryCount")
    return (p.get("Name") or "no") + (":%d" % n if n else "")


def _overlap(a, b):
    return (a + os.sep).startswith(b + os.sep) or (b + os.sep).startswith(a + os.sep)


def _now():
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


class Updater:
    def __init__(self, project, state=None, log=lambda text: None):
        self.p, self.log = project, log
        self.state = os.path.realpath(state or state_dir())
        os.makedirs(self.state, mode=0o700, exist_ok=True)

    # ------------------------------------------------------------ the folder of runs
    @contextlib.contextmanager
    def lock(self):
        home = os.open(os.path.dirname(self.p.files[0]), os.O_RDONLY)   # also for a run with another --state
        try:
            with open(os.path.join(self.state, ".lock"), "a", encoding="utf-8") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(home, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as e:
                    raise Refused("another ownersupdate is running") from e
                yield
        finally:
            os.close(home)

    def _home(self, service):
        return os.path.join(self.state, self.p.name, service)

    def runs(self, service):
        """oldest first; a folder without a readable run.json is an error, never skipped"""
        home = self._home(service)
        out = []
        for n in sorted(os.listdir(home)) if os.path.isdir(home) else []:
            try:
                with open(os.path.join(home, n, "run.json"), encoding="utf-8") as fh:
                    out.append(dict(json.load(fh), folder=os.path.join(home, n)))
            except FileNotFoundError:
                if os.listdir(os.path.join(home, n)):
                    raise Refused("%s has no run.json; look at it by hand" % os.path.join(home, n)) from None
            except ValueError as e:
                raise Refused("%s/run.json is damaged; look at it by hand" % os.path.join(home, n)) from e
        return out

    def _save(self, run, **change):
        run.update(change)
        worker._write(os.path.join(run["folder"], "run.json"), {k: v for k, v in run.items() if k != "folder"})
        if "phase" in change:
            self.log("%s: %s" % (run["service"], change["phase"]))

    # ------------------------------------------------------------ deciding, without changing anything
    def _local(self):
        host = os.environ.get("DOCKER_HOST") or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
        if not host.startswith("unix://"):
            raise Refused("Docker runs on another machine (%s); run this where the data is" % host.split("://")[0])

    def plan(self, service, to=None):
        """What an update would do. Raises Refused with the reason when it would not start."""
        try:
            return self._plan(service, to)
        except (RuntimeError, OSError) as e:
            raise Refused(str(e)) from e

    def _plan(self, service, to):
        self._local()
        cfg, s = self.p.service(service), self.p.settings(service)
        if cfg.get("build"):
            raise Refused("%s is built here, not pulled" % service)
        for r in self.runs(service):
            if r["phase"] in OPEN:
                raise Refused("run %s of %s is unfinished (%s): use `continue`, `keep` or `back` first"
                              % (r["id"], service, r["phase"]))
        c = self.p.container(service)
        self._well(c, service)
        repo, tag, digest = split_ref(c["Config"]["Image"])
        digests = {}
        for d in inspect(c["Image"])[0].get("RepoDigests") or []:
            digests.setdefault(full(d.split("@")[0]), d.split("@")[1])
        digest = digest or digests.get(full(repo))
        if not digest:
            raise Refused("the running image of %s has no digest, so it could not be fetched again; was it built here?" % service)
        old = "%s%s@%s" % (repo, ":" + tag if tag else "", digest)
        new = to or cfg["image"]
        nrepo, ntag, ndig = split_ref(new)
        if full(nrepo) != full(repo):
            raise Refused("%s is another image than %s" % (nrepo, repo))
        if not ntag and not ndig:
            raise Refused("name a tag or a digest for %s" % nrepo)
        why = policy_refusal(s, tag, ntag)
        if why:
            raise Refused(why)
        group = {service: c}
        for w in s["with"]:
            group[w] = self.p.container(w)
            self._well(group[w], w)
        drift = ["%s: %s" % (n, d) for n, x in group.items() for d in self.p.drift(n, x)]
        if drift:
            raise Refused("the compose file was changed and not applied yet (%s); run `docker compose up` first"
                          % ", ".join(drift[:6]))
        for ref in (new, old):                               # both ways must be open before anything stops
            self.p.set_image(service, ref, write=False)
        mounts = self._data(group, s)
        if (mounts or s["dumps"]) and not (s["check"] or s["check_host"] or s["allow_unchecked"]
                                           or (c["State"].get("Health"))):
            raise Refused("%s has data but no health check and no `check`: a broken update would not be noticed" % service)
        return {"service": service, "old": old, "new": new, "with": s["with"], "mounts": mounts, "dumps": sorted(s["dumps"]),
                "containers": {n: x["Id"] for n, x in group.items()}, "image_id": c["Image"],
                "restart": {n: _policy(x) for n, x in group.items()}}

    @staticmethod
    def _well(c, name):
        st = c["State"]
        health = (st.get("Health") or {}).get("Status", "healthy")
        if st["Status"] != "running" or health != "healthy":
            raise Refused("%s is not well before the update (%s, %s)" % (name, st["Status"], health))

    def _data(self, group, s):
        """the volumes and folders that hold the data of these containers, or Refused when one cannot be put back safely"""
        out, home = {}, os.path.realpath(os.path.dirname(self.p.files[0]))
        allowed = [os.path.realpath(b) for b in s["binds"]]
        named = {v.get("name", k) for k, v in (self.p.config.get("volumes") or {}).items()}
        for name, c in group.items():
            for m in c["Mounts"]:
                dst, src = m["Destination"], m.get("Source") or ""
                if not m.get("RW") or dst in s["skip"] or m["Type"] == "tmpfs":
                    continue
                if m["Type"] == "volume":
                    if m["Name"] not in named:
                        raise Refused("%s: the volume at %s has no name in the compose file, and Docker may leave it behind; name "
                                      "it there, or list %s in `skip` if it holds nothing you need" % (name, dst, dst))
                    v = json.loads(docker("volume", "inspect", m["Name"]))[0]
                    if v["Driver"] != "local" or v.get("Options"):
                        raise Refused("%s: volume %s is not a plain local volume" % (name, m["Name"]))
                    out[("volume", m["Name"])] = dst
                    continue
                if m["Type"] != "bind":
                    raise Refused("%s: %s is a %s mount" % (name, dst, m["Type"]))
                try:
                    mode = os.stat(src).st_mode
                except OSError as e:
                    raise Refused("%s: cannot look at %s (%s)" % (name, src, e.strerror)) from e
                if stat.S_ISSOCK(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
                    continue
                if not stat.S_ISDIR(mode):
                    raise Refused("%s: %s is a single writable file; mount it with :ro or list %s in `skip`" % (name, src, dst))
                real = os.path.realpath(src)
                inside = real.startswith(home + os.sep) or any(real == b or real.startswith(b + os.sep) for b in allowed)
                if real in NEVER or real == os.path.expanduser("~") or real == home or not inside:
                    raise Refused("%s: folder %s is outside the project; list it in `binds` if it is only this service's data, "
                                  "or list %s in `skip`" % (name, real, dst))
                if "," in real:
                    raise Refused("%s: a comma in %s cannot be handed to docker" % (name, real))
                out[("bind", real)] = dst
        binds = sorted(src for t, src in out if t == "bind")
        for a, b in zip(binds, binds[1:]):
            if b.startswith(a + os.sep):
                raise Refused("folder %s lies inside folder %s" % (b, a))
        if any(_overlap(b, self.state) for b in binds):
            raise Refused("the backups (%s) and the data share a folder" % self.state)
        ours = {c["Id"] for c in group.values()}
        for c in running():
            if c["Id"] in ours:
                continue
            for m in c["Mounts"]:
                if m.get("RW") and (("volume", m.get("Name")) in out or m["Type"] == "bind" and m["Source"] != "/" and any(
                        _overlap(os.path.realpath(m["Source"]), b) for b in binds)):
                    raise Refused("%s also writes to %s; list its service in `with`" % (c["Name"].lstrip("/"), m["Source"]))
        return [{"type": t, "source": src, "path": dst} for (t, src), dst in out.items()]

    # ------------------------------------------------------------ the helper container
    def _wait_helper(self, run):
        """a helper outlives a killed run: let it finish first"""
        box = "ownersupdate-%s-%s" % (self.p.name, run["service"])
        if sh(["docker", "container", "inspect", box]).returncode == 0:
            self.log("waiting for the helper of the interrupted run")
            sh(["docker", "wait", box], timeout=86400)
            sh(["docker", "rm", box])
        return box

    def _helper(self, run, what, name="-", failed="-"):
        box = self._wait_helper(run)
        cmd = ["docker", "run", "--rm", "--init", "--name", box, "--network", "none", "--security-opt", "label=disable",
               "--label", "ownersupdate=1", "-e", "OWNERSUPDATE_OWNER=%d:%d" % (os.geteuid(), os.getegid()),
               "--mount", "type=bind,src=%s,dst=/b" % run["folder"],
               "--mount", "type=bind,src=%s,dst=/worker.py,readonly" % os.path.realpath(worker.__file__)]
        roots = []
        for i, m in enumerate(run["mounts"]):
            cmd += ["--mount", "type=%s,src=%s,dst=/v/%d" % (m["type"], m["source"], i)]
            roots.append("/v/%d" % i)
        r = sh(cmd + ["--entrypoint", "python", HELPER, "-I", "-B", "/worker.py", what, "/b", name, failed] + roots, timeout=86400)
        try:
            out = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {"error": "the helper ended without an answer: %s" % tail(r)}
        if r.returncode or "error" in out:
            raise Broken(out.get("error") or tail(r))
        return out

    def _stopped(self, run):
        """nothing may write to the data now; no restart policy may bring a container back while Docker restarts"""
        for c in [c for name in [run["service"]] + run["with"] for c in self.p.containers(name)]:
            if c["State"]["Status"] not in ("exited", "created", "dead"):
                docker("update", "--restart=no", c["Id"])
                docker("stop", "-t", str(run["stop_wait"]), c["Id"], timeout=run["stop_wait"] + 120)
            if inspect(c["Id"])[0]["State"]["Running"]:
                raise Broken("%s does not stop" % c["Name"].lstrip("/"))

    def _start(self, run, names):
        for name in names:
            c = self.p.container(name)
            docker("update", "--restart=" + run["restart"].get(name, "no"), c["Id"])
            docker("start", c["Id"], timeout=300)
        end = time.monotonic() + run["health_wait"]
        for name in names:
            while True:
                st = self.p.container(name)["State"]
                health = (st.get("Health") or {}).get("Status", "healthy")
                if st["Status"] == "running" and health == "healthy":
                    break
                if time.monotonic() > end or st["Status"] in ("exited", "dead"):
                    raise Broken("%s does not come back (%s, %s)" % (name, st["Status"], health))
                time.sleep(1)

    # ------------------------------------------------------------ checking
    def _snapshot(self, which):
        if which == "none":
            return {}
        args = ["ps", "-q"] + (["--filter", "label=com.docker.compose.project=" + self.p.name] if which == "project" else [])
        out = {}
        for c in inspect(*docker(*args).split()):
            if c["HostConfig"].get("AutoRemove") or c["Config"]["Labels"].get("com.docker.compose.oneoff") == "True":
                continue
            out[c["Name"].lstrip("/")] = (c["State"].get("Health") or {}).get("Status", "running")
        return out

    def _up_and_check(self, run):
        """start what the compose file says now and check it; None when it is well, or the reason"""
        s, service = self.p.settings(run["service"]), run["service"]
        r = self.p.compose("--profile", "*", "up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate",
                           "--wait", "--wait-timeout", str(s["health_wait"]), service, timeout=s["health_wait"] + 300)
        if r.returncode:
            return "did not start: %s" % tail(r)
        time.sleep(s["steady"])
        c = self.p.container(service)
        health = (c["State"].get("Health") or {}).get("Status", "healthy")
        if c["State"]["Status"] != "running" or c["RestartCount"] or health != "healthy":
            return "not steady after the start (%s, %s, %d restarts)" % (c["State"]["Status"], health, c["RestartCount"])
        there = {m.get("Name") or os.path.realpath(m.get("Source") or "") for n in [service] + run["with"]
                 for m in self.p.container(n)["Mounts"]}
        lost = [m["path"] for m in run["mounts"] if m["source"] not in there]
        if lost:
            return "the data of %s is not attached any more" % ", ".join(lost)
        for where, cmds in ((["docker", "exec", c["Id"], "sh", "-c"], s["check"]), (["sh", "-c"], s["check_host"])):
            for cmd in cmds:
                r = sh(where + [cmd], timeout=60)
                if r.returncode:
                    return "check failed: %s (exit code %d) %s" % (cmd, r.returncode, tail(r) if r.stderr or r.stdout else "")
        mine = {self.p.container(n)["Name"].lstrip("/") for n in [service] + run["with"]}
        for _ in range(12):
            now = self._snapshot(s["neighbours"])
            down = [n for n, h in run["neighbours"].items() if n not in mine and (
                n not in now or h == "healthy" and now[n] == "unhealthy")]
            waiting = [n for n, h in run["neighbours"].items() if n not in mine and h == "healthy" and now.get(n) == "starting"]
            if down or not waiting:
                break
            time.sleep(10)
        return "other containers went down with it: %s" % ", ".join(sorted(down or waiting)) if down or waiting else None

    # ------------------------------------------------------------ dumps of databases that keep running
    def _dump(self, run, label):
        for name, d in self.p.settings(run["service"])["dumps"].items():
            path = os.path.join(run["folder"], "%s.%s.dump" % (name, label))
            with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
                self._shell(d["save"], "saving dump " + name, stdout=out)
                os.fsync(out.fileno())
            if not os.path.getsize(path + ".tmp"):
                raise Broken("dump %s is empty" % name)
            with open(path + ".tmp", "rb") as fh:
                self._shell(d["check"], "checking dump " + name, stdin=fh)
            os.replace(path + ".tmp", path)

    def _load_dumps(self, run, label):
        for name, d in self.p.settings(run["service"])["dumps"].items():
            with open(os.path.join(run["folder"], "%s.%s.dump" % (name, label)), "rb") as fh:
                self._shell(d["load"], "loading dump " + name, stdin=fh)

    @staticmethod
    def _shell(cmd, what, **kw):
        kw.setdefault("stdout", subprocess.DEVNULL)
        kw.setdefault("stdin", subprocess.DEVNULL)
        r = subprocess.run(["sh", "-c", cmd], stderr=subprocess.PIPE, **kw)
        if r.returncode:
            raise Broken("%s failed (exit code %d): %s" % (what, r.returncode, r.stderr.decode(errors="replace").strip()[-300:]))

    # ------------------------------------------------------------ update
    def update(self, service, to=None):
        try:
            with self.lock():
                return self._update(service, to)
        except Refused as e:
            return Result("refused", service, reason=str(e))

    def _pull(self, ref):
        """-> (reference with digest, image id)"""
        r = sh(["docker", "pull", "-q", ref], timeout=3600)
        if r.returncode:
            raise Refused("cannot pull %s: %s" % (ref, tail(r)))
        repo, tag, digest = split_ref(ref)
        img = inspect(ref)[0]
        digest = digest or next((d.split("@")[1] for d in img.get("RepoDigests") or [] if full(d.split("@")[0]) == full(repo)), None)
        if not digest:
            raise Refused("%s has no digest" % ref)
        return "%s%s@%s" % (repo, ":" + tag if tag else "", digest), img["Id"]

    def _update(self, service, to):
        plan, s = self.plan(service, to), self.p.settings(service)
        try:
            new, new_id = self._pull(plan["new"])
            neighbours = self._snapshot(s["neighbours"])
        except RuntimeError as e:
            raise Refused(str(e)) from e
        if new_id == plan["image_id"]:
            return Result("nothing to do", service, plan["old"], new)
        folder = os.path.join(self._home(service), _now())
        run = dict(plan, new=new, folder=folder, id=os.path.basename(folder), neighbours=neighbours,
                   stop_wait=s["stop_wait"], health_wait=s["health_wait"], attempts=[], side="new", dump_side="new", project=self.p.name, files=self.p.files)
        stop = bool(run["mounts"] or run["dumps"])
        if stop and sh(["docker", "image", "inspect", HELPER]).returncode:
            self._pull(HELPER)
        os.makedirs(folder, mode=0o700)
        try:
            if run["mounts"]:
                self._room(run, s)
            elif shutil.disk_usage(folder).free < s["reserve_gb"] * 1e9:
                raise Refused("less than %s GB free for the backups" % s["reserve_gb"])
        except (Refused, Broken) as e:
            shutil.rmtree(folder)                            # made a moment ago, holds only the helper's lock file
            raise Refused(str(e)) from e
        self._save(run, phase="stopping" if stop else "switching")
        if stop:
            try:
                self._stopped(run)
                if run["mounts"]:
                    self._helper(run, "backup", "before")
                self._dump(run, "before")
                self._start(run, run["with"])
            except (Broken, RuntimeError, Refused, OSError) as e:
                return self._result(run, *self._abort(run, "nothing was changed: %s" % e))
            self._save(run, phase="switching")
        try:
            self.p.set_image(service, run["new"])
            bad = self._up_and_check(run)
        except (Broken, RuntimeError, Refused, OSError) as e:
            bad = str(e)
        if not bad:
            self._save(run, phase="ok")
            return self._result(run, "updated")
        self._save(run, phase="rolling back", reason=bad)
        return self._roll_back(run)

    def _room(self, run, s):
        """space for the copy before, the copy of the failed state and the unpacked data, next to a reserve"""
        ratio = 1.0
        for r in reversed(self.runs(run["service"])):
            try:
                with open(os.path.join(r["folder"], "before.json"), encoding="utf-8") as fh:
                    raw = json.load(fh)["bytes"]
                ratio = min(1.0, 1.25 * os.path.getsize(os.path.join(r["folder"], "before.tgz")) / max(raw, 1))
                break
            except (OSError, ValueError, KeyError):
                continue                                     # that run has no finished copy to learn the size from
        m = self._helper(run, "measure")
        copies, reserve = 2 * ratio * m["bytes"], s["reserve_gb"] * 1e9
        need = [("the backups", m["free_backup"], copies + reserve + (m["bytes"] if m["same_disk"] else 0)),
                ("the data", m["free_data"], m["bytes"] + reserve)]
        for what, free, want in need:
            if free < want:
                raise Refused("not enough room on the disk of %s: %.1f GB free, %.1f GB needed" % (what, free / 1e9, want / 1e9))

    def _abort(self, run, reason):
        """the new version never ran: start everything as it was"""
        try:
            self._start(run, run["with"] + [run["service"]])
        except (Broken, RuntimeError, Refused) as e:
            self._save(run, phase="needs you", reason="%s; but the service does not start again: %s" % (reason, e))
            return "needs you", run["reason"]
        for n in os.listdir(run["folder"]):                  # copies of data that was never touched
            if n.startswith("before.") or ".before.dump" in n:
                os.remove(os.path.join(run["folder"], n))
        self._save(run, phase="aborted", reason=reason)
        return "aborted", reason

    # ------------------------------------------------------------ whose data: side "old" or "new"
    def _put_data(self, run, side):
        """The present data is saved first, under a new name. An unfinished step is finished, or taken back when it goes
        the other way."""
        last = run["attempts"][-1] if run["attempts"] else None
        if last and not last["done"]:
            if last["to"] != side and self._complete(run, last):
                self._helper(run, "restore", last["from"], last["save"])     # cut off after the swap: that one is finished
                last["done"] = True
                self._save(run, side=last["to"])
                return self._put_data(run, side)
            if last["to"] != side:
                self._helper(run, "undo", last["from"], last["save"])
                last.update(done=True, undone=True)
                self._save(run)
                return
        elif run["side"] == side:
            return
        else:
            put = [a["save"] for a in run["attempts"] if a["to"] == "old" and not a.get("undone")]
            last = {"to": side, "from": "before" if side == "old" else put[-1], "save": "saved-%d" % (len(run["attempts"]) + 1),
                    "done": False}
            run["attempts"].append(last)
            self._save(run)
        self._helper(run, "restore", last["from"], last["save"])
        last["done"] = True
        self._save(run, side=side)

    @staticmethod
    def _complete(run, attempt):
        """the swap was finished and compared; only the clean-up, or the note of it, may be missing"""
        path = os.path.join(run["folder"], attempt["save"] + ".restore.json")
        return os.path.exists(path) and worker._load(path)["phase"] in ("clean", "done")

    def _put_dumps(self, run, side):
        if run["dump_side"] == side:
            return
        if run["dump_side"] != "half loaded":                # a half loaded one was saved before the loading began
            self._dump(run, "failed" if side == "old" else "later")
            self._save(run, dump_side="half loaded")
        self._load_dumps(run, "before" if side == "old" else "failed")
        self._save(run, dump_side=side)

    def _switch(self, run, side):
        """version and data of one side, started and checked; the reason when it is not well"""
        ref = run[side]
        self.p.set_image(run["service"], ref)
        if run["mounts"] or run["dumps"]:
            self._stopped(run)
            if run["mounts"]:
                self._put_data(run, side)
            if run["dumps"]:
                self._put_dumps(run, side)
            self._start(run, run["with"])
        if sh(["docker", "image", "inspect", ref]).returncode:
            self._pull(ref)
        return self._up_and_check(run)

    def _roll_back(self, run):
        why = run.get("reason", "")
        try:
            bad = self._switch(run, "old")
        except (Broken, RuntimeError, Refused, OSError) as e:
            return self._result(run, "needs you", "%s. Going back stopped: %s. Nothing is lost, every copy is in %s. Remove the "
                                "cause, then `continue`; or `keep` for the new version with its data." % (why, e, run["folder"]))
        if bad:
            self._save(run, phase="needs you", reason="%s; old version and data are back, but: %s" % (why, bad))
            return self._result(run, "needs you", run["reason"])
        self._save(run, phase="rolled back")
        return self._result(run, "rolled back", why)

    @staticmethod
    def _result(run, status, reason=""):
        return Result(status, run["service"], run["old"], run["new"], reason, run["folder"])

    # ------------------------------------------------------------ after an interruption, or by hand
    def _open_run(self, service):
        self._local()
        runs = self.runs(service)
        if not runs or runs[-1]["phase"] not in OPEN:
            raise Refused("%s has no unfinished run" % service)
        return runs[-1]

    def resume(self, service):
        """`continue`: finish a run that was cut off, when there is only one way to go"""
        try:
            with self.lock():
                run = self._open_run(service)
                if run["phase"] == "stopping":
                    self._wait_helper(run)
                    return self._result(run, *self._abort(run, "cut off before the switch, nothing was changed"))
                if run["phase"] == "switching":
                    raise Refused("the new version of %s was started and may have taken in new data: `keep` it, or go `back` "
                                  "(what it wrote is then only in the saved copy)" % service)
                return self._roll_back(run)
        except Refused as e:
            return Result("refused", service, reason=str(e))

    def keep(self, service):
        """the new version, with the data it had"""
        try:
            with self.lock():
                run = self._open_run(service)
                if run["phase"] == "stopping":
                    raise Refused("the new version of %s never ran; use `continue`" % service)
                try:
                    bad = self._switch(run, "new")
                except (Broken, RuntimeError, OSError) as e:
                    bad = str(e)
                if bad:
                    self._save(run, phase="needs you", reason="the new version is not well: %s" % bad)
                    return self._result(run, "needs you", run["reason"])
                self._save(run, phase="ok")
                return self._result(run, "updated", "kept by hand")
        except Refused as e:
            return Result("refused", service, reason=str(e))

    def back(self, service):
        """version and data as before the last update, also after one that went well"""
        try:
            with self.lock():
                self._local()
                runs = [r for r in self.runs(service) if r["phase"] != "aborted"]
                if not runs or runs[-1]["phase"] not in OPEN + ("ok",) or runs[-1]["phase"] == "stopping":
                    raise Refused("there is no update of %s to go back from" % service)
                run = runs[-1]
                if run["phase"] == "ok":
                    group = {n: self.p.container(n) for n in [service] + run["with"]}
                    if inspect(run["new"])[0]["Id"] != group[service]["Image"]:
                        raise Refused("%s was changed by something else since that update" % service)
                    have = {m.get("Name") or os.path.realpath(m.get("Source") or "") for c in group.values() for m in c["Mounts"]}
                    if any(m["source"] not in have for m in run["mounts"]):
                        raise Refused("%s has other volumes now than at that update" % service)
                self._save(run, phase="rolling back", reason="asked for by hand")
                return self._roll_back(run)
        except Refused as e:
            return Result("refused", service, reason=str(e))

    def forget(self, service, keep):
        """delete the folders of finished runs, except the newest `keep` that hold a copy"""
        with self.lock():
            runs = [r for r in self.runs(service) if r["phase"] not in OPEN]
            full_ones = [r for r in runs if r["phase"] != "aborted"]
            gone = [r for r in runs if r not in full_ones[len(full_ones) - keep:]] if keep else runs
            for r in gone:
                shutil.rmtree(r["folder"])
            return [r["folder"] for r in gone]
