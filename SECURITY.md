# Security Policy

## Reporting a vulnerability

**Do not open a public issue for a security problem.**

Report privately via GitHub's **Security → Report a vulnerability** tab on this
repository (Security → Advisories → Report a vulnerability). If that is unavailable,
contact the maintainer directly.

Please include: what you found, how to reproduce it, and the impact you believe it has.
You will get an acknowledgement. Do not include real credentials in the report — describe
them by variable name only.

---

## Live trading is not enabled

This project is a **market-data research system**. It captures ticks and writes them to
local storage.

**It cannot place an order.** The Kotak client is wrapped in a `MarketDataOnly` allowlist
proxy that refuses every order-execution verb, the live execution adapter's
`can_place_orders` is `False`, and a static test asserts no engine module can reach an
order path.

If you ever see this repository placing a live order, **treat it as a critical
vulnerability** and report it immediately.

---

## Credential handling

### The rules

1. **Never commit a credential.** Not in source, not in tests, not in a config file, not
   in a commit message, not in a PR description or chat.
2. **Credentials are read from the local environment at run time.** They are never read
   from a file inside the repository.
3. **Keep the credential file outside the repository**, mode `600`:
   ```bash
   umask 077
   mkdir -p ~/.config
   printf 'KOTAK_CONSUMER_KEY=...\nKOTAK_MOBILE=...\nKOTAK_UCC=...\n' \
     > ~/.config/tradepulse.env
   chmod 600 ~/.config/tradepulse.env
   ```
4. **`.env.example` contains variable names with empty values, and nothing else.** Never
   fill in its values.
5. **TOTP and MPIN are prompted interactively.** They are deliberately not read from the
   environment or a file, so they never land in a file, a log, or shell history.

### What is ignored, and why

`.gitignore` blocks `.env`, `.env.*`, `*.env`, `tradepulse.env`, `logs/`, `*.log`,
`nohup.out`, `data/`, `*.db`, and all caches. These are a second line of defence, not the
primary control — the primary control is that credentials live outside the repository.

Before committing, confirm what is staged:

```bash
git status --porcelain
git diff --cached --name-only
```

---

## Logs must never contain authentication material

**This is a known hazard in the Kotak SDK, and the project mitigates it two ways.**

The SDK's REST layer logs the **full HTTP request body** on every response with status
`>= 400`, with **no redaction**. On a failed login that body contains the mobile number,
UCC and TOTP verbatim. It attaches a rotating file handler at
`logs/neo-api-client.log` at **import time**, before any application code runs.

| Control | Where |
|---|---|
| The recorder sets `NEO_LOG_FILE_ENABLED=false` before the SDK is imported, so the file handler is never attached | `configure_sdk_logging()` in `recorder/feed_kotak.py` |
| `logs/` and `*.log` are gitignored | `.gitignore` |
| Tests prove no log file is created by normal recorder initialisation, and prove a deliberate `NEO_LOG_FILE_ENABLED=true` is still respected | `tests/unit/test_recorder_sdk_logging.py` |

Because the mitigation is a deliberate opt-out rather than a hard override, an operator
who exports `NEO_LOG_FILE_ENABLED=true` re-enables the file log. **Do not set it** when
capturing against a live account.

**If you find a `logs/neo-api-client.log`, or any log containing a consumer key, mobile
number, UCC, TOTP, MPIN, token, `sid`, or `Authorization` header: delete it immediately
and treat the credential as exposed.**

---

## If a credential is exposed

1. **Delete the file** and remove it from the working tree.
2. **Check whether it was committed.** `git log --all --oneline -- <path>`. If the
   repository has never been pushed, rewriting history is the correct fix — get the
   maintainer to do it rather than improvising.
3. **Rotate the credential at the broker.** For a Kotak Default Application API key this
   means regenerating the key in the dashboard. Assume anything committed is compromised:
   history rewrite is not a substitute for rotation.
4. **Report it** as described above.

Do not attempt to clean history or force-push without explicit approval.

---

## Synthetic values in tests

Tests contain placeholder credentials so they can run offline. They are deliberately
obviously fake — named placeholders like `synthetic-consumer-key`, and repeating-digit
numbers that are not valid Indian mobile numbers.

**Never replace a placeholder with a real value to make a test pass or reproduce a live
issue.** Add a dedicated synthetic fixture instead.

---

## Scope

This document covers credential handling, log hygiene, and the reporting path. For
development workflow and change policy, see [CONTRIBUTING.md](CONTRIBUTING.md).