"""Update one service, check it, and put version and data back when the check fails.

Each run has a folder with run.json, which is written before every step:
  stopping      the service is stopped and its data copied; version and data are still the old ones
  switching     the new version was started; the checked copy of the old data is in the folder
  rolling back  the old version and the old data are being put back
  trying        only for a trial or a drill: the service runs as before, the work is done on a copy of it
and at the end: ok, aborted (nothing changed), rolled back, or needs you; for a trial or a drill: passed or failed.
"""
import contextlib
import datetime
import fcntl
import glob
import json
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import asdict, dataclass, field

from . import copies, project, worker
from .project import NEVER, Refused, docker, full, inspect, numbers, policy_refusal, running, sh, split_ref, step, stops, tail

HELPER = os.environ.get("OWNERSUPDATE_HELPER") or (
    "python:3-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd")
OPEN = ("stopping", "trying", "switching", "rolling back", "needs you")
EXIT = {"updated": 0, "nothing to do": 0, "aborted": 1, "rolled back": 1, "refused": 2, "needs you": 3,
        "waiting": 0, "passed": 0, "failed": 1}
DRILL = "failed on purpose, this is a drill"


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
    warnings: list = field(default_factory=list)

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


def _born(created):
    """when an image was built, in seconds, or None when it does not say (some builds leave the date out or write 1970 or 1980)"""
    try:
        t = datetime.datetime.fromisoformat(re.sub(r"\.\d+", "", created or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.timestamp() if t.year >= 2000 and t.tzinfo else None


def _now():
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


class Updater:
    only = None              # in a copy: the volumes that hold data; the others are empty stand-ins
    marked = None            # in a drill: the volumes the failed version left something in

    def __init__(self, project, state=None, log=lambda text: None):
        self.p, self.log = project, log
        self.state = os.path.realpath(state or state_dir())
        os.makedirs(self.state, mode=0o700, exist_ok=True)

    # ------------------------------------------------------------ the folder of runs
    @contextlib.contextmanager
    def lock(self, wait=0):
        """wait: seconds to wait for a docker command that a killed run left behind"""
        home = os.open(os.path.dirname(self.p.files[0]), os.O_RDONLY)   # also for a run with another --state
        try:
            with open(os.path.join(self.state, ".lock"), "a", encoding="utf-8") as fh:
                end, said = time.monotonic() + wait, False
                while True:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(home, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as e:
                        if time.monotonic() > end:
                            raise Refused("another ownersupdate is running, or a docker command of one that was cut off; "
                                          "nothing was done, try again later") from e
                        if wait and not said:
                            said = True
                            self.log("waiting for another ownersupdate, or for a docker command of one that was cut off")
                        time.sleep(1)
                before, project.held = project.held, project.held + (fh.fileno(), home)
                try:
                    yield
                finally:
                    project.held = before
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

    def _plan(self, service, to, drill=False):
        self._local()
        cfg, s = self.p.service(service), self.p.settings(service)
        if cfg.get("build") and not s["local_image"]:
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
        if s["local_image"]:
            old = self._own_name(repo, c["Image"])
            if sh(["docker", "image", "inspect", c["Image"]]).returncode:
                raise Refused("the way back is not open: the running image of %s is not on this machine any more" % service)
        elif not digest:
            raise Refused("the running image of %s has no digest, so it could not be fetched again; was it built here? "
                          "Then set `local_image: true`" % service)
        else:
            old = "%s%s@%s" % (repo, ":" + tag if tag else "", digest)
        new = to or (old if drill else cfg["image"])
        nrepo, ntag, ndig = split_ref(new)
        if full(nrepo) != full(repo):
            raise Refused("%s is another image than %s" % (nrepo, repo))
        if not ntag and not ndig:
            raise Refused("name a tag or a digest for %s" % nrepo)
        why = None if drill or s["local_image"] else policy_refusal(s, tag, ntag)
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
        r = sh(["docker", "image", "inspect", "--format", "{{.Id}}", old])
        if not s["local_image"] and (r.returncode or r.stdout.strip() != c["Image"]):
            raise Refused("the way back is not open: the old image %s is not on this machine under that name; pull it first" % old)
        gone = [f for n in group for f in self.p.missing_files(n)]
        if gone:
            raise Refused("the way back is not open: %s is not there any more, so the old version could not be started again"
                          % ", ".join(gone[:3]))
        mounts = self._data(group, s)
        if (mounts or s["dumps"]) and not (s["check"] or s["check_host"] or s["allow_unchecked"]
                                           or (c["State"].get("Health"))):
            raise Refused("%s has data but no health check and no `check`: a broken update would not be noticed" % service)
        warnings = []
        if (mounts or s["dumps"]) and not s["counts"]:
            warnings.append("%s keeps data but has no `counts`: a new version that loses half of it would NOT be noticed" % service)
        warnings += ["dump %s has no `list`: what a new version adds to that database may stay there after going back" % n
                     for n, d in s["dumps"].items() if "list" not in d]
        last = [r for r in self.runs(service) if r.get("kind", "update") == "update" and r["phase"] != "aborted"][-1:]
        warnings += ["since going back on %s: %s" % (r["id"], x) for r in last if r["phase"] == "rolled back" for x in r.get("inexact", [])]
        drills = [r for r in self.runs(service) if r.get("kind") == "drill"]
        return {"service": service, "old": old, "new": new, "with": s["with"], "mounts": mounts, "dumps": sorted(s["dumps"]),
                "containers": {n: x["Id"] for n, x in group.items()}, "image_id": c["Image"], "warnings": warnings,
                "restart": {n: _policy(x) for n, x in group.items()},
                "last_drill": "%s %s" % (drills[-1]["id"], drills[-1]["phase"]) if drills else "never"}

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
                if self.only is not None and m.get("Name") not in self.only:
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
            if c["State"]["Status"] in ("exited", "created", "dead"):
                continue
            for i in range(5):                               # one that crashes and restarts all the time may slip through a stop
                try:
                    docker("update", "--restart=no", c["Id"])
                    docker("stop", "-t", str(run["stop_wait"]), c["Id"], timeout=run["stop_wait"] + 120)
                    if inspect(c["Id"])[0]["State"]["Status"] in ("exited", "dead"):
                        break
                    why = "it still runs"
                except RuntimeError as e:
                    why = str(e)
                time.sleep(i)
            else:
                raise Broken("%s does not stop: %s" % (c["Name"].lstrip("/"), why))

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

    def _counts(self, service, s):
        out = {}
        for name, c in s["counts"].items():
            where, cmd = (service, c) if isinstance(c, str) else (c["in"], c["run"])
            r = sh(["docker", "exec", self.p.container(where)["Id"], "sh", "-c", cmd], timeout=300)
            last = r.stdout.split()[-1:]
            if r.returncode or not last or not re.fullmatch(r"\d+", last[0]):
                raise Broken("count %s gives no number: %s" % (name, tail(r)))
            out[name] = int(last[0])
        return out

    def _fallen(self, run):
        """which counts are lower than before; None when none is"""
        s, before = self.p.settings(run["service"]), run.get("counts") or {}
        now = self._counts(run["service"], s) if before else {}
        less = ["%s %d -> %d" % (n, v, now[n]) for n, v in before.items() if n in now and now[n] * 100 < v * (100 - s["count_drop"])]
        return "less data than before: %s" % ", ".join(less) if less else None

    def _up_and_check(self, run):
        """start what the compose file says now and check it; None when it is well, or the reason"""
        s, service = self.p.settings(run["service"]), run["service"]
        r = self.p.compose("--profile", "*", "up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate",
                           "--wait", "--wait-timeout", str(s["health_wait"]), service, timeout=s["health_wait"] + 300)
        if r.returncode:
            return "did not start: %s" % tail(r)
        return self._check(run)

    def _check(self, run):
        """is what runs now well? Starts and changes nothing; None, or the reason"""
        s, service = self.p.settings(run["service"]), run["service"]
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
                r = sh(where + [cmd], timeout=s["check_timeout"])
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
            run.setdefault("dump_sha256", {})[os.path.basename(path)] = worker._sha(path)
            if label == "before" and "list" in d:
                run.setdefault("lists", {})[name] = self._list(name, d)
        self._save(run)

    @staticmethod
    def _list(name, d):
        r = sh(["sh", "-c", d["list"]])
        if r.returncode:
            raise Broken("listing what is in %s failed: %s" % (name, tail(r)))
        return sorted(r.stdout.split("\n"))

    def _load_dumps(self, run, label):
        for name, d in self.p.settings(run["service"])["dumps"].items():
            path = os.path.join(run["folder"], "%s.%s.dump" % (name, label))
            want = run.get("dump_sha256", {}).get(os.path.basename(path))
            if want and worker._sha(path) != want:
                raise Broken("dump %s is damaged; the database was not touched" % os.path.basename(path))
            with open(path, "rb") as fh:
                self._shell(d["load"], "loading dump " + name, stdin=fh)
            if label == "before" and name in run.get("lists", {}):
                was, now = set(run["lists"][name]), set(self._list(name, d))
                if was != now:
                    self._save(run, inexact=run.get("inexact", []) + ["database %s is NOT exactly as before: %s" % (
                        name, ", ".join(["left behind: " + x for x in sorted(now - was)] + ["missing: " + x for x in sorted(was - now)]))])

    @staticmethod
    def _shell(cmd, what, **kw):
        kw.setdefault("stdout", subprocess.DEVNULL)
        kw.setdefault("stdin", subprocess.DEVNULL)
        r = subprocess.run(["sh", "-c", cmd], stderr=subprocess.PIPE, pass_fds=project.held, **kw)
        if r.returncode:
            raise Broken("%s failed (exit code %d): %s" % (what, r.returncode, r.stderr.decode(errors="replace").strip()[-300:]))

    # ------------------------------------------------------------ update
    def update(self, service, to=None, trial=None, security=False, again=False):
        """trial: try it on a copy first (None: as the settings say). security: a security fix, do not wait for its age.
        again: also a version that failed here before. A run that was cut off is finished first, instead of a new update."""
        def go():
            last = self.runs(service)[-1:]
            if last and last[0]["phase"] in OPEN and last[0]["phase"] != "needs you":
                r = self._resume(service)
                r.reason = "an earlier run was cut off and is dealt with first, no new update this time: %s" % r.reason
                return r
            target, first = to or self.p.service(service)["image"], None      # the compose file changes on the way
            for ref in self._stops(service, target):             # one update after the other, each with its own copy, check and way back
                r = self._update(service, ref, trial=trial, security=security, again=again)
                first = first or r.old
                if r.status not in ("updated", "nothing to do"):     # it stays on the last version that was well
                    r.reason = "on the way to %s, %s: %s" % (target, ref, r.reason)
                    return r
            r = self._update(service, target if first else to, trial=trial, security=security, again=again)
            if r.status == "updated":
                r.old = first or r.old
            return r
        return self._locked(service, go)

    def _stops(self, service, target):
        """the images to go by when several majors lie between the present version and the new one (setting `tags`)"""
        s = self.p.settings(service)
        if not s["tags"] or s["local_image"]:
            return []
        repo, tag, _ = split_ref(target)
        old = split_ref(self.p.container(service)["Config"]["Image"])[1]
        a, b = numbers(old), numbers(tag)
        if not a or not b or b[0] - a[0] < 2:
            return []
        r = sh(["sh", "-c", s["tags"]])
        if r.returncode or not r.stdout.split():
            raise Refused("`tags` names no versions, so the ones between %s and %s are not known: %s" % (old, tag, tail(r)))
        return ["%s:%s" % (repo, t) for t in stops(old, tag, r.stdout.split(), s["withdrawn"])]

    def _locked(self, service, what):
        try:
            with self.lock():
                return what()
        except Refused as e:
            return Result("refused", service, reason=str(e))

    @staticmethod
    def _own_name(repo, image_id):
        """The name an image built here keeps: a tag like `latest` moves with the next build, and an image without a tag is what
        `docker image prune` removes, the way back with it."""
        return "%s:ownersupdate-%s" % (repo, image_id.split(":")[-1][:20])

    def _built_here(self, plan):
        """give both images of a `local_image` service their own names; -> (name of the new one, its id)"""
        docker("tag", plan["image_id"], plan["old"])
        r = sh(["docker", "image", "inspect", "--format", "{{.Id}}", plan["new"]])
        if r.returncode:
            raise Refused("%s is not on this machine; build it first" % plan["new"])
        new_id = r.stdout.strip()
        new = self._own_name(split_ref(plan["new"])[0], new_id)
        docker("tag", new_id, new)
        return new, new_id

    @staticmethod
    def _there(ref):
        """an image built here is never pulled: on a registry somebody else could own that name"""
        if sh(["docker", "image", "inspect", ref]).returncode:
            raise Refused("the image %s was built here and is not on this machine any more" % ref)

    def _fetch(self, plan, s, drill=False):
        """the new image, on this machine; -> (its lasting name, its id)"""
        if s["local_image"]:
            return self._built_here(plan)
        if not drill:
            self._image_room(plan["new"], s["reserve_gb"], plan["image_id"])
        return self._pull(plan["new"])

    def _image_room(self, ref, reserve_gb, image_id):
        """Room for the new image, before it is pulled. Its size is guessed from the present one: asking the registry would
        count as a pull each time, and Docker Hub allows few of them."""
        if split_ref(ref)[2] and sh(["docker", "image", "inspect", ref]).returncode == 0:
            return
        want = 2 * inspect(image_id)[0]["Size"]              # packed and unpacked lie side by side for a while
        free = shutil.disk_usage(copies.docker_root()).free
        if free < want + reserve_gb * 1e9:
            raise Refused("not enough room to pull %s: %.1f GB free, %.1f GB needed (twice the present image, and %s GB reserve)" % (
                ref, free / 1e9, want / 1e9 + reserve_gb, reserve_gb))

    def _young(self, plan, new, s):
        """why this release has to wait, or None"""
        kind = step(split_ref(plan["old"])[1], split_ref(new)[1])
        days = s[kind + "_wait_days"] if kind else 0
        if not days:
            return None
        born = _born(inspect(new)[0].get("Created")) or self._first_seen(plan["service"], new)
        age = (time.time() - born) / 86400
        if age >= days:
            return None
        if s["security"]:
            r = sh(["sh", "-c", s["security"]], env=dict(os.environ, OWNERSUPDATE_OLD=plan["old"], OWNERSUPDATE_NEW=new))
            self.log("%s: security fix: %s" % (plan["service"], "no" if r.returncode else "yes, not waiting"))
            if not r.returncode:
                return None
        return "%s is %.1f days old; a new %s waits until it is %d days old (`--security` for a security fix)" % (
            new.split("@")[0], max(age, 0), kind, days)

    def _failed_before(self, service, new, s):
        """why this very image is not tried again by itself, or None; changed settings are a reason to try again"""
        for r in reversed(self.runs(service)):
            if r["new"] == new and r["phase"] in ("rolled back", "failed") and not r.get("tool_error") and r.get("kind") != "drill" and r.get("settings") == s:
                return "%s failed here on %s (%s); waiting for a newer one, or say `--again`" % (
                    new.split("@")[0], r["id"], r.get("reason", "")[:200])
        return None

    def _first_seen(self, service, ref):
        os.makedirs(os.path.join(self.state, self.p.name), mode=0o700, exist_ok=True)
        path = os.path.join(self.state, self.p.name, service + ".seen.json")
        seen, digest = worker._load(path) or {}, split_ref(ref)[2]
        if digest not in seen:
            worker._write(path, {digest: time.time()})       # only the newest one matters
            return time.time()
        return seen[digest]

    def _pull(self, ref):
        """-> (reference with digest, image id)"""
        if split_ref(ref)[2] and sh(["docker", "image", "inspect", ref]).returncode == 0:
            return ref, inspect(ref)[0]["Id"]
        r = sh(["docker", "pull", "-q", ref], timeout=3600)
        if r.returncode:
            raise Refused("cannot pull %s: %s" % (ref, tail(r)))
        repo, tag, digest = split_ref(ref)
        img = inspect(ref)[0]
        digest = digest or next((d.split("@")[1] for d in img.get("RepoDigests") or [] if full(d.split("@")[0]) == full(repo)), None)
        if not digest:
            raise Refused("%s has no digest" % ref)
        return "%s%s@%s" % (repo, ":" + tag if tag else "", digest), img["Id"]

    def _new_run(self, plan, s, **more):
        try:
            neighbours, counts = self._snapshot(s["neighbours"]), self._counts(plan["service"], s)
        except (RuntimeError, Broken) as e:
            raise Refused(str(e)) from e
        ident = _now()
        while os.path.exists(os.path.join(self._home(plan["service"]), ident)):
            time.sleep(0.2)                                  # a trial that took less than a second
            ident = _now()
        if (plan["mounts"] or plan["dumps"]) and sh(["docker", "image", "inspect", HELPER]).returncode:
            self._pull(HELPER)
        return dict(plan, folder=os.path.join(self._home(plan["service"]), ident), id=ident, neighbours=neighbours, counts=counts,
                    stop_wait=s["stop_wait"], health_wait=s["health_wait"], attempts=[], side="new", dump_side="new",
                    project=self.p.name, files=self.p.files, settings=s, **more)

    def _update(self, service, to, trial=None, security=False, drill=False, again=False):
        s = self.p.settings(service)
        try:
            plan = self._plan(service, to, drill)
            new, new_id = self._fetch(plan, s, drill)
            if new_id == plan["image_id"] and not drill:
                return Result("nothing to do", service, plan["old"], new, warnings=plan["warnings"])
            why = None if drill or again else self._failed_before(service, new, s)
            why = why or (None if drill or security or s["local_image"] else self._young(plan, new, s))
        except (RuntimeError, OSError) as e:
            raise Refused(str(e)) from e
        if why:
            return Result("waiting", service, plan["old"], new, why, warnings=plan["warnings"])
        trial = s["trial"] if trial is None else trial
        if trial:
            try:
                r = self._trial(dict(plan, new=new), s)
            except Refused as e:
                if trial != "auto":
                    raise
                plan["warnings"].append("not tried on a copy first: %s" % e)
            else:
                if r.status != "passed":
                    r.reason = ("the trial on a copy: %s. (Does it fail only because the copy is cut off from everything? Name what it "
                                "needs in `trial_with`, or set `trial: false`.)" % r.reason)
                    return r
                plan = dict(self.plan(service, to), new=new)     # the service was stopped for the copy: look again
        run = self._new_run(dict(plan, new=new), s, kind="update")
        folder, stop = run["folder"], bool(run["mounts"] or run["dumps"])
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
            bad = self._up_and_check(run) or self._fallen(run)
        except (Broken, RuntimeError, Refused, OSError) as e:
            bad = str(e)
        if drill:                                            # also when the new version failed by itself
            copies.plant(run["mounts"])
            self.marked = {m["source"] for m in run["mounts"]}
            bad = bad or DRILL
        if not bad:
            self._save(run, phase="ok")
            return self._result(run, "updated")
        self._save(run, phase="rolling back", reason=bad)
        return self._roll_back(run)

    # ------------------------------------------------------------ trial and drill, on a copy
    def trial(self, service, to=None):
        """Would this update work? Tried on an isolated copy; the service itself is only stopped while its data is copied."""
        def go():
            s = self.p.settings(service)
            try:
                plan = self._plan(service, to)
                new, new_id = self._fetch(plan, s)
            except (RuntimeError, OSError) as e:
                raise Refused(str(e)) from e
            if new_id == plan["image_id"]:
                return Result("nothing to do", service, plan["old"], new)
            return self._trial(dict(plan, new=new), s)
        return self._locked(service, go)

    def _trial(self, plan, s):
        return self._on_copy(self._new_run(plan, s, kind="trial"), s, copies.trial, 1, 1)

    def drill(self, service, to=None, copy=None):
        """Does the way back work? On an isolated copy: the old version with its data, an update that fails on purpose, and the
        old version with its data again. copy: the id of a run whose kept copy is used, or "last"; then nothing is stopped."""
        def go():
            s = self.p.settings(service)
            try:
                plan = self._plan(service, to, drill=True)
                kept = self._kept(service, copy) if copy else None
                if kept:
                    plan.update({k: kept[k] for k in ("old", "with", "mounts")}, new=plan["new"] if to else kept["old"])
                    if s["local_image"]:
                        self._there(plan["old"])
                    else:
                        self._pull(plan["old"])
                plan["new"] = self._fetch(plan, s, drill=not to)[0]
            except (RuntimeError, OSError) as e:
                raise Refused(str(e)) from e
            run = self._new_run(plan, s, kind="drill")
            if kept:
                run.update(copy=kept["id"], counts=kept.get("counts") or {})
            return self._on_copy(run, s, copies.drill, 2 if kept else 3, 2, kept and kept["folder"])
        return self._locked(service, go)

    def _kept(self, service, copy):
        full_ones = [r for r in self.runs(service) if os.path.exists(os.path.join(r["folder"], "before.json"))
                     and copy in ("last", r["id"])]
        if not full_ones:
            raise Refused("%s has no kept copy%s; see `ownersupdate list %s`" % (service, "" if copy == "last" else " " + copy, service))
        return full_ones[-1]

    def _on_copy(self, run, s, work, n_copies, n_raw, source=None):
        """copy the data (the service is stopped for that and started again), then do `work` on the copy and remove it"""
        copies.refuse(self.p, run)
        copies.sweep(run)
        os.makedirs(run["folder"], mode=0o700)
        try:
            if run["mounts"]:
                self._room(run, s, n_copies, n_raw)
        except (Refused, Broken) as e:
            shutil.rmtree(run["folder"])
            raise Refused(str(e)) from e
        if run["mounts"] and not source:
            self._save(run, phase="stopping")
            try:
                self._stopped(run)
                self._helper(run, "backup", "before")
            except (Broken, RuntimeError, Refused, OSError) as e:
                return self._result(run, *self._abort(run, "nothing was changed: %s" % e))
            try:
                self._start(run, run["with"] + [run["service"]])
            except (Broken, RuntimeError, Refused) as e:
                self._save(run, phase="needs you", reason="after copying its data the service does not start again: %s" % e)
                return self._result(run, "needs you", run["reason"])
        self._save(run, phase="trying")
        try:
            bad, note = work(self, run, source or run["folder"]), ""
        except (Broken, RuntimeError, Refused, OSError) as e:
            bad = str(e)
            run["tool_error"] = not isinstance(e, Broken)    # says nothing about the version
        finally:
            note = self._drop_copy(run)
        if note:
            return self._result(run, "needs you", "the service runs as before, but its copy could not be removed: %s; `continue` "
                                "tries again" % note)
        self._save(run, phase="failed" if bad else "passed", reason=bad or "")
        return self._result(run, run["phase"], run["reason"])

    def _drop_copy(self, run):
        """remove the copy of the service and of its data; what is in the way, or None"""
        try:
            copies.sweep(run)
            if os.path.isdir(os.path.join(run["folder"], "copy")):
                shutil.rmtree(os.path.join(run["folder"], "copy"))
            self._drop_before(run)
        except (RuntimeError, OSError) as e:
            return str(e)
        return None

    @staticmethod
    def _drop_before(run):
        for n in os.listdir(run["folder"]):                  # copies of data that was never touched
            if n.startswith("before.") or ".before.dump" in n:
                os.remove(os.path.join(run["folder"], n))

    # ------------------------------------------------------------ room, and stopping before anything changed
    def _room(self, run, s, n_copies=2, n_raw=0):
        """space for the copy before, the copy of the failed state and the unpacked data, next to a reserve; for a trial or a
        drill: n_copies packed copies and n_raw unpacked ones among Docker's volumes"""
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
        packed, reserve = n_copies * ratio * m["bytes"], s["reserve_gb"] * 1e9
        if n_raw:
            root, raw = copies.docker_root(), n_raw * m["bytes"]
            same = os.stat(root).st_dev == os.stat(run["folder"]).st_dev
            need = [("the backups", m["free_backup"], packed + reserve + (raw if same else 0)),
                    ("Docker's volumes", shutil.disk_usage(root).free, raw + reserve)]
        else:
            need = [("the backups", m["free_backup"], packed + reserve + (m["bytes"] if m["same_disk"] else 0)),
                    ("the data", m["free_data"], m["bytes"] + reserve)]
        for what, free, want in need:
            if free < want:
                raise Refused("not enough room on the disk of %s: %.1f GB free, %.1f GB needed" % (what, free / 1e9, want / 1e9))

    def _abort(self, run, reason):
        """the new version never ran: start everything as it was"""
        try:
            self._start(run, run["with"] + [run["service"]])
        except (Broken, RuntimeError, Refused) as e:
            # the phase stays: `continue` starts it again and never puts the copy back, which is older by then
            self._save(run, reason="%s; but the service does not start again: %s. Remove the cause, then `continue`" % (reason, e))
            return "needs you", run["reason"]
        self._drop_before(run)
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
            self._save(run, stopped=True)
            if run["mounts"]:
                self._put_data(run, side)
            if run["dumps"]:
                self._put_dumps(run, side)
            self._save(run, stopped=False)
            self._start(run, run["with"])
        if self.p.settings(run["service"])["local_image"]:
            self._there(ref)
        elif sh(["docker", "image", "inspect", ref]).returncode:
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
        if run.get("inexact"):
            return self._result(run, "needs you", "the old version runs again, but %s. Put that right by hand; there is nothing "
                                "to `continue` (%s)" % ("; ".join(run["inexact"]), why))
        return self._result(run, "rolled back", why)

    @staticmethod
    def _result(run, status, reason=""):
        return Result(status, run["service"], run["old"], run["new"], reason, run["folder"], run.get("warnings", []))

    # ------------------------------------------------------------ after an interruption, or by hand
    def _open_run(self, service):
        self._local()
        runs = self.runs(service)
        if not runs or runs[-1]["phase"] not in OPEN:
            raise Refused("%s has no unfinished run" % service)
        return runs[-1]

    def resume(self, service):
        """`continue`: finish a run that was cut off, when nothing can be lost by it"""
        try:
            with self.lock(wait=86400):
                return self._resume(service)
        except Refused as e:
            return Result("refused", service, reason=str(e))

    def resume_all(self):
        """every service with an unfinished run, for a job at start-up; one that already waits for a person is only named"""
        out = []
        for name in sorted(self.p.config["services"]):
            last = self.runs(name)[-1:]
            if last and last[0]["phase"] == "needs you":
                out.append(self._result(last[0], "needs you", last[0].get("reason", "")))
            elif last and last[0]["phase"] in OPEN:
                out.append(self.resume(name))
        return out

    def _resume(self, service):
        run = self._open_run(service)
        try:
            self._wait_helper(run)
            if run.get("kind") in ("trial", "drill"):
                note = self._drop_copy(run)
                if note:
                    return self._result(run, "needs you", "the copy could not be removed: %s" % note)
                return self._result(run, *self._abort(run, "the %s was cut off, nothing was changed" % run["kind"]))
            if run["phase"] == "stopping":
                return self._result(run, *self._abort(run, "cut off before the switch, nothing was changed"))
            if run["phase"] == "switching":
                return self._resume_switch(run)
            to_move = run["mounts"] and run["side"] != "old" or run["dumps"] and run["dump_side"] != "old"
            names = [service] + (run["with"] if run["mounts"] else [])
            if to_move and (not run.get("stopped") or any(
                    c["State"]["Status"] not in ("exited", "created", "dead") for n in names for c in self.p.containers(n))):
                return self._choose(run, "it was cut off before going back had begun, or something was started since")
            return self._roll_back(run)
        except (Broken, RuntimeError, Refused, OSError) as e:
            return self._result(run, "needs you", "%s. Remove the cause, then `continue`" % e)

    def _choose(self, run, why):
        """People may have used the new version since, so its data is never put away without a person"""
        return self._result(run, "needs you", "%s; the new version may have taken in new data. Nothing was changed now. `keep` it, or go "
                            "`back` (what it wrote is then only in the saved copy)" % why)

    def _resume_switch(self, run):
        """Cut off between the start of the new version and the end of its checks: it is well and stays, or it never ran, or a
        person decides."""
        service = run["service"]
        if run["mounts"] and run["side"] != "new" or run["dumps"] and run["dump_side"] != "new" or any(
                not a["done"] for a in run["attempts"]):
            return self._choose(run, "`keep` was cut off while the data was put in place")
        found, first = self.p.containers(service), run["containers"][service]
        others = [c for c in found if c["Id"] != first]
        if found and not run.get("kept") and all(c["State"]["StartedAt"].startswith("0001") for c in others):     # nothing new ever ran
            self.p.set_image(service, run["old"])
            for c in others:
                docker("rm", c["Id"])
            if len(found) > len(others):
                return self._result(run, *self._abort(run, "cut off before the new version ran, nothing was changed"))
            self._start(run, run["with"])
            bad = self._up_and_check(run)
            if bad:
                return self._result(run, "needs you", "cut off before the new version ran; the old one is started again, but: %s" % bad)
            self._drop_before(run)
            self._save(run, phase="aborted", reason="cut off before the new version ran, nothing was changed")
            return self._result(run, "aborted", run["reason"])
        try:
            bad = "it has %d containers" % len(found) if len(found) != 1 else self._settled(run) or self._check(run) or self._fallen(run)
        except (Broken, RuntimeError, Refused, OSError) as e:
            bad = str(e)
        if bad:
            return self._choose(run, "the new version was started before the cut and is not well: %s" % bad)
        self._save(run, phase="ok")
        return self._result(run, "updated", "it was cut off during the checks; the new version is well and keeps its data")

    def _settled(self, run):
        """wait until the new version, already started, says whether it is healthy"""
        end = time.monotonic() + run["health_wait"]
        while True:
            c = self.p.container(run["service"])
            health = (c["State"].get("Health") or {}).get("Status", "healthy")
            if c["Image"] != inspect(run["new"])[0]["Id"]:
                return "another image runs than the one of this update"
            if c["State"]["Status"] == "running" and health == "healthy":
                return None
            if c["State"]["Status"] in ("exited", "dead", "created") or time.monotonic() > end:
                return "%s, %s" % (c["State"]["Status"], health)
            time.sleep(1)

    def keep(self, service):
        """the new version, with the data it had"""
        try:
            with self.lock(wait=300):
                run = self._open_run(service)
                if run["phase"] == "stopping" or run.get("kind") in ("trial", "drill"):
                    raise Refused("the new version of %s never ran; use `continue`" % service)
                self._save(run, phase="switching", kept=True)          # from here on nothing goes back by itself
                try:
                    bad = self._switch(run, "new")
                except (Broken, RuntimeError, Refused, OSError) as e:
                    bad = str(e)
                if bad:
                    self._save(run, reason="the new version is not well: %s" % bad)
                    return self._result(run, "needs you", run["reason"])
                self._save(run, phase="ok")
                return self._result(run, "updated", "kept by hand")
        except Refused as e:
            return Result("refused", service, reason=str(e))

    def back(self, service):
        """version and data as before the last update, also after one that went well"""
        try:
            seen = [r["id"] for r in self.runs(service)]
            with self.lock(wait=300):
                self._local()
                if seen != [r["id"] for r in self.runs(service)]:
                    raise Refused("another run of %s came first; look at `list`, then say it again" % service)
                runs = [r for r in self.runs(service) if r["phase"] != "aborted" and (
                    r["phase"] in OPEN or r.get("kind", "update") == "update")]
                if runs and runs[-1].get("kind", "update") != "update":
                    raise Refused("a %s of %s was cut off; use `continue` first" % (runs[-1]["kind"], service))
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

    def _untag(self, service):
        """names given to images built here go with the last run that needs them; Docker keeps an image that is in use"""
        need = {self.p.service(service)["image"]}
        for path in glob.glob(os.path.join(glob.escape(self.state), "*", "*", "*", "run.json")):   # of every project
            r = worker._load(path) or {}
            need |= {r.get("old"), r.get("new")}
        repo = split_ref(self.p.service(service)["image"])[0]
        for ref in docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}", repo).split():
            if split_ref(ref)[1].startswith("ownersupdate-") and ref not in need:
                sh(["docker", "image", "rm", "--no-prune", ref])

    def forget(self, service, keep):
        """delete the folders of finished runs, except the newest `keep` that hold a copy"""
        with self.lock():
            runs = [r for r in self.runs(service) if r["phase"] not in OPEN]
            full_ones = [r for r in runs if r["phase"] != "aborted" and r.get("kind", "update") == "update"]
            gone = [r for r in runs if r not in full_ones[len(full_ones) - keep:]] if keep else runs
            failed = [r for r in gone if r["phase"] == "failed" and r["kind"] == "trial"][-1:]
            gone = [r for r in gone if not keep or r not in failed]        # so that it is not tried again every night
            for r in gone:
                shutil.rmtree(r["folder"])
            self._untag(service)
            return [r["folder"] for r in gone]
