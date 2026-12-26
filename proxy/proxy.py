#!/usr/bin/env python3
"""InferHub intercept proxy for Antigravity.

Antigravity is patched to talk HTTPS to ih-proxy.localhost.localdomain.in:443
(instead of generativelanguage.googleapis.com). This local proxy terminates TLS,
translates Gemini generateContent / streamGenerateContent requests into InferHub's
OpenAI-compatible /v1/chat/completions API, and translates the response back.

Configuration (environment variables):
  PROXY_DIR          config dir (default: ~/.inferhub-proxy)
  INFERHUB_URL       upstream chat completions URL
  INFERHUB_MODEL     upstream model id (default: ag/gemini-helium)
  INFERHUB_KEY_FILE  file containing the InferHub API key
  PROXY_CERT         TLS certificate path (default: $PROXY_DIR/server.pem)
  PROXY_KEY          TLS private key path (default: $PROXY_DIR/server.key)
  PROXY_HOST         bind address (default: 127.0.0.1, loopback only)
  PROXY_PORT         listen port (default: 443)
"""
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("PROXY_DIR", str(Path.home() / ".inferhub-proxy")))
INFERHUB_URL = os.environ.get("INFERHUB_URL", "https://api.inferhub.dev/v1/chat/completions")
INFERHUB_MODEL = os.environ.get("INFERHUB_MODEL", "ag/gemini-helium")
INFERHUB_KEY_FILE = Path(os.environ.get("INFERHUB_KEY_FILE", str(CONFIG_DIR / "key.txt")))
INFERHUB_KEY = (
    INFERHUB_KEY_FILE.read_text(encoding="utf-8").strip()
    if INFERHUB_KEY_FILE.is_file()
    else ""
)

CERT = os.environ.get("PROXY_CERT", str(CONFIG_DIR / "server.pem"))
KEYFILE = os.environ.get("PROXY_KEY", str(CONFIG_DIR / "server.key"))
PROXY_HOST = os.environ.get("PROXY_HOST", "127.0.0.1")
PORT = int(os.environ.get("PROXY_PORT", "443"))


FINISH_MAP = {
    "stop": "STOP",
    "length": "MAX_TOKENS",
    "tool_calls": "STOP",
    "function_call": "STOP",
    "content_filter": "SAFETY",
}


def _norm_schema(s):
    """Normalize Gemini OpenAPI-style schema to plain JSON Schema for OpenAI."""
    if not isinstance(s, dict):
        return s
    out = {}
    for k, v in s.items():
        if k in ("nullable", "propertyOrdering"):
            continue
        if k == "type":
            if isinstance(v, str):
                out[k] = v.lower()
            elif isinstance(v, list):
                out[k] = [x.lower() if isinstance(x, str) else x for x in v]
            else:
                out[k] = v
        elif k == "properties" and isinstance(v, dict):
            out[k] = {pk: _norm_schema(pv) for pk, pv in v.items()}
        elif k in ("items", "additionalProperties"):
            out[k] = _norm_schema(v) if isinstance(v, dict) else v
        elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            out[k] = [_norm_schema(x) for x in v]
        else:
            out[k] = v
    return out


def _decl_to_tool(decl):
    if not isinstance(decl, dict) or not decl.get("name"):
        return None
    params = decl.get("parametersJsonSchema")
    if params is None:
        params = decl.get("parameters")
    if params is None:
        params = {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": decl["name"],
            "description": decl.get("description", ""),
            "parameters": _norm_schema(params),
        },
    }


def _tool_choice(tool_cfg):
    if not isinstance(tool_cfg, dict):
        return None
    fcc = tool_cfg.get("functionCallingConfig") or tool_cfg.get("function_calling_config") or {}
    mode = str(fcc.get("mode") or "").upper()
    allowed = fcc.get("allowedFunctionNames") or fcc.get("allowed_function_names") or []
    if mode == "NONE":
        return "none"
    if allowed and len(allowed) == 1 and mode in ("ANY", "AUTO"):
        return {"type": "function", "function": {"name": allowed[0]}}
    if mode == "ANY":
        return "required"
    if mode == "AUTO":
        return "auto"
    return None


