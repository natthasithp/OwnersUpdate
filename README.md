# OwnersUpdate

**Update a Docker Compose service, check it, and roll back by itself when the check fails: the old version and its data too.**

A new version that starts, migrates its database and then fails cannot be repaired by starting the old image again: the data
has moved on. `ownersupdate` copies the data before the update and puts it back together with the old version.

```console
$ ownersupdate update app
app: rolled back (example/app:4.1 -> example/app:5.0)
  check failed: app-cli selftest: error: table orders has no column total
  copies: /home/me/.local/state/ownersupdate/shop/app/20261225T231002Z
$ echo $?
1
```

(Example output; the names are invented.)

Built for a one-person company run with AI agents. It is shaped by how one owner really uses it every day; if you work the same way,
it should fit you too.

> **Early version (alpha).** Independent checks of 0.1.0 and of a draft of 0.4.0 found faults. They are fixed, but those fixes are
> proven only by our own tests, not by a second independent check. It has done the updates on our own server since December 2026, which is
> a short time. Run `drill` and `trial` for your service before you trust it with an update.

Python 3.10 or newer on Linux, Docker with Compose v2. No Python dependencies. MIT licensed.

## Limits first

- **The service is down while its data is copied**, and again while it is put back. This is a tool for one machine and a quiet
  hour, not for updates without downtime.
- **What was written after the update is not in the restored data.** A failed check puts back the data as it was at the stop.
  What the new version wrote stays in a second copy.
- **It is only as good as your check.** "The container runs" says little. Write a check that uses the service.
- **A check must only read.** After a roll-back the same check runs again, on the old version with your restored data. What a
  check writes there stays there: at best the data is no longer exactly as before, at worst the check then fails for the old
  version too and the run ends as "needs you".
- **It needs room**: the copy before the update, a second copy when it fails, and the data once more unpacked. When the room
  is not there, it refuses before it stops anything.
- **It is not your backup system.** The copies lie on the same machine.
- Data in volumes that the compose file names, and in folders of the project. A volume without a name is refused, because Docker
  may leave it behind on an update. The size of `dumps` is not known beforehand; only `reserve_gb` is checked for them. Network file systems, swarm, Kubernetes and Podman are not supported.
