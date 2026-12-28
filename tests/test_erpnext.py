"""ERPNext itself, with a custom app: real upgrades over a major, and real failures. Slow (a site takes two minutes to make), so only
with OU_REAL=1; in GitHub Actions each test is a job of its own (.github/workflows/real.yml)."""
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

import pytest
from conftest import Stack, sh

from ownersupdate import copies

pytestmark = pytest.mark.real
HERE = pathlib.Path(__file__).parent / "erpnext"
V15, V16 = os.environ.get("OU_ERPNEXT_OLD", "v15.129.5"), os.environ.get("OU_ERPNEXT_NEW", "v16.64.1")
PG = {"failed": ("v15.129.5", "v16.64.1"), "updated": ("v16.60.0", "v16.64.1")}         # fixed: what the makers support changes
FAST = "steady: 5, stop_wait: 20, major_wait_days: 0, minor_wait_days: 0, patch_wait_days: 0"


def run(*cmd, stdin=None, timeout=1500):
    r = subprocess.run(cmd, stdin=stdin, capture_output=True, text=True, timeout=timeout)
    assert r.returncode == 0, "%s\n%s\n%s" % (cmd, r.stdout[-3000:], r.stderr[-3000:])
    return r.stdout.strip()


def image(version, app="yes"):
    """the image somebody builds with a custom app in it"""
    name = "ou-test-erpnext:%s%s" % (version, "" if app == "yes" else "-without")
    run("docker", "build", "-q", "--build-arg", "BASE=frappe/erpnext:" + version, "--build-arg", "APP=" + app,
        "--build-arg", "PATCHES=" + ("invented.patches.leave_a_note" if version in (V16, PG["updated"][1]) else ""), "-t", name, str(HERE))
    return name


class Shop(Stack):
    """a site with a company, 20 customers, an invoice and a private file"""
    major_wait = "      major_wait_days: 30\n"

    def make(self, version, more="", change=lambda text: text):
        text = (HERE / "compose.yaml").read_text().replace("IMAGE", image(version)).replace("{reserve_gb: 1}", "{reserve_gb: 1, %s}" % FAST)
        assert self.major_wait in text
        self.file.write_text("name: %s\n" % self.name + change(text.replace(self.major_wait, more)))
        self.compose("up", "-d", "--wait", "db", "redis-cache", "redis-queue")
        self.compose("run", "--rm", "configurator")
        self.site()
        self.compose("up", "-d")
        with open(HERE / "seed.py") as fh:
            out = run("docker", "compose", "-f", str(self.file), "exec", "-T", "web", "sh", "-c", "cd sites && ../env/bin/python - shop.example",
                      stdin=fh)
        self.has = json.loads(out.splitlines()[-1])

    def site(self, *how):
        self.compose("run", "--rm", "-T", "web", "bench", "new-site", "shop.example", "--db-name", "shop", "--admin-password", "admin-pw",
                     "--install-app", "erpnext", "--install-app", "invented",
                     *(how or ("--mariadb-user-host-login-scope=%", "--db-root-username", "root", "--db-root-password", "root-pw")))

    def compose(self, *args):
        return run("docker", "compose", "-f", str(self.file), *args)

    def ask(self, doctype, name=""):
        """what the site itself answers, as a user of its API"""
        out = self.run("web", "curl -sS --retry 30 --retry-all-errors --retry-delay 2 -H 'Host: shop.example' -H 'Authorization: token "
                       "invented-key:invented-secret' 'localhost:8000/api/resource/%s?limit_page_length=0'" % "/".join([doctype] + [name] * bool(name)))
        assert '"data"' in out, out[-1500:]
        return json.loads(out)["data"]

    def is_whole(self, version):
        """every container runs this version, and the site has all it had"""
        up = self.updater()
        running = {n: up.p.container(n)["Image"] for n in ("web", "frontend", "websocket", "worker", "scheduler")}
        assert len(set(running.values())) == 1, running
        assert "erpnext  %s" % version.lstrip("v") in self.run("web", "bench --site shop.example list-apps").replace("erpnext ", "erpnext  ").replace("   ", "  ")
        assert len(self.ask("Customer")) == self.has["customers"] == 20
        if self.has["bill"]:
            bill = self.ask("Sales%20Invoice", self.has["bill"])
            assert (bill["grand_total"], bill["docstatus"], len(self.ask("GL%20Entry"))) == (37.5, 1, self.has["ledger"]) and self.has["ledger"] == 2
        assert self.run("web", "cat sites/shop.example/private/files/kept*.txt") == "a private file"
        assert "Login" in self.run("frontend", "curl -fsS localhost:8080/login")
        return [n["name"] for n in self.ask("Note")]


@pytest.fixture
def shop(tmp_path):
    s = Shop(tmp_path)
    yield s
    s.down()
    name = copies.name_of({"project": s.name, "service": "web"})
    assert not sh("docker", "ps", "-aq", "--filter", "name=" + name).stdout + sh("docker", "volume", "ls", "-q", "--filter", "name=" + name).stdout
    sh("docker", "run", "--rm", "-v", "%s:/x" % tmp_path, "alpine:3.21", "sh", "-c", "rm -rf /x/*")


