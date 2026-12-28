"""The command line."""
import argparse
import json
import os
import signal
import sys

from . import __version__, renovate
from .project import Project, Refused
from .update import Broken, Result, Updater

HELP = """exit codes: 0 updated, nothing to do, waiting, passed, or gone `back`; 1 not updated or not passed, and the old version is running;
2 refused; 3 needs you now"""


def parser():
    p = argparse.ArgumentParser(prog="ownersupdate", epilog=HELP, description="Update a compose service, check it, and roll "
                                "back by itself, data included, when the check fails.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("-f", "--file", action="append", default=[], help="compose file, as for docker compose")
    p.add_argument("--env-file", action="append", default=[])
    p.add_argument("-p", "--project-name")
    p.add_argument("--state", help="folder for the backups (default ~/.local/state/ownersupdate)")
    p.add_argument("--json", action="store_true", help="one JSON object per result")
    sub = p.add_subparsers(dest="cmd", required=True)
    for cmd, text in (("plan", "say which version an update would take now, what waits and why, and what it would do; changes nothing"),
                      ("update", "update, check, roll back if needed")):
        c = sub.add_parser(cmd, help=text)
        c.add_argument("service", nargs="*", help="default: every service named in x-ownersupdate, one after the other")
        c.add_argument("--to", metavar="IMAGE", help="the new image; default is what the compose file says")
        if cmd == "update":
            c.add_argument("--trial", action=argparse.BooleanOptionalAction, help="try it on an isolated copy first (default: as the "
                           "setting `trial` says)")
            c.add_argument("--again", action="store_true", help="also a version that failed here before")
            c.add_argument("--security", action="store_true", help="this is a security fix: do not wait for its age")
    c = sub.add_parser("trial", help="try an update on an isolated copy; the service is stopped only while its data is copied")
    c.add_argument("service")
    c.add_argument("--to", metavar="IMAGE", help="the new image; default is what the compose file says")
    c = sub.add_parser("drill", help="fire drill on an isolated copy: an update that fails on purpose, and the way back")
    c.add_argument("service")
    c.add_argument("--to", metavar="IMAGE", help="the image to fail with; default is the version that runs")
    c.add_argument("--copy", metavar="ID", help="use the kept copy of this run, or `last`; the service is not stopped then")
    for cmd, text in (("continue", "finish a run that was cut off"),
                      ("keep", "after a cut-off or failed run: the new version with its data"),
                      ("back", "version and data as before the last update")):
        c = sub.add_parser(cmd, help=text)
        if cmd == "continue":
            c.add_argument("service", nargs="?", help="default: every service with a run that was cut off, for a job at start-up")
        else:
            c.add_argument("service")
        if cmd == "back":
            c.add_argument("--yes", action="store_true", help="yes, what was written since the update leaves the service "
                           "(it stays in the saved copy)")
    c = sub.add_parser("list", help="runs and their backups")
    c.add_argument("service", nargs="*")
    c = sub.add_parser("forget", help="delete old backups")
    c.add_argument("service")
    c.add_argument("--keep", type=int, required=True, metavar="N", help="how many of the newest stay")
    c = sub.add_parser("renovate", help="write renovate.json from the policies in x-ownersupdate")
    c.add_argument("output")
    c.add_argument("--base", help="JSON file with your own Renovate settings")
    c.add_argument("--check", action="store_true", help="write nothing; exit code 1 when the file is not up to date")
    return p


def _stop(signum, _frame):
    raise KeyboardInterrupt(signal.Signals(signum).name)


def main(argv=None):
    a = parser().parse_args(argv)
    signal.signal(signal.SIGTERM, _stop)

    def show(r):
        if a.json:
            print(json.dumps(r.asdict()), flush=True)
        else:
            print("%s: %s" % (r.service, r.status) + (" (%s -> %s)" % (r.old, r.new) if r.new else "")
                  + "".join("\n  WARNING: " + w for w in r.warnings) + ("\n  " + r.reason if r.reason else "")
                  + ("\n  copies: " + r.folder if r.folder else ""), flush=True)
        return r.exit_code
    try:
        if a.cmd == "renovate":
            return _renovate(a)
        project = Project(a.file, a.env_file, a.project_name)
        up = Updater(project, a.state, log=lambda t: print(t, file=sys.stderr, flush=True))
        if a.cmd in ("plan", "update"):
            names = a.service or project.managed()
            if not names or (a.to and len(names) != 1):
                raise Refused("name one service" if a.to else "name a service, or list them under x-ownersupdate: services:")
            code = 0
            for n in names:
                if a.cmd == "plan":
                    code = max(code, _plan(up, n, a))
                    continue
                r = show(up.update(n, a.to, trial=a.trial, security=a.security, again=a.again))
                code = max(code, r)
                if r in (1, 3):                              # one failure is enough for one round
                    break
            return code
        if a.cmd == "list":
            for n in a.service or sorted(project.config["services"]):
                for r in up.runs(n):
                    print(json.dumps(r) if a.json else "%s  %s  %-12s %s -> %s\n    %s" % (
                        r["id"], n, (r["kind"] + " " if r.get("kind", "update") != "update" else "") + r["phase"],
                        r["old"].split("@")[0], r["new"].split("@")[0], r["folder"]))
            return 0
        if a.cmd == "forget":
            if a.keep < 0:
                raise Refused("--keep needs a number from 0")
            for f in up.forget(a.service, a.keep):
                print("deleted %s" % f)
            return 0
        if a.cmd == "back" and not a.yes:
            raise Refused("everything %s wrote since the update leaves the service and stays only in the saved copy; "
                          "say --yes if that is right" % a.service)
        if a.cmd == "trial":
            return show(up.trial(a.service, a.to))
        if a.cmd == "drill":
            return show(up.drill(a.service, a.to, a.copy))
        if a.cmd == "continue" and not a.service:
            return max([show(r) for r in up.resume_all()], default=0)
        r = {"continue": up.resume, "keep": up.keep, "back": up.back}[a.cmd](a.service)
        code = show(r)
        return 0 if a.cmd == "back" and r.status == "rolled back" else code     # that is what was asked for
    except Refused as e:
        return show(Result("refused", getattr(a, "service", None) and str(a.service) or "-", reason=str(e)))
    except KeyboardInterrupt:
        print("cut off; `ownersupdate list` shows where, `ownersupdate continue` goes on", file=sys.stderr)
        return 3
    except (Broken, RuntimeError, OSError) as e:
        return show(Result("needs you", "-", reason=str(e)))


def _plan(up, name, a):
    try:
        p = up.plan(name, a.to)
    except Refused as e:
        print(json.dumps({"service": name, "refused": str(e)}) if a.json else "%s: refused\n  %s" % (name, e))
        return 2
    if a.json:
        print(json.dumps(p))
    else:
        for w in p["warnings"]:
            print("%s: WARNING: %s" % (name, w))
        if p["waiting"]:
            print("%s: %s: %s" % (name, "waiting" if p["next"] is None else "note", p["waiting"]))
        print("%s: next: %s" % (name, p["next"] or ("nothing now" if p["waiting"] else "nothing, %s is what runs" % p["old"].split("@")[0])))
        print("%s: %s -> %s\n  stopped and saved together with: %s\n  data: %s\n  dumps: %s\n  last drill: %s" % (
            name, p["old"], p["new"], ", ".join(p["with"]) or "nothing else",
            ", ".join("%s (%s)" % (m["path"], m["source"]) for m in p["mounts"]) or "none", ", ".join(p["dumps"]) or "none",
            p["last_drill"]))
    return 0


def _renovate(a):
    base = None
    if a.base:
        try:
            with open(a.base, encoding="utf-8") as fh:
                base = json.load(fh)
        except (OSError, ValueError) as e:
            raise Refused("cannot read %s: %s" % (a.base, e)) from e
    projects = [Project([f], a.env_file, a.project_name) for f in a.file] or [Project()]
    new = renovate.text(renovate.config(projects, base))
    try:
        with open(a.output, encoding="utf-8") as fh:
            old = fh.read()
    except FileNotFoundError:
        old = None
    if a.check:
        print("%s %s" % (a.output, "is up to date" if old == new else "is NOT up to date: run ownersupdate renovate"))
        return 0 if old == new else 1
    if old != new:
        tmp = a.output + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(new)
        os.replace(tmp, a.output)
    print("%s %s" % (a.output, "unchanged" if old == new else "written"))
    return 0
