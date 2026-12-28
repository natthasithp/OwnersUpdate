"""A throw-away copy of a service and its data, where an update can fail without harm.

The copy has no way out: its own internal network without an address on this machine, no ports, no labels (a proxy that
watches Docker would send visitors to it), no Docker socket. What cannot be cut off like that is refused.
"""
import hashlib
import json
import os
import re
import stat
import time

from .project import NEVER, Project, Refused, docker, inspect, sh, tail

LABEL = "ownersupdate.copy"
DRILL = "failed on purpose, this is a drill"
KEEP = {"image", "command", "entrypoint", "environment", "user", "group_add", "working_dir", "healthcheck", "init", "tmpfs",
        "read_only", "shm_size", "stop_signal", "stop_grace_period", "sysctls", "ulimits", "cap_add", "cap_drop", "security_opt",
        "hostname", "domainname", "secrets", "configs", "mem_limit", "mem_reservation", "memswap_limit", "mem_swappiness", "cpus",
        "cpu_count", "cpu_percent", "cpu_shares", "cpu_quota", "cpu_period", "cpuset", "pids_limit", "oom_kill_disable",
        "oom_score_adj", "platform", "stdin_open", "tty", "runtime"}
DROP = {"container_name", "ports", "expose", "networks", "network_mode", "restart", "labels", "label_file", "logging", "depends_on",
        "links", "external_links", "extra_hosts", "dns", "dns_opt", "dns_search", "mac_address", "profiles", "build", "develop",
        "pull_policy", "scale", "annotations", "attach", "env_file", "volumes", "deploy"}
CAPS = {"ALL", "SYS_ADMIN", "SYS_MODULE", "SYS_RAWIO", "SYS_BOOT", "SYS_TIME", "BPF", "PERFMON", "DAC_READ_SEARCH"}
CONTROL = ("/run/docker.sock", "/var/run/docker.sock", "/run/containerd", "/run/podman", "/run/systemd", "/run/dbus")


DOOR = """import os, stat, sys
def stop(e):
    raise e
for d, dirs, files in os.walk('/v', onerror=stop):
    for f in files:
        try:
            mode = os.lstat(os.path.join(d, f)).st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISSOCK(mode) or stat.S_ISFIFO(mode):
            sys.exit(print(ascii(os.path.join(d, f)[3:])))
"""


def docker_root():
    """the folder Docker keeps images and volumes in, or the nearest one above it that can be looked at"""
    path = docker("info", "--format", "{{.DockerRootDir}}")
    while not os.path.isdir(path):
        path = os.path.dirname(path) or "/"
    return path


def name_of(run, kind="ou-copy"):
    whole = "%s/%s" % (run["project"], run["service"])
    return "%s-%s-%s" % (kind, re.sub("[^a-z0-9]+", "-", whole.lower())[:30].strip("-"), hashlib.sha256(whole.encode()).hexdigest()[:8])


def _volume(run, i):
    return "%s-%d" % (name_of(run), i)


def sweep(run, kind="ou-copy"):
    """remove everything of the copy; found by its label and its name, so also after a crash"""
    name = name_of(run, kind)
    if kind == "ou-copy":
        sweep(dict(run, project=name), "ou-stage")           # what a conversion inside the copy left behind
    sh(["docker", "rm", "-f", "ownersupdate-%s-%s" % (name, run["service"])])        # its helper
    for what, find, remove in (
            ("containers", ["ps", "-aq", "--filter", "label=com.docker.compose.project=" + name], ["rm", "-f", "-v"]),
            ("volumes", ["volume", "ls", "-q", "--filter", "label=%s=%s" % (LABEL, name)], ["volume", "rm"]),
            ("networks", ["network", "ls", "-q", "--filter", "label=com.docker.compose.project=" + name], ["network", "rm"])):
        found = docker(*find).split()
        if found:
            docker(*remove, *found)
        if docker(*find):
            raise RuntimeError("%s of %s are still there" % (what, name))


def group(p, run):
    """every service of the copy that is in this compose file"""
    s = p.settings(run["service"])
    out = [run["service"]] + run.get("together", []) + run["with"]
    for n in run.get("caches", []) + s["trial_with"] + [d["in"] for d in s["dumps"].values() if isinstance(d.get("in"), str)]:
        if n not in out:
            out.append(n)
    return out


def _key(d):
    """the name of a dump's service inside the copy"""
    return d["in"] if isinstance(d["in"], str) else "other-%(project)s-%(service)s" % d["in"]


