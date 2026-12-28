# Security

Please report a security problem privately through "Report a vulnerability" on the Security tab of the GitHub
repository, not in a public issue. Lost or wrongly restored data counts as one.

What to know before you run it:

- `ownersupdate` drives the `docker` command, so whoever may run it has the power of root on that machine.
- The commands in the settings (`check`, `check_host`, `dumps`, `migrate`, `convert`, `tags`, `build` and others) are run as written. Treat the compose file like a script.
- Backups are readable copies of your data. They are written with owner-only rights and are not encrypted.
- `convert: postgres` writes the names of databases, tables and roles, and MD5 sums of the stored password hashes, into `holds.*.txt` in the run's
  folder, readable only by you.
- The helper container that copies the data runs as root, without network, and sees only the data folders of the service
  and the backup folder.
- The package itself opens no network connection and sends nothing anywhere. `docker pull` does.
