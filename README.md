# OwnersUpdate

OwnersUpdate updates a Docker Compose service, runs a configured check, and restores the previous version together with its data if the check fails.

After a new version has migrated its database, starting the old image again does not restore the service, because the data format has changed. OwnersUpdate copies the data before the update. If the check fails, version
and data are restored together.

## Features

- Verified data copy before an update, and restore by renaming instead of overwriting
- Trial of an update on an isolated copy of the data (`trial`), and test of the rollback (`drill`)
- Version selection by policy, minimum release age and tag list, with stepwise major updates
- Service groups with shared databases, migration commands and caches
- Major updates of PostgreSQL by dump and restore, with comparison of schema and row counts
- Continuation after an interrupted run
- Command-line interface and Python API without Python dependencies

## Install

```bash
pip install ownersupdate
```

Python 3.10 or newer on Linux, Docker with Compose v2. No Python dependencies. Trying an update on a copy needs Docker 28 or newer.

## Quick start

The compose file defines the check that a service must pass:

```yaml
x-ownersupdate:
  services:
    app:
      check: ["app-cli selftest"]    # run inside the new container; must end with 0
      with: [db]                     # its database: stopped, saved and put back together with it
      policy: minor                  # the default; a new major needs: all

services:
  app:
    image: example/app:4.1
  db:
    image: postgres:17
```

Output of an update whose check fails (synthetic names):

```console
$ ownersupdate update app --to example/app:5.0
app: rolled back (example/app:4.1 -> example/app:5.0)
  check failed: app-cli selftest: error: table orders has no column total
  copies: /home/me/.local/state/ownersupdate/shop/app/20261225T231002Z
$ echo $?
1
```

From Python:

```python
from ownersupdate import Project, Updater

r = Updater(Project(["compose.yaml"])).update("app", "example/app:4.2")
print(r.status, r.reason, r.exit_code)
```

## Command-line reference

| Command | What it does |
|---|---|
| `plan app` | which version it would take now, what waits and why. Changes nothing, pulls nothing |
| `update app --to example/app:4.2` | update, check, go back if needed. Without `--to`: the image the compose file names, or the newest one with `follow` |
| `trial app --to example/app:4.2` | tests the update on a copy |
| `drill app` | tests the rollback: a failed update, simulated on a copy |
| `back app --yes` | version and data as before the last update |
| `continue app` | finishes a run that was cut off; without a name, every service that has one |
| `keep app` | after a cut-off or failed run: stay on the new version |
| `list app`, `forget app --keep 2` | runs and their copies; deletes old ones |
| `renovate FILE` | writes Renovate rules from the same policy |

| Exit code | Meaning |
|---|---|
| 0 | updated, gone `back`, nothing to do, waiting (the release is too young, or failed here before), or a trial or drill that passed |
| 1 | not updated, or a trial or drill that failed; the old version is running with its data |
| 2 | refused; nothing was touched |
| 3 | manual action required: the output states the remaining steps and commands |

The image line of the compose file is rewritten to the exact image that runs, tag and digest. Comments and all other lines stay as they are.

## Configuration

The table lists the most frequently used settings. [All settings](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/settings.md) are in a table of their own.

| Setting | Default | Meaning |
|---|---|---|
| `check` | none | commands run inside the new container. A service with data but no check and no health check is refused |
| `with` | none | services whose data belongs to this one |
| `counts` | none | commands that print a number, such as the number of orders. It must not be lower after the update |
| `policy` | `minor` | which steps are allowed: `all`, `minor`, `patch`, `none` |
| `major_wait_days`, `minor_wait_days`, `patch_wait_days` | 7, 3, 3 | how old a release must be before it is installed |
| `follow`, `tags` | off | find the newest version by itself, from a command that lists the tags |
| `trial` | auto | try every update on a copy first |

More, with examples:

- [Trial, drill and a run that was cut off](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/trial-and-drill.md)
- [Which version, and when](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/new-versions.md): `follow`, waiting days, several majors, images you build yourself, Renovate
- [A database that other programs use too](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/shared-databases.md): `dumps`
- [Groups, programs without data, and Temporal](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/program-groups.md): `together`, `migrate`, `caches`, with ERPNext as the example
- [A new PostgreSQL major](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/postgresql-majors.md): `convert`

