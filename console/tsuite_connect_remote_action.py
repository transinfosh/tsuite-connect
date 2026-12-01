#!/usr/bin/env python3
"""Broker per-session operator keys and constrained support actions."""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import secrets
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import struct
import tempfile
import time
from dataclasses import dataclass
from typing import Any


CUSTOMER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
SESSION_RE = re.compile(r"^[a-f0-9]{12}$")
CREATED_BY_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,128}$")
PUBLIC_KEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp256) [A-Za-z0-9+/=]+$")
CONTROL_PATH = "/var/lib/tsuite-connect-operator/ssh-control-%C"
CONFIG_PATH = pathlib.Path("/etc/tsuite-connect-control/action.json")


class RemoteActionError(RuntimeError):
	def __init__(self, message: str, code: str | None = None):
		super().__init__(message)
		self.code = code


def atomic_write(path: pathlib.Path, content: str, mode: int = 0o600) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
	try:
		with os.fdopen(fd, "w", encoding="utf-8") as handle:
			handle.write(content)
			handle.flush()
			os.fsync(handle.fileno())
		os.chmod(temporary_name, mode)
		os.replace(temporary_name, path)
	finally:
		with contextlib.suppress(FileNotFoundError):
			os.unlink(temporary_name)


def read_json(path: pathlib.Path) -> dict[str, Any]:
	try:
		with path.open(encoding="utf-8") as handle:
			value = json.load(handle)
	except (FileNotFoundError, json.JSONDecodeError) as error:
		raise RemoteActionError(f"配置或状态无效: {path}") from error
	if not isinstance(value, dict):
		raise RemoteActionError(f"配置或状态必须是 JSON 对象: {path}")
	return value


@dataclass(frozen=True)
class Settings:
	host: str
	port: int
	user: str
	bridge_identity_file: pathlib.Path
	edge_identity_file: pathlib.Path
	known_hosts_file: pathlib.Path
	state_dir: pathlib.Path

	@classmethod
	def load(cls, path: pathlib.Path = CONFIG_PATH) -> "Settings":
		value = read_json(path)
		settings = cls(
			host=str(value["host"]),
			port=int(value.get("port", 22)),
			user=str(value["user"]),
			bridge_identity_file=pathlib.Path(value["bridge_identity_file"]),
			edge_identity_file=pathlib.Path(value["edge_identity_file"]),
			known_hosts_file=pathlib.Path(value["known_hosts_file"]),
			state_dir=pathlib.Path(value["state_dir"]),
		)
		settings.validate()
		return settings

	def validate(self) -> None:
		if not re.fullmatch(r"[A-Za-z0-9.-]+", self.host):
			raise RemoteActionError("堡垒机域名无效")
		if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", self.user):
			raise RemoteActionError("堡垒机用户名无效")
		if not 1 <= self.port <= 65535:
			raise RemoteActionError("堡垒机 SSH 端口无效")
		for path in (self.bridge_identity_file, self.edge_identity_file, self.known_hosts_file):
			if not path.is_file():
				raise RemoteActionError(f"SSH 文件不存在: {path}")
		if not self.state_dir.is_dir():
			raise RemoteActionError(f"会话状态目录不存在: {self.state_dir}")


def validate_customer(value: str) -> str:
	if not CUSTOMER_RE.fullmatch(value):
		raise argparse.ArgumentTypeError("客户标识无效")
	return value


def validate_session_id(value: str) -> str:
	if not SESSION_RE.fullmatch(value):
		raise argparse.ArgumentTypeError("会话 ID 无效")
	return value


def validate_created_by(value: str) -> str:
	if not CREATED_BY_RE.fullmatch(value):
		raise argparse.ArgumentTypeError("会话创建人格式无效")
	return value


def validate_purpose(value: str, *, allow_empty: bool = False) -> str:
	value = value.strip()
	if (not value and not allow_empty) or len(value) > 200 or any(ord(character) < 32 for character in value):
		raise argparse.ArgumentTypeError("支持用途必须为 1-200 个可见字符")
	return value


