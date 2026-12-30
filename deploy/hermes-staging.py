"""Pair and test a dedicated Hermes staging peer without opening existing accounts."""

import argparse
import asyncio
import base64
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shutil
import signal
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
from urllib.error import URLError


helpers = runpy.run_path(str(Path(__file__).with_name("peer-acceptance.py")))
core_rpc, expect, wait, Mcp = (
    helpers[name] for name in ("core_rpc", "expect", "wait", "Mcp")
)
STAGE_HOST = "dc-stage.ansrlabs.org"
VM_LOOPBACK = "127.0.0.1"
BRIDGE_IMAP, BRIDGE_SMTP = 10993, 10465
STAGE_MAIL_PORTS = {BRIDGE_IMAP: 993, BRIDGE_SMTP: 465}
STAGE_ADDRESS = re.compile(r"[a-z0-9][a-z0-9_-]{2,31}@" + re.escape(STAGE_HOST))
LAB_ADDRESSES = ("bot@example.invalid", "peer@example.invalid")
PAIRING = "pairing.json"
TOKEN_ENV = "DELTACHAT_MCP_TOKEN"


def report(phase, **details):
    print(json.dumps({"phase": phase, **details}), flush=True)


def private_directory(path):
    expect(path.is_absolute() and path.resolve() == path, "use an absolute, nonsymlink staging path")
    info = path.stat()
    expect(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
           and stat.S_IMODE(info.st_mode) == 0o700, "staging directory must be private and owned")


def stage_addresses(bot, peer):
    expect(bot != peer, "staging addresses must be distinct")
    expect(all(STAGE_ADDRESS.fullmatch(address) for address in (bot, peer)),
           f"both addresses must be dedicated mailboxes on {STAGE_HOST}")


def key_digest(call, account, contact):
    vcard = call("make_vcard", account, [contact])
    expect(isinstance(vcard, str) and len(vcard) < 131072, "invalid Core vCard")
    unfolded = re.sub(r"\r?\n[ \t]", "", vcard).replace("\r\n", "\n")
    matches = re.findall(r"(?im)^KEY(?:;[^:\r\n]*)?:([^\r\n]+)$", unfolded)
    expect(len(matches) == 1, "paired contact must have one public key")
    payload = re.fullmatch(r"data:application/pgp-keys;base64\\?,(.+)", matches[0])
    expect(payload is not None, "invalid public-key data in Core vCard")
    key = base64.b64decode(payload[1], validate=True)
    expect(32 <= len(key) <= 65536, "invalid public-key length")
    return hashlib.sha256(key).hexdigest()


def identity(call, account, chat_id, address):
    chat = call("get_full_chat_by_id", account, chat_id)
    members = chat.get("contactIds", [])
    expect(chat["id"] == chat_id and chat["chatType"] == "Single"
           and chat["isContactRequest"] is False and chat["canSend"] is True
           and chat["isSelfTalk"] is False and chat["isDeviceChat"] is False
           and len(members) == 1 and members[0] > 9, "expected an accepted single-peer chat")
    target = call("get_contact", account, members[0])
    expect(target["id"] == members[0] and target["address"].casefold() == address
           and target["isBlocked"] is False, "paired contact identity disagrees with staging address")
    return {
        "account": account, "chat": chat_id,
        "self_key_digest": key_digest(call, account, 1),
        "contact_key_digest": key_digest(call, account, target["id"]),
    }


def verify_pairing(record, lab=False):
    expect(record.get("schema") == 1 and record.get("mcp_revision") == helpers["PROTOCOL"],
           "unsupported staging pairing record")
    addresses = record["bot_address"], record["peer_address"]
    if lab:
        expect(addresses == LAB_ADDRESSES, "unexpected lab mailboxes")
    else:
        stage_addresses(*addresses)
    bot, peer = record["bot"], record["peer"]
    expect(bot["self_key_digest"] == peer["contact_key_digest"]
           and peer["self_key_digest"] == bot["contact_key_digest"]
           and bot["self_key_digest"] != peer["self_key_digest"],
           "SecureJoin must bind two distinct reciprocal keys")
    for side in (bot, peer):
        expect(all(type(side[key]) is int and 0 < side[key] < 2**32 for key in ("account", "chat"))
               and all(re.fullmatch(r"[a-f0-9]{64}", side[key])
                       for key in ("self_key_digest", "contact_key_digest")),
               "invalid staging pairing metadata")
    return record


