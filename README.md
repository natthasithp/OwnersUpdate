# OwnersUpdate

Updates a Docker Compose service, runs your check, and puts back the old version together with its data when the check fails.

A new version that starts, migrates its database and then fails cannot be repaired by starting the old image again: the data has moved on.
OwnersUpdate copies the data before the update. When your check fails, version and data go back together.

On our own server it looks after 39 of the 47 containers: ERPNext and its database, PostgreSQL, Temporal, the mail server, search, metrics, proxies
and others. A job calls it once a night. For most of them the package finds the new version itself, waits until it is old enough, tries it on a copy where that is possible, and
updates. For a few, such as ERPNext and PostgreSQL, scripts of ours pick the version and build the image, and the package does the rest. The other 8 run our own code
and have a deploy script of their own. The nightly job, the settings and the checks for each program are ours and not in this package.

We have used it since the end of December 2026. Its live updates so far were small steps of programs like Redis, Forgejo, SearXNG and VictoriaMetrics.
New versions of ERPNext and PostgreSQL have run on copies of our data, not yet on the live programs.

## Install

```bash
pip install ownersupdate
```

Python 3.10 or newer on Linux, Docker with Compose v2. No Python dependencies. Trying an update on a copy needs Docker 28 or newer.

## Example

Say in the compose file what "well" means for a service:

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

An update whose check fails (the names are made up):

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

## Commands

| Command | What it does |
|---|---|
| `plan app` | which version it would take now, what waits and why. Changes nothing, pulls nothing |
| `update app --to example/app:4.2` | update, check, go back if needed. Without `--to`: the image the compose file names, or the newest one with `follow` |
| `trial app --to example/app:4.2` | would this update work? Tried on a copy |
| `drill app` | does the way back work? A failed update, played on a copy |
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
| 3 | needs you now: the output says what is left and what to type |

The image line of the compose file is rewritten to the exact image that runs, tag and digest. Comments and all other lines stay as they are.

## Settings

The ones you need first. [All settings](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/settings.md) are in a table of their own.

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

1. It looks first: is there room for the image and the copies, and is the old image still here?
2. When a copy is possible, the new version starts on a copy of your data, in a network without a way out, and your checks run there. If they fail,
   your service never saw the new version.
3. The service stops. Its data is copied, and the copy is read back from the disk and compared, file by file.
4. The new version starts. Health, checks and counts decide.
5. If something is wrong, the backup is unpacked **beside** the present data, compared, and then swapped in by renaming. What the new version left is
   kept in a second copy.

Each step is written down before it is done, so `ownersupdate continue` can go on after a crash. When people may have used the new version since, its
data is never replaced without you. The details are in [How the data stays safe](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/how-data-stays-safe.md).

## Limits

- **The service is down while its data is copied**, and again while it is put back. This is a tool for one machine and a quiet hour, not for updates
  without downtime. An update with a trial stops the service twice.
- **What was written after the update is not in the restored data.** A failed check puts back the data as it was at the stop. What the new version
  wrote stays in a second copy.
- **It is only as good as your check.** "The container runs" says little. Write a check that uses the service.
- **A check must only read.** After a roll-back the same check runs again on the old version with your restored data, and what it writes stays there.
- **It needs room**: the copy before the update, a second copy when it fails, and the data once more unpacked. When the room is not there, it refuses
  before it stops anything. The size of `dumps` is not known beforehand; only `reserve_gb` is checked for them.
- **It is not your backup system.** The copies lie on the same machine.
- It saves volumes that the compose file names, and folders of the project. A volume without a name is refused, because Docker may leave it behind on an
  update. Network file systems, swarm, Kubernetes and Podman are not supported.
