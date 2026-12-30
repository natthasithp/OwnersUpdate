# Settings

Reference of all keys under `x-ownersupdate` in the compose file.

[Back to the main page](../README.md)

In the compose file, write `$$` for every `$` in a command; Compose would replace a single one itself.

Under `services: <name>:`, or under `defaults:` for all.

| Setting | Default | Meaning |
|---|---|---|
| `check` | none | commands run inside the new container; `{in: worker, run: "…"}` for one of `together` or `with`, `{image: …, run: …}` [from outside](trial-and-drill.md#a-check-from-outside) |
| `check_host` | none | commands run on this machine |
| `allow_unchecked` | false | a service with data but no health check and no check is refused unless this is true |
| `check_timeout` | 60 | seconds one check may take |
| `local_image` | false | the image is built on this machine, see [Images you build yourself](new-versions.md#images-you-build-yourself) |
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
| `tags` | none | command on this machine that prints the image's tags, one a line, see [Several majors at once](new-versions.md#several-majors-at-once) |
| `steps` | major | `minor`: no minor version is skipped either; `listed`: none that `tags` names, see [Temporal](program-groups.md#tools-in-another-image-and-no-minor-version-skipped-temporal); needs `tags` |
| `follow` | false | without `--to`: find the newest version in `tags`, see [New versions by themselves](new-versions.md#new-versions-by-themselves) |
| `version` | none | command run in the image that prints its version, for images whose tag does not say it. `convert: postgres` knows its own |
| `build` | none | command on this machine that builds `$OWNERSUPDATE_IMAGE` of version `$OWNERSUPDATE_TAG`, with `local_image` |
| `withdrawn` | none | versions never to install, for example ones the maker took back |

## Counts that must not fall

A new version can start successfully with incomplete data. `counts` defines the values to compare:

```yaml
    app:
      counts:
        orders: app-cli count orders                                   # inside the container; must print a number
        rows: {in: db, run: "psql -U app -Atc 'select count(*) from orders'"}    # inside a service named in `with`
```

The numbers are taken before the stop and again after the update. When one is lower, the update is rolled back. A service that keeps
data and has no `counts` gets a WARNING every time, because such a loss would not be noticed.
If entries expire by themselves, as in a cache, allow that with `count_drop: 5` (percent).
