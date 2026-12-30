"""Exercise the packaged MCP daemon with two real Cores on disposable local mail."""

import argparse
from contextlib import contextmanager
from itertools import count
import json
import os
from pathlib import Path
import secrets
import select
import socket
import subprocess
import tempfile
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

PROTOCOL = "2026-07-28"
INCOMING = "dc://events/incoming"
BOT = "bot@example.invalid"
PEER = "peer@example.invalid"
PHASE_TIMEOUT = 40


def expect(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def wait(predicate, reason):
    deadline = time.monotonic() + PHASE_TIMEOUT
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.15)
    raise TimeoutError(reason)


@contextmanager
def core_rpc(executable, directory):
    with subprocess.Popen(
        [executable], env={**os.environ, "DC_ACCOUNTS_PATH": str(directory)},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as core:
        ids = count(1)

        def call(method, *params, timeout=12):
            request_id = next(ids)
            payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            core.stdin.write(json.dumps(payload).encode() + b"\n")
            core.stdin.flush()
            if not select.select([core.stdout], [], [], timeout)[0]:
                raise TimeoutError(f"synthetic Core RPC timed out: {method}")
            reply = json.loads(core.stdout.readline())
            expect(reply.get("id") == request_id and "result" in reply,
                   f"synthetic Core RPC failed: {method}")
            return reply["result"]

        try:
            yield call
        finally:
            core.stdin.close()
            try:
                core.wait(timeout=5)
            except subprocess.TimeoutExpired:
                core.kill()
                core.wait(timeout=5)


def configure(call, mail, name, address):
    account = call("add_account")
    call("add_or_update_transport", account, {
        **mail.settings(name), "addr": address, "password": secrets.token_urlsafe(24),
    })
    call("set_config", account, "bot", "1")
    call("start_io", account)
    return account


def accept_peer(bot, bot_account, peer_address=PEER):
    deadline = time.monotonic() + PHASE_TIMEOUT
    while (remaining := deadline - time.monotonic()) > 0:
        message = bot("get_next_event", timeout=remaining)
        event = message["event"]
        if (message["contextId"] == bot_account and event["kind"] == "SecurejoinInviterProgress"
                and event["progress"] == 1000):
            contact = event["contactId"]
            expect(bot("get_contact", bot_account, contact)["address"].casefold() == peer_address,
                   "SecureJoin resolved an unexpected peer")
            chat_id = bot("create_chat_by_contact_id", bot_account, contact)
            chat = bot("get_full_chat_by_id", bot_account, chat_id)
            expect(chat["isContactRequest"] is False and chat["canSend"] is True,
                   "SecureJoin did not yield an accepted chat")
            return chat_id
    raise TimeoutError("SecureJoin did not complete")


class Mcp:
    def __init__(self, base, token):
        self.base = base
        self.auth = {"Authorization": f"Bearer {token}"}
        self.ids = count(1)

    def status_payload(self):
        with urlopen(Request(f"{self.base}/status", headers=self.auth), timeout=5) as response:
            return json.load(response)

    def status(self):
        return self.status_payload()["core"]

    def request(self, method, name, params):
        request_id = next(self.ids)
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL,
            "io.modelcontextprotocol/clientInfo": {"name": "synthetic-peer-test", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        body = json.dumps({
            "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
        }).encode()
        headers = {
            **self.auth, "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json", "MCP-Protocol-Version": PROTOCOL,
            "Mcp-Method": method, "Mcp-Name": name,
        }
        with urlopen(Request(f"{self.base}/mcp", data=body, headers=headers), timeout=5) as response:
            if response.headers.get_content_type() == "text/event-stream":
                replies = (json.loads(line[5:]) for line in response if line.startswith(b"data:"))
                reply = next(item for item in replies if item.get("id") == request_id)
            else:
                reply = json.load(response)
        result = reply.get("result")
        expect(result is not None and not result.get("isError"),
               f"synthetic MCP operation failed: {method} {name}")
        return result

    def incoming(self):
        result = self.request("resources/read", INCOMING, {"uri": INCOMING})
        resource, = result["contents"]
        expect(resource["uri"] == INCOMING, "MCP returned a mismatched resource")
        return json.loads(resource["text"])

    def tool(self, name, **arguments):
        return self.request("tools/call", name, {"name": name, "arguments": arguments})[
            "structuredContent"
        ]


@contextmanager
def daemon_mcp(daemon, core, directory, account):
    token = secrets.token_hex(32)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
    with subprocess.Popen([
        daemon, "--listen", f"{host}:{port}", "--rpc-bin", core, "--accounts-dir", directory,
        "--account-id", str(account), "--token-env", "MCP_PEER_TEST_TOKEN",
    ], env={**os.environ, "MCP_PEER_TEST_TOKEN": token}) as process:
        mcp = Mcp(f"http://{host}:{port}", token)

        def ready():
            expect(process.poll() is None, "MCP daemon exited before becoming ready")
            try:
                core_state = mcp.status()
            except URLError:
                return False
            return core_state["ready"] and core_state["mandatory_encryption"]

        try:
            wait(ready, "MCP daemon did not report a ready 2.73 Core")
            yield mcp
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise
        expect(process.returncode == 0, "MCP daemon shutdown failed")


def round_trip(mcp, peer, peer_account, peer_chat, bot_chat, mail):
    before = mail.delivery.counts()
    request = "synthetic request " + secrets.token_hex(12)
    response = "synthetic response " + secrets.token_hex(12)
    peer("misc_send_text_message", peer_account, peer_chat, request)

    def live_message():
        snapshot = mcp.incoming()
        expect(snapshot["gap"] == 0, "MCP reported a gap in the incoming event stream")
        return next((item for item in snapshot["messages"] if item["text"] == request), None)

    incoming = wait(live_message, "MCP did not receive the synthetic peer text")
    expect(mail.delivery.counts()["bot"] > before["bot"], "request had no encrypted MIME delivery")
    expect(incoming["chat_id"] == bot_chat and incoming["sender_addr"] == PEER
           and incoming["is_contact_request"] is False and incoming["is_outgoing"] is False
           and incoming["verified_live_receipt"] is True and incoming["is_encrypted"] is None,
           "MCP did not report the expected live receipt provenance")
    history = mcp.tool("get_messages", chat_id=bot_chat)["messages"]
    stored = next((item for item in history if item["id"] == incoming["id"]), None)
    expect(stored is not None and stored["text"] == request
           and stored["is_encrypted"] is None and stored["verified_live_receipt"] is False,
           "MCP history did not preserve unknown encryption provenance")
    sent = mcp.tool("send_message", chat_id=bot_chat, text=response, require_encryption=True)
    expect(sent["status"] == "queued", "MCP did not queue the encrypted reply")

    def reply_received():
        ids = peer("get_message_ids", peer_account, peer_chat, False, False)
        for message_id in ids[-10:]:
            message = peer("get_message", peer_account, message_id)
            if message["text"] == response:
                return message["sender"]["address"] == BOT and message["downloadState"] == "Done"
        return False

    wait(reply_received, "synthetic peer did not decrypt the MCP reply")
    expect(mail.delivery.counts()["peer"] > before["peer"], "reply had no encrypted MIME delivery")


def run(daemon, core):
    from chatmaild.tests.manager_local_mail import LocalMail

    expect({name for _, name in socket.if_nameindex()} == {"lo"},
           "run with a loopback-only network namespace")
    expect(any(line.split()[1:3] == ["/tmp", "tmpfs"]
               for line in Path("/proc/mounts").read_text().splitlines()),
           "run with /tmp mounted as tmpfs")
    with tempfile.TemporaryDirectory(prefix="mcp-peer-", dir="/tmp") as tmp, LocalMail() as mail:
        bot_directory, peer_directory = Path(tmp) / "bot", Path(tmp) / "peer"
        with core_rpc(core, peer_directory) as peer:
            with core_rpc(core, bot_directory) as bot:
                bot_account = configure(bot, mail, "bot", BOT)
                peer_account = configure(peer, mail, "peer", PEER)
                invitation = bot("get_chat_securejoin_qr_code", bot_account, None)
                peer_chat = peer("secure_join", peer_account, invitation)
                bot_chat = accept_peer(bot, bot_account)
                wait(lambda: peer("can_send", peer_account, peer_chat),
                     "synthetic peer chat could not send after SecureJoin")
            print("Synthetic accounts configured and SecureJoin completed", flush=True)
            with daemon_mcp(daemon, core, bot_directory, bot_account) as mcp:
                round_trip(mcp, peer, peer_account, peer_chat, bot_chat, mail)
    print("Encrypted peer request and reply passed with live and historical provenance verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("daemon", type=Path)
    parser.add_argument("core", type=Path)
    args = parser.parse_args()
    run(args.daemon.resolve(strict=True), args.core.resolve(strict=True))
