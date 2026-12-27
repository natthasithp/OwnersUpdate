"""What Docker and the compose files say. Nothing here changes a container or its data."""
import copy
import json
import os
import re
import shutil
import subprocess
import tempfile

DEFAULTS = {
    "check": [],             # shell commands run inside the new container; each must end with 0
    "check_host": [],        # shell commands run on this machine
    "allow_unchecked": False,  # a service with data but no health check and no check is refused unless this is true
    "check_timeout": 60,     # seconds one check or count may take
    "local_image": False,    # the image is built on this machine: `to` names the new build, nothing is pulled
    "with": [],              # services whose data belongs to this one (its database): stopped, saved and put back together
    "skip": [],              # container paths that are not data, never saved and never put back
    "binds": [],             # host folders outside the project folder that may be saved and put back
    "dumps": {},             # name -> {"save": cmd, "check": cmd, "load": cmd, "list": cmd or left out}, for a database that must
                             # keep running; list names what is in it (its tables), to see that loading put back exactly that
    "counts": {},            # name -> command that prints a number, which must not be lower after the update
    "count_drop": 0,         # by how many percent a count may fall all the same
    "trial": "auto",         # try every update on an isolated copy first: true, false, or "auto" (when a copy is possible)
    "trial_with": [],        # services the copy needs besides `with`; they start there without data
    "neighbours": "project",  # which other containers must stay well: "project", "host" or "none"
    "health_wait": 240, "steady": 30, "stop_wait": 60, "reserve_gb": 2,
    "policy": "minor", "major_wait_days": 7, "minor_wait_days": 3, "patch_wait_days": 3,
    "security": None,        # host command; exit code 0 says: this is a security fix, do not wait
    "versions": None, "withdrawn": [],
    "tags": None,            # host command that prints the tags of the image, one a line: a jump over several majors goes by each of them
}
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


def running():
    """every running container; one that ends between the list and the look is left out"""
    names = docker("ps", "-q").split()
    if not names:
        return []
    r = sh(["docker", "inspect", *names])
    lines = [line for line in r.stderr.splitlines() if line.strip()]
    if r.returncode and not (lines and all("no such object" in line.lower() for line in lines)):
        raise RuntimeError("docker inspect: %s" % tail(r))
    return json.loads(r.stdout)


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


