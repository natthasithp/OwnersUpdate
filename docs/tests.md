# Tests, and what they do not prove

[Back to the main page](../README.md)

```
pip install -e ".[test]"
pytest                  # without Docker
OU_DOCKER=1 pytest      # also starts and removes throw-away containers named ou-test-*, ou-copy-* and ou-stage-*
OU_REAL=1 pytest tests/test_postgres.py tests/test_erpnext.py tests/test_temporal.py tests/test_plain.py     # real upgrades: over an hour, 50 GB
```

[real.yml](https://github.com/natthasithp/OwnersUpdate/blob/main/.github/workflows/real.yml) runs the real upgrades on GitHub: with fixed versions
for every change, and every Monday with the newest that exist.

## What is not proven

- The servers in the tests are small and contain synthetic data: some MB, seconds of migration. The duration for hundreds of GB has not been measured.
- PostgreSQL: 14 (Alpine) and 17 to 19 in the official images, and the extensions that come with it. Extensions that need steps of their own
  around a restore (TimescaleDB), PostGIS, other people's images, and more than one server were not tried. That each row is *equal*
  is checked by the tests; an update itself compares the numbers of rows, not their content.
- ERPNext: 15 to 16 on MariaDB 11.8 with one site and one small custom app. Several sites and larger apps were not tried, nor new
  majors of MariaDB. **On PostgreSQL, ERPNext's own migration from 15 to 16 fails**; PostgreSQL is officially supported from 16 on. The trial finds
  that and the site stays as it was. A minor step of 16 on PostgreSQL works. In the tests ERPNext itself could not submit an invoice on
  PostgreSQL, neither 15.129 nor 16.60, so there the tests hold customers, notes and files, but no invoice.
- Temporal: 1.30 to 1.33 with PostgreSQL 17, one server container and open workflows without a worker. A worker that keeps working through an
  update, Elasticsearch, Cassandra, MySQL and a cluster of several servers were not tried.
- Programs without data: one run each of Traefik, node-exporter, SearXNG and Ollama. No GPU, and no model was loaded; in Traefik, no certificates.
- A power failure is simulated by killing processes; an actual power failure was not tested.
- The result depends on the quality of the checks. The function of every page and report of ERPNext is not verified.
