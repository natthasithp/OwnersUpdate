# Changelog

## 0.6.0

**For users of 0.5.0:** all settings and commands of 0.5.0 are still there. What behaves differently without a change of settings:

- `follow` can choose another version than 0.5.0 did: the newest fix of the present minor while a newer minor waits or has failed, and of
  several builds of one version the one built last.
- Tags with text before the version (`release-1.2.3`) follow the policy and the waiting days as other versions do. Before, `policy: minor` refused
  them, and `policy: all` took every step for a new major.
- The age of a release is asked from the registry before the download. This needs `docker buildx`; without it, or with a `security` command, the
  image is pulled first, as before.
- For scripts that use the Python code: `Project.set_image()` and `project.stops()` work as in 0.5.0. Inside they are now `set_images()`, for
  several services at once, and `way()`. Functions whose names begin with `_`, and `copies.build()`, have changed.

**Not proven:** the tests use small, invented data only, and this version has not yet run for long on programs with real data. Try each program
on a copy of your own data first (`plan`, `trial`, `drill`), and keep a backup of your own. After a new major of PostgreSQL, rows are compared by
number and large objects by size, not by content.

What is new:

- `steps: minor`: no minor version is skipped; each one in between is an update of its own, with its own trial, check and way back. When one
  is not to be had, nothing starts.
- `migrate` can name another image, `{image, run}`, for programs whose schema tool is not in the server's image. It runs as the service.
- `follow` also works for tags that end with a commit, like `2026.12.26-b034a411c`.
- README: programs that keep no data, such as a proxy or a search engine. They needed no new setting.
- `together`: services on one image (web, workers, scheduler) change version, are checked and go back as one. An image line in a shared `x-...`
  block can be changed now.
- `migrate`: commands of the new version that work on the data before it starts. When one fails, or is cut off, version and data go back.
- `convert: postgres`: a new PostgreSQL major by dump and restore, away from the real data: the old version runs on the unpacked backup, the new
  one takes everything over, and names, structure, rights and row counts must be the same before anything is replaced. Other programs can
  bring commands of their own.
- `caches`: started empty with every change of version. Without it a restored ERPNext 15 could not read what 16 had left in Redis.
- A trial also goes back on the copy when `together`, `migrate` or `convert` is used (`trial_back`).
- `dumps` with `in`: they run inside a service, and a trial can load them into its copy.
- `follow`: finds the newest version by itself, one major at a time; a major that waits or failed does not hold back the present one's fixes.
- `major_from`: never an x.0. `version` and `build`: policy and waiting days also for images built here. `check` can ask another container of the group.
- Containers of a group are stopped side by side, no longer one after the other.
- The start order (`depends_on`) is kept in a copy.
- When containers do not start, the reason names them, also when Compose does not.
- `plan` says which version an update would take now, and what waits and why; it pulls nothing. In JSON: `next`, `status`, `waiting`.
- The age of a release is asked from the registry before anything is downloaded.
- `follow` also takes the newest version of the present minor while a newer minor waits or has failed here.
- `steps: listed` takes every minor version that `tags` names, for programs that leave out numbers.
- Versions with text before them, and dates with dashes, are read (`release-1.2.3`, `RELEASE.2026-12-01T10-20-30Z`). With `policy: minor` such tags
  were refused before; with `policy: all` every step counted as a new major.
- Of several builds of one day, `follow` takes the one built last, not any one.
- The digest that is written down is the one just pulled; an image with several digests could get an older one.
- `together` may have services with another image of the same program.
- `dumps` can say `in: {project, service}`: a trial then works with a database of another compose project.
- A `check` with `image` looks from outside, on a copy too.
- After a new major of PostgreSQL, the whole structure is compared as well: defaults, function bodies, views, comments, and the size of every
  large object. Before, a change in one of these was not noticed. A database without the schema `public` is no longer refused.