def configure(call, address, settings, password):
    account = call("add_account")
    call("add_or_update_transport", account, {**settings, "addr": address, "password": password},
         timeout=40)
    call("set_config", account, "bot", "1")
    call("start_io", account)
    return account


def pair(core, work, addresses, settings, passwords, lab=False):
    work.mkdir(mode=0o700)
    private_directory(work)
    for name in ("accounts", "peer"):
        (work / name).mkdir(mode=0o700)
    bot_address, peer_address = addresses
    with core_rpc(core, work / "peer") as peer, core_rpc(core, work / "accounts") as bot:
        bot_account = configure(bot, bot_address, settings[0], passwords[0])
        peer_account = configure(peer, peer_address, settings[1], passwords[1])
        invitation = bot("get_chat_securejoin_qr_code", bot_account, None)
        peer_chat = peer("secure_join", peer_account, invitation)
        bot_chat = helpers["accept_peer"](bot, bot_account, peer_address)
        wait(lambda: peer("can_send", peer_account, peer_chat), "staging peer chat could not send")
        bot_identity = identity(bot, bot_account, bot_chat, peer_address)
        peer_identity = identity(peer, peer_account, peer_chat, bot_address)
        record = verify_pairing({
            "schema": 1, "mcp_revision": helpers["PROTOCOL"],
            "bot_address": bot_address, "peer_address": peer_address,
            "bot": bot_identity, "peer": peer_identity,
        }, lab)
    with (work / PAIRING).open("x") as file:
        json.dump(record, file, indent=2)
        file.write("\n")
    report("securejoin", passed=True, bot_account=bot_identity["account"],
           bot_chat=bot_chat, peer_account=peer_account, peer_chat=peer_chat)
    return record


def read_pairing(path):
    return verify_pairing(json.loads(path.read_text()))


def settings_for_stage(address, loopback_tls=False):
    if loopback_tls:
        return {
            "imapServer": VM_LOOPBACK, "imapPort": BRIDGE_IMAP, "imapSecurity": "plain",
            "imapUser": address, "smtpServer": VM_LOOPBACK, "smtpPort": BRIDGE_SMTP,
            "smtpSecurity": "plain", "smtpUser": address, "certificateChecks": "strict",
        }
    return {
        "imapServer": STAGE_HOST, "imapPort": 993, "imapSecurity": "ssl", "imapUser": address,
        "smtpServer": STAGE_HOST, "smtpPort": 465, "smtpSecurity": "ssl", "smtpUser": address,
        "certificateChecks": "strict",
    }


def stage_pair(core, work, bot, peer, loopback_tls=False):
    stage_addresses(bot, peer)
    passwords = json.load(sys.stdin)
    expect(type(passwords) is list and len(passwords) == 2
           and all(isinstance(value, str) and value for value in passwords),
           "supply two staging mailbox passwords on stdin")
    pair(core, work, (bot, peer),
         [settings_for_stage(bot, loopback_tls), settings_for_stage(peer, loopback_tls)], passwords)


def stage_tls_context(ca_file):
    ca_file = ca_file.resolve(strict=True)
    expect(ca_file.is_file() and ca_file.stat().st_size <= 65536,
           "expected the isolated VM staging CA certificate")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cafile=str(ca_file))
    return context


async def open_stage_tls(port, context):
    expect(port in STAGE_MAIL_PORTS.values(), "bridge destination must be local staging IMAPS or SMTPS")
    return await asyncio.wait_for(asyncio.open_connection(
        VM_LOOPBACK, port, ssl=context, server_hostname=STAGE_HOST, ssl_handshake_timeout=8,
        ssl_shutdown_timeout=2,
    ), timeout=10)


