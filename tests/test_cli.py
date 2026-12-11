"""End-to-end tests: real PostgreSQL binaries must be on PATH."""
import getpass
import os
import subprocess
import sys

import pytest

PORT = "5199"


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    e = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    e.update(HOME=str(home), XDG_CONFIG_HOME=str(home), APPDATA=str(home),
             PGGSSENCMODE="disable")
    return e


def msnoisedb(env, *args, cwd=None, input=None, check=True):
    r = subprocess.run([sys.executable, "-m", "msnoise_db.cli", *args], env=env,
                       cwd=cwd, input=input, capture_output=True, text=True, timeout=120)
    if check and r.returncode != 0:
        raise AssertionError(f"{args} -> {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r


def psql(env, sql, user="msnoise", password="msnoise", db="postgres", port=PORT):
    return subprocess.run(
        ["psql", "-X", "-w", "-At", "-h", "127.0.0.1", "-p", port, "-U", user, "-d", db,
         "-c", sql], env={**env, "PGPASSWORD": password}, capture_output=True, text=True,
        stdin=subprocess.DEVNULL, timeout=60)


@pytest.fixture(scope="module")
def server(env, tmp_path_factory):
    project = tmp_path_factory.mktemp("project")
    msnoisedb(env, "start", "--port", PORT, cwd=project)
    yield project
    msnoisedb(env, "stop", "--port", PORT, cwd=project, check=False)


def test_version(env):
    assert "version" in msnoisedb(env, "--version").stdout


def test_lifecycle(env, server):
    assert msnoisedb(env, "status", "--port", PORT, cwd=server).returncode == 0
    msnoisedb(env, "create-db", "bubu", "--port", PORT, cwd=server)
    assert "bubu" in msnoisedb(env, "list-db", "--port", PORT, cwd=server).stdout.split()
    msnoisedb(env, "drop-db", "bubu", "--yes", "--port", PORT, cwd=server)
    assert "bubu" not in msnoisedb(env, "list-db", "--port", PORT, cwd=server).stdout.split()


def test_password_required(env, server):
    assert psql(env, "select 1").stdout.strip() == "1"
    assert psql(env, "select 1", password="WRONG").returncode != 0
    assert psql(env, "select 1", user="postgres", password="msnoise").returncode != 0
    assert psql(env, "select 1", user=getpass.getuser(), password="").returncode != 0


def test_utf8(env, server):
    assert psql(env, "show server_encoding").stdout.strip() == "UTF8"


def test_drop_asks_confirmation(env, server):
    msnoisedb(env, "create-db", "keep", "--port", PORT, cwd=server)
    r = msnoisedb(env, "drop-db", "keep", "--port", PORT, cwd=server, input="n\n",
                  check=False)
    assert r.returncode != 0
    assert "keep" in msnoisedb(env, "list-db", "--port", PORT, cwd=server).stdout.split()
    msnoisedb(env, "drop-db", "keep", "--yes", "--port", PORT, cwd=server)


def test_other_folder_finds_server(env, server, tmp_path):
    assert msnoisedb(env, "status", "--port", PORT, cwd=tmp_path).returncode == 0
    assert not (tmp_path / "postgres_data").exists()


def test_change_password(env, server):
    msnoisedb(env, "start", "--port", PORT, "--password", "s3cr'et", cwd=server)
    assert psql(env, "select 1", password="s3cr'et").returncode == 0
    assert psql(env, "select 1").returncode != 0
    msnoisedb(env, "start", "--port", PORT, "--password", "msnoise", cwd=server)


def test_dump_restore(env, server, tmp_path):
    msnoisedb(env, "create-db", "src", "--port", PORT, cwd=server)
    psql(env, "create table t (x int); insert into t values (42)", db="src")
    dump = tmp_path / "src.dump"
    msnoisedb(env, "dump", "src", str(dump), "--port", PORT, cwd=server)
    msnoisedb(env, "restore", "dst", str(dump), "--port", PORT, cwd=server)
    assert psql(env, "select x from t", db="dst").stdout.strip() == "42"
    assert psql(env, "select tableowner from pg_tables where tablename='t'",
                db="dst").stdout.strip() == "msnoise"
    for db in ("src", "dst"):
        msnoisedb(env, "drop-db", db, "--yes", "--port", PORT, cwd=server)


def test_not_running_fails(env, tmp_path):
    r = msnoisedb(env, "create-db", "x", "--port", "5198", "--data-dir",
                  str(tmp_path / "none"), check=False)
    assert r.returncode == 1
    r = msnoisedb(env, "status", "--port", "5198", "--data-dir",
                  str(tmp_path / "none"), check=False)
    assert r.returncode == 3


def test_allow_network(env, tmp_path):
    data = tmp_path / "pg"
    msnoisedb(env, "start", "--port", "5197", "--data-dir", str(data),
              "--allow", "10.0.0.0/8")
    try:
        hba = (data / "pg_hba.conf").read_text()
        assert "host all msnoise 10.0.0.0/8 scram-sha-256" in hba
        assert "trust" not in hba
        assert "listen_addresses = '*'" in (data / "msnoisedb.conf").read_text()
    finally:
        msnoisedb(env, "stop", "--data-dir", str(data))


def test_legacy_cluster_is_secured(env, tmp_path):
    """A cluster made by msnoisedb 0.1 (trust auth) gets passwords on start."""
    data = tmp_path / "postgres_data"
    subprocess.run(["initdb", "-D", str(data)], env=env, check=True, capture_output=True)
    with open(data / "pg_hba.conf", "a") as f:
        f.write("host all msnoise 127.0.0.1/32 md5\n")
    with open(data / "postgresql.conf", "a") as f:
        f.write("max_connections = 1000\nlisten_addresses = '*'\n")
    msnoisedb(env, "start", "--port", "5196", cwd=tmp_path)
    try:
        me = getpass.getuser()
        assert psql(env, "select 1", user=me, password="", port="5196").returncode != 0
        assert psql(env, "select 1", password="WRONG", port="5196").returncode != 0
        assert psql(env, "select 1", port="5196").stdout.strip() == "1"
        msnoisedb(env, "create-db", "old", "--port", "5196", cwd=tmp_path)
    finally:
        msnoisedb(env, "stop", "--port", "5196", cwd=tmp_path)


def test_package_version():
    import msnoise_db
    assert msnoise_db.__version__ != "unknown"
