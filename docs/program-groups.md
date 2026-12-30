# Groups, programs without data, and Temporal

Configuration of three types of programs that require more than a change of one image line. The settings are those used by the tests.

[Back to the main page](../README.md)

## Programs of several containers

Web, workers and scheduler often run the same image and must change version together. The example shows the ERPNext configuration used by the tests
([the whole compose file](https://github.com/natthasithp/OwnersUpdate/blob/main/tests/erpnext/compose.yaml)); the tool contains no code specific to ERPNext:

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
- `caches`: started empty with every change of version, both ways. This is required: with ERPNext 16's entries in its Redis, a restored
  ERPNext 15 answered every page with error 500.
- The database and the files are copied while everything is stopped, so they belong to the same moment. That copy is the backup and the way
  back; the program's own backup command is not needed for it.
- An app that is not in the new image makes `bench migrate` fail, and so the update. Build your image with your apps, see
  [Images you build yourself](new-versions.md#images-you-build-yourself).
- Built web pages kept in a volume without a name go along to the next version, old pages included. Older ERPNext images have one
  at `sites/assets`: list it in `skip` and set `renew_anonymous: true`.
- `bench execute` prints nothing at all for 0, and then a count is refused. Ask the database, as above.

## Programs that keep no data

A proxy, metrics, search, a model server: nothing is copied, only the image changes, and when a check fails the old one comes back. The
example shows the configuration used by the tests for Traefik, node-exporter, SearXNG and Ollama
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

- **A check is recommended.** It is not enforced for services without data: without a check and a health check, only the state of the container is evaluated.
- With the Docker socket, host rights or devices, a trial is not possible. `trial: auto` says so in its result and updates the real one at
  once, so the service is away until the check has passed or the old version is back.
- **Only at certain hours:** this tool has no clock of its own. Give that service a line of its own in cron, `ownersupdate update proxy`.
- Tags with a commit in them (`2026.12.26-b034a411c`) are followed by their date. Of several builds on one day it takes the
  one built last, as the registry says; when that cannot be asked, any one, and it says so.
- A new image needs room beside the old one, and a model server's can have 9 GB: it asks for twice that before it pulls.

## Tools in another image, and no minor version skipped: Temporal

Temporal's server only starts when its database already has the schema of that version, the tool for that is in another image, and
every minor version must be installed in sequence. The example shows the configuration used by the tests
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
