"""Programs that keep no data of their own: the images themselves, updated, failing and going back. Only with OU_REAL=1; in GitHub
Actions a job of its own (.github/workflows/real.yml)."""
import os
import pathlib
import re
import socket
import subprocess

import pytest
from conftest import Stack, sh
from test_copies import left

pytestmark = pytest.mark.real
HERE = pathlib.Path(__file__).parent / "plain"
IMAGES = {"proxy": ("traefik", "v3.8.2", "v3.8.3"), "metrics": ("prom/node-exporter", "v1.12.1", "v1.13.1"),
          "search": ("searxng/searxng", "2026.12.25-06c57d66c", "2026.12.26-b034a411c"), "models": ("ollama/ollama", "0.40.25", "0.40.26")}
FAST = "steady: 3, stop_wait: 10, minor_wait_days: 0, patch_wait_days: 0"
ONLY_OLD = {"proxy": "traefik version | grep -qF 3.8.2", "metrics": "node_exporter --version 2>&1 | grep -qF 1.12.1",
            "search": "grep -rqF 06c57d66c /usr/local/searxng/searx/version_frozen.py", "models": "ollama --version | grep -qF 0.40.25"}
ON_A_COPY = ("search", "models")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return str(s.getsockname()[1])


class Plain(Stack):
    def make(self, service):
        repo, old, new = IMAGES[service]
        login = subprocess.run(["openssl", "passwd", "-apr1", "invented-pw"], capture_output=True, text=True, check=True).stdout.strip()
        text = (HERE / "compose.yaml").read_text().replace("OLD_" + service.upper(), old).replace("{reserve_gb: 0}", "{reserve_gb: 0, %s}" % FAST)
        text = text.replace("crane ls " + repo, "echo %s %s" % (old, new) + " | tr ' ' '\\\\n'")
        text = text.replace("PORT2", free_port()).replace("PORT", free_port()).replace("NAME", self.name).replace("LOGIN", login.replace("$", "$$"))
        self.file.write_text("name: %s\n" % self.name + re.sub(r"OLD_\w+", "latest", text))
        r = sh("docker", "compose", "-f", str(self.file), "up", "-d", "--quiet-pull", service, *["behind"] * (service == "proxy"))
        assert r.returncode == 0, r.stderr


@pytest.fixture
def plain(tmp_path):
    s = Plain(tmp_path)
    yield s
    s.down()


@pytest.mark.parametrize("service", IMAGES)
def test_a_bad_version_goes_back_and_a_good_one_stays(plain, service):
    plain.make(service)
    repo, old, new = IMAGES[service]
    text, up = plain.file.read_text(), plain.updater(log=print)
    was = up.p.container(service)

    def runs(tag):
        return "%s:%s" % (repo, tag) in up.p.container(service)["Config"]["Image"]
    if service == "models":
        plain.run("models", "echo weights > /root/.ollama/kept")

    # forced: a check that only the old version can pass, because the way back is checked too
    a = text.index("follow: true\n", text.index("    %s:" % service))
    bad = text[:a] + "check_timeout: 59\n      " + text[a:]
    if service == "proxy":
        bad = bad.replace("      check_host:", "      check: ['%s']\n      check_host:" % ONLY_OLD[service], 1)
    else:
        c = bad.index("      check: [", a) + len("      check: [")
        bad = bad[:c] + "'%s', " % ONLY_OLD[service] + bad[c:]
    plain.file.write_text(bad)
    up = plain.updater(log=print)
    r = up.update(service)
    print(r)
    if service in ON_A_COPY:                                 # found on the copy: the real one was never stopped
        assert r.status == "failed" and "check failed" in r.reason and up.p.container(service)["Id"] == was["Id"], r
    else:
        assert r.status == "rolled back" and "check failed" in r.reason and any("not tried on a copy" in w for w in r.warnings), r
    assert runs(old) and up.p.container(service)["Image"] == was["Image"]
    assert up.update(service).status == "waiting"            # not again every night

    plain.file.write_text(text.replace("%s:%s" % (repo, old), re.search(r"image: (%s:\S+)" % re.escape(repo), plain.file.read_text()).group(1)))
    up = plain.updater(log=print)
    r = up.update(service)
    print(r)
    assert r.status == "updated" and runs(new) and not left(plain), r
    assert up.update(service).status == "nothing to do"
    r = up.back(service)
    assert r.status == "rolled back" and runs(old), r
    if service == "models":
        assert plain.run("models", "cat /root/.ollama/kept") == "weights"
