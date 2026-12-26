# InferHub Antigravity Proxy

Run **Google Antigravity** on your own [InferHub](https://inferhub.dev) quota instead of Google's built-in quota.

A small local intercept proxy plus a reproducible patcher. No Antigravity fork, no modified releases — the patcher copies your own installed app, changes its API server hostname, re-signs the copy ad-hoc, and routes only Antigravity's Gemini traffic through InferHub (`ag/gemini-helium` by default).

> Unofficial, community-made project. Not affiliated with Google or InferHub. Use at your own risk; automating/redirecting a client may be against its terms of service.

## How it works

```text
Antigravity.app (patched copy)
  LS_API_SERVER_URL = https://ih-proxy.localhost.localdomain.in
        │  HTTPS :443 (via /etc/hosts → 127.0.0.1)
        ▼
Local TLS proxy  ~/.inferhub-proxy/proxy.py  (launchd: com.inferhub.gemini-intercept)
  • terminates TLS with a local root CA you trust
  • translates Gemini native API ⇄ OpenAI /chat/completions
  • tools, streaming, thinking effort, images, thought signatures
        │  HTTPS
        ▼
https://api.inferhub.dev/v1/chat/completions  (model: ag/gemini-helium)
```

What the patcher changes in the copied app (byte-for-byte same length, so no offsets or archive repacking):

| File in `Antigravity.app` | Change |
| --- | --- |
| `Contents/Resources/app.asar` → `dist/lsDefaults.js` | `LS_API_SERVER_URL` becomes `https://ih-proxy.localhost.localdomain.in`; the file's SHA-256 integrity entries in the asar header are updated |
| `Contents/Resources/bin/language_server` | 22 occurrences of `generativelanguage.googleapis.com` → `ih-proxy.localhost.localdomain.in` |

The copy is ad-hoc signed (`language_server` first, then the whole app). Your original app is kept at `~/antigravity_original.app` for reverting.

## Requirements

- macOS (tested with Antigravity **2.43.1**)
- Stock Antigravity installed at `/Applications/Antigravity.app` (launch it once before installing)
- `python3` (Xcode Command Line Tools: `xcode-select --install`), `openssl`, `curl`
- An InferHub API key (BYOK)
- Quit Antigravity before running the installer

## Quick start

```bash
git clone https://github.com/alkhrzmy/inferhub-antigravity-proxy.git
cd inferhub-antigravity-proxy

# Quit Antigravity first. Prompts for sudo and your InferHub API key.
bash scripts/install.sh
```

The installer:

1. stores your key in `~/.inferhub-proxy/key.txt` (`chmod 600`, never printed)
2. creates a local root CA + TLS certificate for `ih-proxy.localhost.localdomain.in` (leaf cert valid 825 days, the macOS maximum)
3. trusts the root CA in the System keychain
4. adds `127.0.0.1 ih-proxy.localhost.localdomain.in` to `/etc/hosts`
5. installs and starts the LaunchAgent (`~/Library/LaunchAgents/com.inferhub.gemini-intercept.plist`), proxy listening on `127.0.0.1:443`
6. backs up stock Antigravity to `~/antigravity_original.app`, builds + signs a patched copy in `~/antigravity_patched/Antigravity.app`, and installs it to `/Applications/Antigravity.app`

Then:

1. Open **Antigravity**.
2. Go to **Settings → Models**, enable **"Using your Gemini API key"** (BYOK), and paste the **same** InferHub key.
3. Start a chat. Watch requests arrive:

   ```bash
   tail -f ~/.inferhub-proxy/proxy.err.log
   ```

### Verify

```bash
# Offline unit tests (no network, no key)
python3 -m unittest discover -s tests -v

# Live end-to-end check through the running proxy
# (sends two small real requests to InferHub; costs a few tokens)
python3 tests/e2e_live.py
```

Expected live output ends with `E2E ANTIGRAVITY-SHAPE PASSED`.

### Use a different InferHub model

The default model is `ag/gemini-helium`. To change it, re-run the installer with an override (or edit `INFERHUB_MODEL` in the plist and restart the agent):

```bash
INFERHUB_MODEL=ag/gemini-helium bash scripts/install.sh
```

### Update the proxy after pulling changes

```bash
cp proxy/proxy.py ~/.inferhub-proxy/proxy.py
launchctl kickstart -k "gui/$(id -u)/com.inferhub.gemini-intercept"
```

## Revert to stock Antigravity (free 5-hour quota mode)

```bash
bash scripts/revert.sh          # keeps ~/.inferhub-proxy and the stock backup
bash scripts/revert.sh --purge  # also deletes the saved API key, certs, patched app, backup
```

Quit Antigravity first. The script:

1. stops and removes the `com.inferhub.gemini-intercept` LaunchAgent
2. restores the untouched stock app from `~/antigravity_original.app` to `/Applications/Antigravity.app`
3. removes `ih-proxy.localhost.localdomain.in` mappings from `/etc/hosts` (also cleans old `generativelanguage.googleapis.com → 127.0.0.1/::1` entries if present)
4. removes **InferHub Intercept Root CA** from the System/login keychains

Then open Antigravity, sign in with your **Google account** (not an API key), and switch the model setting back from BYOK to the Google account option. That is the stock app talking to Google again with the normal 5-hour refresh quota.

If the script cannot finish (for example `/Applications` writes are blocked by macOS privacy settings), the manual fallback is:

```bash
launchctl bootout "gui/$(id -u)/com.inferhub.gemini-intercept" 2>/dev/null || true
rm -f ~/Library/LaunchAgents/com.inferhub.gemini-intercept.plist
osascript -e 'tell application "Antigravity" to quit' 2>/dev/null || true

sudo rm -rf /Applications/Antigravity.app
sudo ditto ~/antigravity_original.app /Applications/Antigravity.app
sudo xattr -cr /Applications/Antigravity.app
```

…then remove the localhost lines from `/etc/hosts`, delete the `InferHub Intercept Root CA` certificate from Keychain Access (System keychain), and optionally delete `~/.inferhub-proxy`, `~/antigravity_patched`, `~/antigravity_original.app`. If `~/antigravity_original.app` is missing, reinstall the official Antigravity app from Google.

## Antigravity updates

An Antigravity update replaces `/Applications/Antigravity.app` with a fresh, stock, Google-signed app. Until you re-run the installer, requests go back to Google (and your BYOK setup does not apply). To re-patch the new version:

```bash
bash scripts/install.sh
```

The installer refreshes `~/antigravity_original.app` from the new stock app and rebuilds `~/antigravity_patched/Antigravity.app`.

## Troubleshooting

| Symptom | Check / fix |
| --- | --- |
| Antigravity shows **"Model produced invalid output"** or errors repeatedly | Look at `~/.inferhub-proxy/proxy.err.log` for `UPSTREAM ERROR`. Usually a bad/expired InferHub key, no credit, or a model your key cannot use. The proxy returns upstream error details in the 502 body. |
| Tools return `{"error": "no response provided"}` or model ignores tool results | You are running an old `proxy.py`. Antigravity wraps **both** `functionCall` and `functionResponse` in `role: "model"` contents; the current converter dispatches on part type. Update with the "Update the proxy" steps above and start a **new chat** (old chats may still contain the poisoned tool results from the old proxy). |
| TLS / certificate errors in the app | `security verify-cert -c ~/.inferhub-proxy/server.pem -p ssl -s ih-proxy.localhost.localdomain.in` should succeed. If not, re-run the CA trust step from `install.sh` or `bash scripts/install.sh` again. |
| Installer says **port 443 is already in use** | Run `lsof -nP -iTCP:443 -sTCP:LISTEN` to see the process. Stop only the old proxy — never blind-kill a port (on macOS, `lsof -ti :443` without `-nP` can return unrelated PIDs). |
| Installer cannot write `/Applications` | macOS App Management/privacy restriction. Run `install.sh` from Terminal (grant Full Disk Access if asked), or do the final swap manually: `sudo rm -rf /Applications/Antigravity.app`, `sudo ditto ~/antigravity_patched/Antigravity.app /Applications/Antigravity.app`, `sudo xattr -cr /Applications/Antigravity.app`. |
| No requests in the proxy log, app still answers normally | Patch or hosts entry is missing. Check `grep ih-proxy /etc/hosts`, confirm the installed app has `ih-proxy` (re-run `bash scripts/install.sh`), and confirm the LaunchAgent is running: `launchctl print "gui/$(id -u)/com.inferhub.gemini-intercept" | grep -E "state|pid"`. |
| Can't log in to Antigravity after reverting | Make sure the stock app was restored (reinstall from Google if needed), localhost hosts lines are gone, and you are signing in with Google rather than the BYOK key field. |

### Useful commands

```bash
# Proxy service status
launchctl print "gui/$(id -u)/com.inferhub.gemini-intercept" | grep -E "state|pid|path"

# Restart proxy
launchctl kickstart -k "gui/$(id -u)/com.inferhub.gemini-intercept"

# Logs
tail -f ~/.inferhub-proxy/proxy.err.log

# Who owns port 443 (always include -nP)
lsof -nP -iTCP:443 -sTCP:LISTEN
```

## Files

```text
proxy/proxy.py                                      local TLS intercept proxy + Gemini ⇄ OpenAI converter
scripts/install.sh                                  one-shot installer (certs, hosts, launchd, patch, swap)
scripts/revert.sh                                   restore stock Antigravity / free quota mode
scripts/patch_app.py                                app.asar + language_server patcher, integrity hash update, ad-hoc signing
scripts/make_certs.sh                               local root CA + 825-day server certificate
scripts/com.inferhub.gemini-intercept.plist.template  LaunchAgent template
tests/test_proxy.py                                 offline converter unit tests
tests/e2e_live.py                                   live two-request E2E check (uses a few InferHub tokens)
AGENTS.md                                           instructions for AI coding agents working in this repo
```

## How the converter handles Antigravity

- **Antigravity's non-standard tool replay:** in `contents`, `functionCall` parts and their `functionResponse` parts both appear in contents with `role: "model"` (often as separate contents), instead of `functionResponse` being in a `user` content. `gemini_to_openai()` dispatches on part type, not content role, and matches responses to calls by `id` (falling back to tool name, then order). A dangling-call safety net exists, but real Antigravity payloads should never trigger it.
- **Parallel tool calls:** Antigravity attaches `thoughtSignature` only to the first of several parallel `functionCall` parts. Signatures are relayed as InferHub `reasoning_details` entries with `type: "function_call_signature"` and restored onto the matching Gemini part on the response.
- **Tool declarations:** all `functionDeclarations` are forwarded, preferring `parametersJsonSchema` over `parameters`; schema keys are normalized (`type` lowercased, `nullable`/`propertyOrdering` removed).
- **Generation config:** `thinkingConfig.thinkingLevel` → `reasoning_effort` (budget fallback: ≥16384 → high, ≥4096 → medium, else low), `toolConfig.functionCallingConfig.mode` → `tool_choice`, `inlineData` images → OpenAI `image_url` data URIs.
- **Streaming:** InferHub streams `tool_calls` fragments by index; the converter accumulates them and emits a single Gemini `functionCall` chunk followed by `finishReason: STOP`. Thought parts (`thought: true`) are skipped when replaying history.

## Security notes

- The proxy creates a local root CA trusted by your macOS System keychain. Its private key lives in `~/.inferhub-proxy/ca.key` (directory mode `700`, files mode `600`). Anyone who obtains that key can sign certificates your Mac trusts — protect it, and run `bash scripts/revert.sh` when you no longer need the setup.
- The proxy listens on **127.0.0.1:443 only** (loopback).
- Your InferHub API key is stored in plain text in `~/.inferhub-proxy/key.txt` (mode `600`) because the LaunchAgent needs to read it at boot. `bash scripts/revert.sh --purge` deletes it. Never commit `key.txt`, `*.pem`, `*.key`, or captured request bodies; `.gitignore` covers the usual names.
- The proxy uses your InferHub key for requests regardless of the API key Antigravity sends, so keep `key.txt` and the key pasted into Antigravity's BYOK setting the same.

## Limitations

- macOS only. The patcher expects the current Antigravity bundle layout (`dist/lsDefaults.js` in `app.asar` + `language_server` with 22 hostname occurrences); new major app versions may change this and cause the patcher to fail loudly rather than corrupt the app.
- Only `generateContent` / `streamGenerateContent` are translated (that is what Antigravity uses). Images are supported; audio/video inline data are not.
- Tested with InferHub model `ag/gemini-helium`. Other OpenAI-compatible models may work via `INFERHUB_MODEL` if they support tool calls and reasoning signatures, but are untested.

## License

MIT — see [LICENSE](LICENSE).
