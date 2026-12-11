"""msnoisedb: a user-run PostgreSQL server for MSNoise.

The data directory holds the cluster and ``msnoisedb.json`` (superuser
credentials). Both are only readable by the owner. Connections are accepted
from this machine only, with a password (scram-sha-256), unless ``--allow``
opens a network to the ``msnoise`` user.
"""
import getpass
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import click

DEFAULT_PORT = 5099
SUPERUSER = "postgres"
MSNOISE_USER = "msnoise"
LEGACY_PASSWORD = "msnoise"
STATE_FILE = "msnoisedb.json"
CONF_FILE = "msnoisedb.conf"
LOOPBACK = ("127.0.0.1/32", "::1/128")
# Server settings stored at setup, changeable with start. MSNoise opens one
# connection per open session (NullPool): about 1-2 per worker process.
DEFAULTS = {"max_connections": 1000, "shared_buffers": "256MB"}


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


def interactive():
    """Questions are asked unless MSNOISEDB_PASSWORD is set (scripts, batch jobs)."""
    return "MSNOISEDB_PASSWORD" not in os.environ


def ask_password():
    """Prompt twice for the msnoise password, or read MSNOISEDB_PASSWORD (scripts, jobs)."""
    password = os.environ.get("MSNOISEDB_PASSWORD")
    if password is None:
        # getpass reads the console directly on Windows: only hide on a real terminal.
        password = click.prompt(f"Password for the '{MSNOISE_USER}' user",
                                hide_input=sys.stdin.isatty(), confirmation_prompt=True)
    if not password:
        raise click.ClickException("Empty password.")
    return password


def node_network(prefix=24):
    """The /24 network of this node's main IP address, e.g. 10.1.2.0/24."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("10.255.255.255", 1))  # no packet sent, picks the main interface
            ip = sock.getsockname()[0]
        except OSError:
            ip = "127.0.0.1"
    if ip.startswith("127."):
        raise click.ClickException("Cannot find this node's network address. "
                                   "Give it explicitly: --allow 10.1.0.0/16")
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))


def parse_allow(values):
    """--allow values -> list of networks. 'none': no network, 'node': this node's /24."""
    networks = []
    for v in values:
        if v == "none":
            continue
        if v == "node":
            v = node_network()
        try:
            networks.append(str(ipaddress.ip_network(v, strict=False)))
        except ValueError:
            raise click.BadParameter(f"'{v}' is not a network (e.g. 10.1.0.0/16), "
                                     "'node' or 'none'.", param_hint="--allow")
    return networks


def ask_allow():
    """Setup: which machines may connect."""
    try:
        node = node_network()
    except click.ClickException:
        node = None
    click.echo("Accept connections from:\n [1] this machine only")
    if node:
        click.echo(f" [2] the network of this node ({node}), e.g. HPC compute nodes")
    click.echo(" [3] another network")
    choice = click.prompt("Choice", type=click.Choice(["1", "2", "3"] if node else ["1", "3"]),
                          default="1", show_choices=False)
    if choice == "1":
        return []
    if choice == "2":
        return [node]
    return parse_allow([click.prompt("Network (e.g. 10.1.0.0/16)")])


def pointer_file():
    """The last data directory set up or started, so commands work from any folder."""
    return Path(click.get_app_dir("msnoisedb")) / "data_dir.txt"


