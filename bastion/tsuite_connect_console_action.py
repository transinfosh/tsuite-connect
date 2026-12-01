#!/usr/bin/env python3
"""Narrow root-only bridge between the support console and session manager."""

from __future__ import annotations

import argparse
import base64
import struct
import contextlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time


CONFIG = "/etc/tsuite-support/config.json"
MANAGER = "/usr/local/sbin/tsuite-support-session"
CUSTOMER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
SESSION_RE = re.compile(r"^[a-f0-9]{12}$")
CREATED_BY_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,128}$")
MAX_CREATE_BYTES = 8192


class ActionError(RuntimeError):
	pass


def run_manager(*arguments: str, input_text: str | None = None) -> int:
	command = [MANAGER, "--config", CONFIG, *arguments]
	if os.geteuid() != 0:
		command = ["sudo", "-n", *command]
	result = subprocess.run(
		command,
		check=False,
		input=input_text,
		stdin=subprocess.DEVNULL if input_text is None else None,
		text=True,
		stdout=sys.stdout,
		stderr=sys.stderr,
	)
	return result.returncode


def manager_output(*arguments: str) -> str:
	command = [MANAGER, "--config", CONFIG, *arguments]
	if os.geteuid() != 0:
		command = ["sudo", "-n", *command]
	result = subprocess.run(command, check=False, capture_output=True, text=True, stdin=subprocess.DEVNULL)
	if result.returncode:
		raise ActionError(result.stderr.strip() or "无法读取会话状态")
	return result.stdout


def certificate_generation(bound_session: str) -> int:
	# OpenSSH exposes the authenticated public certificate, never user-provided
	# command input. Serial zero covers certificates issued before generations.
	path = os.environ.get("SSH_USER_AUTH")
	if not path:
		raise ActionError("无法确认会话证书身份")
	with open(path, "rb") as auth:
		lines = auth.read(16385).splitlines()
	for line in lines:
		fields = line.split()
		if len(fields) < 3 or fields[:2] != [b"publickey", b"ssh-ed25519-cert-v01@openssh.com"]:
			continue
		blob = base64.b64decode(fields[2], validate=True)
		offset = 0
		for _ in range(3):  # type, nonce, Ed25519 public key
			offset += 4 + struct.unpack_from(">I", blob, offset)[0]
		serial, kind, length = struct.unpack_from(">QII", blob, offset)
		key_id = blob[offset + 16:offset + 16 + length]
		if kind == 1 and key_id == f"tsuite-portable:{bound_session}".encode():
			return serial
	raise ActionError("会话证书身份无效")