def run(
	args: list[str],
	*,
	input_text: str | None = None,
	env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
	return subprocess.run(
		args, input=input_text, stdin=subprocess.DEVNULL if input_text is None else None,
		text=True, check=False, capture_output=True, env=env, timeout=23
	)


def customer_proxy_environment() -> dict[str, str]:
	# ProxyCommand is executed through $SHELL. Keep the broker account nologin,
	# and override the shell only for the strictly generated customer SSH child.
	environment = os.environ.copy()
	environment["SHELL"] = "/bin/sh"
	return environment


def ensure_success(result: subprocess.CompletedProcess[str], message: str) -> str:
	if result.returncode != 0:
		detail = result.stderr.strip() or message
		for line in detail.splitlines():
			if re.fullmatch(r"TSUITE_ACTION_ERROR (force_online|tunnel_probe_failed|platform_conflict|session_ended)", line):
				raise RemoteActionError(message, line.split()[1])
		raise RemoteActionError(detail)
	return result.stdout


def bridge_ssh_args(settings: Settings, *, multiplex: bool = True) -> list[str]:
	arguments = [
		"ssh", "-F", "none", "-T", "-i", str(settings.bridge_identity_file),
		"-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
		"-o", "StrictHostKeyChecking=yes",
		"-o", f"UserKnownHostsFile={settings.known_hosts_file}",
		"-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10",
		"-o", "ConnectionAttempts=1", "-o", "ServerAliveInterval=30",
		"-o", "ServerAliveCountMax=3", "-p", str(settings.port),
	]
	if multiplex:
		arguments.extend([
			"-o", "ControlMaster=auto", "-o", "ControlPersist=3600",
			"-o", f"ControlPath={CONTROL_PATH}",
		])
	else:
		arguments.extend(["-o", "ControlMaster=no", "-o", "ControlPath=none"])
	arguments.append(f"{settings.user}@{settings.host}")
	return arguments


def test_edge_operator(settings: Settings) -> None:
	result = run([
		"ssh", "-F", "none", "-T", "-i", str(settings.edge_identity_file),
		"-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
		"-o", "StrictHostKeyChecking=yes",
		"-o", f"UserKnownHostsFile={settings.known_hosts_file}",
		"-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10",
		"-o", "ConnectionAttempts=1", "-p", str(settings.port),
		f"{settings.user}@{settings.host}", "self-test",
	])
	ensure_success(result, "edge forced proxy 自检失败")


def remote_action(
	settings: Settings,
	*arguments: str,
	input_text: str | None = None,
	multiplex: bool = True,
) -> subprocess.CompletedProcess[str]:
	command = [shlex.quote(argument) for argument in arguments]
	result = run([*bridge_ssh_args(settings, multiplex=multiplex), *command], input_text=input_text)
	if multiplex and result.returncode == 255 and arguments[0] in {"show", "list", "policy-show"}:
		return run([*bridge_ssh_args(settings, multiplex=False), *command], input_text=input_text)
	return result


def session_state_path(settings: Settings, session_id: str) -> pathlib.Path:
	if not SESSION_RE.fullmatch(session_id):
		raise RemoteActionError("会话 ID 无效")
	return settings.state_dir / "sessions" / f"{session_id}.json"


def identity_path(settings: Settings, session_id: str) -> pathlib.Path:
	return settings.state_dir / "sessions" / f"{session_id}.ed25519"


def load_local_session(settings: Settings, session_id: str) -> dict[str, Any]:
	value = read_json(session_state_path(settings, session_id))
	if value.get("id") != session_id or value.get("identity_file") != str(identity_path(settings, session_id)):
		raise RemoteActionError("本地会话状态与会话 ID 不一致")
	if not identity_path(settings, session_id).is_file():
		raise RemoteActionError("会话 operator identity 不存在")
	return value


@contextlib.contextmanager
def local_session_lock(settings: Settings, session_id: str):
	# Keep the existing claim lock path so all state writers serialize with claim.
	session_state_path(settings, session_id)
	lock_path = settings.state_dir / "sessions" / f"{session_id}.claim.lock"
	with lock_path.open("a", encoding="utf-8") as lock:
		deadline = time.monotonic() + 22
		while True:
			try:
				fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
				break
			except BlockingIOError:
				if time.monotonic() >= deadline:
					raise RemoteActionError("等待会话锁超时", "operation_timeout")
				time.sleep(0.05)
		yield


def remove_local_session(settings: Settings, session_id: str) -> None:
	state = session_state_path(settings, session_id)
	if state.is_file():
		local = read_json(state)
		events = local.get("claim_reissues")
		if events:
			atomic_write(settings.state_dir / "audit" / f"{session_id}.json",
				json.dumps({"session_id": session_id, "reissues": events}, ensure_ascii=False) + "\n")
		digests = {key: local[key] for key in ("claim_hash", "claim_consumed_hash", "claim_expires_at") if key in local}
		if digests and local.get("claim_expires_at", 0) > int(time.time()):
			atomic_write(state.with_suffix(".ended"), json.dumps(digests) + "\n")
	for path in (identity_path(settings, session_id), session_state_path(settings, session_id)):
		with contextlib.suppress(FileNotFoundError):
			path.unlink()


def remote_session(settings: Settings, session_id: str) -> dict[str, Any]:
	result = remote_action(settings, "show", session_id)
	try:
		value = json.loads(ensure_success(result, "无法读取堡垒机会话"))
	except json.JSONDecodeError as error:
		raise RemoteActionError("堡垒机返回了无效会话状态") from error
	if not isinstance(value, dict) or value.get("id") != session_id:
		raise RemoteActionError("堡垒机会话与请求不一致")
	return value


def close_remote(
	settings: Settings,
	session_id: str,
	closed_by: str,
	mode: str,
	reason: str,
) -> subprocess.CompletedProcess[str]:
	request = json.dumps({
		"closed_by": closed_by,
		"mode": mode,
		"reason": reason,
	}, ensure_ascii=False, separators=(",", ":")) + "\n"
	return remote_action(settings, "close", session_id, input_text=request)


def create_session(
	settings: Settings, customer: str, created_by: str, purpose: str = "", platform: str = "linux",
) -> dict[str, Any]:
	if platform not in ("linux", "windows"):
		raise RemoteActionError("客户操作系统无效")
	sessions_dir = settings.state_dir / "sessions"
	sessions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
	with tempfile.TemporaryDirectory(prefix="tsuite-connect-operator.") as temporary_dir:
		key_path = pathlib.Path(temporary_dir) / "operator_ed25519"
		key_result = run([
			"ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C",
			f"tsuite-support:{customer}:{created_by}", "-f", str(key_path),
		])
		ensure_success(key_result, "无法生成会话 operator identity")
		public_key = key_path.with_suffix(".pub").read_text(encoding="utf-8").strip()
		request = json.dumps({
		"customer": customer,
			"platform": platform,
			"portable_operator": True,
			"operator_public_key": public_key,
			"created_by": created_by,
			"purpose": purpose,
		}, ensure_ascii=False, separators=(",", ":")) + "\n"
		created_result = remote_action(settings, "create", input_text=request)
		try:
			created = json.loads(ensure_success(created_result, "堡垒机会话创建失败"))
		except json.JSONDecodeError as error:
			raise RemoteActionError("堡垒机返回了无效创建结果") from error
		session_id = created.get("id") if isinstance(created, dict) else None
		if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
			raise RemoteActionError("堡垒机返回了无效会话 ID")
		if created.get("platform", "linux") != platform:
			close_remote(settings, session_id, "system:broker", "force", "堡垒机未返回请求的操作系统")
			raise RemoteActionError("堡垒机不支持请求的操作系统，请同步升级")
		if not isinstance(created.get("token"), str) or not isinstance(created.get("customer_command"), str):
			close_remote(settings, session_id, "system:broker", "force", "堡垒机返回的会话凭据无效")
			raise RemoteActionError("堡垒机返回的会话凭据无效")
		if (created.get("portable_operator") is not True or type(created.get("token_expires_at")) is not int
			or created["token_expires_at"] <= int(time.time())):
			close_remote(settings, session_id, "system:broker", "force", "堡垒机未启用支持机授权")
			raise RemoteActionError("请同步升级堡垒机支持机授权模块")
		if not isinstance(created.get("expires_at"), int) or created["expires_at"] <= int(time.time()):
			close_remote(settings, session_id, "system:broker", "force", "堡垒机返回的会话到期时间无效")
			raise RemoteActionError("堡垒机返回的会话到期时间无效")
		claim_token = secrets.token_urlsafe(32)
		try:
			atomic_write(identity_path(settings, session_id), key_path.read_text(encoding="utf-8"))
			atomic_write(
				session_state_path(settings, session_id),
				json.dumps({
					"id": session_id,
					"customer": customer,
					"platform": platform,
					"created_by": created_by,
					"purpose": purpose,
					"expires_at": created["expires_at"],
					"idle_timeout_seconds": created.get("idle_timeout_seconds"),
					"identity_file": str(identity_path(settings, session_id)),
					"claim_hash": hashlib.sha256(claim_token.encode()).hexdigest(),
					"claim_generation": 1,
					"claim_expires_at": created["token_expires_at"],
				}, ensure_ascii=False, sort_keys=True) + "\n",
			)
		except Exception:
			close_remote(settings, session_id, "system:broker", "force", "控制机无法保存会话独立私钥")
			remove_local_session(settings, session_id)
			raise
	created["operator_claim_token"] = claim_token
	return created


def set_customer_platform(settings: Settings, session_id: str, platform: str, expected: str | None = None) -> dict[str, Any]:
	if platform not in ("linux", "windows"):
		raise RemoteActionError("客户操作系统无效")
	with local_session_lock(settings, session_id):
		remote = remote_session(settings, session_id)
		if remote.get("status") != "issued":
			raise RemoteActionError("客户已接入，不能再切换客户机操作系统")
		request = json.dumps({"platform": platform, "expected_platform": expected}, separators=(",", ":")) + "\n"
		result = remote_action(settings, "set-platform", session_id, input_text=request)
		try:
			updated = json.loads(ensure_success(result, "无法设置客户机操作系统"))
		except json.JSONDecodeError as error:
			raise RemoteActionError("堡垒机返回了无效系统设置") from error
		if not isinstance(updated, dict) or updated.get("id") != session_id or updated.get("platform") != platform:
			raise RemoteActionError("堡垒机返回的系统设置与请求不一致")
		local = load_local_session(settings, session_id)
		local["platform"] = platform
		atomic_write(session_state_path(settings, session_id), json.dumps(local, ensure_ascii=False, sort_keys=True) + "\n")
		return updated


def windows_command(command: list[str]) -> str:
	"""Pass native Windows argv without cmd.exe or PowerShell string interpolation."""
	quote = lambda value: "'" + value.replace("'", "''") + "'"
	script = (
		"$ErrorActionPreference = 'Stop'; $start = New-Object Diagnostics.ProcessStartInfo; "
		f"$start.FileName = {quote(command[0])}; "
		f"$start.Arguments = {quote(subprocess.list2cmdline(command[1:]))}; "
		"$start.UseShellExecute = $false; $process = [Diagnostics.Process]::Start($start); "
		"$process.WaitForExit(); exit $process.ExitCode"
	)
	return encoded_powershell(script)


def encoded_powershell(script: str) -> str:
	return "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand " + base64.b64encode(
		script.encode("utf-16-le")
	).decode()


def windows_cleanup(session_id: str) -> str:
	if not re.fullmatch(r"[a-f0-9]{12}", session_id):
		raise ValueError("会话 ID 无效")
	return encoded_powershell(
		f"& (Join-Path $env:ProgramData 'TSuiteSupport/{session_id}/client.ps1') "
		f"-Mode Close -SessionId '{session_id}'"
	)


def customer_login_arguments(remote, session_id):
	if "customer_ssh_user" not in remote:
		return [f"tsuite-ops-{session_id[:8]}@127.0.0.1"]
	user = remote["customer_ssh_user"]
	if remote.get("platform") != "windows" or (not isinstance(user, str) or not user or len(user) > 256 or user.strip() != user
		or re.search(r"""[\x00-\x1f\x7f'`";&<>|(){}$\\*/?\[\]!]""", user)
		or re.search(r"(^-|\s-)", user)
		or ("@" in user and (user.count("@") != 1 or not user.split("@")[0]
			or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", user.split("@")[1])))):
		raise RemoteActionError("Invalid Windows customer SSH user.")
	return ["-l", user, "127.0.0.1"]


def customer_ssh_args(
	settings: Settings,
	session_id: str,
	remote: dict[str, Any],
	known_hosts: pathlib.Path,
) -> list[str]:
	load_local_session(settings, session_id)
	host_key = remote.get("customer_host_key")
	if not isinstance(host_key, str) or not PUBLIC_KEY_RE.fullmatch(host_key):
		raise RemoteActionError("客户尚未接入或客户 Host Key 无效")
	port = int(remote.get("remote_port", 0))
	if not 1024 <= port <= 65535:
		raise RemoteActionError("客户反向端口无效")
	if remote.get("status") != "enrolled" or not remote.get("tunnel_reachable"):
		raise RemoteActionError("客户隧道当前不可达")
	atomic_write(known_hosts, f"[127.0.0.1]:{port} {host_key}\n")
	proxy_command = shlex.join([
		"ssh", "-F", "none", "-T", "-i", str(settings.edge_identity_file),
		"-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
		"-o", "StrictHostKeyChecking=yes",
		"-o", f"UserKnownHostsFile={settings.known_hosts_file}",
		"-o", "ConnectTimeout=10", "-o", "ConnectionAttempts=1",
		"-o", "ClearAllForwardings=yes", "-p", str(settings.port),
		f"{settings.user}@{settings.host}", "proxy", session_id,
	])
	return [
		"ssh", "-F", "none", "-i", str(identity_path(settings, session_id)),
		"-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
		"-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
		"-o", "ConnectTimeout=10", "-o", "ConnectionAttempts=1",
		"-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
		"-o", f"ProxyCommand={proxy_command}", "-p", str(port),
		*customer_login_arguments(remote, session_id),
	]


def connect_with_activity(arguments, base_arguments, remote, session_id, running_command, env=None):
	import importlib.util
	module_path = pathlib.Path(__file__).resolve().with_name("tsuite_connect_activity.py")
	if not module_path.is_file():
		module_path = pathlib.Path(__file__).resolve().parents[1] / "operator" / "tsuite_connect_activity.py"
	spec = importlib.util.spec_from_file_location("tsuite_connect_activity", module_path)
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module.connect(arguments, base_arguments, remote.get("platform", "linux"), session_id,
		running_command=running_command, env=env)


def connect_customer(settings: Settings, session_id: str, command: list[str] | None = None) -> int:
	remote = remote_session(settings, session_id)
	with tempfile.TemporaryDirectory(prefix="tsuite-support-known-hosts.") as temporary_dir:
		known_hosts = pathlib.Path(temporary_dir) / "known_hosts"
		arguments = customer_ssh_args(settings, session_id, remote, known_hosts)
		base_arguments = list(arguments)
		if command:
			arguments.append(windows_command(command) if remote.get("platform") == "windows" else shlex.join(command))
		if remote.get("idle_timeout_seconds"):
			return connect_with_activity(arguments, base_arguments, remote, session_id, bool(command), customer_proxy_environment())
		return subprocess.call(arguments, env=customer_proxy_environment())


def close_session(
	settings: Settings,
	session_id: str,
	closed_by: str,
	*,
	force: bool = False,
	reason: str | None = None,
	web_actor: dict[str, Any] | None = None,
) -> None:
	with local_session_lock(settings, session_id):
		remote = remote_session(settings, session_id)
		status = str(remote.get("status", ""))
		if status in {"closed", "expired"}:
			remove_local_session(settings, session_id)
			return
		if status in {"enrolled", "revoking"} and not force:
			local = load_local_session(settings, session_id)
			if not local.get("cleanup_confirmed_at"):
				with tempfile.TemporaryDirectory(prefix="tsuite-support-known-hosts.") as temporary_dir:
					known_hosts = pathlib.Path(temporary_dir) / "known_hosts"
					arguments = customer_ssh_args(settings, session_id, remote, known_hosts)
					cleanup = run(
						[*arguments, windows_cleanup(session_id) if remote.get("platform") == "windows"
						 else "sudo -n /usr/local/sbin/tsuite-support-client close"],
						env=customer_proxy_environment(),
					)
					# The customer emits this marker only after its cleanup task starts.
					# That task deliberately tears down the SSH tunnel, so the SSH process
					# may report a connection-loss exit code after delivering the marker.
					if f"cleanup-scheduled:{session_id}" not in cleanup.stdout:
						raise RemoteActionError("客户侧清理未确认；会话未撤销，请重试或由运维显式 force-close")
				local["cleanup_confirmed_at"] = int(time.time())
				atomic_write(
					session_state_path(settings, session_id),
					json.dumps(local, ensure_ascii=False, sort_keys=True) + "\n",
				)
		close_reason = reason if force else (
			"客户侧清理已确认" if status in {"enrolled", "revoking"} else "客户尚未接入"
		)
		if web_actor is not None:
			request = json.dumps(web_actor | {"closed_by": closed_by, "mode": "force", "reason": close_reason}) + "\n"
			result = remote_action(settings, "force-close-web", session_id, input_text=request)
		else:
			result = close_remote(
				settings,
				session_id,
				closed_by,
				"force" if force else "normal",
				close_reason or "运维人员强制撤销会话",
			)
		ensure_success(result, "堡垒机会话关闭失败")
		remove_local_session(settings, session_id)


def garbage_collect(settings: Settings) -> None:
	sessions_dir = settings.state_dir / "sessions"
	now = int(time.time())
	for ended in sessions_dir.glob("*.ended"):
		if SESSION_RE.fullmatch(ended.stem):
			with local_session_lock(settings, ended.stem), contextlib.suppress(FileNotFoundError):
				if read_json(ended)["claim_expires_at"] <= now:
					ended.unlink()
	for state_path in sessions_dir.glob("*.json"):
		session_id = state_path.stem
		if not SESSION_RE.fullmatch(session_id):
			continue
		with local_session_lock(settings, session_id):
			try:
				remote = remote_session(settings, session_id)
			except RemoteActionError:
				with contextlib.suppress(RemoteActionError, KeyError, TypeError, ValueError):
					local = load_local_session(settings, session_id)
					if not local.get("idle_timeout_seconds") and int(local["expires_at"]) <= int(time.time()):
						remove_local_session(settings, session_id)
				continue
			if remote.get("status") in {"closed", "expired"}:
				remove_local_session(settings, session_id)
	for key_path in sessions_dir.glob("*.ed25519"):
		session_id = key_path.name.removesuffix(".ed25519")
		if (
			SESSION_RE.fullmatch(session_id)
			and not session_state_path(settings, session_id).exists()
			and int(key_path.stat().st_mtime) <= now - 300
		):
			with local_session_lock(settings, session_id), contextlib.suppress(FileNotFoundError):
				if not session_state_path(settings, session_id).exists():
					key_path.unlink()


def live_portable_session(remote: dict[str, Any], now: int) -> bool:
	return (
		remote.get("portable_operator") is True
		and remote.get("status") in {"issued", "enrolled"}
		and now < remote["expires_at"]
		and (remote["status"] != "issued" or now < remote["token_expires_at"])
	)


def ed25519_key(value: str) -> bool:
	try:
		blob = base64.b64decode(value.split(" ", 1)[1], validate=True)
	except (ValueError, IndexError):
		return False
	return len(blob) == 51 and blob[:19] == struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32)


def claim_operator(settings: Settings, request: dict[str, Any]) -> dict[str, Any]:
	"""Consume a bearer grant under the same lock as grant reissue."""
	session_id = request.get("id", "")
	token = request.get("token", "")
	public_key = request.get("public_key", "")
	if (not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id)
		or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
		or not isinstance(public_key, str) or not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+", public_key)
		or not ed25519_key(public_key)):
		raise RemoteActionError("授权请求无效", "claim_invalid_request")
	state = session_state_path(settings, session_id)
	ended = state.with_suffix(".ended")
	if not (state.is_file() or ended.is_file()):
		raise RemoteActionError("授权无效", "claim_invalid_token")
	with local_session_lock(settings, session_id):
		if not state.is_file():
			prior = read_json(ended) if ended.is_file() else {}
			supplied = hashlib.sha256(token.encode()).hexdigest()
			valid = secrets.compare_digest(prior.get("claim_hash", ""), supplied)
			used = secrets.compare_digest(prior.get("claim_consumed_hash", ""), supplied)
			if valid or used:
				raise RemoteActionError("会话已经结束", "session_ended")
			raise RemoteActionError("授权无效", "claim_invalid_token")
		local = load_local_session(settings, session_id)
		supplied = hashlib.sha256(token.encode()).hexdigest()
		active = secrets.compare_digest(local.get("claim_hash", ""), supplied)
		consumed = secrets.compare_digest(local.get("claim_consumed_hash", ""), supplied)
		if not (active or consumed):
			raise RemoteActionError("授权无效", "claim_invalid_token")
		remote = remote_session(settings, session_id)
		if not live_portable_session(remote, int(time.time())):
			raise RemoteActionError("会话已经结束", "session_ended")
		if int(time.time()) >= local["claim_expires_at"]:
			raise RemoteActionError("授权已过期", "claim_expired")
		if consumed:
			raise RemoteActionError("授权已经领取", "claim_already_consumed")
		known_hosts = settings.known_hosts_file.read_text(encoding="utf-8")
		with tempfile.TemporaryDirectory(prefix="tsuite-support-sign.") as temporary:
			key = pathlib.Path(temporary) / "operator.pub"
			key.write_text(public_key + "\n", encoding="utf-8")
			# The per-session CA trust lines carry the renewable native expiry.
			# No global CA trust exists; deleting those lines revokes this certificate.
			ensure_success(run([
				"ssh-keygen", "-q", "-s", str(identity_path(settings, session_id)),
				"-I", f"tsuite-portable:{session_id}", "-z", str(local.get("claim_generation", 0)), "-n", session_id,
				"-V", "-1m:forever", "-O", "clear", "-O", "permit-pty", str(key),
			]), "无法签发操作端证书")
			certificate = key.with_name("operator-cert.pub").read_text(encoding="utf-8").strip()
		local["claim_consumed_at"] = int(time.time())
		local["claimed_public_key"] = public_key
		local["claim_consumed_hash"] = local.pop("claim_hash")
		atomic_write(session_state_path(settings, session_id), json.dumps(local, ensure_ascii=False) + "\n")
		return {
			"id": session_id, "certificate": certificate, "host": settings.host,
			"port": settings.port, "user": settings.user,
			"known_hosts": known_hosts,
			"expires_at": remote["expires_at"],
		}



def grant_status(settings: Settings, session_id: str) -> dict[str, Any]:
	if not session_state_path(settings, session_id).is_file():
		return {"available": False}
	with local_session_lock(settings, session_id):
		if not session_state_path(settings, session_id).is_file():
			return {"available": False}
		local = load_local_session(settings, session_id)
		now = int(time.time())
		return {
			"available": True,
			"generation": local.get("claim_generation", 0),
			"expires_at": local.get("claim_expires_at", 0),
			"status": "claimed" if local.get("claim_consumed_at") else
				("expired" if now >= local.get("claim_expires_at", 0) else "pending"),
		}


def reissue_claim(settings: Settings, session_id: str, actor: dict[str, Any]) -> dict[str, Any]:
	with local_session_lock(settings, session_id):
		remote = remote_session(settings, session_id)
		if not live_portable_session(remote, int(time.time())):
			raise RemoteActionError("会话已经结束或没有操作端授权", "session_ended")
		if not actor["is_admin"] and remote.get("created_by") != actor["login"]:
			raise RemoteActionError("只有创建者或管理员可以重新签发授权", "grant_forbidden")
		if not session_state_path(settings, session_id).is_file():
			raise RemoteActionError("控制机没有会话授权记录", "grant_unavailable")
		local = load_local_session(settings, session_id)
		generation = local.get("claim_generation", 0)
		if actor["expected_generation"] != generation:
			raise RemoteActionError("操作端授权已经变化", "grant_conflict")
		token = secrets.token_urlsafe(32)
		now = int(time.time())
		for key in ("claim_consumed_at", "claim_consumed_hash", "claimed_public_key"):
			local.pop(key, None)
		local["claim_hash"] = hashlib.sha256(token.encode()).hexdigest()
		local["claim_expires_at"] = now + 900
		local["claim_generation"] = generation + 1
		events = local.setdefault("claim_reissues", [])
		events.append({
			"login": actor["login"], "provider": actor["provider"], "request_id": actor["request_id"],
			"at": now, "generation": generation + 1, "count": len(events) + 1,
		})
		atomic_write(session_state_path(settings, session_id), json.dumps(local, ensure_ascii=False) + "\n")
		return {key: remote[key] for key in ("id", "customer", "platform")} | {
			"purpose": remote.get("purpose", ""), "operator_claim_token": token,
			"grant_generation": generation + 1, "claim_expires_at": local["claim_expires_at"],
		}


def read_actor(action: str) -> dict[str, Any]:
	body = sys.stdin.buffer.read(8193)
	if len(body) > 8192:
		raise RemoteActionError("请求过大")
	value = json.loads(body)
	if not isinstance(value, dict):
		raise RemoteActionError("请求无效")
	required = {"login", "provider", "is_admin", "request_id",
		"reason" if action == "force-close-web" else "expected_generation"}
	if (value.keys() != required or not isinstance(value["login"], str) or type(value["is_admin"]) is not bool
		or value["provider"] not in {"local", "github"}
		or not isinstance(value["request_id"], str)
		or not re.fullmatch(r"[a-f0-9]{12}", value["request_id"])):
		raise RemoteActionError("操作身份无效")
	validate_created_by(value["login"])
	if action == "force-close-web":
		if not isinstance(value["reason"], str):
			raise RemoteActionError("关闭原因无效")
		value["reason"] = validate_purpose(value["reason"])
	elif type(value["expected_generation"]) is not int or value["expected_generation"] < 0:
		raise RemoteActionError("授权代次无效")
	return value

def parser() -> argparse.ArgumentParser:
	root = argparse.ArgumentParser(description=__doc__)
	subparsers = root.add_subparsers(dest="action", required=True)
	create = subparsers.add_parser("create")
	create.add_argument("customer", type=validate_customer)
	create.add_argument("--created-by", required=True, type=validate_created_by)
	create.add_argument("--purpose", default="", type=lambda value: validate_purpose(value, allow_empty=True))
	create.add_argument("--platform", choices=("linux", "windows"), default="linux")
	show = subparsers.add_parser("show")
	show.add_argument("session_id", type=validate_session_id)
	close = subparsers.add_parser("close")
	close.add_argument("session_id", type=validate_session_id)
	close.add_argument("--closed-by", required=True, type=validate_created_by)
	force_close = subparsers.add_parser("force-close")
	force_close.add_argument("session_id", type=validate_session_id)
	force_close.add_argument("--closed-by", required=True, type=validate_created_by)
	force_close.add_argument("--reason", required=True, type=validate_purpose)
	set_platform = subparsers.add_parser("set-platform")
	set_platform.add_argument("session_id", type=validate_session_id)
	set_platform.add_argument("platform", choices=("linux", "windows"))
	set_platform.add_argument("--expected-platform", choices=("linux", "windows", "pending"))
	ssh_parser = subparsers.add_parser("ssh")
	ssh_parser.add_argument("session_id", type=validate_session_id)
	run_parser = subparsers.add_parser("run")
	run_parser.add_argument("session_id", type=validate_session_id)
	run_parser.add_argument("remote_command", nargs=argparse.REMAINDER)
	subparsers.add_parser("list").add_argument("--json", action="store_true")
	for action in ("force-close-web", "grant-status", "reissue-claim"):
		subparsers.add_parser(action).add_argument("session_id", type=validate_session_id)
	subparsers.add_parser("policy-show")
	policy = subparsers.add_parser("policy-set")
	policy.add_argument("--seconds", type=int, required=True)
	policy.add_argument("--expected", type=int, required=True)
	policy.add_argument("--updated-by", type=validate_created_by, required=True)
	subparsers.add_parser("gc")
	subparsers.add_parser("self-test")
	subparsers.add_parser("claim")
	return root


def main() -> int:
	args = parser().parse_args()
	settings = Settings.load()
	if args.action in {"policy-show", "policy-set"}:
		arguments = ["policy-show"]
		if args.action == "policy-set":
			if not 300 <= args.seconds <= 28800:
				raise RemoteActionError("闲置超时必须为 300–28800 秒的整数")
			arguments = ["policy-set", "--seconds", str(args.seconds),
				"--expected", str(args.expected), "--updated-by", args.updated_by]
		sys.stdout.write(ensure_success(remote_action(settings, *arguments), "无法更新闲置设置"))
		return 0
	if args.action == "claim":
		body = sys.stdin.buffer.read(8193)
		if len(body) > 8192:
			raise RemoteActionError("授权请求过大")
		request = json.loads(body)
		if not isinstance(request, dict):
			raise RemoteActionError("授权请求无效")
		print(json.dumps(claim_operator(settings, request), ensure_ascii=False))
		return 0
	if args.action == "grant-status":
		print(json.dumps(grant_status(settings, args.session_id)))
		return 0
	if args.action in {"force-close-web", "reissue-claim"}:
		actor = read_actor(args.action)
		if args.action == "force-close-web":
			close_session(settings, args.session_id, actor.pop("login"), force=True,
				reason=actor.pop("reason"), web_actor=actor)
		else:
			print(json.dumps(reissue_claim(settings, args.session_id, actor), ensure_ascii=False))
		return 0
	if args.action == "create":
		created = create_session(settings, args.customer, args.created_by, args.purpose, args.platform)
		print(json.dumps(created, ensure_ascii=False, separators=(",", ":")))
		return 0
	if args.action == "set-platform":
		print(json.dumps(set_customer_platform(settings, args.session_id, args.platform, args.expected_platform), ensure_ascii=False, separators=(",", ":")))
		return 0
	if args.action == "list":
		result = remote_action(settings, "list", *(("--json",) if args.json else ()))
		sys.stdout.write(ensure_success(result, "无法读取会话列表"))
		return 0
	if args.action == "gc":
		garbage_collect(settings)
		return 0
	if args.action == "self-test":
		result = remote_action(settings, "list", multiplex=False)
		ensure_success(result, "控制台 forced-command bridge 自检失败")
		test_edge_operator(settings)
		return 0
	if args.action == "show":
		print(json.dumps(remote_session(settings, args.session_id), ensure_ascii=False, separators=(",", ":")))
		return 0
	if args.action == "close":
		close_session(settings, args.session_id, args.closed_by)
		return 0
	if args.action == "force-close":
		close_session(settings, args.session_id, args.closed_by, force=True, reason=args.reason)
		return 0
	if args.action == "ssh":
		return connect_customer(settings, args.session_id)
	if not args.remote_command:
		raise RemoteActionError("缺少远端命令")
	command = args.remote_command[1:] if args.remote_command[0] == "--" else args.remote_command
	if not command:
		raise RemoteActionError("缺少远端命令")
	return connect_customer(settings, args.session_id, command)


if __name__ == "__main__":
	try:
		raise SystemExit(main())
	except subprocess.TimeoutExpired:
		print("TSUITE_ACTION_ERROR operation_timeout", file=sys.stderr)
		raise SystemExit(1)
	except RemoteActionError as error:
		print(f"TSUITE_ACTION_ERROR {error.code}" if error.code else f"错误: {error}", file=sys.stderr)
		raise SystemExit(1)
	except (argparse.ArgumentTypeError, KeyError, OSError, TypeError, ValueError) as error:
		print(f"错误: {error}", file=sys.stderr)
		raise SystemExit(1)
