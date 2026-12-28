# The first schema of both databases, made with the tools of the old version. Runs in the service `tools`.
set -e
cd /etc/temporal/schema/postgresql/v12
tool="temporal-sql-tool --plugin postgres12 --ep db -p 5432 -u temporal --pw invented-pw"
$tool --db temporal setup-schema -v 0.0
$tool --db temporal update-schema -d temporal/versioned
$tool --db temporal_visibility setup-schema -v 0.0
$tool --db temporal_visibility update-schema -d visibility/versioned
