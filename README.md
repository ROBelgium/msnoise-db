# MSNoiseDB

A PostgreSQL server for [MSNoise](https://www.msnoise.org) that you run as a
normal user: no system privileges, no server administration. Use it when
several MSNoise workers run in parallel (SQLite cannot handle concurrent
writes).

[![Tests](https://github.com/ROBelgium/msnoise-db/actions/workflows/tests.yml/badge.svg)](https://github.com/ROBelgium/msnoise-db/actions/workflows/tests.yml)

## Install

MSNoiseDB needs the PostgreSQL binaries (`initdb`, `pg_ctl`, `psql`, ...) on
the `PATH`. The easiest is conda-forge:

```sh
conda install -c conda-forge postgresql
pip install msnoisedb
```

A system PostgreSQL works too (Debian/Ubuntu: add
`/usr/lib/postgresql/<version>/bin` to the `PATH`).

## Start and stop

```sh
mkdir ~/msnoisedb
cd ~/msnoisedb
msnoisedb start
```

The first start creates the cluster in `./postgres_data` and the user
`msnoise` (password `msnoise`). It prints the connection details:

```text
MSNoiseDB started.
Host     : localhost:5099
User     : msnoise
Password : msnoise
Data     : /home/me/msnoisedb/postgres_data
```

Later commands find the server from any folder (it remembers the data
directory per port). `--data-dir` or the `MSNOISEDB_DATA` variable choose
another one.

```sh
msnoisedb status
msnoisedb stop
```

## Databases

```sh
msnoisedb create-db msnoise_myproject
msnoisedb list-db
msnoisedb drop-db msnoise_myproject      # asks for confirmation
msnoisedb dump msnoise_myproject backup.dump
msnoisedb restore msnoise_copy backup.dump
```

Then, in the MSNoise project folder, `msnoise db init`:

```text
 [3] postgresql
Choice: 3
Hostname [localhost:5099]: localhost:5099
Database name [msnoise]: msnoise_myproject
Username [msnoise]: msnoise
Password: msnoise
```

## Security

- Only this machine can connect, always with a password (scram-sha-256).
- The PostgreSQL superuser has a random password, stored in
  `postgres_data/msnoisedb.json`, readable by you only.
- The default `msnoise` password is known to everybody. On a shared machine
  (cluster login node, lab server), set your own:
  `msnoisedb start --password ...`, and use it in `msnoise db init`.
- Workers on other machines (e.g. cluster compute nodes) need
  `msnoisedb start --allow 10.0.0.0/8` (your network). This opens the
  `msnoise` user to that network, so use a real password.
- Clusters created by MSNoiseDB 0.1 accepted any password. They are
  secured automatically on the next `start`.

## Notes

- Keep `postgres_data` on a local disk, not on a network file system
  (NFS, GPFS, Lustre).
- The server accepts 1000 connections, enough for many workers.
- After a PostgreSQL major upgrade (e.g. 16 → 17), the old data directory
  does not start. Install the old version, `dump` the databases, then
  `restore` them in a new data directory.

## License

EUPL 1.2, see [LICENSE.TXT](LICENSE.TXT).
