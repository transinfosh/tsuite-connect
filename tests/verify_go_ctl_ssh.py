"""Exercise the Go CLI against isolated TLS claim and two real loopback sshd processes."""

import argparse
import contextlib
import getpass
import hashlib
import importlib.util
import json
import os
import pty
import select
import struct
import termios
import fcntl
import pathlib
import shlex
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from wsgiref.simple_server import make_server
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SESSION = "012345abcdef"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def key(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return " ".join(path.with_name(path.name + ".pub").read_text().split()[:2])


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextlib.contextmanager
def sshd(root, name, listen, authorized, username):
    config = root / (name + ".conf")
    config.write_text(
        f"Port {listen}\nListenAddress 127.0.0.1\nHostKey {root}/{name}-host\n"
        f"PidFile {root}/{name}.pid\nAuthorizedKeysFile {authorized}\n"
        f"PasswordAuthentication no\nKbdInteractiveAuthentication no\nUsePAM yes\n"
        f"AllowUsers {username}\nStrictModes yes\nExposeAuthInfo yes\n"
        "AcceptEnv TSUITE_CLIENT_CLEANUP_REPORTED\n"
    )
    with (root / (name + ".log")).open("w") as log:
        process = subprocess.Popen(
            ["sudo", "-n", "/usr/sbin/sshd", "-D", "-e", "-f", str(config)], stdout=log, stderr=log,
        )
        try:
            for _ in range(100):
                if process.poll() is not None:
                    break
                try:
                    socket.create_connection(("127.0.0.1", listen), timeout=0.1).close()
                    break
                except ConnectionRefusedError:
                    time.sleep(0.025)
            else:
                raise RuntimeError(f"{name} sshd did not start")
            if process.poll() is not None:
                raise RuntimeError((root / (name + ".log")).read_text())
            yield
        finally:
            process.terminate()
            process.wait(timeout=10)


def verify(binary, root):
    sys.path.insert(0, str(ROOT / "console"))
    console = load_module("tsuite_connect_console", ROOT / "console/tsuite_connect_console.py")
    remote_action = load_module("tsuite_connect_remote_action", ROOT / "console/tsuite_connect_remote_action.py")
    username = getpass.getuser()
    edge_port, customer_port = port(), port()
    private_state = root / "broker"
    (private_state / "sessions").mkdir(parents=True)
    ca = key(remote_action.identity_path(mock.Mock(state_dir=private_state), SESSION))
    edge_key = key(root / "edge-host")
    customer_key = key(root / "customer-host")
    edge_pin = root / "edge_known_hosts"
    edge_pin.write_text(f"[127.0.0.1]:{edge_port} {edge_key}\n")
    settings = mock.Mock(state_dir=private_state, host="127.0.0.1", port=edge_port, user=username, known_hosts_file=edge_pin)
    token = "a" * 43
    expires = int(time.time()) + 300
    broker_state = remote_action.session_state_path(settings, SESSION)
    broker_state.write_text(json.dumps({
        "id": SESSION, "identity_file": str(remote_action.identity_path(settings, SESSION)),
        "claim_generation": 7, "claim_hash": hashlib.sha256(token.encode()).hexdigest(),
        "claim_expires_at": expires,
    }))
    state_file = root / "session.json"
    state = {
        "id": SESSION, "status": "issued", "tunnel_reachable": False, "expires_at": expires,
        "token_expires_at": expires, "remote_port": customer_port, "portable_operator": True,
        "platform": "windows", "customer_ssh_user": username, "customer_host_key": customer_key,
    }

    def save_state():
        state_file.write_text(json.dumps(state))

    save_state()
    close_audit = root / "close-audit.json"
    relay = root / "relay.py"
    relay.write_text(
        f"import json, pathlib, sys\nsys.path.insert(0, {str(ROOT / 'bastion')!r})\n"
        "import tsuite_connect_console_action as action\n"
        f"state = pathlib.Path({str(state_file)!r})\n"
        f"audit = pathlib.Path({str(close_audit)!r})\n"
        "action.manager_output = lambda *args: state.read_text()\n"
        "def manager(*args):\n"
        "    audit.write_text(json.dumps(args))\n"
        "    current = json.loads(state.read_text()); current['status'] = 'closed'\n"
        "    state.write_text(json.dumps(current))\n"
        "    return 0\n"
        "action.run_manager = manager\n"
        f"raise SystemExit(action.relay_session({SESSION!r}))\n"
    )
    customer = root / "customer.py"
    # Only the customer OS process is substituted. Both SSH handshakes, pins,
    # certificate checks, proxying and terminal streams use real OpenSSH.
    customer.write_text(
        "import base64, os, shlex, sys\n"
        "raw = os.environ.get('SSH_ORIGINAL_COMMAND', '')\n"
        "if not raw:\n"
        "    print('pty-ready', flush=True)\n"
        "    os.execl('/bin/sh', 'sh', '-i')\n"
        "argv = shlex.split(raw)\n"
        "assert argv[:4] == ['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand']\n"
        "command = base64.b64decode(argv[4]).decode('utf-16-le')\n"
        "if ' -Mode Activity ' in command: raise SystemExit(0)\n"
        f"if ' -Mode Close ' in command: print('cleanup-scheduled:{SESSION}'); raise SystemExit(255)\n"
        "os.execl('/bin/sh', 'sh', '-c', command)\n"
    )
    native_expiry = time.strftime("%Y%m%d%H%M%SZ", time.gmtime(expires))
    trust = f'cert-authority,principals="{SESSION}",expiry-time="{native_expiry}"'
    edge_keys, customer_keys = root / "edge-keys", root / "customer-keys"
    edge_keys.write_text(f'{trust},restrict,command="python3 {shlex.quote(str(relay))}" {ca}\n')
    customer_keys.write_text(f'{trust},restrict,pty,command="python3 {shlex.quote(str(customer))}" {ca}\n')

    server_key, server_cert = root / "tls.key", root / "tls.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
        "-keyout", str(server_key), "-out", str(server_cert),
    ], check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(server_cert, server_key)
    app = console.Application(console.Settings(
        client_id="test-client", client_secret="test-secret", allowed_org="test",
        allowed_team=None, public_url="https://127.0.0.1/connect", state_dir=root / "web",
    ))

    def claim_manager(action, input_text=None):
        assert action == "claim"
        try:
            return json.dumps(remote_action.claim_operator(settings, json.loads(input_text)))
        except remote_action.RemoteActionError as error:
            status, message = console.ACTION_ERRORS[error.code]
            raise console.ConsoleError(message, code=error.code, status=console.HTTPStatus(status)) from error

    def application(environ, respond):
        assert environ["PATH_INFO"] == "/connect/operator-claim"
        return app.operator_claim(environ, respond)

    config = root / "config"
    config.mkdir(mode=0o700)
    env = os.environ | {"SSL_CERT_FILE": str(server_cert), "XDG_CONFIG_HOME": str(config)}

    def cli(*args, data=b""):
        return subprocess.run([str(binary), *args], input=data, capture_output=True, env=env, timeout=30)

    def shell():
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        with subprocess.Popen([str(binary), "shell", "--resume", SESSION], stdin=slave, stdout=slave,
                stderr=slave, env=env) as process:
            os.close(slave)
            received = bytearray()
            sent = False
            deadline = time.monotonic() + 6
            try:
                while time.monotonic() < deadline:
                    if not select.select([master], [], [], 0.1)[0]:
                        if process.poll() is not None:
                            break
                        continue
                    try:
                        received.extend(os.read(master, 4096))
                    except OSError:
                        break
                    if not sent and b"pty-ready" in received:
                        os.write(master, b"printf '%s%s\\n' pty- shell-ok; exit\n")
                        sent = True
                assert b"pty-shell-ok" in received, received.decode(errors="replace")
                assert process.wait(timeout=2) == 0
            finally:
                if process.poll() is None:
                    process.kill()
                os.close(master)

    with (
        mock.patch.object(console, "manager", claim_manager),
        mock.patch.object(remote_action, "remote_session", side_effect=lambda *_: json.loads(state_file.read_text())),
        sshd(root, "edge", edge_port, edge_keys, username),
        sshd(root, "customer", customer_port, customer_keys, username),
        make_server("127.0.0.1", 0, application, handler_class=console.QuietHandler) as server,
    ):
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            grant = json.dumps({"id": SESSION, "token": token, "url": f"https://127.0.0.1:{server.server_port}/connect"})
            result = cli("claim", data=grant.encode())
            assert result.returncode == 0, result.stderr
            duplicate = cli("claim", data=grant.encode())
            assert duplicate.returncode and b"claim_already_consumed" in duplicate.stderr, duplicate.stderr
            status = cli("status")
            assert json.loads(status.stdout)["phase"] == "waiting_for_customer", status.stderr
            timeout = cli("exec", "--wait-timeout", "200ms", "--command", "exit 0")
            assert timeout.returncode and b"Credentials retained" in timeout.stderr and not timeout.stdout, timeout
            state.update(status="enrolled", tunnel_reachable=False)
            save_state()
            status = cli("status")
            assert json.loads(status.stdout)["phase"] == "waiting_for_tunnel", status.stderr
            state.update(tunnel_reachable=True, customer_host_key=edge_key)
            save_state()
            bad_pin = cli("exec", "--command", "exit 0")
            assert bad_pin.returncode and b"host key mismatch" in bad_pin.stderr and not bad_pin.stdout, bad_pin
            state.update(customer_host_key=customer_key)
            save_state()
            payload = bytes(range(256)) * 8192
            ran = cli("exec", "--resume", SESSION, "--command", "cat; exit 37", data=payload)
            assert ran.returncode == 37, ran.stderr
            assert ran.stdout == payload and b"connected" in ran.stderr
            shell()
            closed = cli("close", "--resume", SESSION)
            assert closed.returncode == 0, closed.stderr
            assert json.loads(close_audit.read_bytes()) == [
                "close", SESSION, "--closed-by", f"certificate:{SESSION}", "--mode", "force", "--reason",
                "绑定证书自行撤销会话", "--certificate-generation", "7", "--client-cleanup-reported",
            ]
            assert not (config / "tsuite-ctl" / SESSION / "credential.json").exists()
        finally:
            server.shutdown()
            thread.join()
    print("Go CLI + real OpenSSH: TLS claim, phases, timeout/resume, independent pins, 2 MiB stdin, exit 37, PTY, bound close: PASS")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=pathlib.Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="tsuite-go-sshd-", dir=pathlib.Path.home()) as temp:
        verify(args.binary.resolve(), pathlib.Path(temp))
