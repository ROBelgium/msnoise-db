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

A system PostgreSQL works too, with its `bin` folder on the `PATH`:

- Debian/Ubuntu: `/usr/lib/postgresql/<version>/bin`
- macOS (Homebrew): `$(brew --prefix postgresql@17)/bin`
- Windows (EDB installer): `C:\Program Files\PostgreSQL\<version>\bin`

## Setup (once)

Create a folder for the server and run `setup` in it (Linux, macOS and
Windows PowerShell; in `cmd.exe` use `%USERPROFILE%\msnoisedb`):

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

(Paths and the network are examples; on Windows the data directory is e.g.
`C:\Users\me\msnoisedb\postgres_data`.)

Without questions (scripts, batch jobs), give the password in the
`MSNOISEDB_PASSWORD` variable. Read it without echo, so it stays out of the
shell history.

Linux, macOS (bash, zsh):

```sh
read -rs MSNOISEDB_PASSWORD && export MSNOISEDB_PASSWORD
msnoisedb setup --allow node
```

Windows (PowerShell):

```powershell
$env:MSNOISEDB_PASSWORD = [Net.NetworkCredential]::new("", (Read-Host -AsSecureString "Password")).Password
msnoisedb setup --allow node
```

## Start and stop

```sh
msnoisedb start
msnoisedb status
msnoisedb stop
msnoisedb password
```

`password` changes the `msnoise` password (asked twice).

These commands work from any folder: they use `./postgres_data` if it
exists, else the last data directory used (`--data-dir` or
`MSNOISEDB_DATA` to choose). `start` never creates a cluster and never asks
questions.

`--allow` (on `setup` or `start`) takes a network (`10.1.0.0/16`), `node`
(this node's /24) or `none`. It is remembered; on a running server it is
applied at once (a restart is needed when going from "this machine only" to
a network). Compute nodes are often on a larger network than the /24 of the
login node: ask your admins and give it explicitly.

The server does not restart by itself after a reboot: run `msnoisedb start`.

## Databases

```sh
msnoisedb create-db msnoise_myproject
msnoisedb list-db
msnoisedb drop-db msnoise_myproject
msnoisedb dump msnoise_myproject backup.dump
msnoisedb restore msnoise_copy backup.dump
```

`drop-db` asks for confirmation (`--yes` to skip). `dump` and `restore` use
PostgreSQL's own format (`pg_dump -Fc`).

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

- By default only this machine can connect. `--allow` opens the `msnoise`
  user (not the superuser) to the given networks.
- Every connection needs a password (scram-sha-256: the password itself is
  never sent).
- The traffic is not encrypted. With `--allow`, data travels in clear on
  that network: only allow internal, trusted networks (e.g. the cluster's
  private network), never the internet.
- The PostgreSQL superuser has a random password, stored in
  `postgres_data/msnoisedb.json`. On Linux and macOS only you can read the
  data directory; on Windows it follows the folder's permissions.
- The `msnoise` password gives access to all databases of this server:
  anyone who knows it can read, change or drop your MSNoise projects. Choose
  a real one on shared machines (cluster login nodes, lab servers).
- MSNoise stores this password in clear in each project's `db.ini`. Keep
  project folders private (Linux/macOS: `chmod 700 <folder>`; Windows:
  folders in your user profile are private by default), and update
  `db.ini` after `msnoisedb password`.
- Passwords are never command line arguments (other users see those in
  `ps`).
- Clusters created by MSNoiseDB 0.1 accepted any password, from any local
  user. `start` secures them; the `msnoise` password stays `msnoise` until
  you run `msnoisedb password`.
- Check with your HPC admins that a server may run on the node and that the
  port is reachable from the compute nodes.

## Notes

- Keep `postgres_data` on a local disk, not on a network file system
  (NFS, GPFS, Lustre).
- `--max-connections` (default 1000) is the total for all workers on all
  nodes; MSNoise uses about 1-2 per worker process. `--shared-buffers`
  (default 256MB) is PostgreSQL's cache; 1-4 GB helps large projects. Both
  are set at `setup`, changed with `start` (restart needed), and
  remembered.
- Linux, macOS and Windows (tested with conda-forge PostgreSQL; Linux also
  with the system PostgreSQL).
- After a PostgreSQL major upgrade (e.g. 16 → 17), the old data directory
  does not start. Install the old version, `dump` the databases, then
  `restore` them in a new data directory.

## License

EUPL 1.2, see [LICENSE.TXT](LICENSE.TXT).