## How it works

1. Preconditions are verified: disk space for the image and the copies, and availability of the old image.
2. When a copy is possible, the new version starts on a copy of your data, in a network without a way out, and your checks run there. If they fail,
   the service remains unchanged.
3. The service stops. Its data is copied, and the copy is read back from the disk and compared, file by file.
4. The new version starts and is evaluated by health status, checks and counts.
5. If the evaluation fails, the backup is unpacked **beside** the present data, compared, and then swapped in by renaming. What the new version left is
   kept in a second copy.

Each step is written down before it is done, so `ownersupdate continue` can go on after a crash. When people may have used the new version since, its
data is never replaced without you. The details are in [How the data stays safe](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/how-data-stays-safe.md).

## Limitations

- **The service is down while its data is copied**, and again while it is put back. The tool is intended for a single machine and a maintenance window, not for updates
  without downtime. An update with a trial stops the service twice.
- **What was written after the update is not in the restored data.** A failed check puts back the data as it was at the stop. What the new version
  wrote stays in a second copy.
- **The result depends on the quality of the check.** A running container is weak evidence. A check should use the service.
- **A check must only read.** After a roll-back the same check runs again on the old version with your restored data, and what it writes stays there.
- **It needs room**: the copy before the update, a second copy when it fails, and the data once more unpacked. When the room is not there, it refuses
  before it stops anything. The size of `dumps` is not known beforehand; only `reserve_gb` is checked for them.
- **It does not replace a backup system.** The copies are stored on the same machine.
- It saves volumes that the compose file names, and folders of the project. A volume without a name is refused, because Docker may leave it behind on an
  update. Network file systems, swarm, Kubernetes and Podman are not supported.
