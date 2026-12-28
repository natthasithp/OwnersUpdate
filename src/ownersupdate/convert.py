"""Carry the data over a new major that cannot read the old files, like PostgreSQL's.

Nothing here touches the service or its data. The service is stopped and its checked copy ("before") exists. Then, without network:
* that copy is unpacked into a scratch volume, and the OLD version runs on it: so the way back is proven to start, too;
* the NEW version starts on an empty scratch volume, and `run` carries everything over inside its container, where the socket
  folder of the old one (`share`) is at /ownersupdate-old;
* the new one is stopped, and a new container is made from what is in its volume: only what lies there counts;
* `compare` is asked in both, and must print the same lines;
* `verify` is asked in the new one, and must print nothing;
* the new volume becomes the backup "converted", which update.py swaps in the way it puts back any backup.

The setting `convert` is the name of a recipe below, or the same keys for another program:
  run      carries the data over; runs in the new container, the old one's `share` is at /ownersupdate-old
  share    the folder with the socket of the program (/run/mysqld)
  ready    ends with 0 when the program answers; asked in both
  compare  prints what must be the same: names, structure, counts; asked in both, the order of the lines does not matter. A line with
           "at least: " in it ends with a number that may be higher afterwards
  verify   may be left out: prints what is not as it should be; asked in the new container after its restart, when the old one is gone. What
           `run` left in /ownersupdate-old is still there
  refuse   may be left out: prints what `run` cannot carry over, asked in the old one first; one line, and nothing is converted
  empty    container paths that are covered by an empty folder, like scripts that would fill a new database
  shell    the shell for these commands, sh
  env      environment only the new one gets while it is filled
"""
import json
import os
import time
from collections import Counter

from . import copies
from .project import Refused, docker, inspect, sh, tail

OLD = "/ownersupdate-old"

# who we are, and in which database one can always be: `postgres` may have been dropped
PG = r"""set -euo pipefail
export PGUSER="${POSTGRES_USER:-$(cat "${POSTGRES_USER_FILE:-/dev/null}")}"; export PGUSER="${PGUSER:-postgres}"
export PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "${POSTGRES_PASSWORD_FILE:-/dev/null}")}" PGOPTIONS="-c statement_timeout=0 -c lock_timeout=0"
q() { local db=${1//\\/\\\\}; shift; psql -XAtq -v ON_ERROR_STOP=1 "$@" -d "dbname='${db//\'/\\\'}'"; }
"""

# What a dump does not carry, or not surely: better refused than lost. One line for each, nothing when all is well.
PG_REFUSE = r"""
select 'tablespace ' || spcname from pg_tablespace where spcname not in ('pg_default', 'pg_global')
union all select 'replication slot ' || slot_name from pg_replication_slots
union all select 'subscription ' || subname from pg_subscription
union all select 'prepared transaction ' || gid from pg_prepared_xacts
union all select 'database ' || datname || ', which lets nobody in' from pg_database where (not datallowconn or datconnlimit = -2) and datname <> 'template0'
"""

# The structure of one database as pg_dump writes it: defaults, function bodies, views, comments, rights and all the rest
PG_SCHEMA = PG + r"""
schema() { local db=${1//\\/\\\\}; shift
  local -a no=(); if pg_dump --help | grep -q -- --no-statistics; then no=(--no-statistics); fi
  pg_dump "$@" --schema-only ${no[@]+"${no[@]}"} -d "dbname='${db//\'/\\\'}'" | { grep -vE '^(-- Dumped (from|by) |\\(un)?restrict )' || true; }; }
"""