def test_a_new_major_and_back(shop):
    """tried on a copy, with the way back there; then for real; the custom app comes along; and weeks later back all the same"""
    shop.make(V15)
    up = shop.updater(log=print)
    r = up.update("web", image(V16))
    assert r.status == "updated", r
    assert [(x["kind"], x["phase"], x["from"].split(".")[0], x["to"].split(".")[0]) for x in up.runs("web")] == [
        ("trial", "passed", V15[1:3], V16[1:3]), ("update", "ok", V15[1:3], V16[1:3])]
    notes = shop.is_whole(V16)
    assert len(notes) == 1                                   # what the custom app does in `bench migrate`, once
    r = up.back("web")
    assert r.status == "rolled back" and shop.is_whole(V15) == [], r


def test_failures_on_the_site_itself(shop):
    """no trial, so that each failure hits the real containers: an image without the custom app, a check that fails after the migration,
    and a kill in the middle of it"""
    shop.make(V15, "      trial: false\n")
    up, without = shop.updater(log=print), image(V16, app="no")
    r = up.update("web", without)
    assert r.status == "rolled back" and "migrate failed" in r.reason and "invented" in open(os.path.join(r.folder, "migrate-1.log")).read(), r
    assert shop.is_whole(V15) == []
    assert up.update("web", without).status == "waiting"     # not again every night

    text = shop.file.read_text()
    shop.file.write_text(text.replace("      check:\n", "      check:\n        - '! grep __version__ apps/erpnext/erpnext/__init__.py | grep -q 16'\n"))
    up = shop.updater(log=print)
    r = up.update("web", image(V16))
    assert r.status == "rolled back" and "check failed: ! grep" in r.reason, r
    assert shop.is_whole(V15) == [] and up.update("web", image(V16)).status == "waiting"

    p = subprocess.Popen([sys.executable, "-m", "ownersupdate", "-f", str(shop.file), "--state", str(shop.state), "update", "web", "--again",
                          "--to", image(V16)], stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, start_new_session=True)
    for line in p.stderr:
        if ": migrate: " in line:
            break
    once = "ownersupdate-once-%s-web" % shop.name
    end = time.monotonic() + 600
    while "Updating DocTypes" not in sh("docker", "logs", once).stdout:              # it is really changing the database
        assert p.poll() is None and time.monotonic() < end, "the migration was never seen at work"
        time.sleep(0.5)
    os.killpg(p.pid, signal.SIGKILL)
    p.wait(60)
    p.stderr.close()
    up = shop.updater(log=print)
    assert up.runs("web")[-1]["phase"] == "preparing"
    r = up.resume("web")
    assert r.status == "rolled back" and "cut off" in r.reason and shop.is_whole(V15) == [], r


def on_postgres(text):
    """the database is one of several on a PostgreSQL server that keeps running: it is dumped and loaded, not stopped"""
    a, b = text.index("  db:\n"), text.index("  redis-cache:\n    image")
    text = text[:a] + """  db:
    image: postgres:16.16
    environment: {POSTGRES_PASSWORD: root-pw}
    healthcheck: {test: [CMD, pg_isready, -h, localhost], interval: 2s, retries: 60}
    volumes: [db:/var/lib/postgresql/data]
""" + text[b:]
    a, b = text.index("      counts:\n"), text.index("      # --- to here")
    text = text[:a] + """      counts:
        customers: "bench --site shop.example execute frappe.db.count --args '[\\"Customer\\"]'"
      dumps:
        site:
          in: db
          save: "pg_dump -U postgres -Fc shop"
          check: "pg_restore -l > /dev/null"
          load: "pg_restore -U postgres -d template1 --clean --if-exists --create --exit-on-error"
          list: "psql -U postgres -d shop -Atc \\"select table_schema, table_name, column_name, data_type from information_schema.columns where table_schema not in ('pg_catalog', 'information_schema')\\""
          copy: {save: "pg_dumpall -U postgres --roles-only", load: "psql -q -U postgres -f -"}
""" + text[b:]
    return text.replace("db_port 3306", "db_port 5432").replace("with: [db, redis-queue]", "with: [redis-queue]")


def others(shop, sql):
    return shop.run("db", "psql -U postgres -d others -Atc \"%s\"" % sql)


@pytest.mark.parametrize("status", ["failed", "updated"])
def test_on_a_postgres_server_that_others_use_too(shop, status):
    """a minor step works. From 15 to 16 ERPNext's own migration fails on PostgreSQL (its makers support that only from 16 on): the trial
    finds it, and the site never notices"""
    (old, new), shop.site_of = PG[status], shop.site
    shop.site = lambda: shop.site_of("--db-type", "postgres", "--db-root-username", "postgres", "--db-root-password", "root-pw")
    shop.make(old, change=on_postgres)
    shop.run("db", "psql -U postgres -c 'create database others'")
    others(shop, "create table t (x int); insert into t values (1)")
    up = shop.updater(log=print)
    db = up.p.container("db")["State"]["StartedAt"]
    r = up.update("web", image(new))
    assert r.status == status, r
    if status == "failed":
        assert "migrate failed" in r.reason and [x["kind"] for x in up.runs("web")] == ["trial"], r
        assert up.update("web", image(new)).status == "waiting" and shop.is_whole(old) == []
    else:
        shop.is_whole(new)
        others(shop, "insert into t values (2)")             # what others write meanwhile stays when the site goes back
        r = up.back("web")
        assert r.status == "rolled back" and not r.warnings, r
        shop.is_whole(old)
        assert others(shop, "select count(*) from t") == "2"
    assert up.p.container("db")["State"]["StartedAt"] == db
