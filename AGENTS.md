# AGENTS.md — instructions for AI coding agents

This repo routes **Google Antigravity** on macOS through **InferHub** (or another OpenAI-compatible endpoint) using a patched copy of the user's own Antigravity.app plus a local TLS intercept proxy. Read this before acting. It is the shortest reliable path to installing, updating, verifying, or reverting.

## Hard rules

1. **Never print, log, commit, or paste secrets.** That includes `~/.inferhub-proxy/key.txt`, any `sk-...` key, `~/.inferhub-proxy/{ca,server}.key`, and captured request bodies (`last_request.json`, `antigravity_sample.json`) which contain private chat data. Ask the user to type the key in their own terminal or set `INFERHUB_API_KEY` in the environment.
2. **Never blind-kill port 443.** `lsof -ti :443` (without `-nP` and filtering) can return unrelated macOS processes. Use only:
   ```bash
   lsof -nP -iTCP:443 -sTCP:LISTEN
   ```
   and stop only an old `proxy.py` / the `com.inferhub.gemini-intercept` LaunchAgent. Prefer `launchctl bootout "gui/$(id -u)/com.inferhub.gemini-intercept"` over `kill`.
3. **Do not touch `/Applications` without a stock backup.** `scripts/install.sh` and `scripts/revert.sh` handle backup/restore. If macOS privacy controls (TCC/App Management) block the agent from writing `/Applications`, do **not** work around it by disabling protections — tell the user the exact `sudo` commands or ask them to run `install.sh` / `revert.sh` from Terminal.
4. **Never run `scripts/revert.sh` unless the user asks to go back to stock.** The live setup may be in use. Reverting restores stock Antigravity (free 5-hour Google quota mode).
5. **Verify before claiming success.** Run `python3 -m unittest discover -s tests -v` after changing the converter, and use the checks below after install/update/revert.

## What the system does

- Patches a **copy** of `/Applications/Antigravity.app`:
  - `Contents/Resources/app.asar` (`dist/lsDefaults.js`): `LS_API_SERVER_URL` → `https://ih-proxy.localhost.localdomain.in` (same 33-byte length, asar header SHA-256 integrity updated)
  - `Contents/Resources/bin/language_server`: all 22 occurrences of `generativelanguage.googleapis.com` → `ih-proxy.localhost.localdomain.in`
  - ad-hoc re-sign (`codesign --force --sign -` on `language_server`, then `--deep` on the app)
  - stock original saved at `~/antigravity_original.app`; patched copy at `~/antigravity_patched/Antigravity.app`
- `/etc/hosts`: `127.0.0.1 ih-proxy.localhost.localdomain.in`
- Local CA trusted in `/Library/Keychains/System.keychain` (CN `InferHub Intercept Root CA`); leaf cert SAN includes the proxy host + `generativelanguage.googleapis.com`, valid 825 days (macOS max).
- LaunchAgent `com.inferhub.gemini-intercept` (`~/Library/LaunchAgents/com.inferhub.gemini-intercept.plist`) runs `/usr/bin/python3 ~/.inferhub-proxy/proxy.py` on **127.0.0.1:443**.
- `proxy/proxy.py` converts Gemini native API requests (Antigravity) ⇄ OpenAI chat completions (InferHub default `https://api.inferhub.dev/v1/chat/completions`, model `ag/gemini-helium`). Key read from `~/.inferhub-proxy/key.txt`.

## Recipes

### 1. Install / route Antigravity through InferHub

Preconditions: macOS, stock Antigravity in `/Applications/Antigravity.app` (launch once), Python 3, InferHub key, Antigravity **quit**.

```bash
bash scripts/install.sh
# non-interactive key alternative (do not put real keys in logs/chat):
# INFERHUB_API_KEY=... bash scripts/install.sh
```

The user runs this in their own terminal because it needs `sudo` for the System keychain, `/etc/hosts`, LaunchAgent/port 443 checks, and swapping `/Applications/Antigravity.app`. Optional env overrides: `INFERHUB_MODEL`, `INFERHUB_URL`, `PROXY_DIR`, `SOURCE_APP`, `APP_PATH`, `BACKUP_APP`, `PATCHED_APP`, `NO_APP=1`, `SKIP_APP_SWAP=1`.

After install, tell the user to:
1. Open Antigravity → **Settings → Models** → enable **"Using your Gemini API key"** (BYOK) and paste the same InferHub key.
2. Start a chat and check `tail -f ~/.inferhub-proxy/proxy.err.log`.

Verify:

