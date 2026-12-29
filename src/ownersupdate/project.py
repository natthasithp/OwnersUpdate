"""What Docker and the compose files say. Nothing here changes a container or its data."""
import copy
import json
import os
import re
import shutil
import subprocess
import tempfile

DEFAULTS = {
    "check": [],             # shell commands run inside the new container, or {"in": a service, "run": a command}, or {"image": one with
                             # a client, "run": a command}: from outside, on the network of the service; each must end with 0
    "check_host": [],        # shell commands run on this machine
    "allow_unchecked": False,  # a service with data but no health check and no check is refused unless this is true
    "check_timeout": 60,     # seconds one check or count may take
    "local_image": False,    # the image is built on this machine: `to` names the new build, nothing is pulled
    "with": [],              # services whose data belongs to this one (its database): stopped, saved and put back together
    "together": [],          # services that change version with this one, both ways: on the same image, or on another image of the
                             # same program whose tag names the same version
    "caches": [],            # services that hold nothing but a cache: they start empty with every change of version, both ways
    "migrate": [],           # shell commands run once with the new image, after the copy and before the new version starts; or
                             # {"image": another one, like a schema tool, with $OWNERSUPDATE_TAG for the new tag, "run": a command}
    "convert": None,         # how the data gets over a new major that cannot read the old files: "postgres", or see convert.py
    "work_timeout": 14400,   # seconds one command of `migrate` or `convert` may take
    "renew_anonymous": False,  # volumes without a name start empty with every version, instead of moving on to the next one
    "skip": [],              # container paths that are not data, never saved and never put back
    "binds": [],             # host folders outside the project folder that may be saved and put back
    "dumps": {},             # name -> {"save": cmd, "check": cmd, "load": cmd, "list": cmd or left out}, for a database that must
                             # keep running; list names what is in it (its tables), to see that loading put back exactly that.
                             # with "in": a service, or {"project": another compose project, "service": one of it}, they run inside
                             # its container, and a trial can load the dump into a copy;
                             # "copy": {"save": cmd, "load": cmd} carries what an empty server of the copy needs first (its users)
    "counts": {},            # name -> command that prints a number, which must not be lower after the update
    "count_drop": 0,         # by how many percent a count may fall all the same
    "trial": "auto",         # try every update on an isolated copy first: true, false, or "auto" (when a copy is possible)
    "trial_back": "auto",    # a trial also goes back on the copy: true, false, or "auto" (with together, migrate or a conversion)
    "trial_with": [],        # services the copy needs besides `with`; they start there without data
    "neighbours": "project",  # which other containers must stay well: "project", "host" or "none"
    "health_wait": 240, "steady": 30, "stop_wait": 60, "reserve_gb": 2,
    "policy": "minor", "major_wait_days": 7, "minor_wait_days": 3, "patch_wait_days": 3,
    "security": None,        # host command; exit code 0 says: this is a security fix, do not wait
    "versions": None, "withdrawn": [],
    "major_from": 0,         # a new major is taken from this minor version on: 1 never takes an x.0
    "tags": None,            # host command that prints the tags of the image, one a line: a jump over several majors goes by each of them
    "steps": "major",        # or "minor": no minor version may be skipped either; "listed": none that `tags` names, a number that
                             # was never published does not count
    "follow": False,         # without --to: the newest of `tags` that the policy allows, one major at a time
    "version": None,         # command run in the image that prints its version, when the tag does not say (images built here)
    "build": None,           # host command that builds the image $OWNERSUPDATE_IMAGE (version $OWNERSUPDATE_TAG), with local_image
}
CONVERT = {"ready", "share", "run", "compare"}
POLICIES = ("all", "minor", "patch", "none")
NEVER = ("/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/mnt", "/media", "/opt", "/proc", "/root", "/run", "/sbin",
         "/srv", "/sys", "/tmp", "/usr", "/var", "/var/lib", "/var/lib/docker", "/var/run", "/var/log")


held = ()                    # the open lock files: a docker command that outlives a killed run keeps the lock until it ends


class Refused(Exception):
    """Not started, or stopped before anything was changed."""


def sh(args, timeout=900, **kw):
    if args[0] == "docker":
        kw.setdefault("pass_fds", held)
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, **kw)
    except FileNotFoundError as e:
        raise Refused("%s is not installed" % args[0]) from e
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(args, 124, "", "no answer within %s s" % e.timeout)


def tail(r):
    return (r.stderr or r.stdout or "exit code %s" % r.returncode).strip()[-400:]