- What a service changed elsewhere (another service's database, a mail that went out) is not taken back, unless you name that
  service in `with` or `dumps`.
- Alpha. Try it on a copy of your project first.

## Install

```
pip install ownersupdate
```

## Use

Say in the compose file what "well" means for each service:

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

Then:

```
ownersupdate plan app                          # what would happen; changes nothing
ownersupdate update app --to example/app:4.2   # update, check, roll back if needed
ownersupdate update app                        # the image the compose file names now
ownersupdate drill app                         # fire drill on a copy: does the way back work?
ownersupdate trial app --to example/app:4.2    # would this update work? tried on a copy
ownersupdate list app                          # runs and their copies
ownersupdate back app --yes                    # version and data as before the last update
ownersupdate continue app                      # finish a run that was cut off; without a name: every service that has one
ownersupdate keep app                          # after a cut-off or failed run: stay on the new version
ownersupdate forget app --keep 2               # delete old copies
```

The image line of the compose file is rewritten to the exact image that runs, tag and digest (`example/app:4.2@sha256:…`), after
an update and after a roll-back, also without `--to`. A variable in that line is replaced by the plain name. Comments and all
other lines stay as they are. An image that comes from `extends` or a merged block is refused.

| Exit code | Meaning |
|---|---|
| 0 | updated, gone `back`, nothing to do, waiting (the release is too young, or failed here before), or a trial or drill that passed |
| 1 | not updated, or a trial or drill that failed; the old version is running with its data |
| 2 | refused; nothing was touched |
| 3 | needs you now: the output says what is left and what to type |

### Trial and drill: first on a copy

`trial` starts the new version on a copy of your data and runs your checks there. If it fails, your service never saw the new
version. An update does this first by itself when a copy is possible, and stops when it fails; when no copy is possible it says
why and goes on without. `trial: true` never goes on without, `trial: false` or `update --no-trial` leaves it out.

`drill` asks the other question: does the way back work? On the copy it starts the old version, updates it, lets the check fail
on purpose, goes back, and looks whether the old version runs with the old data. Do it once before you trust a service to this
tool, and now and then after that. `drill app --copy last` does it with the copy kept from the last update, and so tests that
this backup can be used; the service is not stopped for it.

- **The service is stopped while its data is copied**, then started again; the trial goes on beside it. An update with a trial
  therefore stops the service twice.
- The copy has its own network without a way out: not to the internet, not to your other containers, not to this machine. It
  gets no ports, no labels and no Docker socket. A service that cannot be cut off like that (host rights, devices, a socket) is
  refused. Folders mounted read-only are the real ones, read-only; one that holds a socket or a pipe is refused too, unless its
  container path is in `skip` (then the copy gets an empty folder).
- A service that needs the internet or another service to start will fail its trial. Name what it needs in `with` (data copied
  too) or in `trial_with` (started without data).
- `check` runs in the copy. `check_host` does not: on this machine it would look at the real service. An image without a shell
  can only use `check_host`, so its trial shows no more than that the new version starts and stays up. A service with `dumps`
  cannot be tried.
- It needs Docker 28 or newer, room for one more copy and the data unpacked (a drill: three copies and twice the data unpacked),
  and the memory for a second container meanwhile. When there is no room, it refuses first.
- While it runs, the settings of the service, passwords included, lie in a file only you can read. It is deleted afterwards.

### Cut off by a crash

`ownersupdate continue` without a name finishes every run that was cut off; put it in a job at start-up, after Docker is
up. The next `update` of that service does the same before anything else, and starts no new update that time.

- Cut off before the new version was there: the old version is started again.
- Cut off after that: people may have used the new version since, so **its data is never replaced without you**. When it runs and
  passes the checks, it stays, with everything written meanwhile. Otherwise nothing is touched, the exit code is 3, and you
  choose: `keep` or `back`.
- Cut off while going back: that is finished when everything has stayed stopped since. Otherwise it asks you too.
- `keep` that was cut off, or did not go well, is never turned around by itself.

A version that failed here, also in a trial, is not tried again every night: the result is "waiting" until there is a newer one, you
change the settings of that service, or you say `--again`.

### A database that others use too: `dumps`

```yaml
    app:
      dumps:
        shop:                        # PostgreSQL
          save: docker compose exec -T db pg_dump -U postgres -Fc shop
          check: docker compose exec -T db pg_restore -l > /dev/null
          load: docker compose exec -T db pg_restore -U postgres -d template1 --clean --if-exists --create --exit-on-error
          list: docker compose exec -T db psql -U postgres -d shop -Atc "select table_schema, table_name, column_name, data_type
            from information_schema.columns where table_schema not in ('pg_catalog', 'information_schema')"
```

For MariaDB: `mariadb-dump --single-transaction --routines --events --databases shop --add-drop-database` to save,
`tail -n 1 | grep -q 'Dump completed'` to check, `mariadb` to load.

Both put back the whole database `shop` and touch no other one. Without `--create` or `--add-drop-database`, a table that the new
version made **stays behind** after going back. `list` finds that: its lines must be the same as before the update, or the result is
"needs you", exit code 3. The commands run on this machine, in the folder you call `ownersupdate` from. Nothing else may be connected
to that database while it is loaded.

### Counts that must not fall

A new version can start well with half of the data gone. Say what to count:

```yaml
    app:
      counts:
        orders: app-cli count orders                                   # inside the container; must print a number
        rows: {in: db, run: "psql -U app -Atc 'select count(*) from orders'"}    # inside a service named in `with`
```

The numbers are taken before the stop and again after the update. When one is lower, the update is rolled back. A service that keeps
data and has no `counts` gets a WARNING every time, because such a loss would not be noticed.
If entries expire by themselves, as in a cache, allow that with `count_drop: 5` (percent).

### New releases wait three days

A broken release is often withdrawn within days. A new minor or patch version is installed when it is 3 days old, a major one
after 7 days; until then the result is "waiting", exit code 0. **A security fix should not wait**: `update app --security` installs it at
once. No tool can tell from an image alone whether it is one, so for unattended runs name a command that decides, for example with
your vulnerability scanner. It gets the two images in `OWNERSUPDATE_OLD` and `OWNERSUPDATE_NEW`; exit code 0 means: do not wait.

The age is the build date the image states. If it states none, the days count from when this tool first saw it. A rebuild of the
same tag does not wait: it is mostly there to bring fixes.

### Settings

In the compose file, write `$$` for every `$` in a command; Compose would replace a single one itself.

Under `services: <name>:`, or under `defaults:` for all.

| Setting | Default | Meaning |
|---|---|---|
| `check` | none | commands run inside the new container |
| `check_host` | none | commands run on this machine |
| `allow_unchecked` | false | a service with data but no health check and no check is refused unless this is true |
| `check_timeout` | 60 | seconds one check may take |
| `local_image` | false | the image is built on this machine, see [Images you build yourself](#images-you-build-yourself) |
| `with` | none | services whose data belongs to this one |
| `dumps` | none | `name: {save, check, load, list}`, for a database that must keep running for others; `list` may be left out |
| `skip` | none | container paths that are not data |
| `binds` | none | folders outside the project folder that may be saved and put back |
| `counts` | none | `name: command` that prints a number; it must not be lower after the update |
| `count_drop` | 0 | by how many percent a count may fall all the same |
| `trial` | auto | try every update on a copy first: true, false, or auto (when a copy is possible) |
| `trial_with` | none | services the copy needs besides `with`; they start there without data |
| `neighbours` | project | which other containers must stay well: `project`, `host` or `none` |
| `health_wait` | 240 | seconds to wait for a healthy container |
| `steady` | 30 | seconds it must stay well |
| `stop_wait` | 60 | seconds to wait for a clean stop |
| `reserve_gb` | 2 | free space that must be left |
| `policy` | minor | which steps are allowed: `all`, `minor`, `patch`, `none`. A new major needs `all`, and so does a tag without a version, like `latest` |
| `major_wait_days` | 7 | how old a new major must be; also written into the Renovate rules |
| `minor_wait_days` | 3 | the same for a new minor |
| `patch_wait_days` | 3 | the same for a new patch version |
| `security` | none | command on this machine; exit code 0 means: a security fix, do not wait |
| `versions` | none | a Renovate `allowedVersions` value, for the Renovate rules |
| `tags` | none | command on this machine that prints the image's tags, one a line, see [Several majors at once](#several-majors-at-once) |
| `withdrawn` | none | versions never to install, for example ones the maker took back |

### From Python

```python
from ownersupdate import Project, Updater

r = Updater(Project(["compose.yaml"])).update("app", "example/app:4.2")
print(r.status, r.reason, r.exit_code)
```

## Before anything is stopped

- There is room for the new image, before it is pulled: twice the size of the present one. This is a guess, made without asking the
  registry, because each question counts as a pull there.
- There is room for the copies.
- The way back is open: the compose file can be set to the old image, that image is still here, and every file the service is
  started with still exists.

## How the data stays safe

At every moment there is at least one complete copy that was checked.

1. The backup is written, then read back from the disk and compared with the data's own list: every file by content, with owner,
   rights, times, links and extended attributes. Only then does it count.
2. A roll-back proves that backup again, before anything is moved.
3. The present data is saved as well, the same way.
4. The backup is unpacked **beside** the present data and compared.
5. Only then are the two swapped, by renaming. The result is compared once more, and only then is the replaced data deleted.

Each step is written down before it is done. A roll-back that is cut off by a full disk, a kill or a power cut has either
not touched the data yet, or `ownersupdate continue` goes on where it stopped. The tests kill it before every single rename
and check the data after going on, and after going back.

## Images you build yourself
Set `local_image: true`, build under a tag of your choice and name it: `ownersupdate update app --to app:latest`. Both images get a
lasting name of their own (`app:ownersupdate-<id>`), which also goes into the image line of the compose file. So a next build may
move `latest`, and `docker image prune` cannot take the way back. Nothing is pulled, the policy and the waiting days do not apply,
and `forget` drops the names no kept run needs.

A database that has its own backup (for PostgreSQL: pgBackRest or WAL archiving) can list its data path in `skip`. Then nothing is
copied and the stop is short, but going back brings only the old **image** back, never the data. Use that only for steps the old
version can read, such as a patch version.

## Several majors at once

Many programs can only migrate from the major version before. Say how the tags of the image are listed, and a jump over several majors
goes through the newest version of each one in between:

```yaml
      policy: all
      tags: "crane ls example/app"     # or `skopeo list-tags`, or anything that prints one tag a line
```

`5.1` to `8.0` is then three updates: `6.9`, `7.4`, `8.0`, each with its own copy, its own check and its own way back. Only tags spelled like
the new one count (`8.0-alpine` goes by `7.4-alpine`, not by `7.4`). When one fails, that step is taken back and the service stays on the
last version that was well. `back` goes back one step at a time.

## Renovate rules from the same policy

Renovate proposes versions; `ownersupdate` installs them. If the two disagree, you get proposals that are refused every night.
This writes the Renovate settings from the policies in the compose file:

```
ownersupdate renovate renovate.json --base my-settings.json
ownersupdate renovate renovate.json --base my-settings.json --check    # in CI: exit code 1 when it is out of date
```

This part is a convenience. If you have three services, write Renovate's `packageRules` by hand: Renovate can express all of
it, and `renovate-config-validator` checks the spelling.

## Others, and why this one

If you want something else, one of these may fit better:

- **[Watchtower forks](https://github.com/nicholas-fedor/watchtower)**, **[Tugtainer](https://github.com/Quenary/tugtainer)**:
  update containers by themselves, no compose file needed.
- **[Diun](https://github.com/crazy-max/diun)**: tells you about new versions and changes nothing.
- **[What's Up Docker](https://github.com/getwud/wud)**, **[Komodo](https://github.com/moghtech/komodo)**: a web page for many machines.

`ownersupdate` is **not** the first to put data back. Four others that do, as read in their source code in December 2026. We ran
only the first one, with made-up data:

| | [Belay](https://github.com/joel/belay) (joel) 0.1.1 | [Belay](https://github.com/El-Mundos/belay) (El-Mundos) 0.2.23 | [Parachute](https://github.com/KazzyAPI/parachute) 1.0.0 | [backup-tower](https://github.com/Hudint/backup-tower) | OwnersUpdate |
|---|---|---|---|---|---|
| Tries the update on a copy first | yes | not found | not found | not found | yes, when a copy is possible |
| Looks at the backup before restoring | yes, reads the archive | no, errors of `tar` are ignored | yes, checksum and archive | yes, checksum | yes, every file |
| Restores by | emptying, then unpacking | emptying, then unpacking | emptying, then unpacking | emptying, then unpacking | unpacking beside the data, comparing, renaming |
| After a cut-off restore | starts it again by itself | data stays in its backup | has a recovery step | no way to go on found | `continue`, or the next `update` |

The two projects called Belay have nothing to do with each other. If you want a service that watches your containers by itself and
tries each update on a copy, look at joel's. What this one adds: your data is not removed until its replacement is unpacked and compared, and
what the failed version left is kept.

Tell us if something here is wrong or has changed. For Watchtower, Tugtainer, Diun and What's Up Docker we found no restore of data. We
did not check the platforms (Portainer, Coolify, Dokploy, CapRover, Arcane, Komodo) properly for it.

So choose this one if a service keeps data you care about, and you want the way back to be tested as hard as the way forward.

## Tests

```
pip install -e ".[test]"
pytest                  # without Docker
OU_DOCKER=1 pytest      # also starts and removes throw-away containers named ou-test-* and ou-copy-*
```

## Licence

MIT. See [LICENSE](LICENSE). Security: [SECURITY.md](SECURITY.md).