```bash
# Offline tests — expect 10 tests OK
python3 -m unittest discover -s tests -v

# Local TLS + proxy health (no API tokens)
curl -sS --noproxy '*' --cacert ~/.inferhub-proxy/ca.pem \
  --resolve ih-proxy.localhost.localdomain.in:443:127.0.0.1 \
  -o /dev/null -w '%{http_code}\n' https://ih-proxy.localhost.localdomain.in/   # expect 200

# Live E2E (uses 2 small paid InferHub requests; uses the real key in key.txt)
python3 tests/e2e_live.py   # expect: E2E ANTIGRAVITY-SHAPE PASSED
```

### 2. Update the running proxy after code changes

```bash
cp proxy/proxy.py ~/.inferhub-proxy/proxy.py
launchctl kickstart -k "gui/$(id -u)/com.inferhub.gemini-intercept"
# verify no startup errors:
tail -20 ~/.inferhub-proxy/proxy.err.log
```

If a chat was poisoned by an earlier converter version (tool results like `{"error": "no response provided"}` in its history), the user should start a **new chat**; history replay is fixed for new requests but old bad tool outputs remain in that chat's context.

### 3. Revert to stock Antigravity (free 5-hour Google quota)

Only when the user asks to go back:

```bash
bash scripts/revert.sh            # restore stock app + clean hosts/keychain, keep files
bash scripts/revert.sh --purge    # also delete ~/.inferhub-proxy, patched app, backup, key
```

What it does: boots out the LaunchAgent and removes the plist; restores `/Applications/Antigravity.app` from `~/antigravity_original.app`; removes `ih-proxy.localhost.localdomain.in` + localhost `generativelanguage.googleapis.com` lines from `/etc/hosts`; deletes `InferHub Intercept Root CA` from System/login keychains (by certificate hash, with `-t` fallback); `--purge` deletes proxy dir, patched copy, and backup.

After revert: user opens stock Antigravity, signs in with their **Google account** (not API key), and switches the model setting back from BYOK to Google account. That uses the normal free 5-hour refresh quota. If `~/antigravity_original.app` is missing, the script warns and the user must reinstall official Antigravity.

### 4. Re-patch after an Antigravity update

Antigravity updates overwrite `/Applications/Antigravity.app` with a stock build. Re-run `bash scripts/install.sh`; `patch_app.py` detects the stock source, refreshes `~/antigravity_original.app`, rebuilds and re-signs `~/antigravity_patched/Antigravity.app`, and swaps it in. If the new version no longer contains the expected hostname strings, `patch_app.py` fails with a clear error — do not force offsets.

### 5. Change model / provider

```bash
INFERHUB_MODEL=ag/gemini-helium bash scripts/install.sh
```

`INFERHUB_URL` can point at another OpenAI-compatible `/chat/completions` endpoint (must accept OpenAI tools + `reasoning_effort` and return `reasoning_details` signatures for tool calls). `INFERHUB_KEY_FILE` can point elsewhere (default `$PROXY_DIR/key.txt`).

## Converter facts (do not regress these)

The live setup uses `ag/gemini-helium` via InferHub and was validated against a real 677 KB Antigravity request (71 contents, 21 tool declarations, 32 tool calls/responses). Key behaviors encoded in `tests/test_proxy.py`:

