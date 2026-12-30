# A database that other programs use too

For a service whose database has to keep running for others.

[Back to the main page](../README.md)

## A database that others use too: `dumps`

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