def relay_session(bound_session: str | None = None) -> int:
	try:
		arguments = shlex.split(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
	except ValueError as error:
		raise ActionError("代理命令格式无效") from error
	if bound_session is not None:
		if arguments == ["show", bound_session]:
			sys.stdout.write(manager_output("show", bound_session, "--json"))
			return 0
		if arguments == ["close", bound_session]:
			generation = certificate_generation(bound_session)
			return run_manager("close", bound_session, "--closed-by", f"certificate:{bound_session}",
				"--mode", "force", "--reason", "绑定证书自行撤销会话",
				"--certificate-generation", str(generation),
				*(("--client-cleanup-reported",) if os.environ.get("TSUITE_CLIENT_CLEANUP_REPORTED") == "1" else ()))
		if arguments != ["proxy", bound_session]:
			raise ActionError("凭据仅允许访问绑定会话")
	if arguments == ["self-test"]:
		manager_output("list")
		return 0
	if len(arguments) != 2 or arguments[0] != "proxy" or not SESSION_RE.fullmatch(arguments[1]):
		raise ActionError("仅允许代理已登记的支持会话")
	session_id = arguments[1]
	try:
		session = json.loads(manager_output("show", session_id, "--json"))
	except json.JSONDecodeError as error:
		raise ActionError("会话状态格式无效") from error
	if not isinstance(session, dict) or session.get("id") != session_id:
		raise ActionError("会话状态与代理请求不一致")
	if (session.get("status") != "enrolled" or not session.get("tunnel_reachable")
		or int(time.time()) >= session.get("expires_at", 0)):
		raise ActionError("支持会话当前不可达")
	port = int(session.get("remote_port", 0))
	if not 1024 <= port <= 65535:
		raise ActionError("支持会话端口无效")
	with socket.create_connection(("127.0.0.1", port), timeout=10) as upstream:
		upstream.settimeout(None)

		def copy_input() -> None:
			try:
				while chunk := os.read(sys.stdin.fileno(), 65536):
					upstream.sendall(chunk)
			except (BrokenPipeError, ConnectionError, OSError):
				pass
			finally:
				with contextlib.suppress(OSError):
					upstream.shutdown(socket.SHUT_WR)

		threading.Thread(target=copy_input, daemon=True).start()
		while chunk := upstream.recv(65536):
			view = memoryview(chunk)
			while view:
				written = os.write(sys.stdout.fileno(), view)
				view = view[written:]
	return 0


def session_id(value: str) -> str:
	if not SESSION_RE.fullmatch(value):
		raise argparse.ArgumentTypeError("会话 ID 无效")
	return value


def read_request() -> dict[str, object]:
	request = sys.stdin.buffer.readline(MAX_CREATE_BYTES + 1)
	if not request or len(request) > MAX_CREATE_BYTES or sys.stdin.buffer.read(1):
		raise ActionError("会话请求大小无效")
	try:
		value = json.loads(request)
	except json.JSONDecodeError as error:
		raise ActionError("会话请求格式无效") from error
	if not isinstance(value, dict):
		raise ActionError("会话请求必须是 JSON 对象")
	return value


def read_create_request() -> dict[str, str]:
	value = read_request()
	fields = {key: value.get(key) for key in ("customer", "operator_public_key", "created_by")}
	fields["purpose"] = value.get("purpose", "")
	if not all(isinstance(item, str) for item in fields.values()):
		raise ActionError("创建会话请求字段无效")
	if not CUSTOMER_RE.fullmatch(fields["customer"]):
		raise ActionError("客户标识仅允许小写字母、数字和连字符")
	if not CREATED_BY_RE.fullmatch(fields["created_by"]):
		raise ActionError("会话创建人格式无效")
	purpose = fields["purpose"].strip()
	if len(purpose) > 200 or any(ord(character) < 32 for character in purpose):
		raise ActionError("支持用途最多为 200 个可见字符")
	fields["purpose"] = purpose
	platform = value.get("platform", "linux")
	if platform not in ("linux", "windows"):
		raise ActionError("客户操作系统无效")
	fields["platform"] = platform
	if type(value.get("portable_operator", False)) is not bool:
		raise ActionError("操作端模式无效")
	fields["portable_operator"] = value.get("portable_operator", False)
	return fields


def read_close_request(value=None) -> dict[str, str]:
	if value is None:
		value = read_request()
	fields = {key: value.get(key) for key in ("closed_by", "mode", "reason")}
	if not all(isinstance(item, str) for item in fields.values()):
		raise ActionError("关闭会话请求字段无效")
	if not CREATED_BY_RE.fullmatch(fields["closed_by"]):
		raise ActionError("会话关闭人格式无效")
	if fields["mode"] not in {"normal", "force"}:
		raise ActionError("会话关闭方式无效")
	reason = fields["reason"].strip()
	if not reason or len(reason) > 200 or any(ord(character) < 32 for character in reason):
		raise ActionError("关闭原因必须为 1-200 个可见字符")
	fields["reason"] = reason
	return fields


def read_platform_request() -> dict[str, str]:
	value = read_request()
	if value.get("platform") not in {"linux", "windows"}:
		raise ActionError("客户操作系统无效")
	expected = value.get("expected_platform")
	if expected not in (None, "linux", "windows", "pending"):
		raise ActionError("原客户操作系统无效")
	return {"platform": str(value["platform"]), "expected_platform": expected}


def actor_option(flag: str, value: str) -> tuple[str, ...]:
	return (flag + "=" + value,) if value.startswith("-") else (flag, value)


def parser() -> argparse.ArgumentParser:
	root = argparse.ArgumentParser(description=__doc__)
	subparsers = root.add_subparsers(dest="action", required=True)
	subparsers.add_parser("create")
	show = subparsers.add_parser("show")
	show.add_argument("session_id", type=session_id)
	set_platform = subparsers.add_parser("set-platform")
	set_platform.add_argument("session_id", type=session_id)
	close = subparsers.add_parser("close")
	close.add_argument("session_id", type=session_id)
	subparsers.add_parser("list").add_argument("--json", action="store_true")
	subparsers.add_parser("force-close-web").add_argument("session_id", type=session_id)
	subparsers.add_parser("policy-show")
	policy = subparsers.add_parser("policy-set")
	policy.add_argument("--seconds", type=int, required=True)
	policy.add_argument("--expected", type=int, required=True)
	policy.add_argument("--updated-by", required=True)
	return root


def main(arguments: list[str] | None = None) -> int:
	arguments = list(sys.argv[1:] if arguments is None else arguments)
	if len(arguments) == 2 and arguments[0] == "--session-proxy":
		return relay_session(session_id(arguments[1]))
	if arguments == ["--proxy"]:
		return relay_session()
	if arguments == ["--forced"]:
		try:
			arguments = shlex.split(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
		except ValueError as error:
			raise ActionError("远程操作格式无效") from error
	args = parser().parse_args(arguments)
	if args.action == "policy-show":
		return run_manager("policy-show")
	if args.action == "policy-set":
		if not 300 <= args.seconds <= 28800 or not CREATED_BY_RE.fullmatch(args.updated_by):
			raise ActionError("闲置设置请求无效")
		return run_manager("policy-set", "--seconds", str(args.seconds),
			"--expected", str(args.expected), "--updated-by", args.updated_by)
	if args.action == "create":
		request = read_create_request()
		return run_manager(
			"create",
			"--customer", request["customer"],
			"--operator-public-key", "-",
			*actor_option("--created-by", request["created_by"]),
			"--purpose=" + request["purpose"],
			"--platform", request["platform"],
			"--json",
			*(("--portable-operator",) if request["portable_operator"] else ()),
			input_text=request["operator_public_key"],
		)
	if args.action == "show":
		return run_manager("show", args.session_id, "--json")
	if args.action in {"close", "force-close-web"}:
		web = args.action == "force-close-web"
		value = read_request()
		request = read_close_request(value)
		extra = []
		if web:
			provider, admin, request_id = value.get("provider"), value.get("is_admin"), value.get("request_id")
			if (request["mode"] != "force" or provider not in ("github", "local") or type(admin) is not bool
				or not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{12}", request_id)):
				raise ActionError("Web 强关身份无效")
			extra = ["--web-provider", provider, "--request-id", request_id]
			if not admin:
				extra.append("--require-offline")
		return run_manager(
			"close", args.session_id,
			*actor_option("--closed-by", request["closed_by"]),
			"--mode", request["mode"],
			"--reason=" + request["reason"],
			*extra,
		)
	if args.action == "set-platform":
		request = read_platform_request()
		expected = request.get("expected_platform")
		return run_manager("set-platform", args.session_id, request["platform"], "--json",
			*(("--expected-platform", expected) if expected else ()))
	return run_manager("list", *(("--json",) if args.json else ()))


if __name__ == "__main__":
	try:
		raise SystemExit(main())
	except (ActionError, OSError, TypeError, ValueError, struct.error) as error:
		print(f"错误: {error}", file=sys.stderr)
		raise SystemExit(1)