- What a service changed elsewhere (another service's database, a mail that went out) is not taken back, unless you name that service in `with` or
  `dumps`.
- With the Docker socket, host rights or devices, a trial is not possible.
- New majors of PostgreSQL and ERPNext are proven by the tests on small, invented data only.

`drill` and `trial` should be run for a service before its first update.

## Tests

The tests start real programs in throw-away containers, update them, make them fail on purpose and go back. They run on GitHub for every change
([workflow](https://github.com/natthasithp/OwnersUpdate/blob/main/.github/workflows/real.yml)), and every Monday with the newest versions of PostgreSQL, ERPNext and Temporal.

| Program | What the tests update |
|---|---|
| PostgreSQL | 14 (Alpine) and 17, both to 19, with the failures a dump could hide |
| ERPNext | 15 to 16 on MariaDB, one site with a small custom app |
| Temporal | 1.30 to 1.33, one minor version after the other |
| Traefik, node-exporter, SearXNG, Ollama | a bad version that goes back and a good one that stays |

The servers in these tests are small and contain synthetic data. A power failure is simulated by killing processes. What was not tried, such as PostGIS, several ERPNext
sites or a Temporal cluster, is listed in [Tests, and what they do not prove](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/tests.md). Independent reviews of 0.1.0 and of a draft
of 0.4.0 found faults. The faults are fixed; the fixes have been verified only by the tests of this project.

## Production use

On the maintainer's production server it updates 39 of the 47 containers, including ERPNext and its database, PostgreSQL, Temporal, the mail server, search, metrics and proxies. The other 8 run in-house code and are deployed by a separate script.

- A job calls the package once per night. For most containers the package selects the new version, applies the minimum release age, runs a trial where possible and performs the update.
- For some services, such as ERPNext and PostgreSQL, separate scripts select the version and build the image; the package performs the remaining steps.
- The nightly job, the settings and the checks of each program are not part of this package.

The package has been in use since the end of December 2026. Live updates so far were minor steps of programs such as Redis, Forgejo, SearXNG and VictoriaMetrics. New versions of ERPNext and PostgreSQL have run on copies of
the production data, not yet on the live services.

## Comparison with other tools

- **[Watchtower forks](https://github.com/nicholas-fedor/watchtower)** and **[Tugtainer](https://github.com/Quenary/tugtainer)** update containers by
  themselves, without a compose file.
- **[Diun](https://github.com/crazy-max/diun)** reports new versions and changes nothing.
- **[What's Up Docker](https://github.com/getwud/wud)** and **[Komodo](https://github.com/moghtech/komodo)** provide a web interface for many machines.

Four other projects also restore data. The comparison is based on their source code as of December 2026; only the first project was also executed, with synthetic
data:

| | [Belay](https://github.com/joel/belay) (joel) 0.1.1 | [Belay](https://github.com/El-Mundos/belay) (El-Mundos) 0.2.23 | [Parachute](https://github.com/KazzyAPI/parachute) 1.0.0 | [backup-tower](https://github.com/Hudint/backup-tower) | OwnersUpdate |
|---|---|---|---|---|---|
| Tries the update on a copy first | yes | not found | not found | not found | yes, when a copy is possible |
| Looks at the backup before restoring | yes, reads the archive | no, errors of `tar` are ignored | yes, checksum and archive | yes, checksum | yes, every file |
| Restores by | emptying, then unpacking | emptying, then unpacking | emptying, then unpacking | emptying, then unpacking | unpacking beside the data, comparing, renaming |
| After a cut-off restore | starts it again by itself | data stays in its backup | has a recovery step | no way to go on found | `continue`, or the next `update` |

The two projects named Belay are unrelated. Belay (joel) is suited to continuous monitoring of containers with a trial of each update on a
copy. No restore of data was found in Watchtower, Tugtainer, Diun and What's Up Docker. The platforms (Portainer,
Coolify, Dokploy, CapRover, Arcane, Komodo) were not examined completely in this respect. Corrections can be submitted as an issue.

## Releases

Every version is first published as a release candidate, numbered `rc1` and upwards. pip installs a candidate only if the exact version or `--pre` is
specified. The candidate is deployed on the maintainer's production system. If no fault occurs, the same code is published as the final version; otherwise a
corrected candidate follows. This procedure has been in effect since 29 December 2026; 0.6.0 was released on that day without a candidate.

Changes per version are listed in the [CHANGELOG](https://github.com/natthasithp/OwnersUpdate/blob/main/CHANGELOG.md).

## The Owners packages

Each one installs and works on its own.

- [OwnersAsk](https://github.com/natthasithp/OwnersAsk): delegates a task to a lower-cost model and returns one size-capped, draft-only packet
- [OwnersEdit](https://github.com/natthasithp/OwnersEdit): selects which past edits the next AI draft may use, separated by recipient
- [OwnersFix](https://github.com/natthasithp/OwnersFix): checks a fix generated by an AI agent for weakened tests and protected paths before it is merged
- [OwnersMask](https://github.com/natthasithp/OwnersMask): replaces personal data in PostgreSQL and MariaDB dumps with consistent synthetic values
- [OwnersNumbers](https://github.com/natthasithp/OwnersNumbers): verifies that every figure in a text occurs in its sources
- [OwnersRead](https://github.com/natthasithp/OwnersRead): converts books and documents into source-checked, searchable notes
- [OwnersSecret](https://github.com/natthasithp/OwnersSecret): masks secret values in the tool output of an AI coding agent
- [OwnersTrace](https://github.com/natthasithp/OwnersTrace): counts the library functions that a test run executes
- [OwnersUpdate](https://github.com/natthasithp/OwnersUpdate): updates a Docker Compose service and restores version and data when a check fails
- [OwnersWord](https://github.com/natthasithp/OwnersWord): permits agent actions only on an order typed by the owner

MIT licensed.

## Development

```bash
pip install -e ".[test]"
pytest                  # without Docker
OU_DOCKER=1 pytest      # also starts and removes throw-away containers named ou-test-*, ou-copy-* and ou-stage-*
```

All test data is synthetic. A security problem goes to the
[Security tab](https://github.com/natthasithp/OwnersUpdate/security), not into a public issue.