def foreign(up, run):
    """the databases of `dumps` that belong to other compose projects: name in the copy -> (that project, the service, its container).
    How they are set up is read from that project's own files, the ones its container was started with"""
    out = {}
    for n, d in up.p.settings(run["service"])["dumps"].items():
        if not isinstance(d.get("in"), dict) or _key(d) in out:
            continue
        name, c = d["in"]["service"], up._box(d)
        said = c["Config"]["Labels"]
        files, envs = ([x for x in said.get("com.docker.compose.project." + k, "").split(",") if x] for k in ("config_files", "environment_file"))
        gone = [f for f in files + envs if not os.path.isfile(f)]
        if gone or not files:
            raise Refused("the database of dump %s cannot be set up in a copy: the compose file of project %s is not here (%s)" % (
                n, d["in"]["project"], ", ".join(gone) or "its container names none"))
        p = Project(files, envs, d["in"]["project"], settings={}, folder=said.get("com.docker.compose.project.working_dir"))
        odd = p.drift(name, c)
        if odd:
            raise Refused("the compose file of project %s says something else than what runs (%s), so its %s cannot be set up in a copy" % (
                d["in"]["project"], ", ".join(odd[:4]), name))
        if name in group(up.p, run):
            raise Refused("%s has a service %s of its own, and the copy cannot have two of that name" % (up.p.name, name))
        out[_key(d)] = p, name, c
    return out


def refuse(up, run):
    """Refused, before anything is touched, when the copy could not be cut off from the rest"""
    p = up.p
    if int(docker("version", "--format", "{{.Server.Version}}").split(".")[0]) < 28:
        raise Refused("a trial or a drill needs Docker 28 or newer: older ones cannot cut a network off from this machine")
    dumps = p.settings(run["service"])["dumps"]
    alone = [n for n in run["dumps"] if "in" not in dumps[n]]
    if alone:
        raise Refused("a trial or a drill of %s would not have its database (%s): a dump is not a copy that can run; say with `in` "
                      "in which service, of this or of another compose project, its commands run" % (run["service"], ", ".join(alone)))
    for n in group(p, run):
        _service(p, run, n, "-")
    for other, name, _ in foreign(up, run).values():
        _service(other, run, name, "-", p.settings(run["service"])["skip"])


def _service(p, run, name, image, skip=None):
    """the settings of one service of the copy"""
    skip = p.settings(run["service"])["skip"] if skip is None else skip
    cfg = p.service(name)

    def no(what):
        raise Refused("%s cannot be tried on a copy, because the copy could reach out of it: %s" % (name, what))
    odd = [k for k, v in cfg.items() if v and k not in KEEP | DROP and not k.startswith("x-")]
    if odd:
        no("it uses `%s`" % "`, `".join(sorted(odd)))
    if str(cfg.get("network_mode") or "").startswith(("service:", "container:")):
        no("it shares the network of another container")
    caps = {str(c).upper().replace("CAP_", "", 1) for c in cfg.get("cap_add") or []} & CAPS
    if caps:
        no("it has the rights %s" % ", ".join(sorted(caps)))
    out = {k: v for k, v in cfg.items() if k in KEEP and v is not None}
    out["image"] = image
    if (cfg.get("deploy") or {}).get("resources"):
        limits = {k: {n: x for n, x in v.items() if n != "devices"} for k, v in cfg["deploy"]["resources"].items()}
        out["deploy"] = {"resources": limits}
    names = {cfg.get("container_name")} | {a for n in (cfg.get("networks") or {}).values() for a in (n or {}).get("aliases") or []}
    out["networks"] = {"default": {"aliases": sorted(n for n in names if n)}}
    out["volumes"] = [_mount(p, run, v, no, skip) for v in cfg.get("volumes") or []]
    return out


def _mount(p, run, v, no, skip):
    if v["type"] == "tmpfs":
        return v
    if v["type"] not in ("volume", "bind"):
        no("%s is a %s mount" % (v["target"], v["type"]))
    src = v.get("source")
    if v["type"] == "volume":
        real = ((p.config.get("volumes") or {}).get(src) or {}).get("name", src)
    else:
        real = os.path.realpath(src)
    for i, m in enumerate(run["mounts"]):
        if (m["type"], m["source"]) == (v["type"], real):
            keep = {k: v[k] for k in ("target", "read_only", "volume") if k in v}
            return dict(keep, type="volume", source="copy%d" % i)
    empty = {"type": "volume", "target": v["target"]}
    if v["type"] == "volume":                                # not data of this service: never the live one, not even to read
        return empty
    try:
        mode = os.stat(real).st_mode
    except OSError as e:
        raise Refused("cannot look at %s (%s)" % (real, e.strerror)) from e
    if not stat.S_ISDIR(mode) and not stat.S_ISREG(mode):
        no("%s is a socket or a device" % src)
    if stat.S_ISDIR(mode) and (real in NEVER or any((os.path.realpath(c) + os.sep).startswith(real + os.sep) for c in CONTROL)):
        no("it sees the folder %s of this machine" % real)
    if stat.S_ISDIR(mode) and not v.get("read_only"):
        return empty                                         # in `skip`: said not to be data
    if stat.S_ISDIR(mode):
        if v["target"] in skip:
            return empty
        door = _door(real)
        if door:
            no("the folder %s holds a socket or a pipe (%s), and mounting it read-only does not close that; list %s in `skip` if the "
               "copy can do with an empty folder there" % (src, door, v["target"]))
    return {"type": "bind", "source": real, "target": v["target"], "read_only": True}


