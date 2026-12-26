#!/usr/bin/env python3
"""Live end-to-end check against a running InferHub Antigravity proxy.

Sends a real (small, paid) InferHub request in Antigravity's exact payload shape:
  1. asks the model to call two tools in parallel
  2. replays functionCall + functionResponse both wrapped in role="model"
  3. expects a normal final text answer

Requires the proxy to be running and ~/.inferhub-proxy/ca.pem (or PROXY_CA).
Environment:
  PROXY_BASE        default https://ih-proxy.localhost.localdomain.in
  PROXY_CA          default ~/.inferhub-proxy/ca.pem
  PROXY_MODEL_PATH  default /v1beta/models/gemini-4-neon
"""
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE = os.environ.get("PROXY_BASE", "https://ih-proxy.localhost.localdomain.in").rstrip("/")
CA = os.environ.get("PROXY_CA", str(Path.home() / ".inferhub-proxy" / "ca.pem"))
MODEL_PATH = os.environ.get("PROXY_MODEL_PATH", "/v1beta/models/gemini-4-neon")
URL = BASE + MODEL_PATH + ":streamGenerateContent?alt=sse"


def stream_call(body):
    ctx = ssl.create_default_context(cafile=CA)
    req = urllib.request.Request(
        URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=180, context=ctx) as resp:
            raw = resp.read().decode()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode()[:800]}")
    chunks = []
    for line in raw.splitlines():
        if line.startswith("data: "):
            chunks.append(json.loads(line[6:]))
    return chunks


TOOLS = [{
    "functionDeclarations": [
        {
            "name": "echo",
            "description": "Echo a message back",
            "parametersJsonSchema": {
                "type": "object",
                "properties": {"msg": {"type": "string"}},
                "required": ["msg"],
            },
        },
        {
            "name": "echo2",
            "description": "Echo twice",
            "parametersJsonSchema": {
                "type": "object",
                "properties": {"msg": {"type": "string"}},
                "required": ["msg"],
            },
        },
    ]
}]
GEN_CONFIG = {"maxOutputTokens": 4096, "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"}}
PROMPT = (
    "Call the echo tool with msg 'halo' and the echo2 tool with msg 'dunia' in parallel "
    "in this single turn. Do not answer with plain text."
)


def main():
    print(f"Proxy: {URL}")
    chunks = stream_call({
        "contents": [{"role": "user", "parts": [{"text": PROMPT}]}],
        "tools": TOOLS,
        "generationConfig": GEN_CONFIG,
    })

    parts = []
    finish = None
    for chunk in chunks:
        cand = chunk["candidates"][0]
        if cand.get("finishReason"):
            finish = cand["finishReason"]
        parts.extend(cand.get("content", {}).get("parts", []))

    fc_parts = [p for p in parts if "functionCall" in p]
    print(f"Step 1 finish={finish} tool_calls={len(fc_parts)}")
    for p in fc_parts:
        print("  functionCall:", p["functionCall"], "| signature:", "yes" if p.get("thoughtSignature") else "no")
    assert finish == "STOP", f"unexpected finishReason: {finish}"
    assert fc_parts, "model did not call any tool"
    if len(fc_parts) < 2:
        print("WARNING: model chose only one parallel tool call (still valid for this check)")

    # Replay exactly like Antigravity: functionCall and functionResponse contents are both role="model".
    fr_parts = []
    for p in fc_parts:
        fc = p["functionCall"]
        fr_parts.append({
            "functionResponse": {
                "id": fc["id"],
                "name": fc["name"],
                "response": {"output": f"{fc['name']} result OK for {json.dumps(fc['args'])}"},
            }
        })
    chunks2 = stream_call({
        "contents": [
            {"role": "user", "parts": [{"text": PROMPT}]},
            {"role": "model", "parts": fc_parts},
            {"role": "model", "parts": fr_parts},
        ],
        "tools": TOOLS,
        "generationConfig": GEN_CONFIG,
    })

    text_out = ""
    finish2 = None
    for chunk in chunks2:
        cand = chunk["candidates"][0]
        if cand.get("finishReason"):
            finish2 = cand["finishReason"]
        for p in cand.get("content", {}).get("parts", []):
            if p.get("text") and not p.get("thought"):
                text_out += p["text"]
    print(f"Step 2 finish={finish2} text_len={len(text_out)}")
    print("Final text preview:", text_out[:300].replace("\n", " "))
    assert text_out.strip(), "no final text after functionResponse"
    assert "no response provided" not in text_out, "synthetic tool error leaked into the answer"
    print("E2E ANTIGRAVITY-SHAPE PASSED")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"FAILED: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
