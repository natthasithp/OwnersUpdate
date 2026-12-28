"""PostgreSQL itself over real majors, by dump and restore: a server with several databases, roles, extensions and odd names (seed.sql),
and real failures. Only with OU_REAL=1."""
import os
import pathlib
import re
import signal
import subprocess
import time

import pytest
from conftest import sh
from test_copies import left, started
from test_docker import killed

from ownersupdate import convert, update, worker

pytestmark = pytest.mark.real
OLD, NEW = os.environ.get("OU_POSTGRES_OLD", "postgres:17.12"), os.environ.get("OU_POSTGRES_NEW", "postgres:19.0")
SEED = pathlib.Path(__file__).parent / "seed.sql"
DATA = "/var/lib/postgresql/data"
TABLES = {"shop": ["public.orders", "stock.lines", "stock.scratch", "stock.totals"], "it's odd": ['"Odd ""Table"'], "postgres": ["in_the_first_database"]}


def server(stack, image=OLD, env=None, **settings):
    stack.write({"app": {"image": image, "environment": dict({"POSTGRES_PASSWORD": "pw", "PGDATA": DATA}, **(env or {})), "volumes": ["data:" + DATA],
                         "restart": "always", "healthcheck": {"test": ["CMD", "pg_isready", "-h", "localhost"], "interval": "1s", "retries": 90}}},
                {"app": dict({"convert": "postgres", "policy": "all", "skip": ["/var/lib/postgresql"], "major_wait_days": 0, "minor_wait_days": 0,
                              "patch_wait_days": 0, "stop_wait": 30, "health_wait": 120,
                              "check": ["psql -h localhost -U postgres -d shop -Atc 'select count(*) from orders' | grep -q '^20'"],
                              "counts": {"orders": "psql -U postgres -d shop -Atc 'select count(*) from orders'"}}, **settings)})
    text = stack.file.read_text().replace("-h localhost -U", "-U")
    stack.file.write_text(text)
    stack.up()
    with open(SEED) as fh:
        r = subprocess.run(["docker", "exec", "-i", stack.name + "-app-1", "psql", "-qXU", "postgres", "-v", "ON_ERROR_STOP=1"], stdin=fh,
                           capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    stack.run("app", "echo 'log_min_duration_statement = 1234' >> $PGDATA/postgresql.conf; "
                     "echo 'host all alice 10.0.0.0/8 scram-sha-256' >> $PGDATA/pg_hba.conf")
    return stack.updater(log=print)


def sql(stack, query, db="postgres", who="postgres"):
    r = subprocess.run(["docker", "exec", "-i", stack.name + "-app-1", "psql", "-XAtqU", who, "-v", "ON_ERROR_STOP=1", "-d",
                        "dbname='%s'" % db.replace("'", "\\'"), "-f", "-"], input=query, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def content(stack):
    """every row, as text: more than the counts the tool itself compares, and by another way"""
    return {(db, t): sql(stack, "select count(*), md5(string_agg(x::text, '|' order by x::text collate \"C\")) from %s x" % t, db)
            for db, tables in TABLES.items() for t in tables}


def is_whole(stack, version, had):
    assert sql(stack, "show server_version").startswith(version) and content(stack) == had
    assert sql(stack, "select convert_from(lo_get(4242), 'UTF8')", "shop") == "a large object"
    assert sql(stack, "select nextval('stock.tickets') > 105", "shop") == "t"
    assert sql(stack, "show work_mem; show log_min_duration_statement") == "9MB\n1234ms"
    assert "10.0.0.0/8" in stack.run("app", "cat $PGDATA/pg_hba.conf")
    # the password works, and so do the settings and rights that hang on role and database
    out = stack.run("app", "PGPASSWORD=alice-pass psql -h $(hostname -i) -U alice -d shop -Atc "
                             "\"select current_setting('work_mem'), current_setting('timezone'), count(*) from orders\"")
    assert out == "7MB|Asia/Bangkok|20000", out
    assert sh("docker", "exec", "-e", "PGPASSWORD=wrong", stack.name + "-app-1", "psql", "-h", stack.run("app", "hostname -i"), "-U", "alice", "-d", "shop",
              "-c", "").returncode


def major(image):
    return re.search(r":(\d+)", image).group(1)


@pytest.mark.parametrize("old", [OLD, "postgres:14-alpine"])
def test_a_new_major_and_back(stack, old):
    """also from Alpine to Debian, where other sort rules make copied index files wrong; new ones are made here"""
    up = server(stack, old, trial=True)
    had = content(stack)
    r = up.update("app", NEW)
    assert r.status == "updated" and [(x["kind"], x["phase"]) for x in up.runs("app")] == [("trial", "passed"), ("update", "ok")] and not left(stack), r
    is_whole(stack, major(NEW), had)
    lines = open(os.path.join(r.folder, "holds.old.txt")).read().splitlines()
    assert sorted(lines) == sorted(open(os.path.join(r.folder, "holds.new.txt")).read().splitlines()) and "in shop: rows public.orders 20000" in lines
    assert "role alice" in str(lines) and "pw" not in lines and worker.verify(r.folder, "before")["entries"] > 1000
    sql(stack, "insert into orders (name, amount) values ('after the update', 1)", "shop")
    r = up.back("app")
    assert r.status == "rolled back" and sql(stack, "select count(*) from orders", "shop") == "20000", r
    is_whole(stack, major(old), had)
    assert worker.verify(r.folder, "saved-2")["entries"] > 1000          # with the row that came later


def test_failures_on_the_server_itself(stack):
    """no trial, so that each failure hits the real server: a check that fails on the new major, and a kill in the middle"""
    up = server(stack, trial=False, check=["psql -U postgres -Atc 'show server_version' | grep -q '^%s'" % major(OLD)])
    had = content(stack)
    r = up.update("app", NEW)
    assert r.status == "rolled back" and "check failed" in r.reason and up.runs("app")[-1]["prepared"], r
    is_whole(stack, major(OLD), had)
    before = started(up, "app")
    assert up.update("app", NEW).status == "waiting" and started(up, "app") == before        # not again every night

    stack.file.write_text(stack.file.read_text().replace("grep -q '^%s'" % major(OLD), "grep -q ."))
    killed(stack, "takes the data over", signal.SIGKILL, "update", "app", "--to", NEW)
    up = stack.updater(log=print)
    assert up.runs("app")[-1]["phase"] == "preparing"
    end = time.monotonic() + 120
    while (r := up.update("app", NEW)).status == "refused" and time.monotonic() < end:       # a command of the killed run is still at work
        time.sleep(1)
    assert r.status == "rolled back" and "cut off" in r.reason, r
    is_whole(stack, major(OLD), had)
    assert convert.scratch(up.runs("app")[-1]) not in sh("docker", "ps", "-a").stdout + sh("docker", "volume", "ls").stdout
    r = up.update("app", NEW)
    assert r.status == "updated", r
    is_whole(stack, major(NEW), had)


@pytest.mark.parametrize("prepare, why", [
    ("select pg_create_physical_replication_slot('standby')", "replication slot standby"),
    ("create database closed; alter database closed allow_connections false", "database closed, which lets nobody in")])
def test_what_a_dump_would_lose_is_refused(stack, prepare, why):
    up = server(stack, trial=True)
    sql(stack, prepare)
    before = started(up, "app")
    r = up.update("app", NEW)
    assert r.status == "failed" and why in r.reason and not left(stack) and sql(stack, "show server_version").startswith(major(OLD)), r
    assert started(up, "app")[0][0] == before[0][0]          # the same container, only stopped for the copy


@pytest.mark.parametrize("lose, why", [
    ("q shop -c 'delete from stock.lines_0 where order_id = (select max(order_id) from stock.lines_0)'", "rows stock.lines_0"),
    ("q template1 -c 'drop role readers' || q shop -c 'drop owned by readers' && q template1 -c 'revoke readers from alice'", "readers"),
    ("q template1 -c 'drop database empty'", "missing: database empty"), ("q shop -c 'drop policy everybody on orders'", "missing: in shop: policy"),
    ("q shop -c 'revoke select on orders from readers'", "missing: in shop: grant relation public.orders readers SELECT"),
    ("q shop -c 'alter table orders alter at drop default'", "DEFAULT now()"),
    ("q shop -c \"create or replace function plain() returns int language sql as 'select 2'\"", "function plain()"),
    ("q shop -c \"create or replace view cheap as select id, name from orders where amount < 11\"", "(11)::numeric"),
    ("q shop -c \"comment on table orders is 'other'\"", "COMMENT ON TABLE public.orders"),
    ("q shop -c 'select lo_unlink(4242)'", "missing: in shop: large objects"), ("q shop -c 'select lo_truncate(lo_open(4242, 131072), 5)'", "large objects")])
def test_anything_missing_afterwards_is_noticed(stack, monkeypatch, lose, why):
    """one row, one role, one database, one rule, one right: the comparison finds each, and the server stays as it was"""
    monkeypatch.setitem(convert.RECIPES, "postgres", dict(convert.RECIPES["postgres"], run=convert.RECIPES["postgres"]["run"] + "\n" + lose))
    up = server(stack, trial=False)
    had = content(stack)
    r = up.update("app", NEW)
    assert r.status == "rolled back" and "not as before" in r.reason and why in r.reason and not up.runs("app")[-1]["attempts"], r
    is_whole(stack, major(OLD), had)


def test_an_image_built_here_with_its_own_extension(stack, request, monkeypatch):
    """by itself: a new major is found, built, held back as an x.0, tried, refused because its image lacks an extension, not tried again,
    and taken once the image is right"""
    name = stack.name + "-pg"
    request.addfinalizer(lambda: [sh("docker", "image", "rm", "-f", x) for x in sh("docker", "images", "-q", name).stdout.split()])
    (stack.dir / "invented.control").write_text("default_version = '1.0'\nrelocatable = true\n")
    (stack.dir / "invented--1.0.sql").write_text(
        "create table invented_config (x int); select pg_extension_config_dump('invented_config', ''); create table invented_own (x int);\n"
        "create function invented() returns int language sql as 'select 42';\n")
    files = "COPY invented.control invented--1.0.sql /usr/share/postgresql/%s/extension/\n"
    (stack.dir / "Dockerfile").write_text("ARG V\nFROM postgres:$V\n" + files % major(OLD))
    build = "docker build -q --build-arg V=$OWNERSUPDATE_TAG -t $OWNERSUPDATE_IMAGE %s" % stack.dir
    old, new = OLD.split(":")[1], NEW.split(":")[1]
    assert sh("env", "OWNERSUPDATE_TAG=" + old, "OWNERSUPDATE_IMAGE=%s:%s" % (name, old), "sh", "-c", build).returncode == 0
    more = {"local_image": True, "build": build.replace("$", "$$"), "tags": "echo %s %s" % (old, new), "follow": True, "major_from": int(new.split(".")[1]) + 1,
            "major_wait_days": 7, "trial": True}
    up = server(stack, "%s:%s" % (name, old), **more)
    sql(stack, "create extension invented; insert into invented_config values (7); insert into invented_own values (8)", "shop")
    had = content(stack)
    r = up.update("app")
    assert r.status == "nothing to do" and not up.runs("app"), r          # an early x.y is not even looked at
    stack.file.write_text(stack.file.read_text().replace('"major_from": %d' % more["major_from"], '"major_from": 0'))
    r = stack.updater().update("app")
    assert r.status == "waiting" and "waits 7 days" in r.reason, r
    (stack.dir / "Dockerfile").write_text("ARG V\nFROM postgres:$V\n")
    now = update.time.time
    monkeypatch.setattr(update.time, "time", lambda: now() + 8 * 86400)
    up = stack.updater(log=print)
    before = started(up, "app")
    r = up.update("app")
    assert r.status == "failed" and "invented" in r.reason and started(up, "app")[0][0] == before[0][0], r
    before = started(up, "app")
    assert up.update("app").status == "waiting" and started(up, "app") == before
    (stack.dir / "Dockerfile").write_text("ARG V\nFROM postgres:$V\n" + files % major(NEW))
    for x in sh("docker", "images", "-q", "%s:%s" % (name, new)).stdout.split():
        sh("docker", "image", "rm", "-f", x)
    r = up.update("app", again=True)                         # a dump leaves out what lies in a table that belongs to the extension
    assert r.status == "failed" and "less than before: in shop: at least: extension rows public.invented_own 1 -> 0" in r.reason, r
    sql(stack, "delete from invented_own", "shop")
    r = up.update("app", again=True)
    assert r.status == "updated" and sql(stack, "select invented()", "shop") == "42", r
    is_whole(stack, major(NEW), had)


def test_it_goes_by_the_version_in_the_image(stack):
    """a minor step is not converted, whatever the tags are called"""
    low = "postgres:17.9"
    up = server(stack, low, trial=False)
    had = content(stack)
    r = up.update("app", "postgres:17.12")
    assert r.status == "updated" and not up.runs("app")[-1]["convert"], r
    is_whole(stack, "17.12", had)