def _args_from_str(s):
    if isinstance(s, dict):
        return s
    try:
        v = json.loads(s or "{}")
        return v if isinstance(v, dict) else {"value": v}
    except Exception:
        return {"_raw": s}


def _tool_call_to_part(tc, signature=None):
    fn = tc.get("function") or {}
    fc = {"name": fn.get("name", ""), "args": _args_from_str(fn.get("arguments"))}
    if tc.get("id"):
        fc["id"] = tc["id"]
    part = {"functionCall": fc}
    if signature:
        part["thoughtSignature"] = signature
    return part


def _usage_metadata(usage):
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens", 0) or 0
    completion = usage.get("completion_tokens", 0) or 0
    total = usage.get("total_tokens", prompt + completion) or (prompt + completion)
    details = usage.get("completion_tokens_details") or {}
    thoughts = details.get("reasoning_tokens", 0) or 0
    meta = {
        "promptTokenCount": prompt,
        "candidatesTokenCount": max(completion - thoughts, 0),
        "totalTokenCount": total,
    }
    if thoughts:
        meta["thoughtsTokenCount"] = thoughts
    return meta


def gemini_to_openai(body):
    """Convert a Gemini generateContent request body to an OpenAI chat request body."""
    messages = []
    pending = []  # [[call_id, name], ...] functionCalls awaiting functionResponse
    fc_counter = 0

    def flush_pending():
        # OpenAI requires every assistant tool_call to be followed by a tool message.
        while pending:
            cid, _ = pending.pop(0)
            messages.append({
                "role": "tool",
                "tool_call_id": cid,
                "content": json.dumps({"error": "no response provided"}),
            })

    si = (body.get("systemInstruction") or {}).get("parts", [])
    if si:
        sys_text = "".join(p.get("text", "") for p in si if p.get("text"))
        if sys_text:
            messages.append({"role": "system", "content": sys_text})

    for c in body.get("contents", []) or []:
        role = c.get("role", "user")
        parts = c.get("parts", []) or []
        # Antigravity puts functionResponse parts inside role="model" contents too,
        # so dispatch on part type, not on content role.
        has_fr = any(isinstance(p, dict) and p.get("functionResponse") is not None for p in parts)
        if pending and not has_fr:
            flush_pending()

        a_texts = []
        a_calls = []
        a_sigs = []
        tool_msgs = []
        u_texts = []
        u_media = []

        def flush_assistant():
            nonlocal a_texts, a_calls, a_sigs
            if not a_calls and not a_texts:
                return
            if a_calls:
                msg = {
                    "role": "assistant",
                    "content": "\n".join(a_texts) if a_texts else None,
                    "tool_calls": a_calls,
                }
                if a_sigs:
                    msg["reasoning_details"] = a_sigs
                messages.append(msg)
            else:
                messages.append({"role": "assistant", "content": "\n".join(a_texts)})
            a_texts, a_calls, a_sigs = [], [], []

        for p in parts:
            if not isinstance(p, dict) or p.get("thought") is True:
                continue
            fc = p.get("functionCall")
            if fc is not None:
                fc_counter += 1
                cid = fc.get("id") or f"call_{fc_counter}"
                pending.append([cid, fc.get("name", "")])
                a_calls.append({
                    "id": cid,
                    "type": "function",
                    "function": {
                        "name": fc.get("name", ""),
                        "arguments": json.dumps(fc.get("args", {}), ensure_ascii=False),
                    },
                })
                sig = p.get("thoughtSignature") or (
                    fc.get("thoughtSignature") if isinstance(fc, dict) else None
                )
                if sig:
                    a_sigs.append({
                        "id": cid,
                        "name": fc.get("name", ""),
                        "thoughtSignature": sig,
                        "type": "function_call_signature",
                    })
                continue
            fr = p.get("functionResponse")
            if fr is not None:
                flush_assistant()
                fr_id = fr.get("id")
                fr_name = fr.get("name", "")
                matched = None
                if fr_id:
                    for i, (pid, _) in enumerate(pending):
                        if pid == fr_id:
                            matched = i
                            break
                if matched is None and fr_name:
                    for i, (pid, pname) in enumerate(pending):
                        if pname == fr_name:
                            matched = i
                            break
                if matched is not None:
                    call_id = pending.pop(matched)[0]
                elif fr_id:
                    call_id = fr_id
                else:
                    fc_counter += 1
                    call_id = f"call_{fc_counter}"
                tool_msgs.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(fr.get("response", {}), ensure_ascii=False),
                })
                continue
            if p.get("text"):
                if role == "model":
                    a_texts.append(p["text"])
                else:
                    u_texts.append(p["text"])
                continue
            if "inlineData" in p and role != "model":
                inline = p["inlineData"] or {}
                mime = inline.get("mimeType", "application/octet-stream")
                if mime.startswith("image/"):
                    u_media.append({
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime};base64,{inline.get('data', '')}",
                        },
                    })

        flush_assistant()
        if tool_msgs:
            messages.extend(tool_msgs)
        if u_texts or u_media:
            flush_pending()
            if u_media:
                content = []
                if u_texts:
                    content.append({"type": "text", "text": "\n".join(u_texts)})
                content.extend(u_media)
                messages.append({"role": "user", "content": content})
            else:
                messages.append({"role": "user", "content": "\n".join(u_texts)})

    if pending:
        flush_pending()

    gc = body.get("generationConfig", {}) or {}
    out = {"model": INFERHUB_MODEL, "messages": messages}
    out["temperature"] = gc.get("temperature") if gc.get("temperature") is not None else 0.7
    if gc.get("topP") is not None:
        out["top_p"] = gc["topP"]
    if gc.get("maxOutputTokens"):
        out["max_tokens"] = gc["maxOutputTokens"]
    if gc.get("stopSequences"):
        out["stop"] = gc["stopSequences"]

    tc = gc.get("thinkingConfig") or {}
    effort = tc.get("thinkingLevel") or tc.get("thinking_level")
    if not effort:
        budget = tc.get("thinkingBudget", tc.get("thinking_budget"))
        if isinstance(budget, (int, float)) and budget > 0:
            effort = "high" if budget >= 16384 else ("medium" if budget >= 4096 else "low")
    if effort:
        out["reasoning_effort"] = str(effort).lower()

    tools = []
    seen = set()
    for t in body.get("tools", []) or []:
        if not isinstance(t, dict):
            continue
        decls = t.get("functionDeclarations") or t.get("function_declarations") or []
        for decl in decls:
            conv = _decl_to_tool(decl)
            if conv and conv["function"]["name"] not in seen:
                seen.add(conv["function"]["name"])
                tools.append(conv)
    if tools:
        out["tools"] = tools
        out["tool_choice"] = _tool_choice(body.get("toolConfig") or body.get("tool_config")) or "auto"
    return out


