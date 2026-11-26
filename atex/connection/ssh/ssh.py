import os
import shlex
import subprocess
import tempfile
import time
import weakref
from pathlib import Path

from ... import util
from .. import Connection, NotConnectedError

_get_logger = util.get_loggers("atex.connection.ssh")


DEFAULT_OPTIONS = {
    "LogLevel": "ERROR",
    "StrictHostKeyChecking": "no",
    "UserKnownHostsFile": "/dev/null",
    "ConnectionAttempts": 3,
    "ServerAliveCountMax": 4,
    "ServerAliveInterval": 30,
    "TCPKeepAlive": "no",
    "EscapeChar": "none",
    "ExitOnForwardFailure": "yes",
    "IdentitiesOnly": "yes",
    "GSSAPIAuthentication": "no",
    "RequestTTY": "no",
}


class SSHError(ConnectionError):
    pass


class GoneAwayError(SSHError):
    """
    Raised when an already-connected ssh session goes away (breaks connection).
    """


class ConnectError(SSHError):
    """
    Raised when a to-be-opened ssh connection fails to open.
    """


def _shell_cmd(command, sudo=None):
    """
    Make a command line for running `command` on the target system.
    """
    quoted_args = (shlex.quote(str(arg)) for arg in command)
    if sudo:
        return " ".join((
            "exec", "sudo", "--no-update", "--non-interactive", "--user", shlex.quote(sudo),
            "--", *quoted_args,
        ))
    else:
        return " ".join(("exec", *quoted_args))


def _resolve_option_layers(*layers, omit=()):
    """
    Resolve option layers from highest to lowest priority. OpenSSH uses
    the first value it sees for most options, so preserve this order and
    keep the first value for each case-insensitive name.
    Return a list of `ssh(1)` compatible -oFoo=bar options.
    """
    seen = {opt.lower() for opt in omit}
    resolved = {}
    for layer in layers:
        for key, value in layer.items():
            name = key.lower()
            if name in seen:
                continue
            seen.add(name)
            resolved[key] = value
    list_opts = []
    for key, value in resolved.items():
        if isinstance(value, (list, tuple, set)):
            list_opts += (f"-o{key}={v}" for v in value)
        else:
            # also converts int and __str__ capable values to strings
            list_opts.append(f"-o{key}={value}")
    return list_opts


def _options_to_ssh(*options, password=None, extra_cli_flags=()):
    """
    Prefix `sshpass(1)` if password was specified.
    """
    if password:
        # force BatchMode=no to make sshpass(1) work
        cli_opts = _resolve_option_layers({"BatchMode": "no"}, *options)
        return (
            "sshpass", "-p", password, "ssh", *extra_cli_flags, *cli_opts, "ignored_arg",
        )
    else:
        # let cli_opts override BatchMode if specified
        cli_opts = _resolve_option_layers(*options, {"BatchMode": "yes"})
        return ("ssh", *extra_cli_flags, *cli_opts, "ignored_arg")


def _options_to_rsync_e(*options, password=None):
    """
    Return a string usable for the rsync `-e` argument.
    """
    # no ignored_arg inside rsync -e
    if password:
        # force BatchMode=no to make sshpass(1) work
        cli_opts = _resolve_option_layers({"BatchMode": "no"}, *options)
    else:
        cli_opts = _resolve_option_layers(*options, {"BatchMode": "yes"})
    return " ".join(shlex.quote(x) for x in ("ssh", *cli_opts))


def _rsync_host_cmd(*args, options, password=None, sudo=None):
    """
    Assemble a rsync command line, noting that

    - `sshpass` must be before `rsync`, not inside the `-e` argument
    - `ignored_arg` must be passed by user as destination, not inside `-e`
    - `sudo` is part of `--rsync-path`, yet another argument
    """
    return (
        *(("sshpass", "-p", password) if password else ()),
        "rsync",
        "-e", _options_to_rsync_e(*options, password=password),
        "--rsync-path", _shell_cmd(("rsync",), sudo=sudo),
        *args,
    )