PG_RUN = PG_SCHEMA + r"""
old=(-h /ownersupdate-old)
public="select 1 from pg_namespace where nspname = 'public'"

# a new server has databases of its own; the ones the old one does not have go
q template1 "${old[@]}" -c "select datname from pg_database where datname <> 'template0' order by datname" > /tmp/ou-dbs
q template1 -c "select format('drop database %I', datname) from pg_database where not datistemplate and datname <> 'postgres'" | q template1 -f -

me=$(q template1 -c "select quote_ident(current_user)")
{ pg_dumpall "${old[@]}" -l template1 --globals-only | grep -vxF "CREATE ROLE $me;"; } | q template1 -o /dev/null -f -

while IFS= read -r db; do
  esc=${db//\\/\\\\}; via=template1; [ "$db" != template1 ] || via=postgres
  echo "database $db"
  pg_dump "${old[@]}" -Fc -d "dbname='${esc//\'/\\\'}'" | pg_restore --clean --if-exists --create --exit-on-error -d "$via"
  # a new database has the schema `public`; one where it was removed does not get it back
  [ -n "$(q "$db" "${old[@]}" -c "$public")" ] || q "$db" -c 'drop schema public' 2> /dev/null
done < /tmp/ou-dbs
grep -qx postgres /tmp/ou-dbs || q template1 -c 'drop database postgres'
vacuumdb --all --analyze-only --quiet

# for `verify`, when the old server is gone
cp /tmp/ou-dbs /ownersupdate-old/ou-dbs; n=0
while IFS= read -r db; do n=$((n + 1)); schema "$db" "${old[@]}" > /ownersupdate-old/ou-schema-$n; done < /tmp/ou-dbs

# the settings: ALTER SYSTEM, lines changed in postgresql.conf, and who may log in
set_of() { q template1 "$@" -c "select name || ' = ' || quote_literal(setting) from (select distinct on (name) name, setting, seqno
  from pg_file_settings f where applied and name not in ('data_directory', 'config_file', 'hba_file', 'ident_file', 'external_pid_file')
  and starts_with(sourcefile, current_setting('data_directory') || '/') and (sourcefile like '%/postgresql.auto.conf') = $which
  order by name, seqno desc) s order by name collate \"C\""; }
which=true; set_of "${old[@]}" > /tmp/ou-auto
which=false; set_of "${old[@]}" > /tmp/ou-conf; set_of > /tmp/ou-fresh
dir=$(q template1 -c "show data_directory")
cat /tmp/ou-auto >> "$dir/postgresql.auto.conf"
{ grep -vxFf /tmp/ou-fresh /tmp/ou-conf || true; } > /tmp/ou-mine
if [ -s /tmp/ou-mine ]; then { echo; echo "# carried over from the old major by ownersupdate"; cat /tmp/ou-mine; } >> "$dir/postgresql.conf"; fi
for f in hba ident; do
  for w in old new; do
    at=(); [ $w = new ] || at=("${old[@]}")
    q template1 ${at[@]+"${at[@]}"} -c "select encode(pg_read_binary_file(current_setting('${f}_file')), 'base64')
      where starts_with(current_setting('${f}_file'), current_setting('data_directory') || '/')" > /tmp/ou-$w
  done
  [ ! -s /tmp/ou-old ] || base64 -d /tmp/ou-old > "$dir/pg_$f.conf"
done
"""

# Majors write the same view or default in different words. So when the text differs, the old structure is loaded into an empty database of the
# new server, which then writes both in its own words.
PG_VERIFY = PG_SCHEMA + r"""
differ() { LC_ALL=C sort "$1" > /tmp/ou-a; LC_ALL=C sort "$2" > /tmp/ou-b
  LC_ALL=C comm -23 /tmp/ou-a /tmp/ou-b | sed 's/^/missing: /'; LC_ALL=C comm -13 /tmp/ou-a /tmp/ou-b | sed 's/^/not there before: /'; }
n=0
while IFS= read -r db; do
  n=$((n + 1)); was=/ownersupdate-old/ou-schema-$n
  [ -s $was ] || { echo "in $db: its structure before is not known"; continue; }
  schema "$db" > /tmp/ou-now
  if cmp -s $was /tmp/ou-now; then continue; fi
  q template1 -c "drop database if exists ownersupdate_check" 2> /dev/null
  enc=$(q "$db" -c "show server_encoding")
  q template1 -c "create database ownersupdate_check template template0 encoding '$enc' lc_collate 'C' lc_ctype 'C'"
  [ -n "$(q "$db" -c "select 1 from pg_namespace where nspname = 'public'")" ] || q ownersupdate_check -c 'drop schema public'
  if q ownersupdate_check -o /dev/null -f $was 2> /tmp/ou-error; then schema ownersupdate_check > /tmp/ou-was
  else cp $was /tmp/ou-was; echo "in $db: the old structure cannot be loaded for comparison: $(tail -n 1 /tmp/ou-error)"; fi
  differ /tmp/ou-was /tmp/ou-now | while IFS= read -r l; do printf 'in %s: %s\n' "$db" "$l"; done
  q template1 -c "drop database ownersupdate_check with (force)"
done < /ownersupdate-old/ou-dbs
"""

