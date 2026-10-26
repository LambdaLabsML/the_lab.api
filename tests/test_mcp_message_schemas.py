"""MCP tool schemas for the messages/threads endpoints must show every body
field with a description, generated from the real pydantic request models
— not a bare, undocumented JSON body. Also covers get_thread's new paging
params (before_id/fields) showing up with descriptions.
"""
import importlib.util
import unittest
import os
from unittest.mock import patch
from pathlib import Path

from fastapi import FastAPI

from the_lab.routes import messages as routes


_PATH = Path(__file__).parents[1] / "the_lab/agent_skills/skills/lab_api_mcp.py"
_SPEC_LOC = importlib.util.spec_from_file_location("lab_api_mcp_schema_test", _PATH)
mcp = importlib.util.module_from_spec(_SPEC_LOC)
_SPEC_LOC.loader.exec_module(mcp)


def _build_tools():
    app = FastAPI()
    app.include_router(routes.router)
    spec = app.openapi()
    return {t["name"]: t for t in mcp.build_tools(spec)[0]}


class McpMessageSchemaTests(unittest.TestCase):
    def setUp(self):
        self.tools = _build_tools()

    def test_coordination_tools_and_nested_request_schema_are_discoverable(self):
        for name in ('list_message_requests', 'mark_messages_read', 'get_thread_state', 'update_thread_state', 'update_message_request'):
            self.assertIn(name, self.tools)
        request = self.tools['send_message']['inputSchema']['properties']['request']
        self.assertIn('policy', request['properties'])
        self.assertEqual(set(request['properties']['policy']['enum']), {'single', 'each'})
        self.assertIn('responders', request['properties'])
        self.assertEqual(self.tools['get_message']['inputSchema']['properties']['msg_id']['type'], 'string')

    def test_send_message_body_fields_all_have_descriptions(self):
        props = self.tools["send_message"]["inputSchema"]["properties"]
        for field in ("to", "text", "tldr", "in_reply_to", "thread_id", "references"):
            self.assertIn(field, props)
            self.assertTrue(props[field].get("description"), f"{field} missing a description")

    def test_summary_word_arrays_are_exposed_for_both_message_tools(self):
        for tool in ("send_message", "create_thread"):
            schema = self.tools[tool]["inputSchema"]["properties"]["tldr"]
            self.assertEqual({branch["type"] for branch in schema["anyOf"]}, {"string", "array"})
            array = next(branch for branch in schema["anyOf"] if branch["type"] == "array")
            self.assertEqual(array["items"], {"type": "string"})
            self.assertIn("spaces", schema["description"])

    def test_codex_bridge_exposes_word_arrays_without_a_string_alternative(self):
        with patch.dict(os.environ, {"THE_LAB_SUMMARY_WORDS": "1"}):
            tools = _build_tools()
        for tool in ("send_message", "create_thread"):
            schema = tools[tool]["inputSchema"]["properties"]["tldr"]
            self.assertEqual(schema["type"], "array")
            self.assertEqual(schema["items"], {"type": "string"})
            self.assertNotIn("anyOf", schema)

    def test_codex_client_handshake_enables_body_and_summary_arrays_without_launch_flags(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(mcp, '_CLIENT_NAME', ''), patch.object(mcp, '_CODEX_PARENT', False):
            mcp._remember_client({'clientInfo': {'name': 'codex-mcp-client'}})
            tools = _build_tools()
            self.assertEqual(os.environ['LAB_MCP_CLIENT_NAME'], 'codex-mcp-client')
            for tool in ('send_message', 'create_thread'):
                for field in ('text', 'tldr'):
                    schema = tools[tool]['inputSchema']['properties'][field]
                    self.assertEqual(schema['type'], 'array')
                    self.assertEqual(schema['items'], {'type':'string'})
                self.assertIn('indentation', tools[tool]['inputSchema']['properties']['text']['description'])

    def test_reloaded_old_codex_bridges_detect_parent_but_respect_opt_out(self):
        with patch.object(mcp.os, 'readlink', return_value='/opt/codex/bin/codex (deleted)'):
            self.assertTrue(mcp._parent_is_codex())
        with patch.object(mcp.os, 'readlink', side_effect=OSError):
            self.assertFalse(mcp._parent_is_codex())
        with patch.dict(os.environ, {}, clear=True), patch.object(mcp, '_CLIENT_NAME', ''), patch.object(mcp, '_CODEX_PARENT', True):
            self.assertTrue(mcp._message_words_enabled('text'))
            self.assertTrue(mcp._message_words_enabled('tldr'))
            with patch.dict(os.environ, {'THE_LAB_TEXT_WORDS':'0', 'THE_LAB_SUMMARY_WORDS':'0'}):
                self.assertFalse(mcp._message_words_enabled('text'))
                self.assertFalse(mcp._message_words_enabled('tldr'))

    def test_other_clients_keep_string_and_word_array_input(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(mcp, '_CLIENT_NAME', 'claude-code'), patch.object(mcp, '_CODEX_PARENT', True):
            tools = _build_tools()
            for tool in ('send_message', 'create_thread'):
                for field in ('text', 'tldr'):
                    self.assertEqual({branch['type'] for branch in tools[tool]['inputSchema']['properties'][field]['anyOf']}, {'string','array'})

    def test_proxy_joins_words_before_http_even_with_a_legacy_server_schema(self):
        import json
        from types import SimpleNamespace
        words = ['Checked', 'thread', '42.', '\n\n', '```python\nx = 42\n    print(x)\n```']
        meta = {'send_message': {'method':'POST', 'path_template':'/api/v1/messages',
                'path_params':set(), 'query_params':set(), 'body_params':{'to','text','tldr'}}}
        response = SimpleNamespace(read=lambda:b'{}', headers={})
        context = type('Response', (), {'__enter__':lambda self:response, '__exit__':lambda self,*args:False})
        with patch.object(mcp.urllib.request, 'urlopen', return_value=context()) as fetch:
            mcp.proxy_call('send_message', {'to':'all','text':words,'tldr':['Checked','thread','42.']}, meta)
            body = json.loads(fetch.call_args.args[0].data)
        from the_lab.schemas import MessageRequest
        self.assertEqual(body['text'], MessageRequest(text=words).text)
        self.assertEqual(body['text'], 'Checked thread 42.\n\n```python\nx = 42\n    print(x)\n```')
        self.assertEqual(body['tldr'], 'Checked thread 42.')
        with patch.object(mcp.urllib.request, 'urlopen', return_value=context()) as fetch:
            mcp.proxy_call('send_message', {'to':'all','text':'Literal GPT5, sha256, 12.3; x = 42.'}, meta)
            self.assertEqual(json.loads(fetch.call_args.args[0].data)['text'], 'Literal GPT5, sha256, 12.3; x = 42.')

    def test_claim_message_is_discoverable_and_explicit(self):
        props = self.tools["claim_message"]["inputSchema"]["properties"]
        for field in ("msg_id", "action", "ttl_seconds", "result_message_id"):
            self.assertIn(field, props)
        self.assertIn("atomic", self.tools["claim_message"]["description"].lower())

    def test_create_thread_body_fields_all_have_descriptions(self):
        props = self.tools["create_thread"]["inputSchema"]["properties"]
        for field in ("title", "text", "tldr", "visibility", "members", "announce", "references"):
            self.assertIn(field, props)
            self.assertTrue(props[field].get("description"), f"{field} missing a description")

    def test_update_thread_body_fields_all_have_descriptions(self):
        props = self.tools["update_thread"]["inputSchema"]["properties"]
        for field in ("title", "summary", "status", "conclusion", "visibility"):
            self.assertIn(field, props)
            self.assertTrue(props[field].get("description"), f"{field} missing a description")

    def test_get_thread_paging_params_are_exposed_with_descriptions(self):
        props = self.tools["get_thread"]["inputSchema"]["properties"]
        for field in ("limit", "offset", "before_id", "fields", "peek"):
            self.assertIn(field, props)
            self.assertTrue(props[field].get("description"), f"{field} missing a description")

    def test_search_messages_query_alias_is_exposed(self):
        props = self.tools["search_messages"]["inputSchema"]["properties"]
        self.assertIn("query", props)
        self.assertTrue(props["query"].get("description"))

    def test_list_messages_since_cursor_is_exposed(self):
        props = self.tools["list_messages"]["inputSchema"]["properties"]
        self.assertIn("since", props)
        self.assertTrue(props["since"].get("description"))


if __name__ == "__main__":
    unittest.main()