- **Antigravity puts both `functionCall` and `functionResponse` parts inside contents with `role: "model"`** (separate contents), not `functionResponse` in a `user` content. `gemini_to_openai()` must dispatch on **part type**, not content role. Ignoring model-role `functionResponse` parts caused every tool result to be dropped and replaced by synthetic `{"error": "no response provided"}` tool messages, leading to upstream 500s and "Model produced invalid output" in the app. The synthetic fallback in `flush_pending()` is only a safety net for genuinely dangling calls.
- `functionResponse.response` is usually `{"output": "<string>"}`; forward it as the OpenAI tool message JSON, matched by `id` (`call_...`) with name fallback.
- Parallel calls: Antigravity puts `thoughtSignature` only on the **first** `functionCall` part. Relay signatures as OpenAI `reasoning_details`: `{"id", "name", "thoughtSignature", "type": "function_call_signature"}`. On responses (streaming or not), the signature is restored onto the matching `functionCall` part. InferHub accepts omitted signatures on replay, but preserve them.
- Tool declarations: forward all `functionDeclarations`; prefer `parametersJsonSchema` over `parameters`; lowercase schema `type` values, strip `nullable` and `propertyOrdering` recursively.
- `thinkingConfig.thinkingLevel` → `reasoning_effort` (lowercased); budget fallback: ≥16384 high, ≥4096 medium, else low.
- `toolConfig.functionCallingConfig.mode`: `NONE`→`none`, `AUTO`→`auto`, `ANY`→`required`; single `allowedFunctionNames` → named function choice.
- Streaming (`StreamConverter`): InferHub sends `tool_calls` fragments by index, then a `reasoning_details` chunk with signature, then `finish_reason: "tool_calls"`, then a usage chunk with `choices: []`, then `[DONE]`. Accumulate fragments; emit a single Gemini chunk with all `functionCall` parts (id + signature) followed by a `finishReason: STOP` chunk. Map `length`→`MAX_TOKENS`, `content_filter`→`SAFETY`. Ignore `choices: []` chunks.
- Images: Gemini `inlineData` (image/*) → OpenAI `image_url` data URI. Skip `thought: true` text parts when replaying history.
- Real Antigravity request top-level keys: `contents`, `generationConfig`, `sessionId`, `systemInstruction`, `tools` (no `toolConfig`). `maxOutputTokens` can be 65536; `thinkingConfig` has `includeThoughts` + `thinkingLevel`.

## Patching facts

- Target app: Antigravity **2.43.1** on macOS. Old hostname `generativelanguage.googleapis.com` = 33 bytes; new hostname `ih-proxy.localhost.localdomain.in` = 33 bytes. Same-length replacement only.
- `app.asar` format: 16-byte pickle header, JSON header starts at offset 16, data starts at `16 + round_up(json_len, 4)`. Every non-unpacked file has an `integrity` object with SHA-256 `hash` and `blocks`; the patcher replaces the old hash string in the JSON header (same length) so the archive stays byte-length identical and readable by `@electron/asar`.
- `language_server` has 22 occurrences of the old hostname; no length change.
- Cert leaf validity must be ≤ 825 days on macOS; root CA is 3650 days. SAN: `ih-proxy.localhost.localdomain.in`, `*.ih-proxy.localhost.localdomain.in`, `generativelanguage.googleapis.com`, `*.generativelanguage.googleapis.com`.
- Ad-hoc signing order: `codesign --force --sign - <app>/Contents/Resources/bin/language_server`, then `codesign --force --deep --sign - <app>`, then verify.
- `app.asar.unpacked` is copied by `ditto` untouched; no integrity edits needed there.

## Environment reference (typical macOS install)

| Path | Purpose |
| --- | --- |
| `/Applications/Antigravity.app` | installed app (patched when proxy active) |
| `~/antigravity_original.app` | untouched stock backup |
| `~/antigravity_patched/Antigravity.app` | patched, ad-hoc-signed build |
| `~/.inferhub-proxy/proxy.py` | installed proxy code |
| `~/.inferhub-proxy/key.txt` | InferHub API key (mode 600) — **secret** |
| `~/.inferhub-proxy/{ca,server}.pem`, `{ca,server}.key` | local TLS assets — **private keys secret** |
| `~/.inferhub-proxy/proxy.err.log` | proxy logs (includes `UPSTREAM ERROR <code>: <body>`) |
| `~/.inferhub-proxy/proxy.log` | launchd stdout |
| `~/Library/LaunchAgents/com.inferhub.gemini-intercept.plist` | LaunchAgent |
| `/etc/hosts` | `127.0.0.1 ih-proxy.localhost.localdomain.in` |
| `/Library/Keychains/System.keychain` | trusted `InferHub Intercept Root CA` |

## Debugging checklist

1. **App error / "Model produced invalid output"**: `tail -50 ~/.inferhub-proxy/proxy.err.log`. `UPSTREAM ERROR <code>: ...` is the real InferHub rejection (bad key, quota, unsupported model, invalid message sequence). The proxy also returns it in the HTTP 502 body.
2. **No requests reach proxy**: `grep ih-proxy /etc/hosts`; ensure installed app is patched (check strings count for `ih-proxy.localhost.localdomain.in` in `Contents/Resources/app.asar` and `Contents/Resources/bin/language_server`); confirm LaunchAgent running and proxy listening on `127.0.0.1:443`.
3. **Tools broken**: run `python3 -m unittest discover -s tests -v`; if tests pass, confirm `~/.inferhub-proxy/proxy.py` matches repo (diff) and restart agent. Start a new chat if the old session has synthetic tool-error history.
4. **TLS failures**: `security verify-cert -c ~/.inferhub-proxy/server.pem -p ssl -s ih-proxy.localhost.localdomain.in` must exit 0; if not, re-run `bash scripts/install.sh` or trust `ca.pem` in System keychain.
5. **Port conflict**: `lsof -nP -iTCP:443 -sTCP:LISTEN`. Only stop the old proxy process belonging to this setup; never kill unrelated PIDs.
6. **Leaked secret**: revoke/rotate the key at InferHub, replace `~/.inferhub-proxy/key.txt` (mode 600) and the key in Antigravity settings; if `ca.key` leaked, run `bash scripts/revert.sh` then reinstall to generate a new CA.