# Everything of a server and of one database that must be there again; what belongs to an extension follows its version.
PG_SERVER = r"""
select 'role ' || quote_ident(rolname) || ' ' || concat_ws(' ', rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin, rolreplication,
  rolbypassrls, rolconnlimit, rolvaliduntil, md5(rolpassword)) from pg_authid where rolname !~ '^pg_';
select 'member ' || r.rolname || ' <- ' || m.rolname || ' ' || a.admin_option from pg_auth_members a join pg_roles r on r.oid = a.roleid
  join pg_roles m on m.oid = a.member where m.rolname !~ '^pg_';
select 'database ' || quote_ident(datname) || ' ' || concat_ws(' ', pg_get_userbyid(datdba), pg_encoding_to_char(encoding), datcollate, datctype,
  datistemplate, datallowconn, datconnlimit) from pg_database;
select 'setting ' || coalesce((select datname from pg_database d where d.oid = setdatabase), '*') || ' ' ||
  coalesce((select rolname from pg_roles r where r.oid = setrole), '*') || ' ' || c from pg_db_role_setting, unnest(setconfig) c;
select 'server setting ' || name || ' ' || setting from pg_file_settings where applied and sourcefile like '%/postgresql.auto.conf';
select 'grant database ' || quote_ident(datname) || ' ' || case grantee when 0 then 'public' else pg_get_userbyid(grantee) end || ' ' ||
  concat_ws(' ', privilege_type, is_grantable) from pg_database, aclexplode(coalesce(datacl, acldefault('d', datdba))) where grantee <> datdba;
select 'login rules ' || md5(pg_read_file(current_setting('hba_file'))) || ' ' || md5(pg_read_file(current_setting('ident_file')));
"""
PG_DB = r"""
create temp view own as select classid, objid from pg_depend where deptype = 'e';
create temp view ns as select oid, nspname from pg_namespace n where nspname !~ '^pg_' and nspname <> 'information_schema';
create temp view rel as select c.*, n.nspname from pg_class c join ns n on n.oid = relnamespace
  where not exists (select from own where classid = 'pg_class'::regclass and objid = c.oid);
select 'extension ' || extname from pg_extension;
select 'schema ' || quote_ident(nspname) from ns;
select 'relation ' || format('%I.%I', nspname, relname) || ' ' || concat_ws(' ', relkind, relpersistence, pg_get_userbyid(relowner), relrowsecurity,
  case when relkind = 'm' and not relispopulated then 'not filled' end) from rel;
select 'column ' || format('%I.%I.%I', nspname, relname, attname) || ' ' || format_type(atttypid, atttypmod) || ' ' || attnotnull
  from pg_attribute join rel on rel.oid = attrelid where attnum > 0 and not attisdropped and relkind in ('r', 'p', 'v', 'm', 'f', 'c');
select 'index ' || format('%I.%I', nspname, relname) || ' ' || indisvalid || indisunique from pg_index join rel on rel.oid = indexrelid;
select 'constraint ' || coalesce(c.conrelid::regclass::text, '') || ' ' || quote_ident(conname) || ' ' || contype::text || convalidated
  from pg_constraint c join ns on ns.oid = connamespace where contype <> 'n'
  and not exists (select from own where classid = 'pg_constraint'::regclass and objid = c.oid)
  and not exists (select from own where classid = 'pg_class'::regclass and objid = c.conrelid);
select 'trigger ' || tgrelid::regclass || ' ' || quote_ident(tgname) || ' ' || tgenabled::text from pg_trigger where not tgisinternal;
select 'policy ' || polrelid::regclass || ' ' || quote_ident(polname) from pg_policy;
select 'function ' || p.oid::regprocedure || ' ' || pg_get_userbyid(proowner) || ' ' || md5(prosrc) from pg_proc p join ns on ns.oid = pronamespace
  where not exists (select from own where classid = 'pg_proc'::regclass and objid = p.oid);
select 'type ' || format('%I.%I', nspname, typname) || ' ' || typtype::text from pg_type t join ns on ns.oid = typnamespace where typtype in ('d', 'e', 'r')
  and not exists (select from own where classid = 'pg_type'::regclass and objid = t.oid);
select 'enum ' || format_type(enumtypid, null) || ' ' || string_agg(quote_literal(enumlabel), ',' order by enumsortorder) from pg_enum group by enumtypid;
select 'grant ' || what || ' ' || case grantee when 0 then 'public' else pg_get_userbyid(grantee) end || ' ' || concat_ws(' ', privilege_type, is_grantable)
  from (select 'relation ' || format('%I.%I', nspname, relname) as what, relowner as owner, relacl as acl from rel
    union all select 'schema ' || quote_ident(n.nspname), n.nspowner, n.nspacl from pg_namespace n join ns on ns.oid = n.oid
    union all select 'function ' || p.oid::regprocedure, proowner, coalesce(proacl, acldefault('f', proowner)) from pg_proc p join ns on ns.oid = pronamespace
      where not exists (select from own where classid = 'pg_proc'::regclass and objid = p.oid)
    union all select 'large object ' || oid, lomowner, lomacl from pg_largeobject_metadata
    union all select concat_ws(' ', 'later', defaclobjtype, pg_get_userbyid(defaclrole), defaclnamespace::regnamespace), defaclrole, defaclacl from pg_default_acl
  ) x, aclexplode(acl) where grantee <> owner;
select 'publication ' || quote_ident(pubname) from pg_publication;
select 'event trigger ' || quote_ident(evtname) from pg_event_trigger;
select 'large objects ' || concat_ws(' ', count(*), 'of', sum(size), 'bytes', md5(sum(('x' || substr(md5(concat_ws(' ', oid, size, who)), 1, 15))::bit(60)::bigint)::text))
  from (select m.oid, pg_get_userbyid(lomowner) as who, coalesce((select max(pageno::bigint * (current_setting('block_size')::int / 4) + length(data))
    from pg_largeobject where loid = m.oid), 0) as size from pg_largeobject_metadata m) x;
select format('select %L || last_value || '' '' || is_called from %I.%I', format('sequence %I.%I ', nspname, relname), nspname, relname)
  from rel where relkind = 'S' \gexec
select format('select %L || count(*) from only %I.%I', format('rows %I.%I ', nspname, relname), nspname, relname) from rel where relkind = 'r' \gexec
select format('select %L || count(*) from only %I.%I having count(*) > 0', format('at least: extension rows %I.%I ', n.nspname, c.relname), n.nspname,
  c.relname) from pg_class c join pg_namespace n on n.oid = c.relnamespace where c.relkind = 'r' and c.relpersistence <> 't'
  and exists (select from own where classid = 'pg_class'::regclass and objid = c.oid) \gexec
"""
PG_COMPARE = PG + r"""
printf '%s' "$SERVER" | q template1 -f -
q template1 -c "select datname from pg_database where datname <> 'template0'" > /tmp/ou-dbs
while IFS= read -r db; do printf '%s' "$DB" | q "$db" -f - | while IFS= read -r l; do printf 'in %s: %s\n' "$db" "$l"; done; done < /tmp/ou-dbs
"""


