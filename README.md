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
- **New majors of PostgreSQL and ERPNext** are proven by our tests on small, invented data only: see
  [What is not proven](#what-is-not-proven).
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
ownersupdate plan app                          # which version it would take now, what waits and why; changes nothing, pulls nothing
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
other lines stay as they are. An image line in a shared `x-...` block is changed when every service that uses it changes version with
this one ([`together`](#programs-of-several-containers)); otherwise, and for an image that comes from `extends`, the update is refused.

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
  can use a [check from outside](#a-check-from-outside), which does run beside the copy. A service with `dumps`
  can be tried when they say [`in` which service](#a-database-that-others-use-too-dumps) they run.
- With `together`, `migrate` or `convert` a trial also goes back again on the copy, and passes only when the old version runs there
  with the old data. `trial_back: true` does that for every service, `false` for none.
- It needs Docker 28 or newer, room for one more copy and the data unpacked (a drill: three copies and twice the data unpacked),
  and the memory for a second container meanwhile. When there is no room, it refuses first.
- While it runs, the settings of the service, passwords included, lie in a file only you can read. It is deleted afterwards.

### A check from outside

```yaml
      check:
        - {image: "curlimages/curl:8.11.1", run: "curl -fsS http://app:8080/health | grep -q ok"}
```

With `image`, the command runs in a container of its own, on the networks of the service: on the real one after an update, and beside the
copy in a trial, whose network has no other way in. It reaches the service by its name in the compose file, or as `$$OWNERSUPDATE_HOST`,
which is `127.0.0.1` for a service on the network of the machine. The image needs a shell; it is pulled once, before anything stops.
Unlike `check_host` it does not go through this machine's ports, or a proxy in front.

### Cut off by a crash

`ownersupdate continue` without a name finishes every run that was cut off; put it in a job at start-up, after Docker is
up. The next `update` of that service does the same before anything else, and starts no new update that time.

- Cut off before the new version was there: the old version is started again.
- Cut off while `migrate` or `convert` worked on the data: nobody could use the new version yet, so the old one comes back with its data.
  The next `update` tries again from the start.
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

With `in: db`, the four commands run inside the container of the service `db` instead, and a trial becomes possible: the copy gets a `db`
that starts empty, and the dump is loaded there. What else an empty server needs first, like the users of the database, goes into `copy`:

```yaml
        shop:
          in: db
          save: pg_dump -U postgres -Fc shop
          check: pg_restore -l > /dev/null
          load: pg_restore -U postgres -d template1 --clean --if-exists --create --exit-on-error
          copy: {save: pg_dumpall -U postgres --roles-only, load: psql -q -U postgres -f -}
```

**When the database is in another compose project**, name both: `in: {project: shared, service: db}`. The copy then gets a `db` set up as in
that project's own compose file, which must still be where its container was started from and say what runs. The service must reach the database
by its name on a network, not by an address of this machine. Your real database runs on, as with every dump.

Give that `db` a health check that only passes once it is really ready, for PostgreSQL `pg_isready -h localhost`.

### Programs of several containers

Web, workers and scheduler often run the same image and must change version together. This is ERPNext, as our tests run it
([the whole compose file](https://github.com/natthasithp/OwnersUpdate/blob/main/tests/erpnext/compose.yaml)); nothing in the tool knows ERPNext:

```yaml
    web:
      together: [frontend, websocket, worker, scheduler, configurator]
      with: [db, redis-queue]
      caches: [redis-cache]
      migrate: ["bench --site all migrate"]
      policy: all
      major_wait_days: 30
      check_timeout: 180
      check:
        - "curl -fsS --retry 30 --retry-all-errors --retry-delay 2 -H 'Host: shop.example' localhost:8000/api/method/ping | grep -q pong"
        - "curl -fsS -H 'Host: shop.example' -H 'Authorization: token invented-key:invented-secret' 'localhost:8000/api/resource/Customer?limit_page_length=1' | grep -q '\"name\"'"
        - {in: frontend, run: "curl -fsS localhost:8080/login | grep -q '<title>Login'"}
        - {in: frontend, run: "curl -fsS 'localhost:8080/socket.io/?EIO=4&transport=polling' | grep -q sid"}
        - "bench --site shop.example doctor | grep -q 'Workers online: [1-9]'"
      counts:
        customers: {in: db, run: "mariadb -uroot -p$$MARIADB_ROOT_PASSWORD -N shop -e 'select count(*) from tabCustomer'"}
        ledger: {in: db, run: "mariadb -uroot -p$$MARIADB_ROOT_PASSWORD -N shop -e 'select count(*) from `tabGL Entry`'"}
```

- `together`: all of them are stopped, changed, started, checked and taken back as one. One that ran once and ended well (a set-up job)
  only gets the new image line; it is not run again. **Another image of the same program** may be among them, such as `shop-web:1.4` and
  `shop-worker:1.4-gpu`, when both tags name the same version: each goes to its own tag of the new one, `1.5` and `1.5-gpu`. The age, `tags`
  and `version` are those of the service that has the setting. Not with `local_image`.
- `migrate`: run one after the other in a container of the new image, with the volumes and network of the service, after the copy and
  before anything of the new version starts. When one fails, all goes back. What they print is kept in the run's folder.
- `caches`: started empty with every change of version, both ways. This is not a detail: with ERPNext 16's entries in its Redis, a restored
  ERPNext 15 answered every page with error 500.
- The database and the files are copied while everything is stopped, so they belong to the same moment. That copy is the backup and the way
  back; the program's own backup command is not needed for it.
- An app that is not in the new image makes `bench migrate` fail, and so the update. Build your image with your apps, see
  [Images you build yourself](#images-you-build-yourself).
- Built web pages kept in a volume without a name go along to the next version, old pages included. Older ERPNext images have one
  at `sites/assets`: list it in `skip` and set `renew_anonymous: true`.
- `bench execute` prints nothing at all for 0, and then a count is refused. Ask the database, as above.

### Programs that keep no data

A proxy, metrics, search, a model server: nothing is copied, only the image changes, and when a check fails the old one comes back. This is
what our tests run with Traefik, node-exporter, SearXNG and Ollama
([the whole compose file](https://github.com/natthasithp/OwnersUpdate/blob/main/tests/plain/compose.yaml)):

```yaml
    proxy:                           # has the Docker socket, so it cannot be tried on a copy: straight to the check, and back when it fails
      follow: true
      tags: "crane ls traefik"
      check_host:                    # through the proxy to a program behind it: not without the password, and with it
        - "[ $$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/) = 401 ]"
        - "curl -fsS -u visitor:invented-pw http://127.0.0.1:8080/ | grep -q 'the shop'"
    search:                          # tags are dates, so every January is a new major
      follow: true
      tags: "crane ls searxng/searxng"
      policy: all
      major_wait_days: 0             # and there is a new one most days: the newest would never be three days old
      minor_wait_days: 0
      patch_wait_days: 0
      skip: [/etc/searxng, /var/cache/searxng]     # its image makes two volumes without a name, for things it can make again:
      renew_anonymous: true                        # they start empty with every version
      check: ["wget -qO- http://localhost:8080/healthz | grep -q OK"]
    models:
      follow: true
      tags: "crane ls ollama/ollama"
      skip: [/root/.ollama]          # many GB that can be fetched again: neither copied nor put back
      check: ["ollama list"]
```

- **Write a check.** Without data nothing forces you to: with no check and no health check, it only sees whether the container stays up.
- With the Docker socket, host rights or devices, a trial is not possible. `trial: auto` says so in its result and updates the real one at
  once, so the service is away until the check has passed or the old version is back.
- **Only at certain hours:** this tool has no clock of its own. Give that service a line of its own in cron, `ownersupdate update proxy`.
- Tags with a commit in them (`2026.12.26-b034a411c`) are followed by their date. Of several builds on one day it takes the
  one built last, as the registry says; when that cannot be asked, any one, and it says so.
- A new image needs room beside the old one, and a model server's can have 9 GB: it asks for twice that before it pulls.

### Tools in another image, and no minor version skipped: Temporal

Temporal's server only starts when its database already has the schema of that version, the tool for that is in another image, and its
makers want every minor version taken in turn. This is what our tests run
([the whole compose file](https://github.com/natthasithp/OwnersUpdate/blob/main/tests/temporal/compose.yaml)):

```yaml
    temporal:
      steps: minor
      tags: "crane ls temporalio/server"
      with: [tools]                  # a container of temporalio/admin-tools, for the checks: the server image has no client
      migrate:
        - image: "temporalio/admin-tools:$$OWNERSUPDATE_TAG"
          run: >-
            cd /etc/temporal/schema/postgresql/v12;
            tool="temporal-sql-tool --plugin postgres12 --ep $$POSTGRES_SEEDS -p $$DB_PORT -u $$POSTGRES_USER --pw $$POSTGRES_PWD";
            $$tool --db $$DBNAME update-schema -d temporal/versioned &&
            $$tool --db $$VISIBILITY_DBNAME update-schema -d visibility/versioned
      check:
        - {in: tools, run: "for i in $$(seq 25); do temporal operator cluster health | grep -q SERVING && exit; sleep 2; done; exit 1"}
        - {in: tools, run: "temporal operator namespace describe -n shop | grep -q Registered"}
      counts:
        workflows: {in: tools, run: "temporal workflow count -n shop | tr -dc 0-9"}
      dumps: …                       # both databases, as in "A database that others use too"
```

- `migrate` with `image`: the command runs in that image, but as this service: with its variables, network and volumes. The image is fetched
  before anything stops, and `$OWNERSUPDATE_TAG` is the tag of the new version.
- `steps: minor`: 1.30 to 1.33 is three updates, 1.31, 1.32 and 1.33, each the newest of its minor and each with its own trial, backup, check
  and way back. When `tags` lacks one in between, it refuses before the first step. With `follow` it takes the next minor only.
- `steps: listed` is the same for a program that leaves out numbers: every minor that `tags` names is taken in turn, and one that was never
  published is no gap. It trusts `tags`: a list that is cut short lets a minor be skipped.
- The number of workflows falls by itself when Temporal deletes finished ones after their time. Count what does not, or allow it with
  `count_drop`.

### A new major that cannot read the old files: PostgreSQL

```yaml
    db:
      convert: postgres
      policy: all
      major_wait_days: 7
      major_from: 1                  # never an x.0
      skip: [/var/lib/postgresql]    # see below
      check: ["psql -U postgres -d shop -Atc 'select 1 from orders limit 1' | grep -qx 1"]
      counts: {orders: "psql -U postgres -d shop -Atc 'select count(*) from orders'"}
```

A minor step is an update like any other. For a new major, the whole server is carried over by dump and restore:

1. The server is stopped, and its files are copied and checked. That copy is the way back. Until step 5 nothing else touches the real data.
2. The copy is unpacked into a scratch volume and the **old** version runs on it, without network. So the backup is known to start.
3. The **new** version starts on an empty volume beside it and takes over the roles, then every database, with its own `pg_dump`. Then it
   gets the settings that differ (`ALTER SYSTEM`, `postgresql.conf`, `pg_hba.conf`, `pg_ident.conf`) and statistics for the planner.
4. It is stopped and started again from its volume, and compared with the old one: databases, roles, passwords, memberships, settings, schemas,
   extensions, tables, columns, indexes, constraints, triggers, functions, rules, rights, sequences, the size of every large object, and **the
   number of rows of every table**. Then the whole structure as `pg_dump --schema-only` writes it, so also defaults, function bodies, views and
   comments; what two majors only write in different words is no difference. One real difference, and the server stays on the old version.
5. The new files take the place of the old ones the same way a backup is put back: unpacked beside, compared, renamed.

A dump also makes every index new, so it may go from an Alpine image to a Debian one. `pg_upgrade` is faster, but needs both versions in one image.

- **It refuses** what a dump would lose: tablespaces, replication slots, subscriptions, prepared transactions, and databases that let nobody in.
- A materialized view is filled anew, so one that was out of date is up to date afterwards. That is no difference, and its rows are not compared.
- Not carried over: other files you put into the data folder, such as certificates. If the server cannot start without them, the update fails.
- The superuser must be able to log in on the server's own socket, by `trust` (as in the official image) or with `POSTGRES_PASSWORD`.
- **Since PostgreSQL 18 the official image keeps its data somewhere else.** Set `PGDATA: /var/lib/postgresql/data` in `environment` once,
  before the first major, and keep your volume there. The image then also makes a volume without a name at `/var/lib/postgresql`, that is what
  `skip` is for. Without this, the comparison finds an empty server and nothing changes.
- The server is down for the whole time, and it needs room. At the fullest moment there are two unpacked copies and a packed one beside the present
  data: two to three times its size, plus 1 GB and `reserve_gb`; with a trial one unpacked and one packed copy more. How well the data packs is
  known from the last backup; without one it is taken as not at all. When there is no room, nothing is stopped.
- What other services write in the seconds between the start of the new version and the end of its checks is lost when it goes back.

Another program can say the same itself, with `convert: {share: …, ready: …, run: …, compare: …}`; the keys are explained at the top of
[convert.py](https://github.com/natthasithp/OwnersUpdate/blob/main/src/ownersupdate/convert.py).

### New versions by themselves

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

`major_from: 1` never takes an `x.0`: 19.0 waits until there is a 19.1.

The age is the build date the image states. It is asked from the registry, with `docker buildx imagetools`, **before anything is downloaded**, and
only once for a version that has to wait, because each question counts as a pull there. Without buildx or an answer the image is pulled first,
and also with `security`, whose command may want to look at it. If it states none, the days count from when this tool first saw it. A rebuild of the
same tag does not wait: it is mostly there to bring fixes.

### Settings

In the compose file, write `$$` for every `$` in a command; Compose would replace a single one itself.

Under `services: <name>:`, or under `defaults:` for all.

| Setting | Default | Meaning |
|---|---|---|
| `check` | none | commands run inside the new container; `{in: worker, run: "…"}` for one of `together` or `with`, `{image: …, run: …}` [from outside](#a-check-from-outside) |
| `check_host` | none | commands run on this machine |
| `allow_unchecked` | false | a service with data but no health check and no check is refused unless this is true |
| `check_timeout` | 60 | seconds one check may take |
| `local_image` | false | the image is built on this machine, see [Images you build yourself](#images-you-build-yourself) |
| `with` | none | services whose data belongs to this one |
| `together` | none | services that change version with this one, on the same image or on another one of the same program |
| `migrate` | none | commands run once with the new image, before the new version starts; `{image, run}` for one in another image |
| `caches` | none | services that hold only a cache; they start empty with every change of version |
| `convert` | none | how data gets over a major that cannot read the old files: `postgres`, or `{share, ready, run, compare, refuse}` |
| `work_timeout` | 14400 | seconds one command of `migrate` or `convert` may take |
| `renew_anonymous` | false | volumes without a name start empty with every version |
| `dumps` | none | `name: {save, check, load, list, in, copy}`, for a database that must keep running for others; the last three may be left out. `in`: a service, or `{project, service}` |
| `skip` | none | container paths that are not data |
| `binds` | none | folders outside the project folder that may be saved and put back |
| `counts` | none | `name: command` that prints a number; it must not be lower after the update |
| `count_drop` | 0 | by how many percent a count may fall all the same |
| `trial` | auto | try every update on a copy first: true, false, or auto (when a copy is possible) |
| `trial_back` | auto | go back on the copy as well: true, false, or auto (with `together`, `migrate` or `convert`) |
| `trial_with` | none | services the copy needs besides `with`; they start there without data |
| `neighbours` | project | which other containers must stay well: `project`, `host` or `none` |
| `health_wait` | 240 | seconds to wait for a healthy container |
| `steady` | 30 | seconds it must stay well |
| `stop_wait` | 60 | seconds to wait for a clean stop |
| `reserve_gb` | 2 | free space that must be left |
| `policy` | minor | which steps are allowed: `all`, `minor`, `patch`, `none`. A new major needs `all`, and so does a tag without a version, like `latest` |
| `major_wait_days` | 7 | how old a new major must be; also written into the Renovate rules |
| `major_from` | 0 | the first minor version of a new major that is taken; 1 means never an x.0 |
| `minor_wait_days` | 3 | the same for a new minor |
| `patch_wait_days` | 3 | the same for a new patch version |
| `security` | none | command on this machine; exit code 0 means: a security fix, do not wait |
| `versions` | none | a Renovate `allowedVersions` value, for the Renovate rules |
| `tags` | none | command on this machine that prints the image's tags, one a line, see [Several majors at once](#several-majors-at-once) |
| `steps` | major | `minor`: no minor version is skipped either; `listed`: none that `tags` names, see [Temporal](#tools-in-another-image-and-no-minor-version-skipped-temporal); needs `tags` |
| `follow` | false | without `--to`: find the newest version in `tags`, see [New versions by themselves](#new-versions-by-themselves) |
| `version` | none | command run in the image that prints its version, for images whose tag does not say it. `convert: postgres` knows its own |
| `build` | none | command on this machine that builds `$OWNERSUPDATE_IMAGE` of version `$OWNERSUPDATE_TAG`, with `local_image` |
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
OU_DOCKER=1 pytest      # also starts and removes throw-away containers named ou-test-*, ou-copy-* and ou-stage-*
OU_REAL=1 pytest tests/test_postgres.py tests/test_erpnext.py tests/test_temporal.py tests/test_plain.py     # real upgrades: over an hour, 50 GB
```

[real.yml](https://github.com/natthasithp/OwnersUpdate/blob/main/.github/workflows/real.yml) runs the real upgrades on GitHub: with fixed versions
for every change, and every Monday with the newest that exist.

### What is not proven

- The servers in the tests are small and invented: some MB, seconds of migration. How long hundreds of GB take, we do not know.
- PostgreSQL: 14 (Alpine) and 17 to 19 in the official images, and the extensions that come with it. Extensions that need steps of their own
  around a restore (TimescaleDB), PostGIS, other people's images, and more than one server were not tried. That each row is *equal*
  is checked by our tests; an update itself compares the numbers of rows, not their content.
- ERPNext: 15 to 16 on MariaDB 11.8 with one site and one small custom app. Several sites and larger apps were not tried, nor new
  majors of MariaDB. **On PostgreSQL, ERPNext's own migration from 15 to 16 fails**; its makers support PostgreSQL from 16 on. The trial finds
  that and the site stays as it was. A minor step of 16 on PostgreSQL works. In our tests ERPNext itself could not submit an invoice on
  PostgreSQL, neither 15.129 nor 16.60, so there the tests hold customers, notes and files, but no invoice.
- Temporal: 1.30 to 1.33 with PostgreSQL 17, one server container and open workflows without a worker. A worker that keeps working through an
  update, Elasticsearch, Cassandra, MySQL and a cluster of several servers were not tried.
- Programs without data: one run of the four above. No GPU, and no model was loaded; in Traefik, no certificates.
- A power cut is played by killing processes; nobody pulled a plug.
- The checks are only as good as you write them. That every page and report of ERPNext works is not looked at.

## Licence

MIT. See [LICENSE](LICENSE). Security: [SECURITY.md](SECURITY.md).