- Another container that ends at the very moment it is looked at no longer makes an update fail.
- A new major of PostgreSQL needs less room: two to three times the data instead of up to six.
- Going on after a crash also knows runs of 0.5.0. A version that failed under 0.5.0 stays known as failed.
- Tests with real upgrades and forced failures of PostgreSQL, ERPNext, Temporal, Traefik, node-exporter, SearXNG and Ollama, on GitHub, every
  Monday with the newest versions of the first three.

## 0.5.0

- `tags`: a jump over several majors goes through the newest version of every major in between, one update after the other, each with its
  own copy, check and way back. The first one that fails ends it, and the service stays on the last version that was well. Without this
  setting nothing changes. The idea of going step by step comes from Palier; the code is our own.
- README: who this is made for, and what it does every night on our own server.

## 0.4.0

Some of these ideas come from [Belay](https://github.com/joel/belay) by joel; the code is our own.

- **Changed:** an update is tried on a copy first by itself when a copy is possible (`trial: auto`). The service is then stopped twice,
  shortly each time, and needs room for one more copy. `trial: false` or `--no-trial` brings the old behaviour back.
- **Changed:** a version that failed here, also in a trial, is not tried again by itself: "waiting", exit code 0. `--again` tries it.
- `continue` also finishes a run that was cut off after the new version had started: a new version that is well stays, with all that was
  written since. When it is not well, nothing is touched and you choose. Without a name it does every service, for a job at start-up.
- `update` finishes a run that was cut off instead of refusing, and starts no new update that time.
- A docker command that outlives a killed run keeps the lock, so that nothing else starts beside it.
- A WARNING when a service keeps data and has no `counts`, and when a dump has no `list`. In the JSON output: `warnings`.
- `dumps`: `list` finds what a new version left behind after going back. A dump that was damaged since is not loaded. The README has
  commands for PostgreSQL and MariaDB that leave nothing behind.
- Fixed: going back could stop with "needs you" when the new version crashed and restarted all the time, because Docker cannot stop
  or change a container in the middle of a restart. It is now tried again.
- `keep` that was cut off or did not go well is never turned around by `continue`. An update that could not even start the old version
  again no longer lets `continue` put the older copy over newer data.
- `continue` asks first when a run was cut off before going back had begun: the new version may have taken in data since.

## 0.3.0

- `local_image`: update a service whose image is built on this machine. Both images keep a name of their own, so the way back stays
  open after the next build and after a prune. Such an image is never pulled.
- `check_timeout`: a check may take longer than 60 seconds, for example the first question to a large database.
- **Changed:** `back` ends with exit code 0 when the old version and its data are back. It was 1, the code for an update that failed.

## 0.2.0

- `trial` and `update --trial` (setting `trial`): the new version runs on a copy of the data first, in a network without a way out.
- `drill`: a fire drill on a copy, an update that fails on purpose and the way back. `drill --copy last` tests a kept backup.
- `counts`: numbers that must not be lower after the update, or it is rolled back.
- **Changed:** a new minor or patch version now waits until it is 3 days old and a major one 7 days (result "waiting", exit code 0).
  `--security` or the setting `security` installs a security fix at once. `minor_wait_days: 0` and `patch_wait_days: 0` bring the
  old behaviour back. The Renovate rules follow.
- There must be room for the new image before it is pulled.
- An update is refused when the way back is not open: the old image or a file the service starts with is gone.
- Fixed: a `$` in a setting in the compose file (written `$$`) reached the shell as `$$`.
- README: a check runs again on the old version after a roll-back, so it must only read.

## 0.1.0

First release.

- `update` pulls the image, stops the service, copies its data, starts the new version and checks it. When the check fails,
  the old version and the old data come back.
- A backup is read back and compared file by file before anything else happens. A restore unpacks beside the present data and
  swaps by renaming; cut off anywhere, `continue` goes on.
- `back`, `keep`, `list`, `forget`, and `plan`, which changes nothing.
- `renovate` writes the Renovate rules from the same policy the updater obeys.
- Alpha: try it on a copy first. The fixes made after an independent check are proven only by our own tests.