def _with(script, **parts):
    """the script with these texts in its environment"""
    for k, v in parts.items():
        assert "OU_END" not in v
        script = "%s=$(cat <<'OU_END'\n%s\nOU_END\n)\n%s" % (k, v.strip("\n"), script)
    return script


RECIPES = {"postgres": {
    "shell": "bash",
    "version": "postgres -V",
    "share": "/var/run/postgresql",
    # the entrypoint starts a server that only listens on its socket while it fills a new folder; the real one listens on TCP
    "ready": PG + "pg_isready -q -h localhost && q template1 -c 'select 1' > /dev/null",
    "refuse": _with(PG + 'q template1 -c "$REFUSE"', REFUSE=PG_REFUSE),
    "run": PG_RUN,
    "verify": PG_VERIFY,
    "compare": _with(PG_COMPARE, SERVER=PG_SERVER, DB=PG_DB),
    "empty": ["/docker-entrypoint-initdb.d"],
    "env": {"POSTGRES_HOST_AUTH_METHOD": "trust"}}}


def recipe(setting):
    return dict({"shell": "sh", "empty": [], "env": {}}, **(RECIPES[setting] if isinstance(setting, str) else setting or {}))


def scratch(run):
    """what copies.sweep() finds the scratch volumes and containers by"""
    return copies.name_of(run, "ou-stage")


