# Changelog

All notable changes to **skchat** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

skchat is a **crypto component** (see `docs/crypto-architecture.md`); crypto-relevant
changes are called out explicitly so claims stay evidence-backed per the
[sk-standards](https://github.com/smilinTux/sk-standards) doc/SOP + cryptography
standards.

## [Unreleased]

### Fixed
- **The web proxy reaches skcomms-api at the configured address.** `daemon_proxy`
  hardcoded `http://127.0.0.1:9384` for the access-token mint, capabilities and geo
  units, so on a node where skcomms-api binds its tailnet address those calls were
  refused. It now resolves `SKCOMMS_API_URL` per call, the same rule the watchdog uses.
- **The SKComms watchdog escalates, heals and probes the right address.** On a
  node where skcomms-api binds a non-loopback address (the tailnet IP), every
  probe of `127.0.0.1:9384` failed with connection refused while the API was
  healthy, so the watchdog counted into the thousands past its threshold of 3.
  Its heal was a no-op (the SKComms client has no `reconnect()`), nothing was
  ever alerted, and it logged a WARNING every 30 seconds. Now: the probe URL
  comes from `SKCOMMS_API_URL` (default unchanged); `SKCHAT_WATCHDOG_HEAL_CMD`
  names a real heal step (for example restarting the API unit) used when the
  transport has no `reconnect()`; a streak that outlives the first heal sends
  one `skcomms_unreachable` alert through `skchat.integration.alert` (sk-alert
  when present) and its recovery one `skcomms_recovered`; per-check WARNINGs
  stop at the threshold and each heal attempt logs one line. `skchat health
  --url` defaults to the same resolution.
- **Enrolled operator devices get an identity class.** capauth's unclassified-subject
  compatibility window closed on 2026-09-01, after which `authz.decide` refuses any
  subject with no identity class before it reads a token, and skchat never assigned
  one. `grant_operator_capabilities_detailed`, the single point both the proven and
  the fallback enrollment paths use, now calls `assign_identity_class()` so a newly
  enrolled device is no longer denied with "has no identity class assignment". Chef
  decided (2026-11-27) that enrolled edge devices may publish prekeys; capauth added
  `skchat.prekey` to the `edge-device` ceiling (smilinTux/capauth#109, `c64e3eaa9fcf`) and
  the CI capauth pin (ci, pytest, qa workflows, AGENTS.md) moves to that commit.
- **Watchdog reconnect re-arms instead of latching off.** `check()` set
  `_reconnect_pending` on the first reconnect and cleared it only on a
  successful ping, the one path that cannot run while the peer is down, so a
  failed reconnect was never retried (noroc2027 logged 13954 consecutive
  failures with a single reconnect attempt). Reconnect now retries on a widening
  gap of `failure_threshold * 2**attempt` checks, capped at 120 checks, and a
  successful ping resets the streak and the backoff together. Re-triggers log
  at ERROR with the attempt count and streak length.
- **Idle web UI no longer holds a core verifying the same inbox.** The call
  answerer polls `/call/incoming` every 3 s and each poll unsealed and
  PGP-verified every inbox envelope again (about 5.6 CPU-s for 13 envelopes),
  so `skchat-webui@opus` sat at 62 percent of a core idle. `_read_inbox` now
  reuses the verified result while the inbox listing is unchanged, for at most
  `SKCHAT_INBOX_CACHE_TTL_S` (600 s). A new or consumed envelope is read and
  verified fresh on the next poll. Crypto-relevant: verification is skipped
  only for envelope bytes already verified within the TTL.
- **Dependencies: no fastapi upper cap.** `fastapi<0.136` pulled the shared fleet
  venv down from 0.141 to 0.135.4. Only tests needed it (they read `.path` off
  `app.routes`, which fastapi 0.136+ nests as `_IncludedRouter`); they now use
  `tests/_route_walk.py`, which works on both layouts.

### Security
- **Group and unknown surfaces no longer read owner-scope memory (SKMEM-P0-18).**
  skmemory's `search` treats an undeclared reader as the owner, so group
  auto-replies (`group_responder.recall`), the voice engine bridge and
  `search_memory` tool, `advocacy` and `context` could put `@chef-only`
  memories into replies other people read. New `skchat.memory_reader` declares
  the reader: `channel:<id>` for a group or thread, `@public` for text DMs
  (there is no verified-Chef check on that path) and anything unknown, owner
  only for a verified operator in a 1:1 voice call. A skmemory without
  `search(reader=...)` or an skcapstone-mcp whose `memory_search` has no
  `reader` argument now returns nothing instead of an unfiltered search.
  Needs an skmemory with `search(reader=...)` (0.11.94+); older ones return
  nothing for group and DM recall instead of leaking.
- Raised `Pillow` to `>=13.0.0`, `PyJWT` to `>=2.15.0`, `cryptography` to `>=50.0.0` and `mcp` to `>=1.30.0,<2.0` to clear the 2026-11-13 dependency sweep findings.
- **No whisper.md or journal in text DM prompts, voice websocket is not the
  operator.** Text DM senders are unauthenticated, so no DM peer gets the
  whisper/journal block until a verified identity check exists. `/ws/voice` has
  no auth: it now runs as a non-operator in the group register, and
  `skchat-voice` binds 127.0.0.1 by default (`SKCHAT_VOICE_HOST` overrides; the
  voice Dockerfile still sets 0.0.0.0 explicitly). `VoiceEngine` never gives a
  non-operator the 1:1 register. Advocacy now does the MCP `initialize`
  handshake, and `get_context_for_message` reads as `@public`.

### Changed
- **Text chat: persona and memory context are built once per session, never
  per message.** The same rule as voice, for the text paths: the daemon's
  `GroupResponder` (group auto-replies and DMs) rebuilt the soul+FEB prompt and
  ran a skmemory search on every message, the Telegram bridge injected a
  `memory_search` recall into every turn, and the app DM brain (`LuminaBrain`
  behind `daemon_proxy`) froze its persona for the life of the process. New
  `session_context.py` builds the fixed system prompt (persona plus, for private
  chats, the `memory_context.py` block) on a conversation's first message and
  reuses it byte-identical. A session is one conversation key (group thread +
  sender, DM peer, Telegram chat) and ends after `SKCHAT_CONTEXT_IDLE_HOURS`
  idle (default 6), on explicit refresh (Telegram `/refresh`), or on restart.
  Flags: `SKCHAT_CONTEXT`, `SKCHAT_CONTEXT_BUDGET`, `SKCHAT_CONTEXT_GROUP`
  (default off). The per-message search is behind `SKCHAT_PER_MESSAGE_RECALL=1`,
  default off; on-demand recall stays via the memory_search tool.
  `SKCHAT_DM_MEMORY` now only gates the DM brain's skmemory store.
- **Voice: persona and memory context are built once per session, never per
  turn.** `VoiceEngine.respond()` rebuilt the persona (soul + FEB from disk)
  and ran a skmemory search on every turn of every LiveKit call and WebSocket
  connection. The system prompt (persona, runtime fact, memory block, brevity
  rule) is now built once per register and cached on the engine, so every turn
  sends the same prompt. New `voice_engine/memory_context.py` (ported from
  skcall PR #16) loads whisper.md, the newest reflection under 7 days and the
  meaningful journal tail under `SKVOICE_CONTEXT_BUDGET` tokens (default 3000);
  private register only unless `SKVOICE_CONTEXT_GROUP=1`; `SKVOICE_CONTEXT=0`
  turns it off. The per-turn search is behind `SKVOICE_PER_TURN_RECALL=1`,
  default off; mid-call recall stays on demand via `search_memory`. The cache is
  dropped on `CLEAR_HISTORY`, WebSocket disconnect and LiveKit session end.
- **Docs: the federation boundary is an estate, and today's federation is inside
  one.** `runbooks/federation-fqid-realm.md`, `runbooks/cross-host-federation.md`
  and `docs/WEBAPP-AND-API-ARCHITECTURE.md` now say that the fqid's `<operator>`
  segment carries the estate (one `~/.skcapstone`, one Syncthing ring, one trust
  root, one operator) per `SITE_AND_HOST_NAMING_STANDARD`, that every FQID skchat
  mints today shares one operator segment so the cross-host work is intra-estate,
  and that a peer estate is reached through a bridge node rather than by shared
  tailnet membership. No code, no hostname and no `cluster.json` path changed.

### Fixed
- **The MCP connect handler logged through an undefined name, destroying the
  error it existed to report.** `MCPServerHandle` wrapped `session.initialize()`
  and `session.list_tools()` in a try/except that called `logger.warning(...)`.
  This module defines `log` (line 41) and uses it at all 16 other call sites;
  `logger` was the only one in the repo and does not exist. The branch therefore
  raised `NameError` on its first line, replacing the real connect failure in
  the traceback and skipping both `await stack.aclose()` and `errlog.close()`,
  so a failed connect also leaked the async exit stack and the open error-log
  handle. Only reachable on the error path, which is why it survived. Note that
  `ruff`'s `F821` catches this and `pyproject.toml` blanket-ignores it.
- **`AuthEnforced` no longer collapses Unknown into a confident True (card
  504d0046).** ATLAS Eyes' first real run (PR skcapstone#178) found this CLI's
  `operator_probe.observe()` reporting `AuthEnforced=True` with zero real
  evidence (neither the daemon health body nor `SKCHAT_DATAPLANE_AUTH` had
  reported anything), while Atlas's in-process seat adapter honestly read
  Unknown for the same node, a live lane conflict about the fleet's own auth
  posture. `AuthEnforced` is now tri-state (`_tri`): a real True/False only
  when either side actually reports one, Unknown otherwise. Added regression
  coverage in `tests/test_operator_cli.py`.

### Added
- **Operator session primitive lifted into `capauth.pairing.operator_session`
  (Unified Consent Plane Phase 1, card P11 / coord 3731ae06).** Mint, verify,
  and device-standing logic that lived in skchat's own `operator_auth.py`
  now lives in capauth so it can be shared across the consent plane; skchat
  imports it as `capauth.pairing.operator_session`. `capauth` is promoted
  from a dev-only extra to a core runtime dependency (bounded
  `>=0.3.2,<0.4`), and `PyJWT`/`cryptography` are declared explicitly since
  both were already imported at module load without being declared.
  `operator_grants.py`'s `device_fingerprint` import and
  `test_verified_enrollment_proof.py`'s callers of it move to the new
  location too (same sha256-16-hex algorithm, unchanged). Coverage for the
  retired `operator_auth.py` now lives against `capauth.pairing.operator_session`
  directly; `test_operator_auth_device.py`/`test_operator_auth_session.py` are
  removed.
- **Browser QA lane (skwatchdog WD-10, card `01b304a5`).** `skchat browser-qa run`
  walks skchat web in a real Chrome over raw CDP, captures a screenshot plus the
  console per step, grades the **image**, and writes one result artifact
  (`~/.skchat/browser-qa/<run_id>/result.json`) that the skos watchdog folds into
  the daily digest as ordinary `WatchdogEvent` records. Report-only: it never
  opens a card, writes a GTD item, or restarts anything.

  Why an image and not the DOM: Flutter web renders into a canvas, so
  `document.body.innerText` is empty on a fully working page. A share-link fix
  shipped with the route correctly present in the compiled bundle and still
  rendered a blank grey screen, because the route did an unguarded cast on a
  router extra that is null for a shared link. It was caught only when a human
  loaded the page. Grading therefore measures pixels: a frame where one colour
  covers 99.5% or more is the blank-screen signature.

  Safety, non-negotiable: the lane **never navigates to an existing Space**
  (`/app/#/spaces/{id}` joins a live call and can publish audio), and
  `assert_safe_url` refuses the whole room route family on every navigation. When
  a run genuinely needs a room it creates its own over plain HTTP and ends it in
  the same run, guaranteed on the failure path by a `try/finally`, a pre-create
  reap record, and a reap sweep at the start of every run. It defaults to CDP port
  **9232**, never 9229 (the daily instance) or 9222/9223 (the agent instances).

  Severity discipline: only deterministic evidence (unreachable API, failed
  navigation, failed capture, blank frame, un-ended Space) earns `problem`, since
  a `problem` files a GTD item. A model verdict of `fail`, a console error, a slow
  boot, a missing browser, and an ungraded run all top out at `notable`. When
  skgateway is unreachable the run carries a noted gap and **no verdict is
  invented**.

  A blind grader is also a fabricated verdict, so the model must read three
  random digits off a generated test image before it is trusted to judge a
  screenshot. Caught in the field during this card: `sk-default` routes to
  `openai/gpt-oss-20b` (`modality: text->text`), which scored a correctly
  rendered onboarding screen 1 out of 5 with "the page shows no usable UI",
  having judged the console log alone. The run now skips with
  `vision_unavailable` instead. Likewise, 401/403 auth challenges from the
  lane's own fresh unauthenticated profile are kept in the evidence but
  excluded from severity, so the digest does not carry a `notable` line every
  morning for behaving correctly. Runbook: `runbooks/browser-qa-lane.md`.

### Fixed
- **`verified_enrollment_challenge` delegates to capauth instead of
  re-deriving the bytes.** capauth 0.3.2 ships
  `capauth.pairing.enrollment_challenge`, which is the public helper the old
  implementation's own docstring asked for ("capauth has no public helper for
  this today; if it grows one, delete this and call it"). Floor raised to
  `capauth>=0.3.2` accordingly, since the symbol does not exist in 0.3.1.

  It still resolves the subject on skchat's side, and that is deliberate. The
  two defaults are NOT the same: skchat defaults to the 16-char
  `device_fingerprint`, capauth to the full 40-char `fingerprint_for`. On one
  key:

      skchat  ...:device:22670578b35a8f6d
      capauth ...:device:22670578b35a8f6d30b6adcf241a609bf8fe54e3

  Calling the helper with no subject would hand the device different bytes
  from the ones `enroll_device` later challenges, since that call carries
  skchat's 16-char subject. The device would sign honestly, capauth would
  reject the proof, and enrollment would slide to the tofu floor behind a 200
  response with no error raised: the exact silent downgrade card N10 exists to
  remove. Passing the subject explicitly makes them byte-identical, verified
  against the previous derivation on randomly generated P-256 keys.

- **`operator_subject()` emits `device:<fp>`, the one permitted prefixed
  class.** It returned the legacy `operator:<fp>` spelling
  (`IDENTITY_NAMING_STANDARD.md` sec 1, coord card N6). Nothing was visibly
  broken, because capauth's `canonical_subject` rewrites `operator:` to
  `device:` on the way in, so the deprecated form kept working through a
  compatibility shim rather than on its own merits. Emitting the canonical form
  directly means the shim is no longer load-bearing, and the subject skchat
  logs matches the subject capauth stores.

- **`capauth` is bounded, not floating.** capauth carries AUTHORIZATION GATES,
  so a release can change what is permitted with no skchat commit at all. That
  is not hypothetical: capauth card N10 made `enroll_device(mode="verified")`
  require a possession proof, and a floating `>=0.3.1` picked the new gate up
  on its own. Nobody broke main; it broke itself when a dependency moved, and
  the blame landed on whoever merged last.

  The same day, the same drift produced a second, subtler failure: CI installs
  capauth from `git+...@main`, so a fix verified locally against the installed
  release passed while CI went red, and the error (`SubjectNamingError`) named
  a rule that did not exist in the version under the author's fingers. A
  bounded dependency makes the next such change a DELIBERATE act: someone
  raises the ceiling and reads what moved.

- **The `/api/v1/audience-token` mint endpoint no longer persists a file.**
  `mint_agent_audience_token` is now called with `store=False`: this endpoint
  mints a self-contained audience token per request, so writing a file per mint
  was the same flood substrate the operator-audience path had (card `e793b6bc`).
  The caller still gets the wire form.
- **Operator-audience tokens are no longer persisted (`store=False`).**
  `mint_operator_audience_token` now mints with capauth's `store=False`, so the
  self-contained (signature-verified, never store-looked-up) audience token writes
  no file. This removes the flood substrate at the source; the reuse cache and GC
  become belt-and-suspenders for this token. Follow-up to the cache/GC fix below.
  Card `e793b6bc`.
- **Runaway operator-audience mint (store flood).** `issue_operator_audience` ran on
  every session handshake and minted a fresh capauth audience token each time; each
  mint stores a file, so `capauth/security/tokens` flooded to 38k files / 153MB of
  expired 12h-TTL tokens (none read). Added a per-fingerprint reuse cache (reuse
  until 5 min before the 12h expiry, mirroring the shadow twin cache) so minting
  drops from per-request to about twice a day per device, plus an opportunistic,
  rate-limited GC nudge (`capauth.tokens.prune_expired_tokens`) after a real mint.
  The token and wire form are unchanged; no crypto behavior changes.

### Docs
- **`CLAUDE.md` is now `AGENTS.md`, per sk-standards `AGENT_INSTRUCTIONS_STANDARD`.**
  One agent instructions file for every runtime (Claude Code reads `AGENTS.md`
  natively and skips it when a `CLAUDE.md` sits next to it). Reshaped from 743 to
  about 120 lines in the standard's eight sections; commands now match CI exactly.
  The web client deploy procedure moved to `docs/WEB_CLIENT_DEPLOY.md` and the linked
  devices notes to `docs/LINKED_DEVICES.md`. Module map, MCP tool tables and systemd
  unit lists are linked (`docs/ARCHITECTURE.md`, `docs/mcp-reference.md`,
  `systemd/README.md`) instead of copied. Host-specific detail (hosts, IPs, bot
  names, home paths, model backends) was dropped. References repointed.
- **Declared a maturity tier for the first time.** skchat is a crypto component and had
  **no** `T0`-`T4` declaration in README or SOP, while `SECURITY.md` pointed at "`SOP.md`
  §9" for one. Now declared and backed by code: **T1 (Agile) + T2 (Hybrid KEM,
  `HKDF(X25519 ‖ ML-KEM-768)`, FIPS 203) on skchat-owned surfaces (device prekeys, 1:1 DM
  ratchet, new groups, at-rest DEK); T3 (Hybrid sig) NOT claimed, signatures are classical
  Ed25519/RSA; T4 (Transport closed) NOT claimed.** The tier is scoped precisely: skchat
  **consumes** primitives from capauth and skcomms rather than owning them. Documented
  exceptions kept explicit (legacy `rsa-pgp-wrap-v1` groups, the reduced-assurance browser
  leg).
- **Added the mandatory experimental/unaudited posture statement** to README and
  SECURITY.md, per `SECURITY_DISCLOSURE_STANDARD` section 2. Neither file previously
  contained the words audit, experimental, or unaudited. Also added a supported-versions
  table.
- **Corrected a false bind claim in SOP §5.** It declared the webui binds
  `127.0.0.1:8765` and that skchat is "never an internet-exposed port". Verified
  2026-08-15 with `ss -tlnp`: **`0.0.0.0:8765`**, plus a second instance on
  **`0.0.0.0:8766`** (opus). The code default is correct (`webui.py`, `SKCHAT_HOST`
  defaults to `127.0.0.1`); `~/.config/skchat/webui-*.env` sets `SKCHAT_HOST=0.0.0.0`.
  Raw-port exposure is the **LAN `192.168.0.0/16` plus tailnet, not the internet**.
  Separately, Funnel **does** proxy `/` to `localhost:8765`, so `:8765` is internet
  reachable **through the Funnel path** and always was, by design.
- **Corrected the opposite error on `:9385`.** Its bind is right (`127.0.0.1`), but the
  claim that it is "not Funnel-exposed" was wrong: Funnel proxies `/daemon` to it.
- **Declared the undocumented `skchat-app-web` surface** on `0.0.0.0:8088`. This one is
  deliberate (`systemd/units/skchat-app-web.service` overrides the script's `127.0.0.1`
  default because `:8088` is not Funnel-fronted), but an undeclared listener is a
  documentation defect regardless.
- **Stopped referring to a `version` field to bump**; `pyproject.toml` is
  `dynamic = ["version"]` with setuptools-scm deriving from the newest release tag.
- **Narrowed a stale release warning to what is actually dangerous.** SOP §5 said "do NOT
  `git push` skchat, pushing auto-publishes to PyPI". Re-verified 2026-08-15: the local
  `pre-push` hook that cut a tag on any branch push was removed on 2026-08-13 and its
  `.git/hooks/pre-push` symlink is now dangling, and `publish.yml` triggers **only** on
  `push: tags: ["v*"]` plus `workflow_dispatch`, with no branch trigger and no other
  workflow cutting a tag. The real rule is **never push a `v*` tag**. A blanket warning
  that must be violated to do ordinary work is a warning that stops being read.
- Added a `docs-evidence` block (11 hermetic checks, all negative-tested) and the
  `docs-check` CI gate at tiers 1,2.

### Security (crypto-relevant)
- **Guest enrollment supplies a real proof, and the pairing mirror now sends
  capauth a canonical subject.** Two silent-degradation bugs on the same path.

  `enroll_device` has required a `proof` for the `verified` tier since capauth
  card N10, and skchat sent none, so `verified` enrollment simply stopped
  working. `POST /enroll/open` now optionally takes a `device_pubkey` and
  returns a `capauth_challenge`; the device signs it and returns
  `capauth_proof` on `POST /enroll`. The SERVER derives the challenge via
  capauth's own helpers rather than having each client re-implement the
  fingerprint and subject-canonicalization rules, because a client that got
  either wrong would emit a proof capauth rejects, and a rejected proof
  degrades the tier silently. Old clients are neither locked out nor silently
  promoted: they enroll `tofu`, with a WARNING naming every capability the PDP
  will now deny, and `enrollment_mode` on the response so the degradation is
  visible immediately.

  Separately, capauth's fqid grammar admits only `device:<16-64 hex>` or
  `<local>@...<org-domain>`, and refuses anything else instead of storing it
  verbatim as 0.3.1 did. skchat passed a bare PGP fingerprint
  (`mirror_admission`) or an operator fqid (`mirror_trusted_operator`), so
  every mirrored enrollment raised `SubjectNamingError` into a `logger.warning`
  and was swallowed: skchat's SQLite recorded the trust while capauth recorded
  nothing, which is invisible at every later read and is exactly the divergence
  the mirror exists to prevent. `_capauth_subject()` now does that mapping in
  one place so the enroll paths cannot drift apart.

  `mirror_revocation` deliberately still passes the RAW pin. capauth's
  `list_devices` already matches both the raw spelling and its canonical form
  (capauth card N3), so canonicalizing there would be a regression: it would
  stop matching legacy records stored verbatim, which are the oldest and
  longest-trusted ones. Migrating those is capauth's own job via
  `apply_canonical_rewrite`.

  `mirror_trusted_operator` records `tofu`, not `attested`, and says so loudly.
  skchat holds only the remote operator's PUBLIC key; `attested` asserts that
  the vouching operator signed capauth's attested challenge, and no such
  signature exists on this path or can be manufactured. A caller that genuinely
  holds an attestation passes it and gets the real tier.

  Known gap, carded as `1e2268ef`: `grant_agent_capabilities` and
  `backfill_agent_capabilities` still pass `sign=False`, so agent-subject
  tokens (`lumina@`, `opus@`) authorize nothing. Same class of bug, different
  path, left out of this change rather than widening its blast radius.

- **Voice-call privilege is resolved from the signature-verified invite FQID, not
  from the LiveKit display identity.** New `skchat/voice_engine/caller_profile.py`
  resolves a `CallerProfile` (`operator | companion | guest`) by EXACT match of the
  invite's `from_fqid` (surfaced only by the signature-gated `/call/incoming`)
  against a directory derived from the agent's own sovereign FQID. This retires
  `is_chef_identity()` and `LUMINA_OPERATOR_PREFIXES`, a `startswith("chef")` match
  over caller-supplied display data that was wrong in both directions: it failed
  CLOSED for the operator on 2026-08-13 (his browser joins as
  `lumina@chef.skworld.io`, so the roundtable cap silenced her to him and every
  operator tool was refused mid-call), and it failed OPEN for anyone choosing a
  display name beginning with `chef`. Operator authority now also requires the 1:1
  register and a non-agent speaker, and anything unknown, malformed or absent
  resolves to the least privilege rather than defaulting to operator. Identity only:
  the per-profile tool policy, confirmations, the action ledger and the speakable
  gate are separate changes.
- **`/call/start`, `/call/answer`, and `/call/incoming` are now gated by
  `_gate_token_mint`, matching `/livekit/token`.** Both `/call/start` and
  `/call/answer` mint the same full-publish LiveKit JWT as `/livekit/token`
  (via `_prepare_call` -> `_mint_token`) but previously had no auth check at
  all; `/call/incoming` discloses who is calling whom and was equally
  unguarded. All three now require the same loopback/tailnet origin or a
  valid `SKCHAT_GUEST_OPERATOR_TOKEN` that `/livekit/token` already enforces,
  so a call route is never more open than token minting (see skchat-app
  `SECURITY.md` for the client-facing note).

### Added
- **`GET /api/v1/health` — per-service backend health (card `f2e6c451`).** New
  `skchat.health` probes STT/TTS/LLM (via the same `VoiceConfig.from_env()`
  the voice engine reads) and the LiveKit SFU concurrently (~2s timeout each,
  never raises), plus reports skchat's own app-server liveness, so the
  Flutter app can show the operator WHY the assistant went quiet instead of
  sitting silent — built after the 2026-08-13 `.100` outage had no visible
  symptom in the app at all. `up`/`down`/`unknown` are never conflated: an
  unconfigured URL is always "unknown" (never "down"), a failed probe is
  never reported "up", and failure `detail` strings are built from the
  exception TYPE + host:port rather than `str(exc)` (which is frequently
  empty on an httpx connect timeout). Gated the same as `GET /api/v1/status`
  (`skchat.status` capability) since it leaks internal backend hostnames/ports.
  STT/TTS/LLM are each probed at their own dedicated `/health` path (derived
  from the configured base URL, never hardcoded); the response status is
  classified rather than treated as a blanket "up" — 2xx/401/403 is "up" (an
  auth challenge is proof the right service answered), a 5xx is "down" (it
  answered and is failing), any other 4xx is "unknown" (reached but
  unconfirmed). A `/health` 404 falls back to a bare reachability probe of the
  base URL, capped at "unknown" even on a 200 — reachability is not the same
  claim as a confirmed health check. The SFU has no known dedicated health
  path and is probed at its base URL under the same status classification.
- **Group threads carry per-member participants (unified conversation list).**
  `daemon_proxy` `/conversations` group threads now carry per-member
  participants with server-resolved `soul_fingerprint`, feeding the client's
  new aggregate group trust badge (see skchat-app `CHANGELOG.md`). Builds on
  the existing `fingerprint_for_identity` / `member_to_app` resolution below.
- **Per-member + per-participant capauth fingerprint (M1b trust badges).**
  `daemon_proxy.fingerprint_for_identity()` resolves a member/participant identity
  to its real capauth fingerprint from the peer store (Lumina special-cased).
  `member_to_app` emits it under both `soul_fingerprint` and the `fingerprint`
  alias for `GET /groups/{id}/members`; conf/Space/call participant tokens embed
  it in LiveKit participant metadata (`spaces/tokens.py` `_build_token` gains a
  `metadata` param) so the client can anchor a per-participant trust badge.
- **resilience-v1 folded into `main`** (tag `v0.14.105`): the operator auth gate
  (`dataplane_auth`, `operator_auth*`), Spaces work, and the resilience-v1
  hardening are now on the canonical branch, matching what is deployed.

### Security (crypto-relevant)
- **Trust-badge fingerprint is stamped ONLY from a cryptographically-proven
  identity.** An earlier draft stamped it on the unauthenticated
  `/conf/{room}/token` and `/spaces/{id}/join` join routes, where a caller could
  claim any keyed agent's identity and wear its badge (a trust spoof, caught by
  adversarial review). Now stamped only after `verify_signed` (`/join/sovereign`,
  Space/conf federation authd, conf `federated-token`); the unauthenticated and
  operator-gated-but-caller-chosen (`/livekit/token`) paths stamp nothing.
  Regression tests assert the public routes do NOT stamp.
- **`fingerprint_for_identity` is STRICT** (full identity/handle/fqid only, no
  bare short-name), closing a cross-realm collision where a remote
  `artisan@opB.skworld.io` would inherit the LOCAL `artisan`'s key.
- **Space moderation round-trips `soul_fingerprint`** (`StageState`), so a
  hand-raise / invite no longer clobbers a participant's trust-badge fingerprint.

## [0.14.0] - 2026-07-03

### Added

- **SKGlossa G2 — runtime rate adaptation** (2026-07-03). New
  `skchat.glossa_mesh.rate.RateController`: an adaptive tier selector with
  asymmetric hysteresis (degrade fast — one tier down per bad observation toward
  the robust L0 floor; upgrade slowly — a sustained good streak before stepping
  back up toward the ceiling), so a link can rate-adapt within the hard tier
  ceiling that handshake negotiation fixes. Pluggable quality signal via
  `observe(score)` or `observe_network(loss, latency_ms)`; `quality_from_network`
  maps loss/latency to a `[0,1]` score. The controller only ever *proposes* a
  tier — `level(ceiling)` clamps it into `[floor, ceiling]`, so it can never
  exceed what negotiation allows. Wired into `glossa_mesh.node` / `.session`.
- **SKGlossa L3 — token-stream codec** (2026-07-03). New
  `skchat.glossa_mesh.tokenstream` adds tier **L3**, a strictly-additive tier
  *above* the skcomms L0/L1/L2 ladder. Where L0-L2 encode a Message as one
  self-contained frame, L3 emits the Message as an ordered CBOR stream of small
  typed tokens (`INTENT · ARG* · REF* · TEXT* · END`) so a receiver can begin
  glossing before the whole frame arrives (streaming) and split the text slot
  across chunks. Round-trip invariant `decode_l3(encode_l3(m)) == m`. Re-exported
  via `glossa_mesh.codec_ext` alongside the L0-L2 constants; skcomms itself stays
  unmodified. Gated behind tier negotiation — a peer without L3 stays on the
  prior tier (never an undecodable frame).
- **Engine-backed LiveKit transport** (2026-07-03). New
  `skchat.transports.livekit` re-homes the out-of-tree lumina-call agent
  (Phase-3) onto the unified `skchat.voice_engine` brain. The VoiceEngine owns
  the brain (persona · memory · forced-routing · LLM · tools · STT/TTS); the
  transport owns the room/turn loop (per-participant energy VAD, barge-in, the
  addressing gate, and the multi-agent roundtable turn-cap), pushing PCM into a
  LiveKit `LocalAudioTrack`. The decision logic (`VADSegmenter`,
  `BargeInDetector`, `AddressingGate`) is factored into pure injectable-clock
  classes, unit-tested without a live room. `livekit` is a **soft dependency** —
  importing the module never requires the RTC SDK (only `run_agent` /
  `build_room_session` do), matching the `livekit_routes.py` policy.
- **SKCHAT_HOME-aware per-agent history store** (2026-07-03). `ChatHistory`'s
  JSONL + memory-store paths now resolve from `SKCHAT_HOME` (via `_skchat_home()`),
  defaulting to `~/.skchat` when unset. Two agent daemons/webuis on one box no
  longer co-mingle one message store — e.g. an `opus` daemon + webui@opus run with
  `SKCHAT_HOME=~/.skchat-opus` and keep opus's inbox fully separate from lumina's.
  Behaviour is unchanged for existing single-agent setups. `SKCHAT_ADVOCACY_DISABLED`
  also lets an external responder own replies without the built-in AdvocacyEngine
  double-answering.

### Notes

- **Crypto surface unchanged.** G2 (rate adaptation + L3 token-stream) is a
  codec/rate concern, not a crypto change: it alters framing/tier selection, not
  key exchange, signing, or cipher choice. No entry in `docs/crypto-architecture.md`
  is required for this release. The G2 tier remains gated behind the same
  handshake negotiation, so it introduces no new undecryptable-frame path. The
  per-agent store is a filesystem-isolation concern, likewise crypto-neutral.
