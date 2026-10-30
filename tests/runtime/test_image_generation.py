"""Native image bridge: provider evidence, login, isolation, failures and stdio transport."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from execution.image_generation import generate, image_content, _native_turn, NATIVE_CONFIG
from storage.errors import ContractError
from adapters.codex.capabilities import NativeError

PNG = "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAeklEQVR4nO3PUQkAIBTAwBfFqEY0kiH8OITBAtxm7fN1wwUNaEEDWtCAFjSgBQ1oQQNa0IAWNKAFDWhBA1rQgBY0oAUNaEEDWtCAFjSgBQ1oQQNa0IAWNKAFDWhBA1rQgBY0oAUNaEEDWtCAFjSgBQ1oQQNa0IAWPHYBtJsBWtavFqcAAAAASUVORK5CYII="


def completed_image(identity="image-1", **changes):
    return {"method": "item/completed", "params": {"threadId": "thread-1", "turnId": "turn-1",
            "item": {"type": "imageGeneration", "id": identity, "status": "completed", "result": PNG, **changes}}}


def completed_turn(status="completed"):
    return {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1", "status": status}}}


class FakeRpc:
    def __init__(self, events, account="chatgpt"):
        self.events = iter(events)
        self.account = account
        self.calls = []

    def call(self, method, params, timeout=None):
        self.calls.append((method, params))
        if method == "account/read": return {"account": {"type": self.account}}
        if method == "config/read": return {"config": {"mcp_servers": {"agent-factory": {}, "playwright": {}}}}
        if method == "thread/start": return {"thread": {"id": "thread-1"}}
        if method == "turn/start": return {"turn": {"id": "turn-1"}}
        return {}

    def write(self, value):
        pass

    def event(self):
        try: return next(self.events)
        except StopIteration: raise NativeError("unexpected EOF containing private provider detail")


class ImageGenerationTests(unittest.TestCase):
    def test_native_bytes_not_prose_are_bound_to_current_turn_and_mcp_is_disabled(self):
        wrong = completed_image()
        wrong["params"]["threadId"] = "another-thread"
        rpc = FakeRpc([wrong, completed_image(), completed_image(), completed_turn()])
        result = _native_turn(rpc, "blue cup", Path.cwd(), time.monotonic()+10)
        self.assertEqual(result["images"], [{"mimeType": "image/png", "data": PNG}])
        params = dict(rpc.calls)["thread/start"]
        self.assertTrue(params["ephemeral"])
        self.assertEqual(params["sandbox"], "read-only")
        self.assertEqual(params["config"], {"mcp_servers": {"agent-factory": {"enabled": False}, "playwright": {"enabled": False}}})
        self.assertEqual(dict(rpc.calls)["turn/start"]["input"], [{"type": "text", "text": "blue cup"}])

    def test_api_login_missing_output_and_failed_generation_never_fall_back(self):
        cases = [(FakeRpc([], "apiKey"), "image_chatgpt_login_required"),
                 (FakeRpc([completed_turn()]), "image_native_no_output"),
                 (FakeRpc([completed_image(status="failed")]), "image_native_failed"),
                 (FakeRpc([completed_image(result="not base64")]), "image_output_invalid"),
                 (FakeRpc([completed_image(), completed_turn("failed")]), "image_native_failed")]
        for rpc, code in cases:
            with self.subTest(code=code), self.assertRaises(ContractError) as error:
                _native_turn(rpc, "cup", Path.cwd(), time.monotonic()+10)
            self.assertEqual(error.exception.code, code)
            self.assertLessEqual(sum(method=="turn/start" for method,_ in rpc.calls), 1)
        with self.assertRaises(ContractError) as error:
            _native_turn(FakeRpc([]), "cup", Path.cwd(), time.monotonic()-1)
        self.assertEqual(error.exception.code, "image_backend_timeout")

    def test_invalid_image_evidence_is_rejected(self):
        for value in ({}, {"images": []}, {"images": [{"url": "https://example.com/a.png"}]},
                      {"images": [{"mimeType": [], "data": PNG}]},
                      {"images": [{"mimeType": "image/png", "data": "not base64"}]},
                      {"images": [{"mimeType": "image/png", "data": base64.b64encode(b"not image").decode()}]}):
            with self.subTest(value=value), self.assertRaises(ContractError): image_content(value)

    def test_real_stdio_rpc_with_native_event_and_private_environment(self):
        # A real process speaks the provider protocol. It is a transport fixture, not generation.
        program = """
import json,sys
for line in sys.stdin:
 r=json.loads(line); m=r.get('method'); result={}
 if 'id' not in r: continue
 if m=='account/read': result={'account':{'type':'chatgpt'}}
 if m=='config/read': result={'config':{'mcp_servers':{}}}
 if m=='thread/start': result={'thread':{'id':'thread-1'}}
 if m=='turn/start': result={'turn':{'id':'turn-1'}}
 print(json.dumps({'id':r['id'],'result':result}),flush=True)
 if m=='turn/start':
  for event in EVENTS: print(json.dumps(event),flush=True)
""".replace("EVENTS", repr([completed_image(), completed_turn()]))
        real_popen = subprocess.Popen
        seen = []
        def start(command, **kwargs):
            seen.append((command, kwargs["env"]))
            return real_popen([sys.executable, "-u", "-c", program], **kwargs)
        with tempfile.TemporaryDirectory() as home, mock.patch("execution.image_generation.shutil.which", return_value=sys.executable), \
                mock.patch("execution.image_generation.subprocess.Popen", side_effect=start):
            env = {**os.environ, "CODEX_HOME": home, "OPENAI_API_KEY": "secret-api", "CODEX_API_KEY": "secret-api", "OPENAI_BASE_URL": "https://unused.invalid"}
            result = generate('한글 cup; $(shell)', environment=env)
        self.assertEqual(image_content(result), [{"type":"image","mimeType":"image/png","data":PNG}])
        self.assertEqual(len(seen),1)
        self.assertNotIn("OPENAI_API_KEY", seen[0][1]); self.assertNotIn("CODEX_API_KEY", seen[0][1])
        self.assertNotIn("OPENAI_BASE_URL", seen[0][1])
        self.assertIn('forced_login_method="chatgpt"', seen[0][0])
        self.assertFalse(NATIVE_CONFIG["features.shell_tool"])

    def test_missing_cli_and_timeout_config_do_not_start_process(self):
        with mock.patch("execution.image_generation.subprocess.Popen") as start:
            for timeout in ("nan", "0", "bad"):
                with self.assertRaises(ContractError): generate("cup", environment={"AGENT_FACTORY_IMAGE_TIMEOUT":timeout})
            with mock.patch("execution.image_generation.shutil.which", return_value=None), self.assertRaises(ContractError) as error:
                generate("cup")
            self.assertEqual(error.exception.code,"image_codex_unavailable")
            start.assert_not_called()
