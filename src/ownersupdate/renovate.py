"""Renovate rules from the same policy the updater obeys, so that the two never disagree."""
import json
import re

from .project import Refused, split_ref

RANK = {"all": 0, "minor": 1, "patch": 2, "none": 3}


def rules(services):
    """services: [(name, image reference, settings)] -> packageRules. One image used twice gets the stricter policy."""
    by = {}
    for name, ref, s in services:
        repo = split_ref(ref)[0]
        have = by.setdefault(repo, {"names": [], "policy": "all", "wait": {"major": 0, "minor": 0, "patch": 0},
                                    "versions": None, "withdrawn": set()})
        have["names"].append(name)
        have["policy"] = max(have["policy"], s["policy"], key=RANK.get)
        for step in have["wait"]:
            have["wait"][step] = max(have["wait"][step], s[step + "_wait_days"])
        have["withdrawn"] |= set(s["withdrawn"])
        if s["versions"] and have["versions"] not in (None, s["versions"]):
            raise Refused("%s has two different `versions` (%s)" % (repo, ", ".join(have["names"])))
        have["versions"] = have["versions"] or s["versions"]
    out = [{"description": "ownersupdate: only images with a policy are updated", "matchManagers": ["docker-compose"],
            "enabled": False}]
    for repo, h in sorted(by.items()):
        who, m = ", ".join(sorted(h["names"])), {"matchManagers": ["docker-compose"], "matchDepNames": [repo]}
        if h["policy"] == "none":
            continue
        rule = dict({"description": "%s: %s" % (who, h["policy"])}, **m, enabled=True)
        if h["policy"] == "patch":
            rule["separateMinorPatch"] = True
        out.append(rule)
        off = {"all": [], "minor": ["major"], "patch": ["major", "minor"]}[h["policy"]]
        if off:
            out.append(dict({"description": "%s: no %s" % (who, " or ".join(off))}, **m, matchUpdateTypes=off, enabled=False))
        for step, days in h["wait"].items():
            if days and step not in off:
                out.append(dict({"description": "%s: a new %s waits %d days" % (who, step, days)}, **m,
                                matchUpdateTypes=[step], minimumReleaseAge="%d days" % days))
        if h["versions"] and h["withdrawn"]:
            raise Refused("%s: `versions` and `withdrawn` both become Renovate's allowedVersions; put both in `versions`" % who)
        if h["versions"]:
            out.append(dict({"description": "%s: allowed versions" % who}, **m, allowedVersions=h["versions"]))
        if h["withdrawn"]:
            out.append(dict({"description": "%s: withdrawn versions" % who}, **m, allowedVersions="!/^v?(%s)(-|$)/" % "|".join(
                re.escape(v) for v in sorted(h["withdrawn"]))))
    return out


def config(projects, base=None):
    """the whole renovate.json: base (your own settings) with the generated rules before your own packageRules"""
    services = []
    for p in projects:
        for name in p.managed():
            if not p.settings(name)["local_image"]:          # built here: Renovate follows its Dockerfile, not this line
                services.append((name, p.service(name)["image"], p.settings(name)))
    out = dict({"$schema": "https://docs.renovatebot.com/renovate-schema.json"}, **(base or {}))
    out["packageRules"] = rules(services) + list((base or {}).get("packageRules") or [])
    return out


def text(cfg):
    return json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