- What a service changed elsewhere (another service's database, a mail that went out) is not taken back, unless you name that service in `with` or
  `dumps`.
- With the Docker socket, host rights or devices, a trial is not possible.
- New majors of PostgreSQL and ERPNext are proven by the tests on small, invented data only.

Run `drill` and `trial` for your service before you trust it with an update.

## Tested

The tests start real programs in throw-away containers, update them, make them fail on purpose and go back. They run on GitHub for every change
([workflow](https://github.com/natthasithp/OwnersUpdate/blob/main/.github/workflows/real.yml)), and every Monday with the newest versions of PostgreSQL, ERPNext and Temporal.

| Program | What the tests update |
|---|---|
| PostgreSQL | 14 (Alpine) and 17, both to 19, with the failures a dump could hide |
| ERPNext | 15 to 16 on MariaDB, one site with a small custom app |
| Temporal | 1.30 to 1.33, one minor version after the other |
| Traefik, node-exporter, SearXNG, Ollama | a bad version that goes back and a good one that stays |

The servers in these tests are small and invented, and a power cut is played by killing processes. What was not tried, such as PostGIS, several ERPNext
sites or a Temporal cluster, is listed in [Tests, and what they do not prove](https://github.com/natthasithp/OwnersUpdate/blob/main/docs/tests.md). Independent checks of 0.1.0 and of a draft
of 0.4.0 found faults. They are fixed, but only our own tests have looked at the fixes.

## How this differs

- **[Watchtower forks](https://github.com/nicholas-fedor/watchtower)** and **[Tugtainer](https://github.com/Quenary/tugtainer)** update containers by
  themselves, without a compose file.
- **[Diun](https://github.com/crazy-max/diun)** tells you about new versions and changes nothing.
- **[What's Up Docker](https://github.com/getwud/wud)** and **[Komodo](https://github.com/moghtech/komodo)** give you a web page for many machines.

OwnersUpdate is not the first to put data back. Four others do, as read in their source code in December 2026. We ran only the first one, with made-up
data:

| | [Belay](https://github.com/joel/belay) (joel) 0.1.1 | [Belay](https://github.com/El-Mundos/belay) (El-Mundos) 0.2.23 | [Parachute](https://github.com/KazzyAPI/parachute) 1.0.0 | [backup-tower](https://github.com/Hudint/backup-tower) | OwnersUpdate |
|---|---|---|---|---|---|
| Tries the update on a copy first | yes | not found | not found | not found | yes, when a copy is possible |
| Looks at the backup before restoring | yes, reads the archive | no, errors of `tar` are ignored | yes, checksum and archive | yes, checksum | yes, every file |
| Restores by | emptying, then unpacking | emptying, then unpacking | emptying, then unpacking | emptying, then unpacking | unpacking beside the data, comparing, renaming |
| After a cut-off restore | starts it again by itself | data stays in its backup | has a recovery step | no way to go on found | `continue`, or the next `update` |

The two projects called Belay have nothing to do with each other. If you want a service that watches your containers by itself and tries each update on a
copy, look at joel's. For Watchtower, Tugtainer, Diun and What's Up Docker we found no restore of data. We did not check the platforms (Portainer,
Coolify, Dokploy, CapRover, Arcane, Komodo) properly for it. If something here is wrong or has changed, open an issue.

## Releases

A new version is published as a trial first, with a number that ends in `rc1`. pip gives you a trial only when you ask for it, by that exact number or
with `--pre`. We run the trial on our own server. If nothing breaks, the same code is published as the real version. If something does, we fix it and
publish the next trial. We started this on 29 December 2026; 0.6.0 came out on that day without a trial version.

What changed in each version is in the [CHANGELOG](https://github.com/natthasithp/OwnersUpdate/blob/main/CHANGELOG.md).

## The Owners packages

Each one installs and works on its own.

- [OwnersAsk](https://github.com/natthasithp/OwnersAsk): hands a whole task to a cheaper model and returns one small packet
- [OwnersEdit](https://github.com/natthasithp/OwnersEdit): picks which past edits the next AI draft may see
- [OwnersFix](https://github.com/natthasithp/OwnersFix): checks a fix an AI made by itself before it goes in
- [OwnersMask](https://github.com/natthasithp/OwnersMask): turns a database dump into a copy with made-up people in it
- [OwnersNumbers](https://github.com/natthasithp/OwnersNumbers): checks that every figure in a text stands in its sources
- [OwnersRead](https://github.com/natthasithp/OwnersRead): turns books and documents into checked, searchable notes
- [OwnersSecret](https://github.com/natthasithp/OwnersSecret): hides secret values in what an AI coding agent reads back
- [OwnersTrace](https://github.com/natthasithp/OwnersTrace): counts the library functions your tests really call
- [OwnersUpdate](https://github.com/natthasithp/OwnersUpdate): updates a Docker Compose service, and rolls it back with its data when the check fails
- [OwnersWord](https://github.com/natthasithp/OwnersWord): lets an AI agent act only on an order the owner typed

MIT licensed.

## Development

```bash
pip install -e ".[test]"
pytest                  # without Docker
OU_DOCKER=1 pytest      # also starts and removes throw-away containers named ou-test-*, ou-copy-* and ou-stage-*
```

Everything in the tests is invented. A security problem goes to the
[Security tab](https://github.com/natthasithp/OwnersUpdate/security), not into a public issue.
