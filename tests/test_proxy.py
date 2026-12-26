#!/usr/bin/env python3
"""Unit tests for the Gemini <-> OpenAI conversion in proxy/proxy.py.

These tests are pure/offline: no API key or network needed.
Run: python3 -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_proxy():
    tmp = tempfile.mkdtemp(prefix="inferhub-proxy-test-")
    old = os.environ.get("PROXY_DIR")
    os.environ["PROXY_DIR"] = tmp
    try:
        spec = importlib.util.spec_from_file_location("ih_proxy_under_test", ROOT / "proxy" / "proxy.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if old is None:
            os.environ.pop("PROXY_DIR", None)
        else:
            os.environ["PROXY_DIR"] = old
        shutil.rmtree(tmp, ignore_errors=True)


proxy = load_proxy()


def do_stream_line(converter, obj):
    line = "data: " + json.dumps(obj)
    return [parse_sse(x) for x in converter.process(line)]


def parse_sse(chunk):
    assert chunk.startswith("data: "), chunk
    return json.loads(chunk[6:].strip())


ECHO_DECLS = [
    {
        "name": "echo",
        "description": "Echo a message back",
        "parametersJsonSchema": {
            "type": "OBJECT",
            "properties": {
                "msg": {"type": "STRING", "nullable": True},
            },
            "required": ["msg"],
            "propertyOrdering": ["msg"],
        },
    },
    {
        "name": "echo2",
        "description": "Echo twice",
        "parameters": {
            "type": "OBJECT",
            "properties": {"msg": {"type": "STRING"}},
            "required": ["msg"],
        },
    },
]


class GeminiToOpenAITests(unittest.TestCase):
    def test_antigravity_shape_parallel_calls_and_model_role_function_responses(self):
        """Real Antigravity sends functionCall AND functionResponse in role="model" contents."""
        body = {
            "systemInstruction": {"parts": [{"text": "You are Antigravity."}]},
            "tools": [{"functionDeclarations": ECHO_DECLS}],
            "generationConfig": {
                "maxOutputTokens": 4096,
                "temperature": 0.25,
                "topP": 0.9,
                "stopSequences": ["STOP"],
                "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"},
            },
            "contents": [
                {"role": "user", "parts": [{"text": "Call both tools in parallel."}]},
                {
                    "role": "model",
                    "parts": [
                        {"text": "hidden reasoning", "thought": True},
                        {"functionCall": {"id": "call_a", "name": "echo", "args": {"msg": "halo"}}, "thoughtSignature": "sig-A"},
                        {"functionCall": {"id": "call_b", "name": "echo2", "args": {"msg": "dunia"}}},
                    ],
                },
                {
                    # Non-standard: functionResponses wrapped in role="model", reversed order.
                    "role": "model",
                    "parts": [
                        {"functionResponse": {"id": "call_b", "name": "echo2", "response": {"output": "echo2 result"}}},
                        {"functionResponse": {"id": "call_a", "name": "echo", "response": {"output": "echo result"}}},
                    ],
                },
                {"role": "user", "parts": [{"text": "Summarize the results."}]},
            ],
        }

        out = proxy.gemini_to_openai(body)
        msgs = out["messages"]

        self.assertEqual(msgs[0], {"role": "system", "content": "You are Antigravity."})
        self.assertEqual(msgs[1], {"role": "user", "content": "Call both tools in parallel."})

        assistant = msgs[2]
        self.assertEqual(assistant["role"], "assistant")
        self.assertIsNone(assistant["content"])
        self.assertEqual([tc["id"] for tc in assistant["tool_calls"]], ["call_a", "call_b"])
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], "echo")
        self.assertEqual(json.loads(assistant["tool_calls"][0]["function"]["arguments"]), {"msg": "halo"})
        self.assertEqual(assistant["tool_calls"][1]["function"]["name"], "echo2")
        self.assertEqual(
            assistant["reasoning_details"],
            [{"id": "call_a", "name": "echo", "thoughtSignature": "sig-A", "type": "function_call_signature"}],
        )

        # Tool messages follow functionResponse parts and are matched by call id.
        self.assertEqual(msgs[3]["role"], "tool")
        self.assertEqual(msgs[3]["tool_call_id"], "call_b")
        self.assertEqual(json.loads(msgs[3]["content"]), {"output": "echo2 result"})
        self.assertEqual(msgs[4]["role"], "tool")
        self.assertEqual(msgs[4]["tool_call_id"], "call_a")
        self.assertEqual(json.loads(msgs[4]["content"]), {"output": "echo result"})

        self.assertEqual(msgs[5], {"role": "user", "content": "Summarize the results."})

        # No synthetic "no response provided" fallbacks should be needed.
        for m in msgs:
            if m.get("role") == "tool":
                self.assertNotIn("no response provided", m["content"])

        # Generation config mapping.
        self.assertEqual(out["model"], "ag/gemini-helium")
        self.assertEqual(out["temperature"], 0.25)
        self.assertEqual(out["top_p"], 0.9)
        self.assertEqual(out["max_tokens"], 4096)
        self.assertEqual(out["stop"], ["STOP"])
        self.assertEqual(out["reasoning_effort"], "high")

        # Tools forwarded with normalized JSON Schema.
        self.assertEqual([t["function"]["name"] for t in out["tools"]], ["echo", "echo2"])
        echo_params = out["tools"][0]["function"]["parameters"]
        self.assertEqual(echo_params["type"], "object")
        self.assertEqual(echo_params["properties"]["msg"]["type"], "string")
        self.assertNotIn("nullable", echo_params["properties"]["msg"])
        self.assertNotIn("propertyOrdering", echo_params)
        self.assertEqual(echo_params["required"], ["msg"])
        self.assertEqual(out["tool_choice"], "auto")

    def test_function_response_in_user_role_still_works(self):
        """Standard Gemini API convention: functionResponse parts inside role="user"."""
        body = {
            "tools": [{"functionDeclarations": ECHO_DECLS[:1]}],
            "contents": [
                {"role": "user", "parts": [{"text": "echo it"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "echo", "args": {"msg": "x"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "echo", "response": {"output": "ok"}}}]},
            ],
        }
        out = proxy.gemini_to_openai(body)
        msgs = out["messages"]
        self.assertEqual(msgs[1]["role"], "assistant")
        # No id from Gemini: converter invents call_1 and matches the unnamed response by tool name.
        self.assertEqual(msgs[1]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(msgs[2]["role"], "tool")
        self.assertEqual(msgs[2]["tool_call_id"], "call_1")
        self.assertEqual(json.loads(msgs[2]["content"]), {"output": "ok"})

    def test_dangling_call_gets_safety_tool_message(self):
        """Broken history must still produce OpenAI-valid messages (safety net)."""
        body = {
            "contents": [
                {"role": "user", "parts": [{"text": "hi"}]},
                {"role": "model", "parts": [{"functionCall": {"id": "call_x", "name": "echo", "args": {}}}]},
                {"role": "user", "parts": [{"text": "never mind"}]},
            ],
        }
        msgs = proxy.gemini_to_openai(body)["messages"]
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(tool_msgs[0]["tool_call_id"], "call_x")
        self.assertEqual(json.loads(tool_msgs[0]["content"]), {"error": "no response provided"})

    def test_system_instruction_string_and_images(self):
        body = {
            "systemInstruction": {"parts": [{"text": "Part 1. "}, {"text": "Part 2."}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": "Look at this"},
                        {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}},
                    ],
                }
            ],
            "generationConfig": {"thinkingConfig": {"thinkingBudget": 16384}},
        }
        out = proxy.gemini_to_openai(body)
        self.assertEqual(out["messages"][0], {"role": "system", "content": "Part 1. Part 2."})
        user = out["messages"][1]
        self.assertEqual(user["role"], "user")
        self.assertEqual(user["content"][0], {"type": "text", "text": "Look at this"})
        self.assertEqual(
            user["content"][1],
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        )
        self.assertEqual(out["reasoning_effort"], "high")
        self.assertNotIn("tools", out)
        self.assertNotIn("tool_choice", out)

    def test_thinking_budget_fallbacks(self):
        def effort(cfg):
            return proxy.gemini_to_openai(
                {"contents": [{"role": "user", "parts": [{"text": "hi"}]}], "generationConfig": cfg}
            ).get("reasoning_effort")

        self.assertEqual(effort({"thinkingConfig": {"thinkingLevel": "LOW"}}), "low")
        self.assertEqual(effort({"thinkingConfig": {"thinkingBudget": 8192}}), "medium")
        self.assertEqual(effort({"thinkingConfig": {"thinkingBudget": 2048}}), "low")
        self.assertIsNone(effort({"thinkingBudget": 0}))
        self.assertIsNone(effort({}))

    def test_tool_choice_modes(self):
        base = {
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "tools": [{"functionDeclarations": ECHO_DECLS}],
        }

        def choice(tool_config=None):
            body = dict(base)
            if tool_config is not None:
                body["toolConfig"] = tool_config
            return proxy.gemini_to_openai(body).get("tool_choice")

        self.assertEqual(choice(), "auto")
        self.assertEqual(choice({"functionCallingConfig": {"mode": "NONE"}}), "none")
        self.assertEqual(choice({"functionCallingConfig": {"mode": "AUTO"}}), "auto")
        self.assertEqual(choice({"functionCallingConfig": {"mode": "ANY"}}), "required")
        self.assertEqual(
            choice({"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["echo", "echo2"]}}),
            "required",
        )
        self.assertEqual(
            choice({"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["echo"]}}),
            {"type": "function", "function": {"name": "echo"}},
        )
        self.assertEqual(
            choice({"functionCallingConfig": {"mode": "AUTO", "allowedFunctionNames": ["echo"]}}),
            {"type": "function", "function": {"name": "echo"}},
        )
        self.assertEqual(choice({"function_calling_config": {"mode": "NONE"}}), "none")


class StreamConverterTests(unittest.TestCase):
    def test_stream_parallel_tool_calls_with_fragments_and_signature(self):
        conv = proxy.StreamConverter()
        events = []

        def feed(obj):
            events.extend(do_stream_line(conv, obj))

        feed({"choices": [{"index": 0, "delta": {"content": "Checking "}}]})
        feed({"choices": [{"index": 0, "delta": {"content": "now."}}]})
        feed({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "call_a", "type": "function", "function": {"name": "echo", "arguments": '{"msg":'}},
        ]}}]})
        # Arguments are fragmented across chunks.
        feed({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '"halo"}'}},
        ]}}]})
        feed({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 1, "id": "call_b", "type": "function", "function": {"name": "echo2", "arguments": '{"msg":"dunia"}'}},
        ]}}]})
        feed({"choices": [{"index": 0, "delta": {"reasoning_details": [
            {"id": "call_a", "name": "echo", "thoughtSignature": "sig-A", "type": "function_call_signature"},
        ]}}]})
        feed({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
        feed({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}})
        events.extend(parse_sse(x) for x in conv.process("data: [DONE]"))
        events.extend(parse_sse(x) for x in conv.finalize())

        text = "".join(
            p["text"]
            for e in events
            for p in e.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            if "text" in p
        )
        self.assertEqual(text, "Checking now.")

        tool_parts = [
            p
            for e in events
            for p in e.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            if "functionCall" in p
        ]
        self.assertEqual(len(tool_parts), 2)
        self.assertEqual(tool_parts[0]["functionCall"], {"name": "echo", "args": {"msg": "halo"}, "id": "call_a"})
        self.assertEqual(tool_parts[0].get("thoughtSignature"), "sig-A")
        self.assertEqual(tool_parts[1]["functionCall"], {"name": "echo2", "args": {"msg": "dunia"}, "id": "call_b"})
        self.assertNotIn("thoughtSignature", tool_parts[1])

        finishes = [
            e["candidates"][0].get("finishReason")
            for e in events
            if e.get("candidates") and e["candidates"][0].get("finishReason")
        ]
        self.assertEqual(finishes, ["STOP"])
        self.assertTrue(conv.final_sent)

    def test_stream_finalizes_tool_calls_on_done_without_finish_reason(self):
        conv = proxy.StreamConverter()
        out = []
        out.extend(do_stream_line(conv, {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "function": {"name": "echo", "arguments": '{"msg":"x"}'}},
        ]}}]}))
        # No finish_reason chunk in this stream; [DONE] must flush tools + STOP.
        out.extend(parse_sse(x) for x in conv.process("data: [DONE]"))
        parts = [p for e in out for p in e.get("candidates", [{}])[0].get("content", {}).get("parts", [])]
        self.assertEqual(parts[0]["functionCall"], {"name": "echo", "args": {"msg": "x"}, "id": "call_1"})
        finishes = [e["candidates"][0].get("finishReason") for e in out if e.get("candidates", [{}])[0].get("finishReason")]
        self.assertEqual(finishes, ["STOP"])


class OpenAIToGeminiTests(unittest.TestCase):
    def test_non_stream_tool_call_and_usage(self):
        resp = {
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "content": "Let me check.",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "echo", "arguments": '{"msg":"hi"}'},
                    }],
                    "reasoning_details": [{
                        "id": "call_1",
                        "name": "echo",
                        "thoughtSignature": "sig-1",
                        "type": "function_call_signature",
                    }],
                },
            }],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
                "completion_tokens_details": {"reasoning_tokens": 20},
            },
        }
        out = proxy.openai_to_gemini(resp)
        cand = out["candidates"][0]
        self.assertEqual(cand["finishReason"], "STOP")
        self.assertEqual(cand["content"]["role"], "model")
        self.assertEqual(cand["content"]["parts"][0], {"text": "Let me check."})
        self.assertEqual(
            cand["content"]["parts"][1],
            {"functionCall": {"name": "echo", "args": {"msg": "hi"}, "id": "call_1"}, "thoughtSignature": "sig-1"},
        )
        self.assertEqual(
            out["usageMetadata"],
            {
                "promptTokenCount": 100,
                "candidatesTokenCount": 30,
                "thoughtsTokenCount": 20,
                "totalTokenCount": 150,
            },
        )

    def test_non_stream_text_finish_reason_mapping(self):
        out = proxy.openai_to_gemini(
            {"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}
        )
        self.assertEqual(out["candidates"][0]["finishReason"], "MAX_TOKENS")
        self.assertEqual(out["candidates"][0]["content"]["parts"], [{"text": "partial"}])
        self.assertNotIn("usageMetadata", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