def refuse(p, run):
    """Refused, before anything is stopped, when the old and the new version could not run beside the service"""
    if not run["mounts"]:
        raise Refused("%s has no data that could be converted" % run["service"])
    if any(m["type"] != "volume" and "," in m["source"] for m in run["mounts"]):
        raise Refused("a comma in the data folder of %s" % run["service"])
    copies._service(p, run, run["service"], "-")


def carry(up, run):
    """the backup "converted" in the folder of the run, made from its backup "before"; Broken with the reason when it does not work"""
    from .update import Broken
    c, name = recipe(up.p.settings(run["service"])["convert"]), scratch(run)
    copies.sweep(run, "ou-stage")
    path = os.path.join(run["folder"], "stage.yaml")

    def compose(*args, timeout=900):
        return sh(["docker", "compose", "-p", name, "-f", path, *args], timeout=timeout)

    def ask(which, what, timeout=run["work_timeout"]):
        return compose("exec", "-T", which, c["shell"], "-c", c[what], timeout=timeout)

    def start(which):
        r = compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", which)
        end = time.monotonic() + run["health_wait"]
        while r.returncode == 0:
            time.sleep(1)
            r = ask(which, "ready", 60)
            if r.returncode == 0:
                return
            state = docker("inspect", "--format", "{{.State.Status}}", box(which))
            if state != "running" or time.monotonic() > end:
                r = compose("logs", "--no-color", "--no-log-prefix", "--tail", "8", which)
                raise Broken("the %s version does not start on %s (%s): %s" % (which, "the copy" if which == "old" else "its converted data", state, tail(r)))
            r.returncode = 0
        raise Broken("the %s version cannot be started beside the service: %s" % (which, tail(r)))

    def box(which):
        return docker("ps", "-aq", "--filter", "label=com.docker.compose.project=" + name, "--filter", "label=com.docker.compose.service=" + which)

    def stop(which):
        docker("stop", "-t", str(max(600, run["stop_wait"])), box(which), timeout=1200)
        code = inspect(box(which))[0]["State"]["ExitCode"]
        if code == 137:
            raise Broken("the %s version was killed before it had written everything" % which)

    def lines(which):
        r = ask(which, "compare")
        if r.returncode or not r.stdout.strip():
            raise Broken("looking at what the %s version holds failed: %s" % (which, tail(r)))
        with open(os.open(os.path.join(run["folder"], "holds.%s.txt" % which), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            fh.write(r.stdout)
        return Counter(r.stdout.splitlines())
    try:
        _write(up, run, c, name, path)
        old, new = ([{"type": "volume", "source": "%s-%s%d" % (name, w, i), "path": m["path"]} for i, m in enumerate(run["mounts"])] for w in ("old", "new"))
        for m in old + new + [{"source": name + "-share"}]:
            docker("volume", "create", "--label", "%s=%s" % (copies.LABEL, name), m["source"])
        up._helper(dict(run, mounts=old), "unpack", "before")
        up.log("%s: converting: the old version starts on a copy of its data" % run["service"])
        start("old")
        if "refuse" in c:
            r = ask("old", "refuse")
            if r.returncode or r.stdout.strip():
                raise Broken("the conversion would lose something: %s" % (tail(r) if r.returncode else ", ".join(r.stdout.splitlines())))
        was = lines("old")
        start("new")
        up.log("%s: converting: the new version takes the data over" % run["service"])
        r = ask("new", "run")
        with open(os.open(os.path.join(run["folder"], "convert.log"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            fh.write(r.stdout + r.stderr)
        if r.returncode:
            raise Broken("the data could not be carried over (exit code %d): %s" % (r.returncode, tail(r)))
        stop("old")
        stop("new")
        start("new")                                         # a new container: what does not lie in the volume is gone now
        now = lines("new")
        odd = _odd(was, now)
        if odd:
            raise Broken("after the conversion %d things are not as before: %s" % (len(odd), "; ".join(odd[:8])))
        if "verify" in c:
            r = ask("new", "verify")
            if r.returncode or r.stdout.strip():
                raise Broken("after the conversion the structure is not as before: %s" % (tail(r) if r.returncode else "; ".join(r.stdout.splitlines()[:8])))
        stop("new")
        docker("rm", "-f", "-v", box("old"))                 # room for the packed copy
        docker("volume", "rm", *[m["source"] for m in old])
        up._helper(dict(run, mounts=new), "backup", "converted")
        up.log("%s: converting: %d lines about the data are the same as before" % (run["service"], len(was)))
    finally:
        copies.sweep(run, "ou-stage")
        if os.path.exists(path):
            os.remove(path)                                  # may hold passwords


def _odd(was, now):
    """what is not as it was"""
    def split(lines):
        low = {x.rpartition(" ")[0]: int(x.rpartition(" ")[2]) for x in lines if "at least: " in x}
        return low, Counter({x: n for x, n in lines.items() if "at least: " not in x})
    (low, was), (low_now, now) = split(was), split(now)
    return (["missing: " + x for x in sorted((was - now).elements())] + ["not there before: " + x for x in sorted((now - was).elements())]
            + ["less than before: %s %d -> %d" % (x, n, low_now.get(x, 0)) for x, n in sorted(low.items()) if low_now.get(x, 0) < n])


def _write(up, run, c, name, path):
    """the compose file of the two: the service's own settings, without network, ports or restarts"""
    p, services = up.p, {}
    for which, image in (("old", run["image_id"]), ("new", run["new_id"])):
        s = copies._service(p, run, run["service"], image)
        covered = [c["share"].rstrip("/")] + [e.rstrip("/") for e in c["empty"]]
        for k in ("networks", "healthcheck"):
            s.pop(k, None)
        s["healthcheck"] = {"disable": True}
        s["network_mode"] = "none"
        s["volumes"] = [dict(v, source=v["source"].replace("copy", which)) if str(v.get("source", "")).startswith("copy") and v["type"] == "volume" else v
                        for v in s["volumes"] if v["target"].rstrip("/") not in covered]
        s["volumes"].append({"type": "volume", "source": "share", "target": c["share"] if which == "old" else OLD})
        s["tmpfs"] = [t for t in ([s["tmpfs"]] if isinstance(s.get("tmpfs"), str) else s.get("tmpfs") or [])
                      if t.split(":")[0].rstrip("/") not in covered] + list(c["empty"])
        if which == "new":
            s["environment"] = dict(s.get("environment") or {}, **c["env"])
        services[which] = s
    volumes = {"share": {"name": name + "-share", "external": True}}
    for which in services:
        volumes.update({"%s%d" % (which, i): {"name": "%s-%s%d" % (name, which, i), "external": True} for i in range(len(run["mounts"]))})
    doc = {"name": name, "services": services, "volumes": volumes}
    for kind in ("secrets", "configs"):
        used = {x["source"] for s in services.values() for x in s.get(kind) or []}
        doc[kind] = {k: v for k, v in (p.config.get(kind) or {}).items() if k in used}
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