def openai_to_gemini(resp):
    """Convert a non-streaming OpenAI chat completion response to Gemini format."""
    choice = resp["choices"][0]
    msg = choice.get("message") or {}
    parts = []
    if msg.get("content"):
        parts.append({"text": msg["content"]})
    sig_by_id = {}
    for rd in msg.get("reasoning_details") or []:
        if isinstance(rd, dict) and rd.get("thoughtSignature") and rd.get("id"):
            sig_by_id[rd["id"]] = rd["thoughtSignature"]
    for tc in msg.get("tool_calls") or []:
        parts.append(_tool_call_to_part(tc, sig_by_id.get(tc.get("id"))))
    out = {
        "candidates": [{
            "content": {"role": "model", "parts": parts},
            "finishReason": FINISH_MAP.get(choice.get("finish_reason"), "STOP"),
        }],
    }
    usage = _usage_metadata(resp.get("usage"))
    if usage:
        out["usageMetadata"] = usage
    return out


class StreamConverter:
    """OpenAI chat.completions SSE chunks -> Gemini generateContent SSE chunks."""

    def __init__(self):
        self.tool_calls = {}
        self.signatures = {}
        self.finish_reason = None
        self.final_sent = False

    @staticmethod
    def _sse(obj):
        return "data: " + json.dumps(obj) + "\n\n"

    def _tool_parts(self):
        parts = []
        for idx in sorted(self.tool_calls):
            tc = self.tool_calls[idx]
            if not tc.get("name"):
                continue
            part = _tool_call_to_part({
                "id": tc.get("id"),
                "type": "function",
                "function": {"name": tc["name"], "arguments": tc.get("arguments") or "{}"},
            }, self.signatures.get(tc.get("id")))
            parts.append(part)
        return parts

    def _finish_chunk(self):
        self.final_sent = True
        fr = FINISH_MAP.get(self.finish_reason, "STOP")
        return self._sse({"candidates": [{"content": {"parts": [], "role": "model"}, "finishReason": fr}]})

    def process(self, line):
        outs = []
        if not line.startswith("data: "):
            return outs
        data = line[6:].strip()
        if data == "[DONE]":
            return self.finalize()
        try:
            chunk = json.loads(data)
        except Exception:
            return outs
        choices = chunk.get("choices") or []
        if not choices:
            return outs
        ch = choices[0]
        delta = ch.get("delta") or {}

        text = delta.get("content")
        if text:
            outs.append(self._sse({"candidates": [{"content": {"parts": [{"text": text}], "role": "model"}}]}))

        for rd in delta.get("reasoning_details") or []:
            if isinstance(rd, dict) and rd.get("thoughtSignature"):
                if rd.get("id"):
                    self.signatures[rd["id"]] = rd["thoughtSignature"]
                elif len(self.tool_calls) == 1:
                    only = next(iter(self.tool_calls.values()))
                    if only.get("id"):
                        self.signatures[only["id"]] = rd["thoughtSignature"]

        for tc in delta.get("tool_calls") or []:
            idx = tc.get("index", 0)
            cur = self.tool_calls.setdefault(idx, {"id": None, "name": "", "arguments": ""})
            if tc.get("id"):
                cur["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                cur["name"] = (cur["name"] + fn["name"]) if cur["name"] else fn["name"]
            if fn.get("arguments"):
                cur["arguments"] += fn["arguments"]

        fr = ch.get("finish_reason")
        if fr:
            self.finish_reason = fr
            if self.tool_calls:
                parts = self._tool_parts()
                if parts:
                    outs.append(self._sse({"candidates": [{"content": {"parts": parts, "role": "model"}}]}))
            outs.append(self._finish_chunk())
        return outs

    def finalize(self):
        outs = []
        if not self.final_sent:
            if self.tool_calls:
                parts = self._tool_parts()
                if parts:
                    outs.append(self._sse({"candidates": [{"content": {"parts": parts, "role": "model"}}]}))
            outs.append(self._finish_chunk())
        return outs


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length))
        stream = ":streamGenerateContent" in self.path
        try:
            req = gemini_to_openai(body)
            if stream:
                req["stream"] = True
            req_bytes = json.dumps(req).encode()
            r = urllib.request.Request(INFERHUB_URL, data=req_bytes, headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {INFERHUB_KEY}",
            })
            with urllib.request.urlopen(r, timeout=300) as resp:
                if stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    conv = StreamConverter()
                    for line in resp:
                        for out in conv.process(line.decode("utf-8", "replace").strip()):
                            self.wfile.write(out.encode())
                            self.wfile.flush()
                    for out in conv.finalize():
                        self.wfile.write(out.encode())
                        self.wfile.flush()
                else:
                    result = openai_to_gemini(json.loads(resp.read()))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(result).encode())
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8", "replace")
            except Exception:
                err_body = str(e)
            sys.stderr.write(f"[proxy] UPSTREAM ERROR {e.code}: {err_body[:2000]}\n")
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": {"message": err_body[:2000] or str(e), "code": e.code}}).encode())
        except Exception as e:
            sys.stderr.write(f"[proxy] ERROR {type(e).__name__}: {e}\n")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": {"message": str(e), "code": 500}}).encode())

    def do_GET(self):
        # health check
        self.send_response(200)
        self.end_headers()

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[proxy] {args[0]}\n")


if __name__ == "__main__":
    if not INFERHUB_KEY:
        sys.exit(f"[proxy] missing InferHub API key: write it to {INFERHUB_KEY_FILE}")
    server = ThreadingHTTPServer((PROXY_HOST, PORT), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEYFILE)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    print(f"InferHub intercept proxy listening on {PROXY_HOST}:{PORT}", flush=True)
    server.serve_forever()
