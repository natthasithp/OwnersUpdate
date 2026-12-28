"""Update one service, check it, and put version and data back when the check fails.

Each run has a folder with run.json, which is written before every step:
  stopping      the service is stopped and its data copied; version and data are still the old ones
  preparing     only with `migrate` or a conversion: the new version's tools work on the data; nobody can use it yet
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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field

from . import convert, copies, project, worker
from .copies import DRILL
from .project import (DEFAULTS, NEVER, Refused, builds, candidates, docker, full, inspect, numbers, policy_refusal, running, sh, skipped, split_ref,
                      step, stops, tag_like, tail, too_early)

HELPER = os.environ.get("OWNERSUPDATE_HELPER") or (
    "python:3-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd")
OPEN = ("stopping", "trying", "preparing", "switching", "rolling back", "needs you")
EXIT = {"updated": 0, "nothing to do": 0, "aborted": 1, "rolled back": 1, "refused": 2, "needs you": 3,
        "waiting": 0, "passed": 0, "failed": 1}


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


def _fresh(container):
    """started less than a minute ago and not meant to be started again: maybe a job that ends soon"""
    st = container["State"]
    age = time.time() - (_born(st.get("StartedAt")) or 0)
    return st["Status"] == "running" and age < 60 and _policy(container).split(":")[0] in ("no", "on-failure")


def _overlap(a, b):
    return (a + os.sep).startswith(b + os.sep) or (b + os.sep).startswith(a + os.sep)


def _born(created):
    """when an image was built, in seconds, or None when it does not say (some builds leave the date out or write 1970 or 1980)"""
    try:
        t = datetime.datetime.fromisoformat(re.sub(r"\.\d+", "", created or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.timestamp() if t.year >= 2000 and t.tzinfo else None


def _same(run):
    """the services of a run that change version together"""
    return [run["service"]] + run.get("together", [])


def _image(run, name, side):
    """the image of one service of a run, "old" or "new": those of `together` may have one of their own"""
    return ((run.get("others") or {}).get(name) or run)[side]


def _now():
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


class Updater:
    only = None              # in a copy: the volumes that hold data; the others are empty stand-ins
    marked = None            # in a drill: the volumes the failed version left something in
    refs = {}                # in a copy: the new images of services in `together` that have another one, as found outside
    peek = False             # only looking (`plan`): not even a date is written down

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
        """What an update would do now: which version it takes ("next", or None), and what waits and why ("waiting"). Changes nothing
        and pulls nothing. Raises Refused with the reason when it would not start."""
        self.peek = True
        try:
            if not to and self.p.settings(service)["follow"]:
                r = self._follow(service, None, False, False)
            else:
                way = self._stops(service, to or self.p.service(service)["image"])
                r = self._would(service, way[0] if way else to)
            going = r.status == "would update"
            return dict(self._plan(service, r.new if going else to), next=r.new if going else None,
                        waiting=r.reason if r.status == "waiting" or going else "", status=r.status)
        except (RuntimeError, OSError) as e:
            raise Refused(str(e)) from e
        finally:
            self.peek = False

    def _would(self, service, to, follow=False):
        """what _update() would do with this version, as far as that can be known without pulling it"""
        s, plan = self.p.settings(service), self._plan(service, to)
        new = plan["new"]
        repo, tag, digest = split_ref(new)
        if s["local_image"]:
            r = sh(["docker", "image", "inspect", "--format", "{{.Id}}", new])
            same = r.stdout.strip() == plan["image_id"]
            return Result("nothing to do" if same else "would update", service, plan["old"], new)
        about = {} if digest else self._registry(new)
        digest = digest or about.get("digest")
        same = [(plan["image_id"], repo, digest)] + [(x["old"], split_ref(x["new"])[0], split_ref(x["new"])[2] or self._registry(x["new"]).get(
            "digest")) for x in plan["others"].values() if digest in self._digests(plan["image_id"], repo)]
        if all(d in self._digests(image, r) for image, r, d in same):
            return Result("nothing to do", service, plan["old"], new)
        why = digest and self._failed_before(service, "%s%s@%s" % (repo, ":" + tag if tag else "", digest), s, others=plan["others"])
        why = why or self._too_young(plan, s, follow)
        if why:
            return Result("waiting", service, plan["old"], new, why)
        known = about or not any(s[k + "_wait_days"] for k in ("major", "minor", "patch"))
        return Result("would update", service, plan["old"], new, "" if known else "the registry does not say how old it is; that is "
                      "looked at after the download, and it may have to wait")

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
        digest = digest or next(iter(self._digests(c["Image"], repo)), None)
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
        why = None if drill or s["local_image"] or self._asks(s) and not (numbers(tag) and numbers(ntag)) else policy_refusal(s, tag, ntag)
        if why:
            raise Refused(why)
        together, jobs, others = self._together(s, c, repo, tag, new, drill, bool(to))
        group = {service: c}
        for w in together:
            group[w] = self.p.container(w)
            self._well(group[w], w)
        for w in s["with"]:
            group[w] = self.p.container(w)
            self._well(group[w], w)
        drift = ["%s: %s" % (n, d) for n, x in group.items() for d in self.p.drift(n, x)]
        if drift:
            raise Refused("the compose file was changed and not applied yet (%s); run `docker compose up` first"
                          % ", ".join(drift[:6]))
        both = {"old": old, "new": new, "others": others}
        for side in ("new", "old"):                          # both ways must be open before anything stops
            self.p.set_images({n: _image(both, n, side) for n in [service] + together + jobs}, write=False)
        r = sh(["docker", "image", "inspect", "--format", "{{.Id}}", old])
        if not s["local_image"] and (r.returncode or r.stdout.strip() != c["Image"]):
            raise Refused("the way back is not open: the old image %s is not on this machine under that name; pull it first" % old)
        for n in set(others) & set(together):
            r = sh(["docker", "image", "inspect", "--format", "{{.Id}}", others[n]["old"]])
            if r.returncode or r.stdout.strip() != group[n]["Image"]:
                raise Refused("the way back is not open: the old image %s is not on this machine under that name; pull it first" % others[n]["old"])
        gone = [f for n in group for f in self.p.missing_files(n)]
        if gone:
            raise Refused("the way back is not open: %s is not there any more, so the old version could not be started again"
                          % ", ".join(gone[:3]))
        for d in s["dumps"].values():
            if "in" in d:
                self._well(self._box(d), d["in"] if isinstance(d["in"], str) else "%(service)s of %(project)s" % d["in"])
        for n in s["caches"]:
            x = self.p.container(n)
            self._well(x, n)
            kept = [m["Destination"] for m in x["Mounts"] if m.get("RW") and (m["Type"] == "bind" or m["Type"] == "volume" and not re.fullmatch(
                "[0-9a-f]{64}", m["Name"]))]
            if kept:
                raise Refused("%s is in `caches` but keeps %s; that would not start empty" % (n, ", ".join(kept)))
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
        return {"service": service, "old": old, "new": new, "with": s["with"], "together": together, "jobs": jobs, "others": others, "caches": s["caches"],
                "mounts": mounts, "dumps": sorted(s["dumps"]),
                "containers": {n: x["Id"] for n, x in group.items()}, "image_id": c["Image"], "warnings": warnings,
                "restart": {n: _policy(x) for n, x in group.items()},
                "last_drill": "%s %s" % (drills[-1]["id"], drills[-1]["phase"]) if drills else "never"}

    @staticmethod
    def _asks(s):
        """the command that prints the version of an image, or None: then the tag says it"""
        return s["version"] or (convert.recipe(s["convert"]).get("version") if s["convert"] else None)

    def _version(self, s, image_id, tag):
        """the version of an image as numbers with dots, from the image itself when the settings say how, or else its tag"""
        cmd = self._asks(s)
        if not cmd:
            return tag
        r = sh(["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", image_id, "-c", cmd], timeout=300)
        found = re.search(r"\d+(\.\d+)*", r.stdout)
        if r.returncode or not found:
            raise Refused("`version` prints no version for %s: %s" % (tag or image_id, tail(r)))
        return found.group()

    def _together(self, s, c, repo, tag, new, drill, asked):
        """the services of `together` that run; those that ran once and ended well, of which only the image line changes; and those of
        both that have another image than this service: name -> its old and its new one"""
        live, jobs, others = [], [], {}
        for n in s["together"]:
            found, end = self.p.containers(n), time.monotonic() + 60
            while self.only is None and any(_fresh(x) for x in found) and time.monotonic() < end:      # a job that may still be at work
                time.sleep(1)
                found = self.p.containers(n)
            job = not found or all(x["State"]["Status"] in ("created", "exited") and not x["State"]["ExitCode"] for x in found)
            x = None if job else self.p.container(n)
            (jobs if job else live).append(n)
            theirs, ttag, digest = split_ref(x["Config"]["Image"] if x else self.p.service(n).get("image") or "")
            if full(theirs) == full(repo) and full(split_ref(self.p.service(n).get("image") or "")[0]) == full(repo):
                if x and x["Image"] != c["Image"]:
                    raise Refused("%s is in `together` but runs another version" % n)
                continue
            if s["local_image"]:
                raise Refused("%s is in `together` but has another image; with `local_image` all of them must run the same one" % n)
            if not theirs or full(split_ref(self.p.service(n).get("image") or "")[0]) != full(theirs):
                raise Refused("%s runs another image than the compose file names" % n)
            if not numbers(tag) or numbers(ttag) != numbers(tag):
                raise Refused("%s is in `together` with another image, so both tags must name the same version, not %s and %s" % (n, ttag, tag))
            if x:
                digests = self._digests(x["Image"], theirs)
                if not (digest or digests):
                    raise Refused("the running image of %s has no digest, so it could not be fetched again" % n)
                digest = digest or digests[0]
            old = "%s:%s%s" % (theirs, ttag, "@" + digest if digest else "")
            ntag = split_ref(new)[1]
            like = tag_like(ttag, tag, ntag) if ntag else None
            if not like and not drill:
                raise Refused("%s is in `together` with another image; which of its tags belongs to %s cannot be told from %s" % (n, new, ttag))
            line = self.p.service(n)["image"]                # the compose file may already name it, with its digest
            theirs_new = line if not asked and split_ref(line)[1] == like else "%s:%s" % (theirs, like)
            others[n] = {"old": old, "new": self.refs.get(n) or (old if drill and ntag == tag else theirs_new)}
        return live, jobs, others

    @staticmethod
    def _digests(image_id, repo):
        return [d.split("@")[1] for d in inspect(image_id)[0].get("RepoDigests") or [] if full(d.split("@")[0]) == full(repo)]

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
        if run.get("prepare"):
            sh(["docker", "rm", "-f", "-v", self._once_name(run)])
            copies.sweep(run, "ou-stage")
        for names in (_same(run), run["with"]):              # what uses a database stops before it; the rest side by side
            found = [c for name in names for c in self.p.containers(name) if c["State"]["Status"] not in ("exited", "created", "dead")]
            with ThreadPoolExecutor(max_workers=8) as pool:
                for problem in pool.map(lambda c: self._stop(c, run["stop_wait"]), found):
                    if problem:
                        raise Broken(problem)

    def _empty_caches(self, run):
        """what one version cached can break the other one, also on the way back"""
        if run.get("caches"):
            r = self.p.compose("--progress", "quiet", "--profile", "*", "up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate",
                               "--renew-anon-volumes", "--wait", "--wait-timeout", str(run["health_wait"]), *run["caches"],
                               timeout=run["health_wait"] + 300)
            if r.returncode:
                raise Broken("%s cannot be started empty: %s" % (", ".join(run["caches"]), tail(r)))

    @staticmethod
    def _stop(c, wait):
        """None, or why it does not stop"""
        why = ""
        for i in range(5):                                   # one that crashes and restarts all the time may slip through a stop
            try:
                docker("update", "--restart=no", c["Id"])
                docker("stop", "-t", str(wait), c["Id"], timeout=wait + 120)
                if inspect(c["Id"])[0]["State"]["Status"] in ("exited", "dead"):
                    return None
                why = "it still runs"
            except RuntimeError as e:
                why = str(e)
            time.sleep(i)
        return "%s does not stop: %s" % (c["Name"].lstrip("/"), why)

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
        s = self.p.settings(run["service"])
        r = self.p.compose("--progress", "quiet", "--profile", "*", "up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate",
                           *(["--renew-anon-volumes"] if s["renew_anonymous"] else []),
                           "--wait", "--wait-timeout", str(s["health_wait"]), *_same(run), timeout=s["health_wait"] + 300)
        if r.returncode:
            bad = []                                         # compose does not always say which one
            for n in _same(run):
                try:
                    bad += ["%s (%s)" % (n, x) for x in map(self._unwell, self.p.containers(n)) if x]
                except RuntimeError:
                    pass                                     # gone while we look; what compose says must do
            return "did not start: %s%s" % (", ".join(bad) + ": " if bad else "", tail(r))
        return self._check(run)

    @staticmethod
    def _unwell(c):
        """why this container is not steady, or None"""
        health = (c["State"].get("Health") or {}).get("Status", "healthy")
        if c["State"]["Status"] != "running" or c["RestartCount"] or health != "healthy":
            return "%s, %s, %d restarts" % (c["State"]["Status"], health, c["RestartCount"])
        return None

    def _check(self, run):
        """is what runs now well? Starts and changes nothing; None, or the reason"""
        s, service = self.p.settings(run["service"]), run["service"]
        time.sleep(s["steady"])
        for n in _same(run):
            why = self._unwell(self.p.container(n))
            if why:
                return "%snot steady after the start (%s)" % ("" if n == service else n + ": ", why)
        group = _same(run) + run["with"]
        there = {m.get("Name") or os.path.realpath(m.get("Source") or "") for n in group for m in self.p.container(n)["Mounts"]}
        lost = [m["path"] for m in run["mounts"] if m["source"] not in there]
        if lost:
            return "the data of %s is not attached any more" % ", ".join(lost)
        for x in s["check"] + [{"host": True, "run": x} for x in s["check_host"]]:
            x = {"in": service, "run": x} if isinstance(x, str) else x
            cmd = x["run"]
            if "image" in x:
                r = self._from_outside(service, x["image"], cmd, s["check_timeout"])
            else:
                r = sh((["docker", "exec", self.p.container(x["in"])["Id"]] if "in" in x else []) + ["sh", "-c", cmd], timeout=s["check_timeout"])
            if r.returncode:
                return "check failed: %s (exit code %d) %s" % (cmd, r.returncode, tail(r) if r.stderr or r.stdout else "")
        mine = {self.p.container(n)["Name"].lstrip("/") for n in group + run.get("caches", [])}
        for _ in range(12):
            now = self._snapshot(s["neighbours"])
            down = [n for n, h in run["neighbours"].items() if n not in mine and (
                n not in now or h == "healthy" and now[n] == "unhealthy")]
            waiting = [n for n, h in run["neighbours"].items() if n not in mine and h == "healthy" and now.get(n) == "starting"]
            if down or not waiting:
                break
            time.sleep(10)
        return "other containers went down with it: %s" % ", ".join(sorted(down or waiting)) if down or waiting else None

    def _from_outside(self, service, image, cmd, timeout):
        """a check in a container of its own, on the networks of the service: the same on the real service and on a copy, whose
        network has no other way in. $OWNERSUPDATE_HOST is the name the service answers to there"""
        c, name = self.p.container(service), "ownersupdate-check-%s-%s" % (self.p.name, service)
        mode = c["HostConfig"]["NetworkMode"]
        nets = ["host"] if mode == "host" else sorted((c["NetworkSettings"].get("Networks") or {}))
        if mode == "none" or mode.startswith("container:") or not nets:
            raise Broken("a check with `image` needs a network of %s" % service)
        sh(["docker", "rm", "-f", "-v", name])
        try:
            return sh(["docker", "run", "--rm", "--name", name, "--label", "ownersupdate=1", *["--network=" + n for n in nets],
                       "-e", "OWNERSUPDATE_HOST=" + ("127.0.0.1" if mode == "host" else c["Name"].lstrip("/")),
                       "--entrypoint", "sh", image, "-c", cmd], timeout=timeout)
        finally:
            sh(["docker", "rm", "-f", "-v", name])           # after a timeout it would go on

    # ------------------------------------------------------------ dumps of databases that keep running
    def _dump(self, run, label):
        for name, d in self.p.settings(run["service"])["dumps"].items():
            path = os.path.join(run["folder"], "%s.%s.dump" % (name, label))
            with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
                self._shell(d["save"], "saving dump " + name, d, stdout=out)
                os.fsync(out.fileno())
            if not os.path.getsize(path + ".tmp"):
                raise Broken("dump %s is empty" % name)
            with open(path + ".tmp", "rb") as fh:
                self._shell(d["check"], "checking dump " + name, d, stdin=fh)
            os.replace(path + ".tmp", path)
            run.setdefault("dump_sha256", {})[os.path.basename(path)] = worker._sha(path)
            if label == "before" and "list" in d:
                run.setdefault("lists", {})[name] = self._list(name, d)
        self._save(run)

    def _where(self, d):
        """a dump's commands run on this machine, or in the container of the service named in `in`"""
        return ["docker", "exec", "-i", self._box(d)["Id"]] if "in" in d else []

    def _box(self, d):
        """the container `in` names: of a service of this file, or of another compose project"""
        if isinstance(d["in"], str):
            return self.p.container(d["in"])
        found = inspect(*docker("ps", "-aq", *["--filter=label=com.docker.compose." + x for x in (
            "project=" + d["in"]["project"], "service=" + d["in"]["service"], "oneoff=False")]).split())
        if len(found) != 1:
            raise Refused("service %s of project %s has %d containers; exactly one is supported" % (d["in"]["service"], d["in"]["project"], len(found)))
        return found[0]

    def _list(self, name, d):
        r = sh(self._where(d) + ["sh", "-c", d["list"]], stdin=subprocess.DEVNULL)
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
                self._shell(d["load"], "loading dump " + name, d, stdin=fh)
            if label == "before" and name in run.get("lists", {}):
                was, now = set(run["lists"][name]), set(self._list(name, d))
                if was != now:
                    self._save(run, inexact=run.get("inexact", []) + ["database %s is NOT exactly as before: %s" % (
                        name, ", ".join(["left behind: " + x for x in sorted(now - was)] + ["missing: " + x for x in sorted(was - now)]))])

    def _shell(self, cmd, what, d, **kw):
        kw.setdefault("stdout", subprocess.DEVNULL)
        kw.setdefault("stdin", subprocess.DEVNULL)
        r = subprocess.run(self._where(d) + ["sh", "-c", cmd], stderr=subprocess.PIPE, pass_fds=project.held, **kw)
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
            if not to and self.p.settings(service)["follow"]:
                return self._follow(service, trial, security, again)
            return self._go(service, to, trial=trial, security=security, again=again)
        return self._locked(service, go)

    def _go(self, service, to, **how):
        """to this version, by way of the majors (or minors) in between"""
        target, first = to or self.p.service(service)["image"], None      # the compose file changes on the way
        for ref in self._stops(service, target):             # one update after the other, each with its own copy, check and way back
            r = self._update(service, ref, **how)
            first = first or r.old
            if r.status not in ("updated", "nothing to do"):     # it stays on the last version that was well
                r.reason = "on the way to %s, %s: %s" % (target, ref, r.reason)
                return r
        r = self._update(service, target if first else to, **how)
        if r.status == "updated":
            r.old = first or r.old
        return r

    def _follow(self, service, trial, security, again):
        """The newest version by itself: of the next major when it may be taken, or else of the present one. A major that has to
        wait, or that failed here, does not hold back the fixes for the present one."""
        self._local()
        s, c = self.p.settings(service), self.p.container(service)
        repo, tag, _ = split_ref(c["Config"]["Image"])
        old = self._version(s, c["Image"], tag)
        r = sh(["sh", "-c", s["tags"]])
        if r.returncode or not r.stdout.split():
            raise Refused("`tags` names no versions: %s" % tail(r))
        waits, now, tags = [], numbers(old), r.stdout.split()
        for t in candidates(s, old, tags, tag if numbers(tag) else old):
            t = t if s["local_image"] else self._last_built(service, repo, old, tag, t, tags, s, c)
            same = s["local_image"] and numbers(t) == now
            why = None if again or same else self._major_waits(service, old, t, s, security)
            if s["local_image"] and not (why or same or again):
                why = self._failed_before(service, None, s, t) or (None if security else self._young(
                    {"service": service, "old": c["Config"]["Image"]}, "%s:%s" % (repo, t), s, (old, t), True))
            if why:
                waits.append(why)
                continue
            if same:                                         # built here: the same version is not built again every night
                break
            if self.peek:
                r = self._would(service, "%s:%s" % (repo, t), follow=True)
            else:
                r = self._update(service, "%s:%s" % (repo, t), trial=trial, security=security, again=again, follow=True)
            if r.status != "waiting":
                r.reason = "; ".join([x for x in [r.reason] if x] + ["also: " + w for w in waits])
                if r.status != "nothing to do" or not waits:
                    return r
                break
            waits.append(r.reason)
        here = c["Config"]["Image"]
        return Result("waiting" if waits else "nothing to do", service, here, here, "; ".join(waits))

    def _last_built(self, service, repo, old, now, tag, tags, s, c):
        """Of several builds of one version (2026.12.26-b034a411c) the one built last, as the registry says; `now` when none is newer
        than what runs. When it does not say it for all of them, `tag` stays."""
        same = builds(s, old, tag, tags)
        if len(same) < 2:
            return tag
        dates = {t: _born(inspect(c["Image"])[0].get("Created")) if t == now else
                 _born(self._registry("%s:%s" % (repo, t), service).get("created")) for t in same}
        if None in dates.values():
            self.log("%s: which build of %s is the newest is not known; taking %s" % (service, tag, tag))
            return tag
        return max(same, key=lambda t: (dates[t], t == now))

    def _registry(self, ref, service=None):
        """What the registry says about an image, without pulling it: {"digest", "created"}, or {} when it cannot be asked. With
        `service` a date is asked for once and kept: for tags that name one build."""
        path = os.path.join(self.state, self.p.name, "%s.dates.json" % service)
        kept = (worker._load(path) or {}) if service else {}
        if ref in kept:
            return kept[ref]
        r = sh(["docker", "buildx", "imagetools", "inspect", "--format", "{{json .}}", ref], timeout=120)
        try:
            said = json.loads(r.stdout)
            digest, image = said["manifest"]["digest"], said.get("image") or {}
            if "created" not in image and "rootfs" not in image:         # one for each platform
                here = docker("version", "--format", "{{.Server.Os}}/{{.Server.Arch}}")
                image = image.get(here) or next((v for k, v in sorted(image.items()) if k.startswith(here + "/")), {})
            out = {"digest": digest, "created": image.get("created")}
        except (ValueError, KeyError, TypeError, AttributeError):
            self.log("the registry was not asked about %s: %s" % (ref, tail(r)))
            return {}
        if service and out["created"] and not self.peek:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            worker._write(path, dict(list(kept.items())[-200:], **{ref: out}))
        return out

    def _too_young(self, plan, s, follow=False):
        """Why the new version has to wait, or None: asked before it is downloaded. None also when that cannot be known yet; _young()
        looks at the image itself in any case. The answer is kept until the wait is over: each question counts as a pull."""
        service, new = plan["service"], plan["new"]
        repo, tag, digest = split_ref(new)
        old = split_ref(plan["old"])[1]
        if digest or s["local_image"] or s["security"] and not self.peek or not (numbers(tag) and numbers(old)):
            return None
        if self._asks(s):                                    # only when the tag says the same as the image
            a, b = numbers(self._version(s, plan["image_id"], old)), numbers(old)
            if a[:len(b)] != b[:len(a)]:
                return None
        early = too_early(s, old, tag)
        kind = step(old, tag)
        if early or not kind or not any(s[k + "_wait_days"] for k in ("major", "minor", "patch")):
            return early
        path = os.path.join(self.state, self.p.name, service + ".waits.json")
        kept = worker._load(path) or {}
        why = new in kept and self._young(plan, new, s, (old, tag), follow, kept[new])
        if why:
            return why
        about = self._registry(new)
        if not about:
            return None
        born = _born(about["created"]) or self._first_seen(service, about["digest"])
        why = self._young(plan, new, s, (old, tag), follow, born)
        if why and not self.peek:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            worker._write(path, dict(list(kept.items())[-20:], **{new: born}))
        return why

    def _major_waits(self, service, old, new, s, security):
        """A new major that is followed waits `major_wait_days` from the night this tool first saw it: its newest release
        itself is often only days old, and would never be old enough."""
        if step(old, new) != "major" or security:
            return None
        major, days = numbers(new)[0], s["major_wait_days"]
        age = (time.time() - self._first_seen(service, "major %d" % major)) / 86400
        if age >= days:
            return None
        return "%s: major %d was first seen here %.1f days ago; it waits %d days (`--security` for a security fix)" % (new, major, max(age, 0), days)

    def _stops(self, service, target):
        """the images to go by when several majors, or minors with `steps: minor`, lie between the present version and the new one"""
        s = self.p.settings(service)
        if not s["tags"] or s["local_image"]:
            return []
        repo, tag, _ = split_ref(target)
        old = split_ref(self.p.container(service)["Config"]["Image"])[1]
        a, b = numbers(old), numbers(tag)
        if not a or not b or (b[0] - a[0] < 2 if s["steps"] == "major" else a[0] == b[0] and (b[:2] == a[:2] if s["steps"] == "listed" else not skipped(s, old, tag))):
            return []
        r = sh(["sh", "-c", s["tags"]])
        if r.returncode or not r.stdout.split():
            raise Refused("`tags` names no versions, so the ones between %s and %s are not known: %s" % (old, tag, tail(r)))
        tags, c = r.stdout.split(), self.p.container(service)
        return ["%s:%s" % (repo, self._last_built(service, repo, old, old, t, tags, s, c)) for t in stops(s, old, tag, tags)]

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
        build = self.p.settings(plan["service"])["build"]
        if r.returncode and build:
            self.log("%s: building %s" % (plan["service"], plan["new"]))
            b = sh(["sh", "-c", build], timeout=7200, env=dict(os.environ, OWNERSUPDATE_IMAGE=plan["new"],
                                                              OWNERSUPDATE_TAG=split_ref(plan["new"])[1] or ""))
            if b.returncode:
                raise Refused("building %s failed: %s" % (plan["new"], tail(b)))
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
        out = None
        for name, x in [(None, plan)] + sorted(plan["others"].items()):
            if not drill:
                self._image_room(x["new"], s["reserve_gb"], plan["image_id"] if name is None else x["old"])
            ref, image_id = self._pull(x["new"])
            if name is None:
                out = ref, image_id
            else:
                x.update(new=ref, new_id=image_id)
        return out

    @staticmethod
    def _unchanged(plan, new_id):
        return new_id == plan["image_id"] and all(x["new_id"] == inspect(x["old"])[0]["Id"] for x in plan["others"].values())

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

    def _young(self, plan, new, s, versions=None, follow=False, born=None):
        """why this release has to wait, or None. versions: what the images themselves say, old and new. follow: the wait for a
        major is over (_major_waits), so its newest release only waits like any other. born: when it was built, when it is not here yet"""
        versions = versions or (split_ref(plan["old"])[1], split_ref(new)[1])
        kind = step(*versions)
        kind = "minor" if follow and kind == "major" else kind
        days = s[kind + "_wait_days"] if kind else 0
        if not days:
            return None
        early = born is not None
        if early:
            pass
        elif s["local_image"]:                               # its date is that of the build here
            born = self._first_seen(plan["service"], "version " + versions[1])
        else:
            born = _born(inspect(new)[0].get("Created")) or self._first_seen(plan["service"], split_ref(new)[2])
        age = (time.time() - born) / 86400
        if age >= days:
            return None
        if s["security"] and not early:
            r = sh(["sh", "-c", s["security"]], env=dict(os.environ, OWNERSUPDATE_OLD=plan["old"], OWNERSUPDATE_NEW=new))
            self.log("%s: security fix: %s" % (plan["service"], "no" if r.returncode else "yes, not waiting"))
            if not r.returncode:
                return None
        return "%s is %.1f days old; a new %s waits until it is %d days old (`--security` for a security fix)" % (
            new.split("@")[0], max(age, 0), kind, days)

    def _failed_before(self, service, new, s, version=None, others=None):
        """why this very image (or this version, built here) is not tried again by itself, or None; changed settings are a reason
        to try again"""
        for r in reversed(self.runs(service)):
            same = r["new"] == new or version and s["local_image"] and r.get("to") == version and r.get("from") != version
            if same and others and any((r.get("others") or {}).get(n, x)["new"] != x["new"] for n, x in others.items() if "@" in x["new"]):
                continue                                     # one of the others is a newer build
            if same and r["phase"] in ("rolled back", "failed") and not r.get("tool_error") and r.get("kind") != "drill" and dict(
                    DEFAULTS, **(r.get("settings") or {})) == s:
                return "%s failed here on %s (%s); waiting for a newer one, or say `--again`" % (
                    (new or version).split("@")[0], r["id"], r.get("reason", "")[:200])
        return None

    def _first_seen(self, service, what):
        """when this tool first asked about this image, version or major"""
        path = os.path.join(self.state, self.p.name, service + ".seen.json")
        if not self.peek:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        seen = worker._load(path) or {}
        if what not in seen:
            seen[what] = time.time()
            if self.peek:
                return seen[what]
            worker._write(path, dict(sorted(seen.items(), key=lambda x: x[1])[-50:]))    # only the newest ones matter
        return seen[what]

    def _pull(self, ref):
        """-> (reference with digest, image id)"""
        if split_ref(ref)[2] and sh(["docker", "image", "inspect", ref]).returncode == 0:
            return ref, inspect(ref)[0]["Id"]
        r = sh(["docker", "pull", ref], timeout=3600)
        if r.returncode:
            raise Refused("cannot pull %s: %s" % (ref, tail(r)))
        repo, tag, digest = split_ref(ref)
        said = re.findall(r"^Digest: (sha256:[0-9a-f]{64})\s*$", r.stdout, re.M)
        digest = digest or (said[-1] if said else None)      # not one of RepoDigests: one image can have several, older ones too
        if not digest:
            raise Refused("docker does not say which digest it pulled for %s: %s" % (ref, tail(r)))
        return "%s%s@%s" % (repo, ":" + tag if tag else "", digest), inspect("%s@%s" % (repo, digest))[0]["Id"]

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
        return dict({"side": "new"}, **plan, folder=os.path.join(self._home(plan["service"]), ident), id=ident, neighbours=neighbours,
                    counts=counts, stop_wait=s["stop_wait"], health_wait=s["health_wait"], attempts=[], dump_side="new",
                    project=self.p.name, files=self.p.files, settings=s, **more)

    def _known(self, plan, s, new, new_id, drill=False):
        """what is known once the new image is here: both versions, and whether the data must be converted or migrated. Refused when
        the version that the image itself says is not allowed"""
        tags = split_ref(plan["old"])[1], split_ref(new)[1]
        if self._asks(s):
            tags = self._version(s, plan["image_id"], tags[0]), self._version(s, new_id, tags[1])
            why = None if drill else policy_refusal(s, *tags)
            if why:
                raise Refused(why)
        elif s["convert"] and not (numbers(tags[0]) and numbers(tags[1])):
            raise Refused("%s: `convert` needs versions; the tags do not name them, so set `version`" % plan["service"])
        why = None if drill is True or new_id == plan["image_id"] else skipped(s, *tags)
        if why:
            raise Refused(why)
        if s["steps"] == "listed" and not drill and numbers(tags[0]) and numbers(tags[1]):       # what is left out, only `tags` knows
            like, r = split_ref(plan["new"])[1], sh(["sh", "-c", s["tags"]])
            if r.returncode or not r.stdout.split():
                raise Refused("`tags` names no versions: %s" % tail(r))
            between = stops(s, tags[0], like, r.stdout.split()) if numbers(like) else []
            if between:
                raise Refused("%s -> %s would skip %s, and `steps: listed` takes every minor version in turn" % (tags[0], tags[1], between[0]))
        for x in s["check"]:                                 # here before anything stops
            if isinstance(x, dict) and "image" in x and sh(["docker", "image", "inspect", x["image"]]).returncode:
                self._image_room(x["image"], s["reserve_gb"], plan["image_id"])
                self._pull(x["image"])
        plan["tools"] = []
        for m in s["migrate"]:                               # here before anything stops
            ref = None
            if not isinstance(m, str):
                ref = m["image"].replace("$OWNERSUPDATE_TAG", (tags[1] if s["local_image"] else split_ref(new)[1]) or "")
                self._image_room(ref, s["reserve_gb"], plan["image_id"])
                ref = self._pull(ref)[0]
            plan["tools"].append(ref)
        plan.update({"new": new, "new_id": new_id, "from": tags[0], "to": tags[1], "work_timeout": s["work_timeout"],
                     "convert": bool(s["convert"]) and step(*tags) == "major"})
        plan["prepare"] = bool(plan["convert"] or s["migrate"])
        plan["back"] = bool(plan["prepare"] or plan["together"]) if s["trial_back"] == "auto" else s["trial_back"]
        if plan["convert"]:
            convert.refuse(self.p, plan)
        return tags

    def _update(self, service, to, trial=None, security=False, drill=False, again=False, follow=False):
        """drill: inside a copy. True: whatever happens, go back at the end; "forward": a new version that is well stays"""
        s = self.p.settings(service)
        try:
            plan = self._plan(service, to, drill)
            why = None if drill or security else self._too_young(plan, s, follow)
            if why:
                return Result("waiting", service, plan["old"], plan["new"], why, warnings=plan["warnings"])
            new, new_id = self._fetch(plan, s, drill)
            if self._unchanged(plan, new_id) and not drill:
                return Result("nothing to do", service, plan["old"], new, warnings=plan["warnings"])
            versions = self._known(plan, s, new, new_id, drill)
            why = None if drill or again else self._failed_before(service, new, s, versions[1], plan["others"])
            why = why or (None if drill else too_early(s, *versions))
            by_itself = s["local_image"] and not self._asks(s)       # built here and nothing says its version: no waiting
            why = why or (None if drill or security or by_itself else self._young(plan, new, s, versions, follow))
        except (RuntimeError, OSError) as e:
            raise Refused(str(e)) from e
        if why:
            return Result("waiting", service, plan["old"], new, why, warnings=plan["warnings"])
        trial = s["trial"] if trial is None else trial
        if trial:
            try:
                r = self._trial(plan, s)
            except Refused as e:
                if trial != "auto":
                    raise
                plan["warnings"].append("not tried on a copy first: %s" % e)
            else:
                if r.status != "passed":
                    r.reason = ("the trial on a copy: %s. (Does it fail only because the copy is cut off from everything? Name what it "
                                "needs in `trial_with`, or set `trial: false`.)" % r.reason)
                    return r
                others = plan["others"]
                try:
                    plan = self._plan(service, to)               # the service was stopped for the copy: look again
                    for n, x in plan["others"].items():
                        x.update(new=others[n]["new"], new_id=others[n]["new_id"])
                    self._known(plan, s, new, new_id)
                except (RuntimeError, OSError) as e:
                    raise Refused(str(e)) from e
        run = self._new_run(plan, s, kind="update", **({"side": "old"} if plan["convert"] else {}))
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
        if stop or run["prepare"]:
            self._save(run, phase="preparing" if run["prepare"] else "switching")
        try:
            self._set_images(run, "new")
            self._empty_caches(run)
            if run["prepare"]:
                self._prepare(run, s)
                self._save(run, phase="switching", prepared=True)
            bad = self._up_and_check(run) or self._fallen(run)
        except (Broken, RuntimeError, Refused, OSError) as e:
            bad = str(e)
        if drill is True:                                    # also when the new version failed by itself
            copies.plant(run["mounts"])
            self.marked = {m["source"] for m in run["mounts"]}
            bad = bad or DRILL
        if not bad:
            self._save(run, phase="ok")
            self._drop_converted(run)
            return self._result(run, "updated")
        self._save(run, phase="rolling back", reason=bad)
        return self._roll_back(run)

    # ------------------------------------------------------------ the new version's own tools, before anybody can use it
    def _set_images(self, run, side):
        self.p.set_images({n: _image(run, n, side) for n in _same(run) + run.get("jobs", [])})

    def _once_name(self, run):
        return "ownersupdate-once-%s-%s" % (self.p.name, run["service"])

    def _prepare(self, run, s):
        """the data for the new version: carried over a major by `convert`, then `migrate`; Broken when that does not work"""
        if run["convert"]:
            if run["with"]:
                raise Broken("a conversion with other services")     # the settings do not allow it
            convert.carry(self, run)
            self._put_data(run, "new")
            self._drop_converted(run)                        # it is the present data now, and going back saves that first
        for i, cmd in enumerate(s["migrate"]):
            files = None
            if not isinstance(cmd, str):                     # with another image, but as this service: its network, variables and volumes
                cmd, path = cmd["run"], os.path.join(run["folder"], "migrate-%d.json" % (i + 1))
                with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
                    json.dump({"services": {run["service"]: {"image": run["tools"][i]}}}, fh)
                files = [*self.p.files, path]
            self.log("%s: migrate: %s" % (run["service"], cmd))
            sh(["docker", "rm", "-f", "-v", self._once_name(run)])
            r = self.p.compose("--progress", "quiet", "--profile", "*", "run", "--rm", "--no-deps", "-T", "--pull", "never", "--name", self._once_name(run),
                               "--entrypoint", "sh", run["service"], "-c", cmd, files=files, timeout=run["work_timeout"], stdin=subprocess.DEVNULL)
            sh(["docker", "rm", "-f", "-v", self._once_name(run)])       # after a timeout it would work on
            path = os.path.join(run["folder"], "migrate-%d.log" % (i + 1))
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
                fh.write(r.stdout + r.stderr)
            if r.returncode:
                said = "\n".join(x.strip()[-400:] for x in (r.stdout, r.stderr) if x.strip())
                raise Broken("migrate failed: %s (exit code %d) %s" % (cmd, r.returncode, said))

    def _drop_converted(self, run):
        """the converted data is in the volume now, or not wanted"""
        for n in os.listdir(run["folder"]):
            if n.startswith("converted."):
                os.remove(os.path.join(run["folder"], n))

    # ------------------------------------------------------------ trial and drill, on a copy
    def trial(self, service, to=None):
        """Would this update work? Tried on an isolated copy; the service itself is only stopped while its data is copied."""
        def go():
            s = self.p.settings(service)
            try:
                plan = self._plan(service, to)
                new, new_id = self._fetch(plan, s)
                if not self._unchanged(plan, new_id):
                    self._known(plan, s, new, new_id)
            except (RuntimeError, OSError) as e:
                raise Refused(str(e)) from e
            if self._unchanged(plan, new_id):
                return Result("nothing to do", service, plan["old"], new)
            return self._trial(plan, s)
        return self._locked(service, go)

    def _trial(self, plan, s):
        whole = plan["prepare"] or plan["back"]
        return self._on_copy(self._new_run(plan, s, kind="trial"), s, copies.trial, 3 if whole else 1, 2 if whole else 1)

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
                    for n, x in plan["others"].items():
                        was = (kept.get("others") or {}).get(n)
                        if was:
                            x.update(old=was["old"], new=x["new"] if to else was["old"])
                            self._pull(x["old"])
                    if s["local_image"]:
                        self._there(plan["old"])
                    else:
                        self._pull(plan["old"])
                    plan["image_id"] = inspect(plan["old"])[0]["Id"]
                self._known(plan, s, *self._fetch(plan, s, drill=not to), drill=True)
            except (RuntimeError, OSError) as e:
                raise Refused(str(e)) from e
            run = self._new_run(plan, s, kind="drill")
            if kept:
                run.update(copy=kept["id"], counts=kept.get("counts") or {}, dump_sha256=kept.get("dump_sha256") or {})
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
        copies.refuse(self, run)
        copies.sweep(run)
        os.makedirs(run["folder"], mode=0o700)
        try:
            if run["mounts"]:
                self._room(run, s, n_copies, n_raw)
        except (Refused, Broken) as e:
            shutil.rmtree(run["folder"])
            raise Refused(str(e)) from e
        if (run["mounts"] or run["dumps"]) and not source:
            self._save(run, phase="stopping")
            try:
                self._stopped(run)
                if run["mounts"]:
                    self._helper(run, "backup", "before")
                self._dump(run, "before")
            except (Broken, RuntimeError, Refused, OSError) as e:
                return self._result(run, *self._abort(run, "nothing was changed: %s" % e))
            try:
                self._start(run, run["with"] + _same(run))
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
        if run["convert"]:
            return self._room_to_convert(run, s, m, ratio, bool(n_raw))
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

    @staticmethod
    def _room_to_convert(run, s, m, ratio, trial):
        """What lies on the disks at the fullest moment of a conversion. First the backup packed and both versions unpacked; then,
        the old one gone, the converted data packed beside it and unpacked beside the present data. Going back needs no more: the
        converted copy is gone by then. A trial has all of that once more beside its own copy of the data and the backup it came from."""
        root, reserve = copies.docker_root(), s["reserve_gb"] * 1e9
        packed, raw = ratio * m["bytes"], m["bytes"]
        logs = 1e9                                           # what the new version writes beside the data while it is filled
        more, copy = (1, 1) if trial else (0, 0)
        if os.stat(root).st_dev == os.stat(run["folder"]).st_dev:
            need = [("the backups and Docker's volumes", shutil.disk_usage(root).free, max(
                (1 + more) * packed + (2 + copy) * raw + logs, (2 + more) * packed + (1 + copy) * raw))]
        else:
            need = [("the backups", m["free_backup"], (2 + more) * packed), ("Docker's volumes", shutil.disk_usage(root).free, (2 + copy) * raw + logs)]
        if not trial and not (m["same_disk"] and len(need) == 1):
            need.append(("the data", m["free_data"], raw + (2 * packed if m["same_disk"] else 0)))
        for what, free, want in need:
            if free < want + reserve:
                raise Refused("not enough room on the disk of %s to convert the data: %.1f GB free, %.1f GB needed" % (what, free / 1e9, (want + reserve) / 1e9))

    def _abort(self, run, reason):
        """the new version never ran: start everything as it was"""
        try:
            self._start(run, run["with"] + _same(run))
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
            put = ["converted"] + [a["save"] for a in run["attempts"] if a["to"] == "old" and not a.get("undone")]
            last = {"to": side, "from": "before" if side == "old" else put[-1], "save": "saved-%d" % (len(run["attempts"]) + 1),
                    "done": False}
            run["attempts"].append(last)
            self._save(run)
        if last["from"] == "converted":                      # the present data is the old data, and its copy is there: "before". The
            for end in (".tgz", ".list.gz", ".json"):        # helper compares the two again before it swaps
                if not os.path.exists(os.path.join(run["folder"], last["save"] + end)):
                    os.link(os.path.join(run["folder"], "before" + end), os.path.join(run["folder"], last["save"] + end))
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
        self._set_images(run, side)
        if run["mounts"] or run["dumps"]:
            self._stopped(run)
            self._save(run, stopped=True)
            if run["mounts"]:
                self._put_data(run, side)
            if run["dumps"]:
                self._put_dumps(run, side)
            self._save(run, stopped=False)
            self._start(run, run["with"])
        self._empty_caches(run)
        for ref in {_image(run, n, side) for n in _same(run)}:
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
        self._drop_converted(run)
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
            if run["phase"] == "preparing":
                return self._resume_prepare(run)
            if run["phase"] == "switching":
                return self._resume_switch(run)
            to_move = run["mounts"] and run["side"] != "old" or run["dumps"] and run["dump_side"] != "old"
            unused = run.get("prepare") and not run.get("prepared")      # nobody ever used the new version
            names = _same(run) + (run["with"] if run["mounts"] else [])
            if to_move and not unused and (not run.get("stopped") or any(
                    c["State"]["Status"] not in ("exited", "created", "dead") for n in names for c in self.p.containers(n))):
                return self._choose(run, "it was cut off before going back had begun, or something was started since")
            return self._roll_back(run)
        except (Broken, RuntimeError, Refused, OSError) as e:
            return self._result(run, "needs you", "%s. Remove the cause, then `continue`" % e)

    def _resume_prepare(self, run):
        """Cut off while the new version's tools worked on the data. Nobody could use it, so nothing is lost by going back to the
        copy; the next `update` tries again from the start, because a cut says nothing about the version."""
        first = set(run["containers"].values())
        if any(c["Id"] in first and c["State"]["Status"] == "running" for n in _same(run) for c in self.p.containers(n)):
            return self._choose(run, "it was cut off while the data was prepared, and the old version was started since")
        self._save(run, phase="rolling back", reason="cut off while the data was prepared for the new version", tool_error=True)
        return self._roll_back(run)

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
        names, first = _same(run), {run["containers"][n] for n in _same(run)}
        found = [c for n in names for c in self.p.containers(n)]
        others = [c for c in found if c["Id"] not in first]
        if found and not run.get("kept") and all(c["State"]["StartedAt"].startswith("0001") for c in others):     # nothing new ever ran
            if run.get("prepared"):                          # but its tools have changed the data
                return self._resume_prepare(run)
            self._set_images(run, "old")
            for c in others:
                docker("rm", c["Id"])
            self._empty_caches(run)                          # one may have been cut off while it was made anew
            if len(found) - len(others) == len(names):
                return self._result(run, *self._abort(run, "cut off before the new version ran, nothing was changed"))
            self._start(run, run["with"])
            bad = self._up_and_check(run)
            if bad:
                return self._result(run, "needs you", "cut off before the new version ran; the old one is started again, but: %s" % bad)
            self._drop_before(run)
            self._save(run, phase="aborted", reason="cut off before the new version ran, nothing was changed")
            return self._result(run, "aborted", run["reason"])
        try:
            bad = "it has %d containers" % len(found) if len(found) != len(names) else self._settled(run) or self._check(run) or self._fallen(run)
        except (Broken, RuntimeError, Refused, OSError) as e:
            bad = str(e)
        if bad:
            return self._choose(run, "the new version was started before the cut and is not well: %s" % bad)
        self._save(run, phase="ok")
        self._drop_converted(run)
        return self._result(run, "updated", "it was cut off during the checks; the new version is well and keeps its data")

    def _settled(self, run):
        """wait until the new version, already started, says whether it is healthy"""
        end = time.monotonic() + run["health_wait"]
        for name in _same(run):
            while True:
                c = self.p.container(name)
                health = (c["State"].get("Health") or {}).get("Status", "healthy")
                if c["Image"] != inspect(_image(run, name, "new"))[0]["Id"]:
                    return "another image runs than the one of this update"
                if c["State"]["Status"] == "running" and health == "healthy":
                    break
                if c["State"]["Status"] in ("exited", "dead", "created") or time.monotonic() > end:
                    return "%s, %s" % (c["State"]["Status"], health)
                time.sleep(1)
        return None

    def keep(self, service):
        """the new version, with the data it had"""
        try:
            with self.lock(wait=300):
                run = self._open_run(service)
                if run["phase"] == "stopping" or run.get("kind") in ("trial", "drill") or run.get("prepare") and not run.get("prepared"):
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
                    group = {n: self.p.container(n) for n in _same(run) + run["with"]}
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
