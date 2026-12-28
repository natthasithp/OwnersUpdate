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
                                    "versions": None, "withdrawn": set(), "from": 0})
        have["names"].append(name)
        have["policy"] = max(have["policy"], s["policy"], key=RANK.get)
        for step in have["wait"]:
            have["wait"][step] = max(have["wait"][step], s[step + "_wait_days"])
        have["withdrawn"] |= set(s["withdrawn"])
        have["from"] = max(have["from"], s["major_from"])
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
        early = h["from"] if "major" not in off else 0
        if h["versions"] and (h["withdrawn"] or early):
            raise Refused("%s: `versions`, `withdrawn` and `major_from` all become Renovate's allowedVersions; put them in `versions`" % who)
        if h["versions"]:
            out.append(dict({"description": "%s: allowed versions" % who}, **m, allowedVersions=h["versions"]))
        no = ["(%s)(-|$)" % "|".join(re.escape(v) for v in sorted(h["withdrawn"]))] if h["withdrawn"] else []
        if early:                                            # Renovate cannot tell a new major here: this also holds for the present one
            no.append("\\d+\\.(%s)([.-]|$)" % "|".join(map(str, range(early))))
        if no:
            out.append(dict({"description": "%s: %s" % (who, "withdrawn versions" if not early else "early or withdrawn versions")}, **m,
                            allowedVersions="!/^v?%s/" % (no[0] if len(no) == 1 else "(%s)" % "|".join(no))))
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
