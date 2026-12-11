"""msnoisedb: a user-run PostgreSQL server for MSNoise.

The data directory holds the cluster and ``msnoisedb.json`` (superuser
credentials). Both are only readable by the owner. Connections are accepted
from this machine only, with a password (scram-sha-256), unless ``--allow``
opens a network to the ``msnoise`` user.
"""
import getpass
import json
import os
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

import click

DEFAULT_PORT = 5099
SUPERUSER = "postgres"
MSNOISE_USER = "msnoise"
MSNOISE_PASSWORD = "msnoise"
STATE_FILE = "msnoisedb.json"
CONF_FILE = "msnoisedb.conf"
LOOPBACK = ("127.0.0.1/32", "::1/128")


def pg_env(password=None):
    """Environment without PG* variables, so that e.g. PGUSER can't interfere."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env["PGGSSENCMODE"] = "disable"
    if password:
        env["PGPASSWORD"] = password
    return env


def pg_run(cmd, password=None, input=None, capture=True):
    """Run a PostgreSQL binary, raise a ClickException with its output on failure."""
    if shutil.which(cmd[0]) is None:
        raise click.ClickException(
            f"'{cmd[0]}' not found. Install PostgreSQL "
            "(conda install -c conda-forge postgresql) or add its bin folder to PATH.")
    r = subprocess.run(cmd, input=input, text=True, env=pg_env(password),
                       capture_output=capture,
                       stdin=None if input is not None else subprocess.DEVNULL)
    if r.returncode != 0:
        msg = f"{cmd[0]} failed (exit {r.returncode})"
        if capture:
            msg += ":\n" + (r.stderr or r.stdout).strip()
        raise click.ClickException(msg)
    return r.stdout


def literal(value):
    """SQL string literal. Secrets go through stdin, never argv (visible in ps)."""
    return "'" + value.replace("'", "''") + "'"


def pointer_file(port):
    """Remembers which data directory serves a port, so commands work from any folder."""
    return Path(click.get_app_dir("msnoisedb")) / f"port{port}.txt"


class Server:
    def __init__(self, data_dir, port=DEFAULT_PORT, host="localhost"):
        self.port = port
        self.host = host
        if data_dir:
            self.data_dir = Path(data_dir).resolve()
        elif (Path.cwd() / "postgres_data").exists() or not pointer_file(port).exists():
            self.data_dir = Path.cwd() / "postgres_data"
        else:
            self.data_dir = Path(pointer_file(port).read_text().strip())
        self.state_path = self.data_dir / STATE_FILE

    @property
    def client_host(self):
        return "127.0.0.1" if self.host in ("*", "0.0.0.0", "::", "") else self.host

    @property
    def state(self):
        return json.loads(self.state_path.read_text())

    def save_state(self, **kw):
        state = self.state if self.state_path.exists() else {}
        state.update(kw)
        self.state_path.write_text(json.dumps(state, indent=1))
        self.state_path.chmod(0o600)

    def is_initialised(self):
        return (self.data_dir / "PG_VERSION").exists()

    def is_running(self):
        if not self.is_initialised():
            return False
        r = subprocess.run(["pg_ctl", "status", "-D", str(self.data_dir)],
                           capture_output=True, env=pg_env())
        return r.returncode == 0

    def require_running(self):
        if not self.is_running():
            raise click.ClickException(
                f"No server running for {self.data_dir}. Run 'msnoisedb start' first.")

    def psql(self, sql, db="postgres", tuples=False, **variables):
        """Run SQL as superuser. Use :'var' / :"var" in sql for quoted values."""
        cmd = ["psql", "-X", "-w", "-q", "-v", "ON_ERROR_STOP=1",
               "-h", self.client_host, "-p", str(self.port),
               "-U", self.state["superuser"], "-d", db]
        if tuples:
            cmd += ["-A", "-t"]
        for k, v in variables.items():
            cmd += ["-v", f"{k}={v}"]
        return pg_run(cmd, password=self.state["password"], input=sql)

    # --- setup -------------------------------------------------------------
    def init(self):
        click.echo(f"Initialising PostgreSQL data directory at {self.data_dir}")
        self.data_dir.parent.mkdir(parents=True, exist_ok=True)
        password = secrets.token_urlsafe(24)
        fd, pwfile = tempfile.mkstemp()
        try:
            with os.fdopen(fd, "w") as f:
                f.write(password + "\n")
            pg_run(["initdb", "-D", str(self.data_dir), "-U", SUPERUSER,
                 "--pwfile", pwfile, "-A", "scram-sha-256",
                 "-E", "UTF8", "--locale=C"])
        finally:
            os.remove(pwfile)
        self.save_state(superuser=SUPERUSER, password=password)

    def check_version(self):
        data_major = (self.data_dir / "PG_VERSION").read_text().strip()
        out = pg_run(["postgres", "--version"])  # "postgres (PostgreSQL) 16.4"
        bin_major = out.split()[-1].split(".")[0]
        if data_major != bin_major:
            raise click.ClickException(
                f"{self.data_dir} was created by PostgreSQL {data_major}, but the installed "
                f"binaries are PostgreSQL {bin_major}. Install postgresql={data_major} to "
                "start it and 'msnoisedb dump' your databases, then restore them in a new "
                "data directory.")

    def write_config(self, allow):
        """Rewrite msnoisedb.conf and pg_hba.conf from the command line options."""
        conf = self.data_dir / "postgresql.conf"
        include = f"include_if_exists = '{CONF_FILE}'"
        if include not in conf.read_text():
            with open(conf, "a") as f:
                f.write(f"\n{include}\n")
        listen = "*" if allow else self.host
        (self.data_dir / CONF_FILE).write_text(
            "# Written by msnoisedb at each start, edits are overwritten.\n"
            f"port = {self.port}\n"
            f"listen_addresses = '{listen}'\n"
            "unix_socket_directories = ''\n"
            "max_connections = 1000\n"
            "shared_buffers = 256MB\n"
            "password_encryption = 'scram-sha-256'\n")
        lines = ["# Written by msnoisedb at each start, edits are overwritten."]
        lines += [f"host all all {net} scram-sha-256" for net in LOOPBACK]
        lines += [f"host all {MSNOISE_USER} {net} scram-sha-256" for net in allow]
        (self.data_dir / "pg_hba.conf").write_text("\n".join(lines) + "\n")

    def secure_legacy_cluster(self):
        """Clusters made by msnoisedb < 0.2 use 'trust': set a superuser password."""
        click.echo("Old cluster without password protection: securing it.")
        user, password = getpass.getuser(), secrets.token_urlsafe(24)
        pg_run(["psql", "-X", "-w", "-q", "-v", "ON_ERROR_STOP=1", "-h", self.client_host,
             "-p", str(self.port), "-U", user, "-d", "postgres"],
            input=f'ALTER ROLE "{user}" PASSWORD {literal(password)};\n')
        self.save_state(superuser=user, password=password)

    def setup_msnoise_user(self, password, force):
        self.psql(f"""
            SELECT 'CREATE ROLE {MSNOISE_USER} LOGIN CREATEDB'
            WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{MSNOISE_USER}')
            \\gexec
        """)
        if force or "msnoise_password" not in self.state:
            password = password or MSNOISE_PASSWORD
            self.psql(f"ALTER ROLE {MSNOISE_USER} PASSWORD {literal(password)};\n")
            self.save_state(msnoise_password=password)

    # --- commands ----------------------------------------------------------
    def start(self, password=None, allow=()):
        if self.is_running():
            click.echo(f"Server already running for {self.data_dir}")
            if password:
                self.setup_msnoise_user(password, force=True)
            return
        if not self.is_initialised():
            self.init()
        self.check_version()
        legacy = not self.state_path.exists()
        if legacy:
            self.write_config_legacy(allow)
        else:
            self.write_config(allow)
        self.pg_ctl_start()
        if legacy:
            self.secure_legacy_cluster()
            self.write_config(allow)
            pg_run(["pg_ctl", "reload", "-D", str(self.data_dir)])
        self.setup_msnoise_user(password, force=bool(password) or legacy)
        pointer = pointer_file(self.port)
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(str(self.data_dir))
        click.echo("MSNoiseDB started.\n"
                   f"Host     : {self.client_host}:{self.port}\n"
                   f"User     : {MSNOISE_USER}\n"
                   f"Password : {self.state['msnoise_password']}\n"
                   f"Data     : {self.data_dir}")

    def pg_ctl_start(self):
        # No pipes: on Windows the server would inherit them and block the caller.
        log = self.data_dir / "postgres.log"
        r = subprocess.run(["pg_ctl", "start", "-w", "-t", "60", "-D", str(self.data_dir),
                            "-l", str(log)], env=pg_env(), stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r.returncode != 0:
            tail = log.read_text(errors="replace").splitlines()[-5:] if log.exists() else []
            raise click.ClickException("Server did not start. End of %s:\n%s"
                                       % (log, "\n".join(tail)))

    def write_config_legacy(self, allow):
        """Like write_config, but keep the old pg_hba.conf until a password is set."""
        hba = (self.data_dir / "pg_hba.conf").read_text()
        self.write_config(allow)
        (self.data_dir / "pg_hba.conf").write_text(hba)

    def stop(self):
        if not self.is_running():
            click.echo(f"No server running for {self.data_dir}")
            return
        pg_run(["pg_ctl", "stop", "-w", "-m", "fast", "-D", str(self.data_dir)], capture=False)

    def status(self):
        if not self.is_running():
            click.echo(f"Not running ({self.data_dir})")
            raise SystemExit(3)
        version = self.psql("SHOW server_version;", tuples=True).strip()
        click.echo(f"Running: PostgreSQL {version} on {self.client_host}:{self.port}\n"
                   f"Data directory: {self.data_dir}")

    def databases(self):
        self.require_running()
        out = self.psql("SELECT datname FROM pg_database WHERE NOT datistemplate "
                        "AND datname <> 'postgres' ORDER BY 1;", tuples=True)
        return out.split()

    def create_db(self, name):
        self.require_running()
        self.psql(f'CREATE DATABASE :"name" OWNER {MSNOISE_USER};\n', name=name)
        click.echo(f"Database '{name}' created (owner: {MSNOISE_USER})")

    def drop_db(self, name):
        self.require_running()
        self.psql('DROP DATABASE :"name";\n', name=name)
        click.echo(f"Database '{name}' dropped")

    def dump(self, name, path):
        self.require_running()
        pg_run(["pg_dump", "-w", "-h", self.client_host, "-p", str(self.port),
             "-U", self.state["superuser"], "-Fc", "-f", str(path), name],
            password=self.state["password"])
        click.echo(f"Database '{name}' saved to {path}")

    def restore(self, name, path):
        self.create_db(name)
        pg_run(["pg_restore", "-w", "-h", self.client_host, "-p", str(self.port),
             "-U", self.state["superuser"], "--no-owner", "--role", MSNOISE_USER,
             "-d", name, str(path)], password=self.state["password"])
        click.echo(f"Database '{name}' restored from {path}")


def server_options(f):
    f = click.option("--data-dir", type=click.Path(file_okay=False), envvar="MSNOISEDB_DATA",
                     help="Data directory (default: ./postgres_data, or the one "
                          "last started on this port).")(f)
    f = click.option("--host", default="localhost", show_default=True,
                     help="Address to listen on.")(f)
    f = click.option("--port", default=DEFAULT_PORT, show_default=True)(f)
    return f


@click.group()
@click.version_option(package_name="msnoisedb")
def cli():
    """User-run PostgreSQL server for MSNoise (user: msnoise)."""


@cli.command()
@server_options
@click.option("--password", help=f"Set the {MSNOISE_USER} password "
                                 f"(default at creation: {MSNOISE_PASSWORD}).")
@click.option("--allow", multiple=True, metavar="CIDR",
              help="Also accept the msnoise user from this network, e.g. 10.0.0.0/8. "
                   "Repeatable. Only for this start.")
def start(port, host, data_dir, password, allow):
    """Start the server (initialises the data directory if needed)."""
    Server(data_dir, port, host).start(password, allow)


@cli.command()
@server_options
def stop(port, host, data_dir):
    """Stop the server."""
    Server(data_dir, port, host).stop()


@cli.command()
@server_options
def status(port, host, data_dir):
    """Show whether the server runs (exit code 3 if not)."""
    Server(data_dir, port, host).status()


@cli.command("list-db")
@server_options
def list_db(port, host, data_dir):
    """List the databases."""
    for name in Server(data_dir, port, host).databases():
        click.echo(name)


@cli.command("create-db")
@click.argument("name")
@server_options
def create_db(name, port, host, data_dir):
    """Create a database owned by the msnoise user."""
    Server(data_dir, port, host).create_db(name)


@cli.command("drop-db")
@click.argument("name")
@server_options
@click.confirmation_option(prompt="This deletes the database and all its jobs and "
                                  "results tables. Continue?")
def drop_db(name, port, host, data_dir):
    """Delete a database."""
    Server(data_dir, port, host).drop_db(name)


@cli.command()
@click.argument("name")
@click.argument("path", type=click.Path(dir_okay=False))
@server_options
def dump(name, path, port, host, data_dir):
    """Save a database to a file (pg_dump custom format)."""
    Server(data_dir, port, host).dump(name, path)


@cli.command()
@click.argument("name")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@server_options
def restore(name, path, port, host, data_dir):
    """Create a database from a file made by 'dump'."""
    Server(data_dir, port, host).restore(name, path)


def run():
    """Console script entry point."""
    cli()


if __name__ == "__main__":
    cli()
