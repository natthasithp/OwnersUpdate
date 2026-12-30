# Which version, and when

How the next version is found, how long a release waits, and how several majors, own images and Renovate fit in.

[Back to the main page](../README.md)

## New versions by themselves

`update` normally goes to the image that the compose file names or `--to` says. With `follow` it finds the newest version itself:

```yaml
      follow: true
      tags: "crane ls postgres"      # or anything that prints one tag a line
```

It takes the newest version of the **next** major that `policy`, `major_from` and `withdrawn` allow, never more than one major at a time. While
that one has to wait, or after it failed here, it takes the newest version of the present major instead, and while that waits, the newest of the
present minor: a new or bad version does not hold back fixes. Only tags spelled like the present one count.

A version may have text before it (`release-1.2.3`, `RELEASE.2026-12-01T10-20-30Z`), and may be a date. The first number is the version. Text that
names a system, a branch or a commit (`alpine3.20`, `main-12`, `sha-…`) says no version.

`plan` shows which version it would take tonight and what it waits for. With `--json` that is `next`, `status` and `waiting`.

A followed major waits `major_wait_days` from the day this tool first saw it, not from the date of its newest release: a program that
releases every week would never be old enough otherwise. Its release itself then waits `minor_wait_days`.

## New releases wait three days

A broken release is often withdrawn within days. A new minor or patch version is installed when it is 3 days old, a major one
after 7 days; until then the result is "waiting", exit code 0. **A security fix should not wait**: `update app --security` installs it at
once. No tool can tell from an image alone whether it is one, so for unattended runs name a command that decides, for example with
your vulnerability scanner. It gets the two images in `OWNERSUPDATE_OLD` and `OWNERSUPDATE_NEW`; exit code 0 means: do not wait.

`major_from: 1` never takes an `x.0`: 19.0 waits until there is a 19.1.

The age is the build date the image states. It is asked from the registry, with `docker buildx imagetools`, **before anything is downloaded**, and
only once for a version that has to wait, because each question counts as a pull there. Without buildx or an answer the image is pulled first,
and also with `security`, whose command may want to look at it. If it states none, the days count from when this tool first saw it. A rebuild of the
same tag does not wait: it is mostly there to bring fixes.

## Several majors at once

Many programs can only migrate from the major version before. Say how the tags of the image are listed, and a jump over several majors
goes through the newest version of each one in between:

```yaml
      policy: all
      tags: "crane ls example/app"     # or `skopeo list-tags`, or anything that prints one tag a line
```

`5.1` to `8.0` is then three updates: `6.9`, `7.4`, `8.0`, each with its own copy, its own check and its own way back. Only tags spelled like
the new one count (`8.0-alpine` goes by `7.4-alpine`, not by `7.4`). When one fails, that step is taken back and the service stays on the
last version that was well. `back` goes back one step at a time. With `steps: minor` every minor version in between is a step too.

## Images you build yourself

Set `local_image: true`, build under a tag of your choice and name it: `ownersupdate update app --to app:latest`. Both images get a
lasting name of their own (`app:ownersupdate-<id>`), which also goes into the image line of the compose file. So a next build may
move `latest`, and `docker image prune` cannot take the way back. Nothing is pulled, the policy and the waiting days do not apply,
and `forget` drops the names no kept run needs.

Say with `version` how the image tells its version, and policy, waiting days, `major_from` and `convert` work as for any other. The days count
from when this tool first saw that version. With `build` and `follow`, new versions are built and installed without you:

```yaml
    db:
      local_image: true
      convert: postgres              # knows its version; another program: version: "cat /app/VERSION"
      build: "docker build --pull -t $$OWNERSUPDATE_IMAGE --build-arg VERSION=$$OWNERSUPDATE_TAG ./db"
      tags: "crane ls postgres"
      follow: true
```

The version that runs is not built again by itself, also when its base image got fixes: do that with `--to`. A version that failed is only built
and tried again with `--again`, or when its settings change.

A database that has its own backup (for PostgreSQL: pgBackRest or WAL archiving) can list its data path in `skip`. Then nothing is
copied and the stop is short, but going back brings only the old **image** back, never the data. Use that only for steps the old
version can read, such as a patch version.

## Renovate rules from the same policy

Renovate proposes versions; `ownersupdate` installs them. If the two disagree, you get proposals that are refused every night.
This writes the Renovate settings from the policies in the compose file:

```
ownersupdate renovate renovate.json --base my-settings.json
ownersupdate renovate renovate.json --base my-settings.json --check    # in CI: exit code 1 when it is out of date
```

This part is a convenience. If you have three services, write Renovate's `packageRules` by hand: Renovate can express all of
it, and `renovate-config-validator` checks the spelling.
