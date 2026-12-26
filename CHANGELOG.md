# Changelog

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
