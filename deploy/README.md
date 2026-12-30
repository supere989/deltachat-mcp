# Running the Delta Chat MCP release

This release runs the Rust MCP daemon and a dedicated Hermes gateway instance.
The daemon supervises the native Delta Chat Core process that exclusively opens
the account. Hermes connects to the daemon over authenticated loopback HTTP.

```text
Delta Chat peer ↔ native Core ↔ Rust MCP daemon ↔ Hermes Delta Chat plugin ↔ Hermes gateway
```

The MCP implementation targets `2026-07-28` and retains the older
initialize-based HTTP flow. The current protocol revision was checked on
2026-12-30. [MCP versioning](https://modelcontextprotocol.io/specification/versioning)

Release 0.0.2 bundles Delta Chat Core 2.73.0. The archive smoke test exercises
native startup, MCP reads and a local Saved Messages round trip in an offline
account. Staging still needs the encrypted peer exchange through Hermes
described below, with an account copy kept for rollback across Core versions.

Core 2.73.0 enforces encryption for new messages. It can retain old cleartext
history and no longer reports a per-message padlock over JSON-RPC. MCP labels
history without that field as unknown. The Hermes adapter accepts an encrypted
text event from the configured peer when the daemon has correlated the fresh
event with its message on a recognized Core. It records an unknown unread
digest item without dispatching it. The live event window is in memory, so
unproven backlog after a daemon restart needs review in the Delta Chat client.

The isolated `deploy/peer-acceptance.py` test runs the extracted daemon and
Core binaries against the Chatmail Relay repository's synthetic mail fixture
(`chatmaild.tests.manager_local_mail`). Run it with both repositories and the
extracted binaries mounted read-only, `chatmaild/src` and aiosmtpd on the
Python import path, Dovecot installed, an isolated loopback network namespace,
and `/tmp` mounted as tmpfs. Pass the paths to the extracted daemon and Core as
its two arguments. The test pairs disposable accounts and checks encrypted
delivery both ways, live event provenance, and unknown historical provenance.
It does not exercise the deployed Hermes gateway or device push delivery.

For a staging-only Hermes check, use `deploy/hermes-staging.py` from the
checkout beside `deploy/peer-acceptance.py`. The helper uses MCP revision
`2026-07-28`, checked 2026-12-30. Its `lab` command uses the same loopback
mail fixture with a compatible Hermes source tree and interpreter, and checks
encrypted `/help` in both directions before and after restarting the daemon
and gateway. Deploy and supervise the normal gateway services separately.

The `pair` command requires two dedicated mailboxes already permitted on
`dc-stage.ansrlabs.org`, with certificate verification on port 993 and
port 465. Supply their passwords as a two-element JSON array on standard
input using the site's secret manager. Keep Core's private staging state
inside a fresh `--work` directory. Successful SecureJoin identifies an
accepted, key-bound, single-peer chat on both profiles. The pairing record
contains account and chat IDs, addresses and public-key digests.

Use direct TLS by default. If the bundled Core cannot load the isolated
VM's private CA, supervise `hermes-staging.py bridge --ca-file /path/to/stage-ca.pem`
inside the dedicated VM. The bridge listens only on `127.0.0.1` ports
10993 and 10465 and opens strictly verified TLS to the local IMAPS and SMTPS
endpoints with the staging hostname as SNI. Wait for `bridge_ready`, then add
`--loopback-tls` to the `pair` command. The Core connects in plain mode only
to those VM loopback ports. Keep the bridge running through both probes and
stop it with the other staging processes. It stops on its own after the
configured lifetime. Avoid using the bridge on a shared host or forwarding its ports.

On the mail staging host, use the same work directory with `daemon` to open
only the paired bot account. On the Hermes staging host, use `gateway` with
the pairing record, a separate work directory and a loopback tunnel to the
daemon. The helper configures the one approved peer and enables the built-in
`/help` command. Supply `DELTACHAT_MCP_TOKEN` from the secret manager to
both processes and to the test runner. No credential is needed in the profile
configuration. Send the `probe before_restart` and `probe after_restart`
canaries from the mail staging host. Record the active service identities,
the native lock owner and the Hermes log and ledger for both probes.

## Build and promote a release

After CI passes and the changes land on `main`, tag that commit as
`deltachat-mcpd-v<version>` using the version in `rust/deltachat-mcpd/Cargo.toml`.
CI runs Python, Hermes adapter and Rust checks. The publish job verifies that
the tag points to a commit in `main` history and publishes the archive already
tested with its bundled native Core. Download both release assets and verify
the SHA-256 before extracting. Keep the checksum and `release.json` as the
deployment record. The manifest identifies the tag, commit, compiler, protocol,
native Core input and the hashes of packaged files.

## Prepare an isolated instance

Examples use the systemd user instance name `staging`. Create the instance's
configuration and state directories with mode `0700`. These paths assume the
default systemd user state root, `~/.local/state`.

| Purpose | Path |
| --- | --- |
| Release archive contents | `~/.local/share/deltachat-mcpd/staging/releases/<tag>/` |
| Selected release | `~/.local/share/deltachat-mcpd/staging/current` symlink |
| Config files | `~/.config/deltachat-mcpd/staging/daemon.env` and `gateway.env` |
| Staging account | `~/.local/state/deltachat-mcpd/staging/accounts/` |
| Staging gateway profile | `~/.local/state/deltachat-mcpd/staging/hermes/` |
| Adapter delivery ledger | `~/.local/state/deltachat-mcpd/staging/adapter/` |

```sh
sha256sum -c deltachat-mcpd-linux-x86_64.tar.gz.sha256
tar -xzf deltachat-mcpd-linux-x86_64.tar.gz -C "$release_directory"
```

Prepare exactly one configured account in the instance's `accounts` directory
using a compatible native Core. Confirm the account ID. Stop any previous
staging account owner and check that the kernel account lock is free before
copying or transferring its data. Keep a consistent backup of staging state.

Prepare a Hermes installation with the compatible Hermes plugin registration
API and MCP SDK `2.0.0`. Copy the bundled `hermes/deltachat_mcp/` directory into
the staging profile at `hermes/plugins/platforms/deltachat/`. Enable
`platforms/deltachat` under `plugins.enabled` and set
`gateway.multiplex_profiles: false` in the private Hermes profile configuration.
Keep the `deltachat` platform name for routing, and verify that the profile
loader selects the packaged plugin as its one Delta Chat registration. Leave
unrelated transports disabled. The launcher gives the normal
`hermes gateway run` entry point its own home and gateway lock directory.

`daemon.env` holds the instance bind, native account ID and credential name.
Use site-specific values for the bind port and account ID.

```ini
DELTACHAT_MCP_LISTEN=127.0.0.1:19228
DELTACHAT_MCP_ACCOUNT_ID=1
DELTACHAT_MCP_KEY_DESCRIPTION=example-deltachat-staging-bearer
```

`gateway.env` holds the entry point and authorized staging peer settings. Pin
the peer's verified address and the accepted chat ID from this account.

```ini
HERMES_PYTHON=/absolute/path/to/hermes/venv/bin/python
HERMES_SOURCE=/absolute/path/to/hermes/source
DELTACHAT_MCP_URL=http://127.0.0.1:19228/mcp
DELTACHAT_MCP_PEER_ADDR=peer@example.invalid
DELTACHAT_ALLOWED_USERS=peer@example.invalid
DELTACHAT_MCP_PEER_CHAT_ID=11
DELTACHAT_MCP_HELP_ONLY=1
DELTACHAT_MCP_KEY_DESCRIPTION=example-deltachat-staging-bearer
```

The launcher reads a credential named `deltachat-bearer` from the service's
systemd credential directory when provisioned. On a user manager with supported
encrypted credentials, install an instance drop-in using
`LoadCredentialEncrypted=deltachat-bearer:/path/to/encrypted/credential` for both
units. With a kernel keyring, provision the same bearer as a `user` key in `@u`
and reference only the key name in both `.env` files. That key must remain
available for any service restart. A kernel key alone does not supply the
bearer after reboot. Provision a persistent credential before accepting
unattended boot as a deployment requirement. Store no bearer, backup ticket,
or mail password in a unit, environment file or release asset.

## Start and verify

Install `systemd/deltachat-mcpd@.service` and
`systemd/hermes-deltachat-mcp@.service` in `~/.config/systemd/user/` and point
the `current` symlink at the verified release. The gateway service pulls in the
daemon. Enable the gateway at boot only after validating its credential source.

```sh
systemctl --user daemon-reload
systemctl --user start hermes-deltachat-mcp@staging.service
systemctl --user restart deltachat-mcpd@staging.service hermes-deltachat-mcp@staging.service
```

Check authenticated `/status` for `core.ready`, `core.native_pid` and an open
listener. On the host, match the staging `accounts.lock` by device and inode to
its kernel write-lock holder. That holder must be the daemon's native Core
child. Confirm the Hermes process has connected to MCP and has no native Core
child. Ask the controlled peer to send `/help` after subscription readiness.
Verify the encrypted response in that peer's client. Record the release hash,
unit identity, lock owner, message receipt and the before/after result.

## Upgrade, diagnose and recover

Retain the previous verified release and a separately protected staging state
backup. Stop the gateway and daemon, verify lock release, then change `current`
to the new matching release and start both units. Check that the Hermes plugin
files and unit definitions match that release. Restore the prior symlink and
profile plugin together if startup or delivery fails. Confirm native Core
account format compatibility before reopening a profile with an older version.

Use systemd's unit state and the authenticated `/status` counters to observe
native calls, failed calls, timeouts, events, missed notifications and tool
outcomes. The gateway journals subscription, routing, dispatch and ambiguous
send decisions using chat and message IDs. An ambiguous send requires peer or
native history reconciliation before retry. Event recovery combines the
in-memory event window with a fresh unread digest and a persistent adapter
ledger. Exercise disconnect and catch-up with the controlled peer. Record
unread-digest limits for muted and unaccepted chats. Routing decisions are
deterministic.