def docker(*args, **kw):
    r = sh(["docker", *args], **kw)
    if r.returncode:
        raise RuntimeError("docker %s: %s" % (args[0], tail(r)))
    return r.stdout.strip()


def inspect(*names):
    return json.loads(docker("inspect", *names)) if names else []


def listed(*args):
    """the containers that `docker ps -q` with these arguments lists; one that goes away between the list and the look is left out"""
    names = docker("ps", "-q", *args).split()
    if not names:
        return []
    r = sh(["docker", "inspect", *names])
    lines = [line for line in r.stderr.splitlines() if line.strip()]
    if r.returncode and not (lines and all("no such object" in line.lower() for line in lines)):
        raise RuntimeError("docker inspect: %s" % tail(r))
    return json.loads(r.stdout)


def running():
    return listed()


def split_ref(ref):
    """'repo:tag@sha256:x' -> (repo, tag or None, digest or None)"""
    ref, _, digest = ref.partition("@")
    if ":" in ref.rsplit("/", 1)[-1]:
        repo, _, tag = ref.rpartition(":")
        return repo, tag, digest or None
    return ref, None, digest or None


def full(repo):
    """the name Docker Hub short names stand for"""
    first = repo.split("/")[0]
    if "/" not in repo:
        return "docker.io/library/" + repo
    return repo if "." in first or ":" in first or first == "localhost" else "docker.io/" + repo


# words before a number that is not the version of the program: of the system below it, or of a commit or a branch
NO_VERSION = {"alpine", "debian", "ubuntu", "bookworm", "trixie", "bullseye", "ubi", "rhel", "centos", "fedora", "rocky", "alma", "ltsc", "windows",
              "nanoserver", "sha", "git", "commit", "main", "master", "develop", "dev", "edge", "nightly", "latest", "pr", "branch", "snapshot"}
DATE = r"\d{4}-\d\d-\d\d(?:T\d\d-\d\d-\d\dZ?)?(?![0-9A-Za-z])"


def _where(tag):
    """the place of the version in a tag, as (start, end), or None: 1.2.3-alpine, v1.2, release-1.2, RELEASE.2026-12-01T10-20-30Z"""
    tag = tag or ""
    m = re.match(r"[vV]?(%s|\d+(?:\.\d+)*)" % DATE, tag)
    if not m:                                                # text first: only a whole number after it, not the start of a commit
        m = re.match(r"[A-Za-z][A-Za-z._-]*?(%s|\d+(?:\.\d+)*(?![0-9A-Za-z]))" % DATE, tag)
        if m and NO_VERSION & set(re.split(r"[^a-z]+", tag[:m.start(1)].lower())):
            return None
    return m.span(1) if m else None


def numbers(tag):
    at = _where(tag)
    return tuple(int(x) for x in re.findall(r"\d+", tag[at[0]:at[1]])) if at else None


def step(old_tag, new_tag):
    """what kind of update this is: major, minor, patch, or None for a rebuild of the same tag"""
    if new_tag and new_tag == old_tag:
        return None
    a, b = numbers(old_tag), numbers(new_tag)
    if not a or not b or a[0] != b[0]:
        return "major"                                       # also when the tags do not say
    n = min(len(a), len(b))
    return "patch" if n >= 2 and a[:2] == b[:2] or n < 2 and a == b else "minor"


COMMIT = r"-(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}$"


def spelling(tag):
    """how a tag is written, without its numbers: v1.2.3-alpine -> v..-alpine, and without the commit it was built from"""
    tag = re.sub(COMMIT, "-commit", tag)
    a, b = _where(tag) or next((m.span() for m in re.finditer(r"\d+(\.\d+)*", tag)), (0, 0))
    return tag[:a] + re.sub(r"\d+", "", tag[a:b]) + tag[b:]


def tag_like(tag, old, new):
    """the tag of another image of the same program, `tag` now, when this one goes from old to new; None when nothing says it"""
    if tag == old or new == old:
        return new if tag == old else tag
    if not numbers(tag) or numbers(tag) != numbers(old) or not numbers(new):
        return None
    if spelling(tag) == spelling(old):
        return new
    (a, b), (c, d) = _where(tag), _where(new)
    return None if re.search(COMMIT, tag) else tag[:a] + new[c:d] + tag[b:]


def too_early(settings, old, new):
    """why this new major is not taken yet, or None (setting `major_from`)"""
    a, b = numbers(old), numbers(new)
    if a and b and b[0] > a[0] and (b + (0,))[1] < settings["major_from"]:
        return "%s is an early release of a new major; the first one taken is %d.%d" % (new, b[0], settings["major_from"])
    return None


