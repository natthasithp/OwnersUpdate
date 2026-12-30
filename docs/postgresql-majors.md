# A new PostgreSQL major

A new major version of PostgreSQL cannot read the data files of the previous one. This page describes the transfer of the data.

[Back to the main page](../README.md)

## A new major that cannot read the old files: PostgreSQL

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

- **It refuses** what a dump would lose: tablespaces, replication slots, subscriptions, prepared transactions, and databases that do not accept connections.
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