class StatelessSSHConnection(Connection):
    """
    Prepare to connect to an SSH server specified in `options`.

    - If `password` is given, spawn the `ssh` command via `sshpass` and
      pass the password to it.

    - If `sudo` specifies a username, call `sudo(8)` on the remote shell
      to run under a different user on the remote host.
    """

    def __init__(self, options, *, password=None, sudo=None):
        self.options = dict(options)
        self.password = password
        self.sudo = sudo

    def connect(self):
        pass

    def disconnect(self):
        pass

    # have options as kwarg to be compatible with other functions here
    def cmd(self, command, *, options=None, func=subprocess.run, **func_args):
        option_layers = (options or {}, self.options, DEFAULT_OPTIONS)
        if command:
            # ssh_config RemoteCommand interprets %-tokens (%h, %p, etc.)
            remote_cmd = _shell_cmd(command, sudo=self.sudo)
            option_layers = ({"RemoteCommand": remote_cmd.replace("%", "%%")}, *option_layers)
        return func(
            _options_to_ssh(*option_layers, password=self.password),
            **func_args,
        )

    def rsync(self, *args, options=None, func=subprocess.run, **func_args):
        return func(
            _rsync_host_cmd(
                *args,
                options=(options or {}, self.options, DEFAULT_OPTIONS),
                password=self.password,
                sudo=self.sudo,
            ),
            **{"check": True, "stdin": subprocess.DEVNULL} | func_args,
        )


# Note that when ControlMaster goes away (connection breaks), any ssh clients
# connected through it will time out after a combination of
#   ServerAliveCountMax + ServerAliveInterval + ConnectionAttempts
# identical to the ControlMaster process.
# Specifying different values for the clients, to make them exit faster when
# the ControlMaster dies, has no effect. They seem to ignore the options.
#
# If you need to kill the clients quickly after ControlMaster disconnects,
# you need to set up an independent polling logic (ie. every 0.1sec) that
# checks .assert_master() and manually signals the running clients
# when it gets GoneAwayError from it.