def _unit(settings, n):
    """what may not be skipped: the major version, or with `steps: minor` (or `listed`) major and minor; None when the tag does not say it"""
    k = 1 if settings["steps"] == "major" else 2
    return n[:k] if len(n) >= k else None


def skipped(settings, old, new):
    """why this step would leave out a minor version, or None (setting `steps`). Over a new major nobody can count them"""
    a, b = numbers(old), numbers(new)
    if settings["steps"] == "major" or new == old:
        return None
    if not (a and b and _unit(settings, a) and _unit(settings, b)):
        return "`steps: %s` needs versions with a minor number, not %s -> %s" % (settings["steps"], old, new)
    if settings["steps"] == "minor" and a[0] == b[0] and b[1] - a[1] > 1:
        return "%s -> %s would skip %d.%d, and `steps` allows no minor version to be skipped" % (old, new, a[0], a[1] + 1)
    return None


def candidates(settings, old, tags, like):
    """the tags to try by themselves, best first: the newest of the next major, then the newest of the present one, then the newest
    of the present minor: a new minor that waits does not hold back the fixes for this one. Never more than one major at a time (one
    minor, with `steps: minor` or `listed`); `like`: a tag spelled the way the new one has to be"""
    a, by, fixes = numbers(old), {}, None
    if not a:
        raise Refused("`follow` needs to know the present version; %s does not say it, set `version`" % (old or "the tag"))
    for t in tags:
        n = numbers(t)
        u = n and _unit(settings, n)
        if n == a and t != like and re.search(COMMIT, t):    # another build of the same version: nothing says which is newer
            continue
        if u and spelling(t) == spelling(like) and n >= a and not policy_refusal(settings, old, t) and not too_early(settings, old, t):
            by[u] = max(by.get(u, (n, t)), (n, t))
            if len(a) > 1 and n[:2] == a[:2]:
                fixes = max(fixes or (n, t), (n, t))
    now = _unit(settings, a)
    if not now:
        raise Refused("`steps: %s` needs a present version with a minor number, not %s" % (settings["steps"], old))
    later = sorted(u for u in by if u > now)
    out = [by[u][1] for u in later[:1] + [now] if u in by]
    return out + ([fixes[1]] if fixes and fixes[1] not in out else [])


def builds(settings, old, tag, tags):
    """all tags of the version `tag` that differ from it only in the commit they were built from, itself included"""
    if not re.search(COMMIT, tag):
        return [tag]
    return [tag] + sorted({t for t in tags if t != tag and numbers(t) == numbers(tag) and spelling(t) == spelling(tag)
                           and re.search(COMMIT, t) and not policy_refusal(settings, old, t)})


def way(settings, old_tag, new_tag, tags):
    """the versions to go by from old to new: the newest one of every major in between (with `steps: minor` or `listed` of every minor),
    spelled like the new one"""
    a, b = (_unit(settings, numbers(t)) for t in (old_tag, new_tag))
    out = {}
    for t in tags:
        n = numbers(t)
        u = n and _unit(settings, n)
        if u and a and b and a < u < b and spelling(t) == spelling(new_tag) and t.lstrip("vV") not in settings["withdrawn"]:
            out[u] = max(out.get(u, (n, t)), (n, t))
    found = [out[u][1] for u in sorted(out)]
    for x, y in zip([old_tag] + found, found + [new_tag]):       # known before the first step, not halfway
        why = skipped(settings, x, y)
        if why:
            raise Refused(why + "; `tags` does not name one that is spelled like %s" % new_tag)
    return found


def stops(old_tag, new_tag, tags, withdrawn=()):
    """as way(), major by major: the name from before 0.6.0, for scripts that call it"""
    return way(dict(DEFAULTS, withdrawn=list(withdrawn)), old_tag, new_tag, tags)


def policy_refusal(settings, old_tag, new_tag):
    """why the policy does not allow this step, or None"""
    pol = settings["policy"]
    if pol == "none":
        return "policy none: this service is not updated"
    if new_tag and any(new_tag.lstrip("vV") == w or new_tag.lstrip("vV").startswith(w + "-") for w in settings["withdrawn"]):
        return "%s is on the withdrawn list" % new_tag
    a, b = numbers(old_tag), numbers(new_tag)
    if a and b and b[:len(a)] < a[:len(b)]:
        return "%s is older than %s" % (new_tag, old_tag)
    keep = {"all": 0, "minor": 1, "patch": 2}[pol]
    if keep and not (a and b and len(a) >= keep and len(b) >= keep):
        return "policy %s needs tags that name the version (at least %s), not %s -> %s" % (
            pol, "17" if keep == 1 else "17.2", old_tag, new_tag)
    if keep and a[:keep] != b[:keep]:
        return "policy %s does not allow %s -> %s" % (pol, old_tag, new_tag)
    return None