def build(up, run, source, side):
    """side: the version it gets, "old" or "new". Fill new volumes from the backup in folder `source`, write the
    compose file of the copy, start what the service needs; -> the updater of the copy"""
    from .update import Broken, Updater, _image
    p, name, s = up.p, name_of(run), up.p.settings(run["service"])
    folder = os.path.join(run["folder"], "copy")
    os.makedirs(folder, mode=0o700)
    mounts = []
    for i, m in enumerate(run["mounts"]):
        docker("volume", "create", "--label", "%s=%s" % (LABEL, name), _volume(run, i))
        mounts.append({"type": "volume", "source": _volume(run, i), "path": m["path"]})
    if mounts:
        up._helper(dict(run, folder=source, mounts=mounts), "unpack", "before")
    same = [run["service"]] + run.get("together", [])
    services = {n: _service(p, run, n, _image(run, n, side)) for n in same}
    others = [n for n in group(p, run) if n not in same]
    for n in others:
        services[n] = _service(p, run, n, p.container(n)["Image"])
    for n, c in services.items():                            # the order they start in, as far as they are here
        c["depends_on"] = {d: how for d, how in (p.service(n).get("depends_on") or {}).items() if d in services}
    files = {kind: {k: v for k, v in (p.config.get(kind) or {}).items() if k in {x["source"] for c in services.values() for x in c.get(kind) or []}}
             for kind in ("secrets", "configs")}
    far = foreign(up, run)
    for key, (other, n, box) in far.items():
        c = services[key] = _service(other, run, n, box["Image"], s["skip"])
        c["networks"]["default"]["aliases"].append(n)
        for kind, here in files.items():
            for i, x in enumerate(c.get(kind) or []):        # two projects may use one name for different things
                here["%s-%d" % (key, i)] = other.config[kind][x["source"]]
                c[kind][i] = dict(x, source="%s-%d" % (key, i), target=x.get("target") or ("" if kind == "secrets" else "/") + x["source"])
    others += list(far)
    volumes = {"copy%d" % i: {"name": m["source"], "external": True} for i, m in enumerate(mounts)}
    lines = ["name: " + name, "volumes: " + json.dumps(volumes),
             "networks: " + json.dumps({"default": {"internal": True, "driver_opts": {
                 "com.docker.network.bridge.gateway_mode_ipv%d" % v: "isolated" for v in (4, 6)}}})]
    for kind in ("secrets", "configs"):
        lines.append("%s: %s" % (kind, json.dumps({k: {n: x for n, x in v.items() if n != "name"} for k, v in files[kind].items()})))
    lines.append("services:")
    for n, c in services.items():
        lines.append("  %s:" % json.dumps(n))
        lines += ["    %s: %s" % (k, v if k == "image" else json.dumps(v)) for k, v in c.items()]
    path = os.path.join(folder, "compose.yaml")
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")                    # may hold passwords from the environment: readable by nobody else
    mine = dict(s, check_host=[], neighbours="none", trial=False, allow_unchecked=True, together=run.get("together", []), follow=False,
                build=None, dumps={n: dict(d, **{"in": _key(d)}) for n, d in s["dumps"].items()})
    if s["check_host"]:
        up.log("%s: check_host is left out, on this machine it would look at the real service; a `check` with `image` looks from outside at a copy, "
               "too" % run["service"])
    copy = Updater(Project([path], name=name, settings={"services": {run["service"]: mine}}), os.path.join(folder, "state"),
                   log=lambda text: up.log("copy of " + text))
    copy.refs = {n: x["new"] for n, x in run.get("others", {}).items()}
    copy.only = {m["source"] for m in mounts}                # the other volumes of the copy are empty stand-ins
    if others:
        r = copy.p.compose("--progress", "quiet", "up", "-d", "--no-deps", "--no-build", "--pull", "never", "--wait", "--wait-timeout", str(s["health_wait"]),
                           *others, timeout=s["health_wait"] + 300)
        if r.returncode:
            raise Broken("%s did not start in the copy: %s" % (", ".join(others), tail(r)))
    for n, d in s["dumps"].items():
        if not services[_key(d)].get("healthcheck"):
            time.sleep(s["steady"])                          # nothing says when it is ready
        if "copy" in d:
            first = os.path.join(folder, n + ".copy")
            with open(os.open(first, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                up._shell(d["copy"]["save"], "saving what the copy of dump %s needs" % n, d, stdout=out)
            with open(first, "rb") as fh:
                copy._shell(d["copy"]["load"], "loading what the copy of dump %s needs" % n, dict(d, **{"in": _key(d)}), stdin=fh)
            os.remove(first)
    copy._load_dumps(dict(run, folder=source, lists={}), "before")
    return copy, dict(run, mounts=mounts, neighbours={}, folder=folder)


def trial(up, run, source):
    """the new version on a copy of the data, and the way back from there when `back` says so; None when it is well, or the reason"""
    if not run["prepare"] and not run["back"]:
        copy, mine = build(up, run, source, "new")
        return copy._up_and_check(mine) or copy._fallen(mine)
    bad, new = _whole(up, run, source, "forward" if not run["back"] else True)
    if new != DRILL and (new or not bad):
        return new                                           # the new version itself failed: that is the news, not the way back
    return bad


def drill(up, run, source):
    """the old version on the restored copy, an update that fails on purpose, and the way back; None, or what does not work"""
    return _whole(up, run, source, True)[0]


def _whole(up, run, source, way):
    """a whole update inside the copy. way: True goes back at the end, whatever happened; "forward" only when it failed.
    -> (what is wrong with the old version or the way back, or None; why the new version went back, DRILL, or None)"""
    copy, mine = build(up, run, source, "old")
    bad = copy._up_and_check(mine) or copy._fallen(mine)
    if bad:
        return "the old version does not run on the restored copy: %s" % bad, None
    r = copy._locked(run["service"], lambda: copy._update(run["service"], run["new"], trial=False, drill=way))
    if r.status == "updated":
        return None, None
    if r.status != "rolled back":
        return "the way back does not work (%s): %s" % (r.status, r.reason), None
    if way is True:
        if copy.marked != copy.only:
            return "the drill did not cover all the data: %s was never changed" % ", ".join(sorted(copy.only - (copy.marked or set()))), r.reason
        if mine["mounts"] and planted(mine["mounts"]):
            return "the data of the failed version is still there after going back", r.reason
        up.log("%s: drill: %s, then went back" % (run["service"], r.reason))
    return None, r.reason


def _door(folder):
    """the first socket or pipe in a folder of this machine, or None; looked at as root, or a closed folder would hide one"""
    from .update import HELPER
    if "," in folder:
        raise Refused("a comma in %s cannot be handed to docker" % folder)
    r = sh(["docker", "run", "--rm", "--network", "none", "--security-opt", "label=disable", "--mount",
            "type=bind,src=%s,dst=/v,readonly" % folder, "--entrypoint", "python", HELPER, "-I", "-c", DOOR], timeout=900)
    if r.returncode:
        raise Refused("cannot look for sockets in %s: %s" % (folder, tail(r)))
    return r.stdout.strip() or None


def _look(mounts, code):
    from .update import HELPER
    cmd = ["docker", "run", "--rm", "--network", "none", "--security-opt", "label=disable"]
    for i, m in enumerate(mounts):
        if (inspect(m["source"])[0].get("Labels") or {}).get(LABEL) is None:
            raise RuntimeError("%s is not a volume of a copy" % m["source"])
        cmd += ["--mount", "type=volume,src=%s,dst=/v/%d" % (m["source"], i)]
    r = sh(cmd + ["--entrypoint", "python", HELPER, "-I", "-c", "import glob, os; " + code])
    if r.returncode:
        raise RuntimeError("the drill could not use its copy: %s" % tail(r))
    return r.stdout.split()


def plant(mounts):
    """something only the failed version knows; the way back must take it away. Only ever in the volume of a copy."""
    if mounts:
        _look(mounts, "[open(d + '/ownersupdate-drill', 'x').close() for d in glob.glob('/v/*')]")


def planted(mounts):
    return _look(mounts, "print(len(glob.glob('/v/*/ownersupdate-drill')))") != ["0"]