def numbers(tag):
    m = re.match(r"^[vV]?(\d+(?:\.\d+)*)", tag or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def step(old_tag, new_tag):
    """what kind of update this is: major, minor, patch, or None for a rebuild of the same tag"""
    if new_tag and new_tag == old_tag:
        return None
    a, b = numbers(old_tag), numbers(new_tag)
    if not a or not b or a[0] != b[0]:
        return "major"                                       # also when the tags do not say
    n = min(len(a), len(b))
    return "patch" if n >= 2 and a[:2] == b[:2] or n < 2 and a == b else "minor"


def stops(old_tag, new_tag, tags, withdrawn=()):
    """the versions to go by from old to new: the newest one of every major in between, spelled like the new one"""
    a, b = numbers(old_tag), numbers(new_tag)

    def spelling(tag):
        return re.sub(r"\d+(\.\d+)*", lambda m: "." * m.group().count("."), tag, count=1)     # v1.2.3-alpine -> v..-alpine
    out = {}
    for t in tags:
        n = numbers(t)
        if n and a[0] < n[0] < b[0] and spelling(t) == spelling(new_tag) and t.lstrip("vV") not in withdrawn:
            out[n[0]] = max(out.get(n[0], (n, t)), (n, t))
    return [out[major][1] for major in sorted(out)]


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

    def __init__(self, files=(), env_files=(), name=None, settings=None):
        self.files = [os.path.realpath(f) for f in files] or [self._default_file()]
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

    def compose(self, *args, files=None, timeout=900):
        cmd = ["docker", "compose"] + (["-p", self.name] if self.name else [])
        cmd += ["--project-directory", os.path.dirname(self.files[0])]
        for f in files or self.files:
            cmd += ["-f", f]
        for e in self.env_files:
            cmd += ["--env-file", e]
        return sh(cmd + list(args), timeout=timeout)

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
            if k != "trial" and d is not None and (not isinstance(out[k], type(d)) or (type(d) is int and isinstance(out[k], bool))):
                raise Refused("setting %s of %s must be a %s" % (k, service, type(d).__name__))
        if not (isinstance(out["trial"], bool) or out["trial"] == "auto"):
            raise Refused("setting trial of %s must be true, false or auto" % service)
        if out["policy"] not in POLICIES or out["neighbours"] not in ("project", "host", "none"):
            raise Refused("setting policy or neighbours of %s has an unknown value" % service)
        for n, d in out["dumps"].items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+", n) or set(d) - {"list"} != {"save", "check", "load"}:
                raise Refused("dump %s of %s needs save, check and load, and may have list" % (n, service))
        for n, c in out["counts"].items():
            if not isinstance(c, str) and not (isinstance(c, dict) and set(c) == {"in", "run"} and c["in"] in [service] + out["with"]):
                raise Refused("count %s of %s must be a command, or {in: a service of `with`, run: a command}" % (n, service))
        for k in ("security", "tags"):
            if out[k] is not None and not isinstance(out[k], str):
                raise Refused("setting %s of %s must be a command" % (k, service))
        return out

    def managed(self):
        return sorted((self._settings.get("services") or {}))

    def service(self, name):
        if name not in self.config["services"]:
            raise Refused("no service %s in %s" % (name, ", ".join(self.files)))
        return self.config["services"][name]

    def containers(self, service):
        ids = docker("ps", "-aq", "--filter", "label=com.docker.compose.project=" + self.name,
                     "--filter", "label=com.docker.compose.service=" + service,
                     "--filter", "label=com.docker.compose.oneoff=False").split()
        return inspect(*ids)

    def container(self, service):
        found = self.containers(service)
        if len(found) != 1:
            raise Refused("service %s has %d containers; exactly one is supported" % (service, len(found)))
        return found[0]

    # ------------------------------------------------------------ the image line
    def set_image(self, service, ref, write=True):
        """Change the image line of one service, and nothing else: compose must read the same settings before and after.
        write=False only finds out whether that can be done."""
        before = self.read()
        if before["services"][service]["image"] == ref:
            return
        want = copy.deepcopy(before)
        want["services"][service]["image"] = ref
        for path in reversed(self.files):
            with open(path, encoding="utf-8", newline="") as fh:
                text = fh.read()
            new = _replace_image(text, service, ref)
            if new is None:
                continue
            fd, tmp = tempfile.mkstemp(prefix=".ownersupdate-", suffix=".yaml", dir=os.path.dirname(path))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                    fh.write(new)
                    fh.flush()
                    os.fsync(fh.fileno())
                shutil.copystat(path, tmp)
                st = os.stat(path)
                if st.st_uid != os.geteuid() or st.st_gid != os.getegid():
                    os.chown(tmp, st.st_uid, st.st_gid)
                if self.read([tmp if f == path else f for f in self.files]) == want:
                    if not write:
                        return
                    os.replace(tmp, path)
                    self.config = want
                    return
            except OSError as e:
                raise Refused("cannot write %s: %s" % (path, e)) from e
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        raise Refused("the image line of %s cannot be changed safely: write it out as `image: name:tag` in the service "
                      "itself, not in something it extends or merges" % service)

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
            m = re.match(r"""^(\s+image:\s*)(["']?)([^\s"'#]+)\2(\s.*)?$""", line)
            if m and ind == inner:
                lines[i] = m.group(1) + m.group(2) + ref + m.group(2) + (m.group(4) or "") + whole[len(line):]
                return "".join(lines)
    return None