def _one_dollar(x):
    """`docker compose config` prints every $ as $$ again, so that its output can be read as a compose file"""
    if isinstance(x, dict):
        return {k: _one_dollar(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_one_dollar(v) for v in x]
    return x.replace("$$", "$") if isinstance(x, str) else x


class Project:
    """one compose project, as `docker compose` itself reads it"""

    def __init__(self, files=(), env_files=(), name=None, settings=None, folder=None):
        self.files = [os.path.realpath(f) for f in files] or [self._default_file()]
        self.folder = folder or os.path.dirname(self.files[0])
        self.env_files, self.name = [os.path.abspath(e) for e in env_files], name
        self.config = self.read()
        self.name = self.name or self.config["name"]
        self._settings = settings if settings is not None else _one_dollar(self.config.get("x-ownersupdate") or {})

    @staticmethod
    def _default_file():
        for f in ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml"):
            if os.path.exists(f):
                return os.path.realpath(f)
        raise Refused("no compose file here; name it with -f")

    def compose(self, *args, files=None, timeout=900, **kw):
        cmd = ["docker", "compose"] + (["-p", self.name] if self.name else [])
        cmd += ["--project-directory", self.folder]
        for f in files or self.files:
            cmd += ["-f", f]
        for e in self.env_files:
            cmd += ["--env-file", e]
        return sh(cmd + list(args), timeout=timeout, **kw)

    def read(self, files=None):
        r = self.compose("--profile", "*", "config", "--format", "json", files=files)
        if r.returncode:
            raise Refused("docker compose cannot read the files: %s" % tail(r))
        return json.loads(r.stdout)

    def settings(self, service):
        s = self._settings
        odd = set(s) - {"defaults", "services"}
        mine = (s.get("services") or {}).get(service) or {}
        out = dict(DEFAULTS, **(s.get("defaults") or {}))
        out.update(mine)
        odd |= set(out) - set(DEFAULTS)
        if odd:
            raise Refused("unknown setting: %s" % ", ".join(sorted(odd)))
        for k, d in DEFAULTS.items():
            if k not in ("trial", "trial_back") and d is not None and (not isinstance(out[k], type(d)) or (type(d) is int and isinstance(out[k], bool))):
                raise Refused("setting %s of %s must be a %s" % (k, service, type(d).__name__))
        for k in ("trial", "trial_back"):
            if not (isinstance(out[k], bool) or out[k] == "auto"):
                raise Refused("setting %s of %s must be true, false or auto" % (k, service))
        group = [service] + out["together"] + out["with"]
        if len(set(group + out["caches"])) != len(group + out["caches"]):
            raise Refused("%s: a service can be named only once in `with`, `together` and `caches`" % service)
        if out["policy"] not in POLICIES or out["neighbours"] not in ("project", "host", "none"):
            raise Refused("setting policy or neighbours of %s has an unknown value" % service)
        for n, d in out["dumps"].items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+", n) or set(d) - {"list", "in", "copy"} != {"save", "check", "load"}:
                raise Refused("dump %s of %s needs save, check and load, and may have list, in and copy" % (n, service))
            if isinstance(d.get("in"), dict):
                if set(d["in"]) != {"project", "service"} or not all(isinstance(x, str) and x for x in d["in"].values()):
                    raise Refused("dump %s of %s: `in` must be a service of this file, or {project: another compose project, service: one of it}" % (
                        n, service))
            elif "in" in d and (d["in"] in group or d["in"] not in self.config["services"]):
                raise Refused("dump %s of %s: `in` must be another service of this file, one that keeps running" % (n, service))
            if "copy" in d and ("in" not in d or set(d["copy"]) != {"save", "load"}):
                raise Refused("dump %s of %s: `copy` needs `in`, and has save and load" % (n, service))
        for n, c in out["counts"].items():
            if not isinstance(c, str) and not (isinstance(c, dict) and set(c) == {"in", "run"} and c["in"] in group):
                raise Refused("count %s of %s must be a command, or {in: a service of `with` or `together`, run: a command}" % (n, service))
        for c in out["check"]:
            if not isinstance(c, str) and not (isinstance(c, dict) and all(isinstance(x, str) for x in c.values()) and (
                    set(c) == {"in", "run"} and c["in"] in group or set(c) == {"image", "run"})):
                raise Refused("a check of %s must be a command, or {in: a service of `with` or `together`, run: a command}, or {image: an "
                              "image, run: a command}" % service)
        for m in out["migrate"]:
            if not isinstance(m, str) and not (isinstance(m, dict) and set(m) == {"image", "run"} and all(isinstance(x, str) for x in m.values())):
                raise Refused("`migrate` of %s must have commands, or {image: an image, run: a command}" % service)
        if out["steps"] not in ("major", "minor", "listed"):
            raise Refused("setting steps of %s must be major, minor or listed" % service)
        if not out["tags"] and (out["steps"] == "listed" or out["steps"] == "minor" and not out["local_image"]):
            raise Refused("%s: `steps: %s` needs `tags`, a command that prints the versions there are" % (service, out["steps"]))
        for k in ("security", "tags", "version", "build"):
            if out[k] is not None and not isinstance(out[k], str):
                raise Refused("setting %s of %s must be a command" % (k, service))
        c = out["convert"]
        if c is not None and c != "postgres" and not (isinstance(c, dict) and CONVERT <= set(c) <= CONVERT | {"refuse", "verify", "empty", "shell", "env"}):
            raise Refused("setting convert of %s must be `postgres`, or have %s" % (service, ", ".join(sorted(CONVERT))))
        if c is not None and (out["with"] or out["together"] or out["dumps"]):
            raise Refused("%s: `convert` carries over the data of one service; it cannot go with `with`, `together` or `dumps`" % service)
        if out["follow"] and not out["tags"]:
            raise Refused("%s: `follow` needs `tags`, a command that prints the versions there are" % service)
        if out["build"] and not (out["local_image"] and (out["version"] or c)):
            raise Refused("%s: `build` needs `local_image: true` and `version`" % service)
        return out

    def managed(self):
        return sorted((self._settings.get("services") or {}))

    def service(self, name):
        if name not in self.config["services"]:
            raise Refused("no service %s in %s" % (name, ", ".join(self.files)))
        return self.config["services"][name]

    def containers(self, service):
        return listed("-a", "--filter", "label=com.docker.compose.project=" + self.name, "--filter", "label=com.docker.compose.service=" + service,
                      "--filter", "label=com.docker.compose.oneoff=False")

    def container(self, service):
        found = self.containers(service)
        if len(found) != 1:
            raise Refused("service %s has %d containers; exactly one is supported" % (service, len(found)))
        return found[0]

    # ------------------------------------------------------------ the image line
    def set_images(self, refs, write=True):
        """Change the image lines of these services ({name: reference}) and nothing else: compose must read the same settings before
        and after. write=False only finds out whether that can be done."""
        before = self.read()
        refs = {n: ref for n, ref in refs.items() if before["services"][n]["image"] != ref}
        if not refs:
            return
        want = copy.deepcopy(before)
        for n, ref in refs.items():
            want["services"][n]["image"] = ref
        texts = {}
        for path in self.files:
            with open(path, encoding="utf-8", newline="") as fh:
                texts[path] = fh.read()
        for new in _edits(texts, refs):
            tmps = {}
            try:
                for path in new:
                    tmps[path] = self._beside(path, new[path])
                if _no_x(self.read([tmps.get(f, f) for f in self.files])) == _no_x(want):
                    if not write:
                        return
                    for path in list(tmps):
                        os.replace(tmps.pop(path), path)
                    self.config = self.read()
                    return
            except OSError as e:
                raise Refused("cannot write %s: %s" % (", ".join(new), e)) from e
            finally:
                for tmp in tmps.values():
                    if os.path.exists(tmp):
                        os.remove(tmp)
        raise Refused("the image line of %s cannot be changed safely: write it out as `image: name:tag` in the service "
                      "itself, not in something it extends or shares with services that are not in `together`" % ", ".join(refs))

    def set_image(self, service, ref, write=True, also=()):
        """as set_images(), for one service (and others that get the same image): the name from before 0.6.0, for scripts that call it"""
        self.set_images({n: ref for n in [service, *also]}, write)

    @staticmethod
    def _beside(path, text):
        """the text in a new file next to path, with the same owner and rights"""
        fd, tmp = tempfile.mkstemp(prefix=".ownersupdate-", suffix=".yaml", dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            shutil.copystat(path, tmp)
            st = os.stat(path)
            if st.st_uid != os.geteuid() or st.st_gid != os.getegid():
                os.chown(tmp, st.st_uid, st.st_gid)
        except BaseException:
            os.remove(tmp)
            raise
        return tmp

    def missing_files(self, service):
        """files on this machine that the service is started with and that are not there (any more)"""
        cfg = self.service(service)
        paths = [v["source"] for v in cfg.get("volumes") or [] if v["type"] == "bind"]
        for kind in ("secrets", "configs"):
            for x in cfg.get(kind) or []:
                paths.append(((self.config.get(kind) or {}).get(x["source"]) or {}).get("file"))
        return [p for p in paths if p and not os.path.lexists(p)]

    # ------------------------------------------------------------ comparing file and container
    def drift(self, service, container):
        """names of settings that recreating the container would change besides the image"""
        have = dict(e.split("=", 1) for e in container["Config"].get("Env") or [] if "=" in e)
        cfg = self.service(service)
        out = ["environment %s" % k for k, v in (cfg.get("environment") or {}).items() if have.get(k) != (v or "").replace("$$", "$")]
        vols = self.config.get("volumes") or {}
        mounts = {m["Destination"].rstrip("/") or "/": m for m in container.get("Mounts") or []}
        for v in cfg.get("volumes") or []:
            if v["type"] not in ("volume", "bind"):
                continue
            m = mounts.get(v["target"].rstrip("/") or "/")
            src = v.get("source")
            if m and v["type"] == "volume" and src:
                src = (vols.get(src) or {}).get("name", src)
                same = m.get("Name") == src
            else:
                same = m and (not src or os.path.realpath(m["Source"]) == os.path.realpath(src))
            if not same:
                out.append("volume %s" % v["target"])
        return out


def _no_x(config):
    """what compose acts on: a block that is only there to be shared (x-...) holds the image line too, and may change"""
    return {k: v for k, v in config.items() if not k.startswith("x-") or k == "x-ownersupdate"}


def _edits(texts, refs):
    """Ways to change the image of these services, likeliest first, each as {path: new text}; set_image() finds the right one.
    A service has its own image line, in the last file that names one, or takes it from a shared `x-...` block."""
    paths = list(reversed(texts))
    for start in range(len(paths)):
        new, shared = {}, set()
        for n, ref in refs.items():
            for path in paths[start:]:
                text = _replace_image(new.get(path, texts[path]), n, ref)
                if text is not None:
                    new[path] = text
                    break
            else:
                shared.add(ref)
        if new:
            yield new
        if len(shared) == 1:                                 # a block for two different images cannot be
            for path in paths:
                for text in _shared_images(new.get(path, texts[path]), *shared):
                    yield dict(new, **{path: text})


IMAGE_LINE = r"""^(\s+image:\s*)(["']?)([^\s"'#]+)\2(\s.*)?$"""


def _shared_images(text, ref):
    """the text with the image line of one shared `x-...` block replaced, for each such line"""
    lines, inside = text.splitlines(keepends=True), False
    for i, whole in enumerate(lines):
        line = whole.rstrip("\r\n")
        if line[:1].strip() and not line.startswith("#"):
            inside = line.startswith("x-") and not line.startswith("x-ownersupdate")
        m = re.match(IMAGE_LINE, line)
        if inside and m:
            yield "".join(lines[:i] + [m.group(1) + m.group(2) + ref + m.group(2) + (m.group(4) or "") + whole[len(line):]] + lines[i + 1:])


def _replace_image(text, service, ref):
    """the text with the image line of the service replaced, or None; set_image() then checks the result with compose"""
    lines = text.splitlines(keepends=True)
    in_services = in_service = False
    level = inner = None                                     # indent of the service names, and of the keys inside
    for i, whole in enumerate(lines):
        line = whole.rstrip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        ind = len(line) - len(line.lstrip())
        if ind == 0:
            in_services, in_service = bool(re.match(r"^services:\s*(#.*)?$", line)), False
            continue
        if not in_services:
            continue
        level = level or ind
        if ind <= level:
            in_service = bool(re.match(r"""^\s+(["']?)%s\1:\s*(#.*)?$""" % re.escape(service), line))
            inner = None
            continue
        if in_service:
            inner = inner or ind
            m = re.match(IMAGE_LINE, line)
            if m and ind == inner:
                lines[i] = m.group(1) + m.group(2) + ref + m.group(2) + (m.group(4) or "") + whole[len(line):]
                return "".join(lines)
    return None