async def relay_bytes(reader, writer):
    while block := await reader.read(16384):
        writer.write(block)
        await asyncio.wait_for(writer.drain(), timeout=10)


async def close_stream(writer):
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=2)
    except (OSError, TimeoutError):
        pass


async def bridge_process(ca_file, duration):
    context = stage_tls_context(ca_file)
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopped.set)
    # Prove the upstreams' TLS trust before accepting any cleartext locally.
    for upstream in STAGE_MAIL_PORTS.values():
        _, writer = await open_stage_tls(upstream, context)
        await close_stream(writer)
    active = set()
    stats = {"accepted": 0, "closed": 0, "failed": 0, "cancelled": 0, "saturated": 0}

    async def serve(reader, writer, upstream):
        remote = None
        try:
            upstream_reader, remote = await open_stage_tls(upstream, context)
            forward = asyncio.create_task(relay_bytes(reader, remote))
            reverse = asyncio.create_task(relay_bytes(upstream_reader, writer))
            try:
                done, _ = await asyncio.wait((forward, reverse), return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                stats["closed"] += 1
            finally:
                for task in (forward, reverse):
                    task.cancel()
                await asyncio.gather(forward, reverse, return_exceptions=True)
        except asyncio.CancelledError:
            stats["cancelled"] += 1
            raise
        except (OSError, TimeoutError) as exc:
            stats["failed"] += 1
            report("bridge_connection_failed", upstream_port=upstream, error_type=type(exc).__name__)
        finally:
            if remote:
                await close_stream(remote)
            await close_stream(writer)

    def register(reader, writer, upstream):
        if len(active) >= 16:
            stats["saturated"] += 1
            writer.close()
            report("bridge_connection_refused", saturated=stats["saturated"])
            return
        stats["accepted"] += 1
        task = asyncio.create_task(serve(reader, writer, upstream))
        active.add(task)
        task.add_done_callback(active.discard)

    servers = []
    try:
        for local, upstream in STAGE_MAIL_PORTS.items():
            servers.append(await asyncio.start_server(
                lambda r, w, target=upstream: register(r, w, target), VM_LOOPBACK, local,
                backlog=16,
            ))
        report("bridge_ready", tls_hostname=STAGE_HOST, imap=BRIDGE_IMAP, smtp=BRIDGE_SMTP,
               lifetime_seconds=duration)
        try:
            await asyncio.wait_for(stopped.wait(), timeout=duration)
        except TimeoutError:
            report("bridge_expired", duration=duration)
    finally:
        for server in servers:
            server.close()
        await asyncio.gather(*(server.wait_closed() for server in servers))
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        report("bridge_stopped", **stats)


def prepare_gateway(work, release, record):
    plugin_source = release / "hermes/deltachat_mcp"
    profile = work / "hermes"
    plugin = profile / "plugins/platforms/deltachat"
    cfg = "plugins:\n  enabled:\n    - platforms/deltachat\ngateway:\n  multiplex_profiles: false\n"
    work.mkdir(mode=0o700, exist_ok=True)
    private_directory(work)
    for directory in ("hermes", "adapter"):
        path = work / directory
        path.mkdir(mode=0o700, exist_ok=True)
        private_directory(path)
    config = profile / "config.yaml"
    names = ("__init__.py", "adapter.py", "plugin.yaml", "settings.py")
    if config.exists():
        expect(config.read_text() == cfg, "stage-only Hermes configuration changed")
        expect(all((plugin / name).read_bytes() == (plugin_source / name).read_bytes() for name in names),
               "installed Hermes plugin differs from the selected release")
    else:
        plugin.mkdir(mode=0o700, parents=True)
        for name in names:
            shutil.copyfile(plugin_source / name, plugin / name)
        with config.open("x") as file:
            file.write(cfg)
    stage_pin = work / PAIRING
    if stage_pin.exists():
        expect(json.loads(stage_pin.read_text()) == record, "staging identity changed")
    else:
        with stage_pin.open("x") as file:
            json.dump(record, file)
    return profile


def gateway_environment(work, release, record, token, port, hermes_source):
    profile = prepare_gateway(work, release, record)
    inherited = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    return {
        **inherited,
        "HOME": str(profile), "HERMES_HOME": str(profile),
        "PYTHONPATH": str(hermes_source), "PYTHONDONTWRITEBYTECODE": "1",
        "XDG_CONFIG_HOME": str(profile / ".config"),
        "XDG_CACHE_HOME": str(profile / ".cache"),
        "XDG_DATA_HOME": str(profile / ".local/share"),
        "XDG_STATE_HOME": str(profile / ".local/state"),
        "HERMES_GATEWAY_LOCK_DIR": str(work / "adapter/gateway-locks"),
        "DELTACHAT_MCP_STATE_DIR": str(work / "adapter"),
        "DELTACHAT_MCP_URL": f"http://127.0.0.1:{port}/mcp",
        "DELTACHAT_MCP_PEER_ADDR": record["peer_address"],
        "DELTACHAT_ALLOWED_USERS": record["peer_address"],
        "DELTACHAT_MCP_PEER_CHAT_ID": str(record["bot"]["chat"]),
        "DELTACHAT_MCP_HELP_ONLY": "1",
        TOKEN_ENV: token,
    }


def assert_bot_identity(core, work, record):
    private_directory(work / "accounts")
    with core_rpc(core, work / "accounts") as bot:
        account = record["bot"]["account"]
        current = identity(bot, account, record["bot"]["chat"], record["peer_address"])
        expect(current == record["bot"], "bot staging identity changed after pairing")


def token_from_env():
    token = os.environ.get(TOKEN_ENV, "")
    expect(len(token) >= 32 and all(33 <= ord(char) <= 126 for char in token), "missing staging bearer")
    return token


def release_core(release):
    return (release / "bin/deltachat-rpc-server").resolve(strict=True)


def run_daemon(release, work, record, port):
    token_from_env()
    core = release_core(release)
    assert_bot_identity(core, work, record)
    daemon = release / "bin/deltachat-mcpd"
    command = [
        str(daemon), "--listen", f"127.0.0.1:{port}", "--rpc-bin", str(core),
        "--accounts-dir", str(work / "accounts"), "--account-id", str(record["bot"]["account"]),
        "--token-env", TOKEN_ENV,
    ]
    report("daemon", start=True, port=port, account=record["bot"]["account"])
    os.execv(daemon, command)


def ready_mcp(mcp):
    try:
        current = mcp.status_payload()
    except URLError:
        return False
    status = current["core"]
    return (status["ready"] and status["mandatory_encryption"]
            and current["stats"]["listen_opened"] > 0)


def probe(core, work, record, mcp, phase):
    private_directory(work / "peer")
    wait(lambda: ready_mcp(mcp), "staging Core or Hermes MCP subscription unavailable")
    prior_incoming = {item["id"] for item in mcp.incoming()["messages"]}
    stats_before = mcp.status_payload()["stats"]
    account, chat = record["peer"]["account"], record["peer"]["chat"]
    with core_rpc(core, work / "peer") as rpc:
        expect(identity(rpc, account, chat, record["bot_address"]) == record["peer"],
               "controlled staging peer identity changed after pairing")
        rpc("start_io", account)
        before = set(rpc("get_message_ids", account, chat, False, False))
        sent = rpc("misc_send_text_message", account, chat, "/help")

        def reply():
            for message_id in rpc("get_message_ids", account, chat, False, False)[-16:]:
                if message_id in before:
                    continue
                msg = rpc("get_message", account, message_id)
                sender = ((msg.get("sender") or {}).get("address") or "").casefold()
                if (sender == record["bot_address"] and msg["downloadState"] == "Done"
                        and isinstance(msg["text"], str) and "/help" in msg["text"]):
                    return message_id
            return False

        received = wait(reply, "controlled staging peer did not receive the Hermes help reply")
        snapshot = mcp.incoming()
        expect(snapshot["gap"] == 0, "MCP delivery window has a gap")
        matches = [item for item in snapshot["messages"]
                   if item["id"] not in prior_incoming and item["text"] == "/help"
                   and item["chat_id"] == record["bot"]["chat"]
                   and (item.get("sender_addr") or "").casefold() == record["peer_address"]
                   and item["verified_live_receipt"] is True]
        expect(len(matches) == 1, "expected one correlated live /help in this daemon run")
    stats_after = mcp.status_payload()["stats"]
    before_send = stats_before["by_tool"].get("send_message", {}).get("ok", 0)
    after_send = stats_after["by_tool"].get("send_message", {}).get("ok", 0)
    expect(after_send == before_send + 1
           and stats_before["listen_lagged"] == stats_after["listen_lagged"]
           and stats_before["listen_failed"] == stats_after["listen_failed"],
           "expected one successful send with unchanged subscription error counters")
    report(phase, passed=True, peer_sent=sent, peer_received=received, bot_received=matches[0]["id"],
           native_pid=mcp.status()["native_pid"], confirmed_sends=1)
    return matches[0]["id"]


def stage_log(path, event):
    if not path.exists():
        return False
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - 65536))
        return event in handle.read()


