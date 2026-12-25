# Changelog

## 0.1.0

First release.

- `update` pulls the image, stops the service, copies its data, starts the new version and checks it. When the check fails,
  the old version and the old data come back.
- A backup is read back and compared file by file before anything else happens. A restore unpacks beside the present data and
  swaps by renaming; cut off anywhere, `continue` goes on.
- `back`, `keep`, `list`, `forget`, and `plan`, which changes nothing.
- `renovate` writes the Renovate rules from the same policy the updater obeys.
- Alpha: try it on a copy first. The fixes made after an independent check are proven only by our own tests.
- On GitHub only, not on PyPI yet.
