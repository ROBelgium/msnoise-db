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
             PGGSSENCMODE="disable", MSNOISEDB_PASSWORD="msnoise")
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
    msnoisedb(env, "setup", "--port", PORT, cwd=project)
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
    prompt_env = {k: v for k, v in env.items() if k != "MSNOISEDB_PASSWORD"}
    r = msnoisedb(prompt_env, "password", "--port", PORT, cwd=server,
                  input="s3cr'et\nother\n", check=False)
    assert r.returncode != 0  # confirmation differs
    assert psql(env, "select 1").returncode == 0
    msnoisedb(prompt_env, "password", "--port", PORT, cwd=server,
              input="s3cr'et\ns3cr'et\n")
    assert psql(env, "select 1", password="s3cr'et").returncode == 0
    assert psql(env, "select 1").returncode != 0
    msnoisedb(env, "password", "--port", PORT, cwd=server)  # back to MSNOISEDB_PASSWORD


def test_setup_asks_questions(env, tmp_path):
    prompt_env = {k: v for k, v in env.items() if k != "MSNOISEDB_PASSWORD"}
    data = tmp_path / "pg"
    r = msnoisedb(prompt_env, "setup", "--port", "5194", "--data-dir", str(data),
                  input="\n\n", check=False)
    assert r.returncode != 0 and not data.exists()  # empty password refused
    r = msnoisedb(prompt_env, "setup", input=f"{data}\n5194\npw1\npw1\n3\n10.9.0.0/16\n",
                  cwd=tmp_path)
    try:
        assert "pw1" not in r.stdout
        assert psql(env, "select 1", password="pw1", port="5194").returncode == 0
        assert psql(env, "select 1", port="5194").returncode != 0
        assert "host all msnoise 10.9.0.0/16" in (data / "pg_hba.conf").read_text()
    finally:
        msnoisedb(env, "stop", "--data-dir", str(data))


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
    args = ("--port", "5197", "--data-dir", str(data))
    line = "host all msnoise 10.0.0.0/8 scram-sha-256"
    msnoisedb(env, "setup", *args, "--allow", "10.0.0.0/8")
    try:
        assert line in (data / "pg_hba.conf").read_text()
        assert "trust" not in (data / "pg_hba.conf").read_text()
        assert "listen_addresses = '*'" in (data / "msnoisedb.conf").read_text()
        msnoisedb(env, "stop", *args)
        msnoisedb(env, "start", *args)  # remembered
        assert line in (data / "pg_hba.conf").read_text()
        r = msnoisedb(env, "start", *args, "--allow", "none")  # running: reload
        assert line not in (data / "pg_hba.conf").read_text()
        assert "restart" in r.stdout
    finally:
        msnoisedb(env, "stop", *args)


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


def test_allow_rejects_garbage(env, tmp_path):
    r = msnoisedb(env, "setup", "--port", "5193", "--data-dir", str(tmp_path / "pg"),
                  "--allow", "0.0.0.0/0 trust", check=False)
    assert r.returncode == 2 and not (tmp_path / "pg").exists()


def test_start_never_creates(env, tmp_path):
    r = msnoisedb(env, "start", "--data-dir", str(tmp_path / "pg"), check=False)
    assert r.returncode == 1 and "msnoisedb setup" in r.stderr
    assert not (tmp_path / "pg").exists()


def test_setup_once_and_port_remembered(env, tmp_path):
    data = str(tmp_path / "pg")
    msnoisedb(env, "setup", "--port", "5191", "--data-dir", data)
    try:
        r = msnoisedb(env, "setup", "--port", "5191", "--data-dir", data, check=False)
        assert r.returncode == 1 and "msnoisedb start" in r.stderr
        msnoisedb(env, "stop", "--data-dir", data)
        assert "5191" in msnoisedb(env, "start", "--data-dir", data).stdout
        assert psql(env, "select 1", port="5191").returncode == 0
    finally:
        msnoisedb(env, "stop", "--data-dir", data)


def test_settings(env, tmp_path):
    data = str(tmp_path / "pg")
    args = ("--port", "5189", "--data-dir", data)
    r = msnoisedb(env, "setup", *args, "--shared-buffers", "lots", check=False)
    assert r.returncode == 2
    msnoisedb(env, "setup", *args, "--max-connections", "50", "--shared-buffers", "64MB")
    try:
        assert psql(env, "show max_connections", port="5189").stdout.strip() == "50"
        assert psql(env, "show shared_buffers", port="5189").stdout.strip() == "64MB"
        r = msnoisedb(env, "start", *args, "--max-connections", "60")
        assert "restart" in r.stdout
        msnoisedb(env, "stop", *args)
        msnoisedb(env, "start", *args)
        assert psql(env, "show max_connections", port="5189").stdout.strip() == "60"
        assert psql(env, "show shared_buffers", port="5189").stdout.strip() == "64MB"
    finally:
        msnoisedb(env, "stop", *args)