@contextmanager
def lab_gateway(work, release, record, mcp, token, hermes_python, hermes_source):
    with (work / "gateway.log").open("ab") as log:
        start = log.tell()
        file_log = work / "hermes/logs/gateway.log"
        file_start = file_log.stat().st_size if file_log.exists() else 0
        env = gateway_environment(work, release, record, token, int(mcp.base.rsplit(":", 1)[1]),
                                  hermes_source)
        with subprocess.Popen([hermes_python, "-m", "hermes_cli.main", "gateway", "run"],
                              cwd=work / "hermes", env=env, stdout=log,
                              stderr=subprocess.STDOUT, start_new_session=True) as gateway:
            def subscribed():
                expect(gateway.poll() is None, "Hermes exited before subscribing")
                for path, offset in ((work / "gateway.log", start), (file_log, file_start)):
                    if path.exists():
                        with path.open("rb") as handle:
                            handle.seek(offset)
                            if b"decision=subscription_acknowledged" in handle.read(65536):
                                return True
                return False

            try:
                wait(subscribed, "Hermes did not confirm its MCP subscription")
                yield
            finally:
                if gateway.poll() is None:
                    gateway.terminate()
                try:
                    gateway.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    gateway.kill()
                    gateway.wait(timeout=5)
                    raise