class ManagedSSHConnection(Connection):
    """
    Prepare to connect to an SSH server specified in `options`.

    - If `password` is given, spawn the `ssh` command via `sshpass`
      and pass the password to it.

    - If `sudo` specifies a username, call `sudo(8)` on the remote shell
      to run under a different user on the remote host.
    """

    def __init__(self, options, *, password=None, sudo=None):
        self.logger = _get_logger()

        self.options = dict(options)
        self.password = password
        self.sudo = sudo
        self._tmpdir = None
        self._master_proc = None

    def assert_master(self):
        proc = self._master_proc
        if not proc:
            raise NotConnectedError("SSH ControlMaster is not running")
        # we need to consume any potential proc output for the process to
        # actually terminate (stop being a zombie) if it crashes
        out = proc.stdout.read()
        code = proc.poll()
        if code is not None:
            self._master_proc = None
            out = f":\n{out.decode()}" if out else ""
            raise GoneAwayError(
                f"SSH ControlMaster on {self._tmpdir} exited with {code}{out}",
            )

    def disconnect(self):
        proc = self._master_proc
        if not proc:
            return
        log_opts = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in self.options.items())
        self.logger.info(f"disconnecting: {log_opts}")
        proc.kill()
        # don't zombie forever, return EPIPE on any attempts to write to us
        proc.stdout.close()
        proc.wait()
        (self._tmpdir / "control.sock").unlink(missing_ok=True)
        self._master_proc = None

    def connect(self, *, block=True):
        """
        Establish a persistent connection to the remote.

        If `block` is True, wait for the connection to be up,
        otherwise raise BlockingIOError if the connection is still down.
        """
        if not self._tmpdir:
            tmp_dir = tempfile.TemporaryDirectory(prefix="atex-ssh-")
            self._tmpdir = Path(tmp_dir.name)
            weakref.finalize(self, tmp_dir.cleanup)

        sock = self._tmpdir / "control.sock"

        if not self._master_proc:
            log_opts = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in self.options.items())
            self.logger.info(f"connecting: {log_opts}")
            option_layers = (
                {"SessionType": "none", "ControlMaster": "yes", "ControlPath": sock},
                self.options, DEFAULT_OPTIONS,
            )
            self._master_proc = subprocess.Popen(
                _options_to_ssh(*option_layers, password=self.password),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=str(self._tmpdir),
                start_new_session=True,  # resist Ctrl-C
            )
            os.set_blocking(self._master_proc.stdout.fileno(), False)

        # NOTE: ideally, we would .read() before checking .poll() because
        #       if the process writes a lot, it gets stuck in the pipe
        #       (in kernel) and the process never ends; but output-appending
        #       code would be obscure, and ssh(1) never outputs that much ..

        proc = self._master_proc
        if block:
            while proc.poll() is None:
                if sock.exists():
                    break
                time.sleep(0.1)
            else:
                code = proc.poll()
                os.set_blocking(proc.stdout.fileno(), True)
                out = proc.stdout.read()
                out = f":\n{out.decode()}" if out else ""
                self._master_proc = None
                raise ConnectError(
                    f"SSH ControlMaster failed to start on {self._tmpdir} with {code}{out}",
                )
        else:
            code = proc.poll()
            if code is not None:
                os.set_blocking(proc.stdout.fileno(), True)
                out = proc.stdout.read()
                out = f":\n{out.decode()}" if out else ""
                self._master_proc = None
                raise ConnectError(
                    f"SSH ControlMaster failed to start on {self._tmpdir} with {code}{out}",
                )
            elif not sock.exists():
                raise BlockingIOError("SSH ControlMaster not yet ready")

    def _extra_client_opts(self):
        """
        ssh(1) client has a nasty habit of ignoring ControlPath when the
        socket cannot be reached, trying to connect directly - workaround this
        by setting ProxyCommand to always-failing cmd; if ControlPath works,
        it gets ignored, if it doesn't, client fails
        """
        return {
            "ControlPath": self._tmpdir / "control.sock",
            "ControlMaster": "no",
            "ProxyCommand": "false",
        }

    def forward(self, forward_type, *spec, cancel=False):
        """
        Add (one or more) ssh forwarding specifications as `spec` to an
        already-connected instance. Each specification has to follow the
        format of LocalForward or RemoteForward (see `ssh_config(5)`).
        Ie. `1234 1.2.3.4:22` or `0.0.0.0:1234 1.2.3.4:22`.

        - `forward_type` must be either LocalForward or RemoteForward.

        - If `cancel` is `True`, cancel the forwarding instead of adding it.
        """
        assert forward_type in ("LocalForward", "RemoteForward")
        self.assert_master()
        option_layers = (
            self._extra_client_opts(), {forward_type: spec}, self.options, DEFAULT_OPTIONS,
        )
        action = "forward" if not cancel else "cancel"
        subprocess.run(
            _options_to_ssh(*option_layers, extra_cli_flags=("-O", action)),
            check=True,
        )

    def cmd(self, command, *, options=None, func=subprocess.run, **func_args):
        self.assert_master()
        option_layers = (
            self._extra_client_opts(), options or {}, self.options, DEFAULT_OPTIONS,
        )
        if command:
            # ssh_config RemoteCommand interprets %-tokens (%h, %p, etc.)
            remote_cmd = _shell_cmd(command, sudo=self.sudo)
            option_layers = ({"RemoteCommand": remote_cmd.replace("%", "%%")}, *option_layers)
        return func(
            _options_to_ssh(*option_layers),
            **func_args,
        )

    def rsync(self, *args, options=None, func=subprocess.run, **func_args):
        self.assert_master()
        return func(
            _rsync_host_cmd(
                *args,
                options=(self._extra_client_opts(), options or {}, self.options, DEFAULT_OPTIONS),
                sudo=self.sudo,
            ),
            **{"check": True, "stdin": subprocess.DEVNULL} | func_args,
        )
