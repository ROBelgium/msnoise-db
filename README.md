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

## Setup (once)

```sh
mkdir ~/msnoisedb
cd ~/msnoisedb
msnoisedb setup
```

It asks for the data directory, port, the `msnoise` password and which
machines may connect, then starts the server:

```text
Data directory [/home/me/msnoisedb/postgres_data]:
Port [5099]:
Password for the 'msnoise' user:
Repeat for confirmation:
Accept connections from:
 [1] this machine only
 [2] the network of this node (10.1.2.0/24), e.g. HPC compute nodes
 [3] another network
Choice [1]:
MSNoiseDB started.
Host     : localhost:5099
User     : msnoise
Allowed  : this machine only
Data     : /home/me/msnoisedb/postgres_data
```

Without questions (scripts, batch jobs):

```sh
MSNOISEDB_PASSWORD='...' msnoisedb setup --allow node
```

## Start and stop

```sh
msnoisedb start
msnoisedb status
msnoisedb stop
msnoisedb password      # change the msnoise password (asked twice)
```

These commands work from any folder: they use `./postgres_data` if it
exists, else the last data directory used (`--data-dir` or
`MSNOISEDB_DATA` to choose). `start` never creates a cluster and never asks
questions.

`--allow` (on `setup` or `start`) takes a network (`10.1.0.0/16`), `node`
(this node's /24) or `none`. It is remembered; on a running server it is
applied at once (a restart is needed when going from "this machine only" to
a network).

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
Password: (your msnoise password)
```

On other nodes (HPC workers), the hostname is the server node's name, e.g.
`login01:5099`.

## Security

- Only this machine can connect, always with a password (scram-sha-256).
- The PostgreSQL superuser has a random password, stored in
  `postgres_data/msnoisedb.json`, readable by you only.
- The `msnoise` password is chosen at setup. Passwords are never
  command line arguments (visible to other users in `ps`).
- `--allow` opens only the `msnoise` user to that network. Check with your
  HPC admins that port 5099 is reachable and a server may run on the node.
- Clusters created by MSNoiseDB 0.1 accepted any password. They are
  secured on the next `start`; the `msnoise` password stays `msnoise`
  until you run `msnoisedb password`.
- After a password change, update `db.ini` in your MSNoise projects.

## Notes

- Keep `postgres_data` on a local disk, not on a network file system
  (NFS, GPFS, Lustre).
- The server accepts 1000 connections, enough for many workers.
- After a PostgreSQL major upgrade (e.g. 16 → 17), the old data directory
  does not start. Install the old version, `dump` the databases, then
  `restore` them in a new data directory.

## License

EUPL 1.2, see [LICENSE.TXT](LICENSE.TXT).