def ledger_result(work, chat, message):
    path = work / "adapter/adapter-delivery.sqlite"
    if not path.exists():
        return None
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1) as db:
        row = db.execute("SELECT result FROM delivery WHERE chat_id = ? AND message_id = ?",
                         (chat, message)).fetchone()
    return row[0] if row else None


def lab(release, hermes_python, hermes_source):
    from chatmaild.tests.manager_local_mail import LocalMail

    expect({name for _, name in socket.if_nameindex()} == {"lo"}, "lab requires loopback-only network")
    expect(any(line.split()[1:3] == ["/tmp", "tmpfs"] for line in
               Path("/proc/mounts").read_text().splitlines()), "lab requires /tmp on tmpfs")
    core = release_core(release)
    with ExitStack() as stack:
        tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="mcp-hermes-", dir="/tmp"))
        # The disconnected mail fixture drops privileges after configuring its
        # synthetic store and needs the intended parent-directory traversal bits.
        previous = os.umask(0o022)
        try:
            mail = stack.enter_context(LocalMail())
        finally:
            os.umask(previous)
        work = Path(tmp) / "test"
        record = pair(core, work, LAB_ADDRESSES, [mail.settings("bot"), mail.settings("peer")],
                      [secrets.token_urlsafe(24), secrets.token_urlsafe(24)], lab=True)
        prior_pid = None
        for phase in ("before_restart", "after_restart"):
            before = mail.delivery.counts()
            with helpers["daemon_mcp"](release / "bin/deltachat-mcpd", core, work / "accounts",
                                       record["bot"]["account"]) as mcp:
                token = mcp.auth["Authorization"].removeprefix("Bearer ")
                with lab_gateway(work, release, record, mcp, token, hermes_python, hermes_source):
                    pid = mcp.status()["native_pid"]
                    expect(type(pid) is int and pid > 0 and prior_pid != pid,
                           "restart did not start a new native Core process")
                    prior_pid = pid
                    stats = mcp.status_payload()["stats"]
                    expect(stats["by_tool"].get("send_message", {}).get("ok", 0) == 0,
                           "unexpected send before the fresh help probe")
                    message = probe(core, work, record, mcp, phase)
                    expect(mail.delivery.counts()["bot"] > before["bot"]
                           and mail.delivery.counts()["peer"] > before["peer"],
                           "help round trip lacked encrypted MIME delivery")
                    result = wait(lambda: ledger_result(work, record["bot"]["chat"], message)
                                  not in (None, "pending"), "help dispatch ledger did not settle")
                    expect(result and any(stage_log(path, b"decision=send_queued") for path in (
                        work / "gateway.log", work / "hermes/logs/gateway.log",
                    )),
                           "Hermes did not confirm the MCP send")
                    report("gateway_delivery", restart=phase == "after_restart",
                           ledger=ledger_result(work, record["bot"]["chat"], message),
                           encrypted_mime=True)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path)
    parser.add_argument("--work", type=Path)
    parser.add_argument("--port", type=int, default=19229)
    cmds = parser.add_subparsers(dest="mode", required=True)
    pairing = cmds.add_parser("pair")
    pairing.add_argument("bot")
    pairing.add_argument("peer")
    pairing.add_argument("--loopback-tls", action="store_true")
    bridge = cmds.add_parser("bridge")
    bridge.add_argument("--ca-file", type=Path, required=True)
    bridge.add_argument("--duration", type=int, default=1800)
    cmds.add_parser("daemon")
    gateway = cmds.add_parser("gateway")
    gateway.add_argument("--pairing", type=Path, required=True)
    for sub in (gateway, cmds.add_parser("lab")):
        sub.add_argument("--hermes-python", type=Path, required=True)
        sub.add_argument("--hermes-source", type=Path, required=True)
    test = cmds.add_parser("probe")
    test.add_argument("phase", choices=("before_restart", "after_restart"))
    args = parser.parse_args()
    if args.mode == "bridge":
        expect(30 <= args.duration <= 3600, "bridge lifetime must be 30–3600 seconds")
        asyncio.run(bridge_process(args.ca_file, args.duration))
        return
    expect(args.release is not None, "--release is required for this command")
    release = args.release.resolve(strict=True)
    expect(1024 <= args.port <= 65535, "invalid unprivileged staging port")
    if args.mode == "lab":
        lab(release, args.hermes_python, args.hermes_source)
        return
    expect(args.work is not None and args.work.is_absolute() and args.work.resolve() == args.work,
           "use an absolute, nonsymlink staging work directory")
    work = args.work
    if args.mode == "pair":
        stage_pair(release_core(release), work, args.bot, args.peer, args.loopback_tls)
    elif args.mode == "gateway":
        record = read_pairing(args.pairing)
        env = gateway_environment(work, release, record, token_from_env(), args.port,
                                  args.hermes_source)
        os.chdir(work / "hermes")
        report("gateway", start=True, port=args.port, peer_chat=record["bot"]["chat"])
        os.execve(args.hermes_python, [str(args.hermes_python), "-m", "hermes_cli.main",
                                       "gateway", "run"], env)
    else:
        private_directory(work)
        record = read_pairing(work / PAIRING)
        if args.mode == "daemon":
            run_daemon(release, work, record, args.port)
        else:
            token = token_from_env()
            mcp = Mcp(f"http://127.0.0.1:{args.port}", token)
            probe(release_core(release), work, record, mcp, args.phase)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        report("failed", error_type=type(exc).__name__)
        raise
