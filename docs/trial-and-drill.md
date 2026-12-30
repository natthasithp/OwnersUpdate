# Trial, drill and a run that was cut off

How an update is tried on a copy first, how the way back is practised, and what happens after a crash.

[Back to the main page](../README.md)

## Trial and drill: first on a copy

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
  can be tried when they say [`in` which service](shared-databases.md#a-database-that-others-use-too-dumps) they run.
- With `together`, `migrate` or `convert` a trial also goes back again on the copy, and passes only when the old version runs there
  with the old data. `trial_back: true` does that for every service, `false` for none.
- It needs Docker 28 or newer, room for one more copy and the data unpacked (a drill: three copies and twice the data unpacked),
  and the memory for a second container meanwhile. When there is no room, it refuses first.
- While it runs, the settings of the service, passwords included, lie in a file only you can read. It is deleted afterwards.

## A check from outside

```yaml
      check:
        - {image: "curlimages/curl:8.11.1", run: "curl -fsS http://app:8080/health | grep -q ok"}
```

With `image`, the command runs in a container of its own, on the networks of the service: on the real one after an update, and beside the
copy in a trial, whose network has no other way in. It reaches the service by its name in the compose file, or as `$$OWNERSUPDATE_HOST`,
which is `127.0.0.1` for a service on the network of the machine. The image needs a shell; it is pulled once, before anything stops.
Unlike `check_host` it does not go through this machine's ports, or a proxy in front.

## Cut off by a crash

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