class Server:
    def __init__(self, data_dir=None, port=None, host=None):
        """data_dir: given, else ./postgres_data if it exists, else the last one used.
        port, host: given, else the stored ones."""
        if data_dir:
            self.data_dir = Path(data_dir).resolve()
        elif (Path.cwd() / "postgres_data").exists() or not pointer_file().exists():
            self.data_dir = Path.cwd() / "postgres_data"
        else:
            self.data_dir = Path(pointer_file().read_text().strip())
        self.state_path = self.data_dir / STATE_FILE
        stored = self.state if self.state_path.exists() else {}
        self.port = port or stored.get("port", DEFAULT_PORT)
        self.host = host or stored.get("host", "localhost")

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

    def write_config(self, allow=None):
        """Rewrite msnoisedb.conf and pg_hba.conf (allow: networks, default: stored ones)."""
        if allow is None:
            allow = self.state.get("allow", [])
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
            f"max_connections = {self.setting('max_connections')}\n"
            f"shared_buffers = {self.setting('shared_buffers')}\n"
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

    def set_password(self, password):
        self.psql(f"ALTER ROLE {MSNOISE_USER} PASSWORD {literal(password)};\n")

    def create_msnoise_user(self, password=None):
        exists = self.psql(f"SELECT 1 FROM pg_roles WHERE rolname = '{MSNOISE_USER}';",
                           tuples=True).strip()
        if not exists:
            self.psql(f"CREATE ROLE {MSNOISE_USER} LOGIN CREATEDB;\n")
            self.set_password(password or ask_password())

    def setting(self, name):
        stored = self.state if self.state_path.exists() else {}
        return stored.get(name, DEFAULTS[name])

    def apply_changes(self):
        """New settings on a running server: reload, or tell to restart."""
        conf = self.data_dir / CONF_FILE
        before = conf.read_text()
        self.write_config()
        pg_run(["pg_ctl", "reload", "-D", str(self.data_dir)])
        if conf.read_text() != before:
            click.echo("Listen address, max_connections or shared_buffers changed: "
                       "restart the server (msnoisedb stop, msnoisedb start).")
        click.echo(f"Allowed networks: {', '.join(self.state.get('allow', [])) or 'none'}")

    # --- commands ----------------------------------------------------------
    def setup(self, allow=None, settings=None):
        """Create the cluster and the msnoise user, then start."""
        if self.is_initialised():
            raise click.ClickException(
                f"{self.data_dir} already holds a cluster. Use 'msnoisedb start'.")
        password = ask_password()
        if allow is None:
            allow = ask_allow() if interactive() else []
        self.init()
        self.save_state(port=self.port, host=self.host, allow=allow, **(settings or {}))
        self.check_version()
        self.write_config()
        self.pg_ctl_start()
        self.create_msnoise_user(password)
        self.started()

    def start(self, allow=None, settings=None):
        """allow: networks to store (None: keep the stored ones, []: none).
        settings: max_connections / shared_buffers to store."""
        settings = settings or {}
        if not self.is_initialised():
            raise click.ClickException(
                f"No MSNoiseDB in {self.data_dir}. Create one with 'msnoisedb setup', "
                "or give its folder with --data-dir.")
        if self.is_running():
            click.echo(f"Server already running for {self.data_dir}")
            if allow is not None or settings:
                if allow is not None:
                    settings = {**settings, "allow": allow}
                self.save_state(**settings)
                self.apply_changes()
            return
        self.check_version()
        legacy = not self.state_path.exists()
        if legacy:
            self.write_config_legacy(allow or [])
        else:
            self.save_state(port=self.port, host=self.host, **settings)
            if allow is not None:
                self.save_state(allow=allow)
            self.write_config()
        self.pg_ctl_start()
        if legacy:
            self.secure_legacy_cluster()
            self.save_state(port=self.port, host=self.host, allow=allow or [], **settings)
            self.write_config()
            pg_run(["pg_ctl", "reload", "-D", str(self.data_dir)])
            # scram cannot check the old md5 hash: set the old default again.
            self.create_msnoise_user(LEGACY_PASSWORD)
            self.set_password(LEGACY_PASSWORD)
            click.echo(f"The '{MSNOISE_USER}' password is still '{LEGACY_PASSWORD}'. "
                       "Change it with 'msnoisedb password'.")
        self.started()

    def started(self):
        pointer = pointer_file()
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(str(self.data_dir))
        allowed = ", ".join(self.state.get("allow", [])) or "this machine only"
        click.echo("MSNoiseDB started.\n"
                   f"Host     : {self.client_host}:{self.port}"
                   + (f" (other machines: {socket.getfqdn()}:{self.port})"
                      if self.state.get("allow") else "") + "\n"
                   f"User     : {MSNOISE_USER}\n"
                   f"Allowed  : {allowed}\n"
                   f"Data     : {self.data_dir}")

    def change_password(self):
        self.require_running()
        if not self.state_path.exists():
            raise click.ClickException("Old cluster: restart it with this version first.")
        self.set_password(ask_password())
        click.echo("Password changed. Update db.ini in your MSNoise projects.")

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
                     help="Data directory (default: ./postgres_data if it exists, "
                          "else the last one used).")(f)
    f = click.option("--host", help="Address to listen on (default: as set up, "
                                    "localhost).")(f)
    f = click.option("--port", type=int, help=f"Port (default: as set up, {DEFAULT_PORT}).")(f)
    return f


def shared_buffers(ctx, param, value):
    if value is not None and not re.fullmatch(r"\d+(kB|MB|GB|TB)", value):
        raise click.BadParameter("e.g. 256MB or 2GB.")
    return value


def settings_options(f):
    f = click.option("--shared-buffers", callback=shared_buffers,
                     help=f"PostgreSQL shared_buffers, e.g. 2GB "
                          f"(default {DEFAULTS['shared_buffers']}, remembered).")(f)
    f = click.option("--max-connections", type=click.IntRange(10, 10000),
                     help=f"Total connections, all workers on all nodes "
                          f"(default {DEFAULTS['max_connections']}, remembered).")(f)
    return f


def settings(max_connections, shared_buffers):
    return {k: v for k, v in [("max_connections", max_connections),
                              ("shared_buffers", shared_buffers)] if v is not None}


def allow_option(f):
    return click.option(
        "--allow", multiple=True, metavar="NETWORK",
        help="Also accept the msnoise user from this network: e.g. 10.1.0.0/16, "
             "'node' (this node's /24) or 'none'. Repeatable, remembered.")(f)


@click.group()
@click.version_option(package_name="msnoisedb")
def cli():
    """User-run PostgreSQL server for MSNoise (user: msnoise)."""


@cli.command()
@server_options
@allow_option
@settings_options
def setup(port, host, data_dir, allow, max_connections, shared_buffers):
    """Create a new MSNoiseDB (once) and start it.

    Asks for the data directory, port, msnoise password and allowed networks.
    Without questions (scripts, jobs): set the MSNOISEDB_PASSWORD environment
    variable and give the options, e.g. --allow node.
    """
    if interactive():
        if not data_dir:
            data_dir = click.prompt("Data directory", default=str(Path.cwd() / "postgres_data"))
        if not port:
            port = click.prompt("Port", default=DEFAULT_PORT, type=int)
    Server(data_dir or Path.cwd() / "postgres_data", port, host).setup(
        parse_allow(allow) if allow else None, settings(max_connections, shared_buffers))


@cli.command()
@server_options
@allow_option
@settings_options
def start(port, host, data_dir, allow, max_connections, shared_buffers):
    """Start the server set up with 'msnoisedb setup'."""
    Server(data_dir, port, host).start(parse_allow(allow) if allow else None,
                                       settings(max_connections, shared_buffers))


@cli.command()
@server_options
def password(port, host, data_dir):
    """Change the msnoise password (asked twice, or MSNOISEDB_PASSWORD)."""
    Server(data_dir, port, host).change_password()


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
