"""Full-history personal inbox, thread cursors, and anchored conversation reads."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import itertools
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from the_lab.app_services import bindings
from the_lab import messages
from the_lab.routes import messages as routes


class DashboardInboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        messages._cache = messages._cache_path = None
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.reset)

    def reset(self):
        messages._cache = messages._cache_path = None

    def msg(self, ident, sender="agent:a", to="all", text="update", thread=None, reply=None):
        return {"id": ident, "from_agent": sender, "from_role": None, "to": to,
                "text": text, "tldr": None, "thread_id": thread or ident,
                "in_reply_to": reply, "read_by": [], "delivered_to": [],
                "created_at": (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=ident)).isoformat()}

    def seed(self, rows, metadata=None):
        (self.repo / ".the_lab").mkdir(exist_ok=True)
        (self.repo / ".the_lab/messages.json").write_text(json.dumps({
            "next_id": max((m["id"] for m in rows), default=0) + 1,
            "messages": rows, "threads": metadata or {},
        }))
        self.reset()

    def query(self, **kwargs):
        args = dict(viewer="user:david", aliases=[], sent_ids=set(), read_ids=set(), saved_threads=set())
        args.update(kwargs)
        return messages.dashboard_inbox(self.repo, **args)

    def test_personal_replies_are_found_before_pagination_even_behind_a_busy_thread(self):
        question = self.msg(1, "user:david", text="Why did accuracy drop?")
        answer = self.msg(2, to="user:david", text="Tokenizer mismatch", thread=1, reply=1)
        busy = [self.msg(i, thread=3) for i in range(3, 703)]
        self.seed([question, answer, *busy])
        result = self.query()
        self.assertEqual([t["id"] for t in result["threads"]], [1])
        row = result["threads"][0]
        self.assertEqual(row["focus"]["id"], 2)
        self.assertEqual(row["question"]["id"], 1)
        self.assertEqual(row["participants"], ["user:david", "a"])
        self.assertEqual(row["my_message_count"], 1)
        self.assertEqual(result["counts"]["for_you"], 1)
        self.assertEqual(self.query(view="all")["total"], 2)

    def test_alias_mentions_preserve_boundaries_overlaps_and_unicode_case(self):
        cases = [
            (["David"], "@David please review", True),
            (["David"], "hello DAVID!", True),
            (["David"], "xDavid David_ David2", False),
            (["David"], "x@David @@David _David", False),
            (["David"], "éDavid", False),
            (["David"], "💬David", True),
            (["Ann Marie", "Marie"], "xAnn Marie", True),
            (["Ann Marie", "Marie"], "xAnn Marie2", False),
            (["@David"], "@@David", True),
            (["@David"], "x@@David", False),
            (["a.b"], "a.b", True),
            (["a.b"], "axb", False),
            (["Kiki"], "KİKı", True),
            (["  David  ", "x", ""], "David", True),
            (["x", ""], "x", False),
        ]
        for aliases, body, expected in cases:
            with self.subTest(aliases=aliases, body=body):
                _, addressed = messages._dashboard_addressing([], None, aliases, set())
                self.assertEqual(addressed(self.msg(1, text=body)), expected)

    def test_alias_search_matches_original_expression_for_overlapping_candidates(self):
        aliases = ["ab", "b@", "@a", "a b", " b "]
        names = [alias.strip() for alias in aliases if len(alias.strip()) >= 2]
        original = re.compile(r"(?<![\w@])@?(?:" + "|".join(map(re.escape, names)) + r")(?!\w)", re.I)
        _, addressed = messages._dashboard_addressing([], None, aliases, set())
        for length in range(5):
            for characters in itertools.product("ab@_ é", repeat=length):
                body = "".join(characters)
                self.assertEqual(addressed(self.msg(1, text=body)), bool(original.search(" " + body)), body)

    def test_replies_classify_each_message_once(self):
        self.seed([self.msg(1, "user:david"), self.msg(2, thread=1, reply=1), self.msg(3)])
        addressing = messages._dashboard_addressing
        checked = []

        def track(*args):
            mine, addressed = addressing(*args)

            def once(message):
                checked.append(message["id"])
                return addressed(message)

            return mine, once

        with patch.object(messages, "_dashboard_addressing", side_effect=track):
            result = self.query(view="replies")
        self.assertEqual([row["id"] for row in result["replies"]], [2])
        self.assertCountEqual(checked, [1, 2, 3])

    def test_replies_keep_archive_order_for_imported_duplicate_ids(self):
        self.seed([
            self.msg(1), self.msg(2),
            self.msg(3, to="user:david", thread=2, text="First imported reply"),
            self.msg(3, to="user:david", thread=1, text="Second imported reply"),
            self.msg(3, thread=2, text="Unaddressed duplicate"),
        ])
        result = self.query(view="replies")
        self.assertEqual([row["preview"] for row in result["replies"]],
                         ["First imported reply", "Second imported reply"])

    def test_replies_view_lists_each_personal_message_with_read_flag_and_question(self):
        q1 = self.msg(1, "user:david", text="Why did accuracy drop?")
        a1 = self.msg(2, text="Tokenizer mismatch", thread=1, reply=1)
        a2 = self.msg(3, text="Also the seed", thread=1, reply=1)
        direct = self.msg(4, to="user:david", text="FYI run 12 finished")
        other = self.msg(5, text="unrelated chatter")
        mine = self.msg(6, "user:david", text="thanks", thread=1, reply=2)
        self.seed([q1, a1, a2, direct, other, mine], metadata={"1": {"title": "Accuracy drop", "status": "open"}})
        result = self.query(view="replies", read_ids={2})
        self.assertEqual([r["id"] for r in result["replies"]], [4, 3, 2])
        self.assertEqual([r["read"] for r in result["replies"]], [False, False, True])
        self.assertEqual(result["replies"][1]["question"]["id"], 1)
        self.assertIsNone(result["replies"][0]["question"])
        self.assertEqual(result["replies"][1]["thread_title"], "Accuracy drop")
        self.assertEqual(result["counts"]["replies"], 2)
        page = self.query(view="replies", limit=2)
        self.assertEqual([r["id"] for r in page["replies"]], [4, 3])
        self.assertEqual(page["next_before_id"], 3)
        self.assertEqual([r["id"] for r in self.query(view="replies", before_id=3)["replies"]], [2])
        self.assertEqual([r["id"] for r in self.query(view="replies", q="seed")["replies"]], [3])

    def test_unread_replies_filter_runs_before_pagination_and_search(self):
        self.seed([self.msg(1, "user:david", text="Question")] +
                  [self.msg(i, thread=1, reply=1, text=f"Answer {i}") for i in range(2, 32)])
        read = set(range(5, 32))
        unread = self.query(view="replies", unread_only=True, read_ids=read, limit=2)
        self.assertEqual([r["id"] for r in unread["replies"]], [4, 3])
        self.assertEqual(unread["total"], 3)
        self.assertEqual(unread["next_before_id"], 3)
        older = self.query(view="replies", unread_only=True, read_ids=read, limit=2, before_id=3)
        self.assertEqual([r["id"] for r in older["replies"]], [2])
        self.assertIsNone(older["next_before_id"])
        all_replies = self.query(view="replies", unread_only=False, read_ids=read, limit=2)
        self.assertEqual([r["id"] for r in all_replies["replies"]], [31, 30])
        self.assertEqual(all_replies["total"], 30)
        self.assertEqual(self.query(view="replies", unread_only=True, read_ids=read, q="Answer 3")["total"], 1)

    def test_inbox_aggregates_ideas_and_participants_across_old_replies(self):
        root = self.msg(1, "user:david", text="Compare idea/123 and #124; thread #999 is unrelated")
        old = self.msg(2, "agent:a", to="agent:b", thread=1, text="exp/125.2 and 126.1; loss 0.25; message #888")
        old["references"] = [{"kind": "idea", "id": 127}, {"kind": "experiment", "id": "128.1"}]
        self.seed([root, old, self.msg(3, "agent:b", thread=1, text="Latest update")])
        row = self.query(view="all")["threads"][0]
        self.assertEqual(row["idea_ids"], [126, 125, 128, 127, 124, 123])
        self.assertEqual(row["participants"], ["user:david", "a", "b"])

    def test_idea_mentions_preserve_original_boundaries_and_overlapping_references(self):
        prefixes = ("", " ", "é", "_", "/", ".", "@", "xidea/", "#", "thread #", "message #")
        references = ("idea/123", "ideas #123", "IDEA: 123", "#123", "exp/123.4", "123.4", "12.4", "١٢٣.٤")
        suffixes = ("", "a", "_", "/", ".", " #456", " and #456")
        original = re.compile(r"(?<![\w/])(?:ideas?\s*[/#:]?\s*|#)(\d+)\b|(?<![\w.])exp/(\d+)\.\d+\b|(?<![\w.])(\d{3,})\.\d+\b", re.I)
        for prefix, reference, suffix in itertools.product(prefixes, references, suffixes):
            body = prefix + reference + suffix
            stripped = re.sub(r"\b(?:msgs?|messages?|thread)\s*#?\d+(?:\s*(?:/|,|&|and)\s*#?\d+)*", "", body, flags=re.I)
            expected = [int(next(value for value in match.groups() if value)) for match in original.finditer(stripped)]
            self.assertEqual(list(messages._dashboard_idea_mentions(body)), expected, body)

    def test_small_pages_only_scan_idea_references_in_returned_threads(self):
        self.seed([self.msg(i, text=f"Compare idea/{i + 1000}") for i in range(1, 101)])
        with patch.object(messages, "_dashboard_idea_mentions", wraps=messages._dashboard_idea_mentions) as scan:
            result = self.query(view="all", limit=2)
        self.assertEqual(result["total"], 100)
        self.assertEqual([row["id"] for row in result["threads"]], [100, 99])
        self.assertEqual([row["idea_ids"] for row in result["threads"]], [[1100], [1099]])
        self.assertEqual(scan.call_count, 2, "off-page message bodies must not be scanned for idea chips")
        older = self.query(view="all", limit=2, before_id=result["next_before_id"])
        self.assertEqual([row["id"] for row in older["threads"]], [98, 97])

    def test_notification_feed_resolves_old_replies_without_transferring_archive_bodies(self):
        rows = [self.msg(1, "user:david", text="An old question"),
                self.msg(2, thread=1, reply=1, text="x" * 10_000),
                self.msg(3, text="x" * 10_000 + " @David please review")]
        rows += [self.msg(i, text="Worker status " + "z" * 10_000) for i in range(4, 1004)]
        self.seed(rows)
        result = messages.dashboard_notifications(self.repo, viewer="user:david", aliases=["David"], sent_ids=set())
        self.assertEqual(result["personal_ids"], [2, 3])
        self.assertEqual(result["latest_id"], 1003)
        self.assertLessEqual(len(result["messages"]), 206)
        entries = {m["id"]: m for m in result["messages"]}
        self.assertIn(1, entries)
        self.assertTrue(entries[3]["addressed_to_me"], "mentions beyond the preview still notify")
        self.assertFalse(entries[1]["addressed_to_me"])
        self.assertTrue(all(len(m["text"]) <= 241 for m in result["messages"]))
        self.assertLess(len(json.dumps(result)), 150_000)
        self.assertEqual(messages.get_message(self.repo, 2)["read_by"], [])
        self.assertEqual(messages.get_message(self.repo, 2)["delivered_to"], [])
        other = messages.dashboard_notifications(self.repo, viewer="user:alex", aliases=[], sent_ids=set())
        self.assertEqual(other["personal_ids"], [])

    def test_read_and_saved_are_independent_and_do_not_change_agent_acknowledgements(self):
        self.seed([self.msg(1, "user:david", text="Question"), self.msg(2, to="thread:1", thread=1, reply=1)])
        self.assertEqual(self.query()["counts"]["for_you"], 1)
        self.assertEqual(self.query(read_ids={2}, saved_threads={1})["threads"], [])
        saved = self.query(view="saved", read_ids={2}, saved_threads={1})
        self.assertEqual(saved["threads"][0]["id"], 1)
        self.assertEqual(saved["threads"][0]["unread_for_me"], 0)
        self.assertEqual(messages.get_message(self.repo, 2)["read_by"], [])

    def test_saved_conversation_returns_to_the_saved_answer_not_the_latest_update(self):
        self.seed([self.msg(1, "user:david", text="Question"),
                   self.msg(2, to="thread:1", thread=1, reply=1, text="Actual answer"),
                   self.msg(3, to="thread:1", thread=1, text="Later chatter"), self.msg(4)])
        saved = self.query(view="saved", saved_threads={1}, saved_focus={"1": 2})
        self.assertEqual(saved["threads"][0]["focus"]["id"], 2)
        self.assertEqual(saved["threads"][0]["question"]["preview"], "Question")
        invalid = self.query(view="saved", saved_threads={1}, saved_focus={"1": 4})
        self.assertEqual(invalid["threads"][0]["focus"]["id"], 3)

    def test_mine_includes_single_questions_and_anonymous_identity_is_browser_scoped(self):
        self.seed([self.msg(1, "user", text="Mine"), self.msg(2, "user", text="Other browser"),
                   self.msg(3, "user:david", text="Named question"), self.msg(4, "user:someone", text="Other human")])
        mine = self.query(view="mine", sent_ids={1})
        self.assertEqual({t["id"] for t in mine["threads"]}, {1, 3})
        self.assertTrue(all(t["you_posted_last"] for t in mine["threads"]))

    def test_full_text_search_reaches_old_replies_and_aliases_match_whole_names(self):
        self.seed([self.msg(1, "user:david"), self.msg(2, text="checkpoint stored in reports/rare-result.md", thread=1),
                   self.msg(3, text="@Dave please review"), self.msg(4, text="Davenport finished")])
        search = self.query(view="all", q="rare-result")
        self.assertEqual(search["threads"][0]["focus"]["id"], 2)
        self.assertEqual([t["id"] for t in self.query(aliases=["Dave"])["threads"]], [3])

    def test_search_matches_original_haystack_for_all_terms_and_views(self):
        message = {**self.msg(1, text="İstanbul ALPHA\nsecond"), "tldr": "brief KELVIN",
                   "references": [{"kind": "artifact", "id": "results/βeta.json"}]}
        title = "TITLE Summary"
        for references in (False, True):
            haystack = f"{title} {message.get('tldr') or ''} {message.get('text') or ''}"
            if references:
                haystack += f" {message.get('references') or ''}"
            for query in ("alpha second", "title alpha", "summary brief", "i̇stanbul kelvin",
                          "βeta artifact", "'kind':", "missing alpha", "ALPHA  second", ""):
                terms = query.lower().split()
                with self.subTest(references=references, query=query):
                    self.assertEqual(messages._dashboard_matches(message, title, terms, references=references),
                                     all(term in haystack.lower() for term in terms))

    def test_search_terms_share_a_message_and_filter_before_cursor_paging(self):
        rows = [self.msg(1, text="alpha", thread=1), self.msg(2, text="beta", thread=1),
                self.msg(3, text="alpha beta", thread=3), self.msg(4, text="alpha beta", thread=4),
                self.msg(5, text="new unrelated", thread=3)]
        rows[1]["references"] = [{"kind": "artifact", "id": "rare/path.txt"}]
        self.seed(rows, {str(tid): {"id": tid, "title": "plain", "members": {}} for tid in (1, 3, 4)})
        first = self.query(view="all", q="ALPHA beta", limit=1)
        self.assertEqual(first["total"], 2)
        self.assertEqual(first["threads"][0]["id"], 3)
        self.assertEqual(first["threads"][0]["focus"]["id"], 3)
        second = self.query(view="all", q="alpha beta", before_id=first["next_before_id"], limit=1)
        self.assertEqual([row["id"] for row in second["threads"]], [4])
        self.assertEqual(self.query(view="all", q="rare/path")['threads'][0]['focus']['id'], 2)

    def test_content_memo_reuses_bodies_but_tracks_edits_and_archive_replacement(self):
        self.seed([self.msg(1, text="alpha idea/123")])
        original = messages._dashboard_idea_mentions
        with patch.object(messages, "_dashboard_idea_mentions", wraps=original) as extract:
            first = self.query(view="all", q="alpha")
            self.assertEqual(first['threads'][0]['idea_ids'], [123])
            self.assertEqual(self.query(view="all", q="ALPHA"), first)
            self.assertEqual(extract.call_count, 1)
            messages._cache['messages'][0]['read_by'].append('agent:a')
            self.query(view="all", q="alpha")
            self.assertEqual(extract.call_count, 1)
            messages._cache['messages'][0]['text'] = "alpha idea/456"
            edited = self.query(view="all", q="alpha")
            self.assertEqual(edited['threads'][0]['idea_ids'], [456])
            self.assertEqual(extract.call_count, 2)
            messages._cache['messages'][0]['tldr'] = "idea/789"
            self.assertEqual(self.query(view="all", q="alpha")['threads'][0]['idea_ids'], [456, 789])
            self.assertEqual(extract.call_count, 3)
            messages._cache['messages'][0]['references'] = [{"kind": "idea", "id": "202"}]
            messages._cache['threads']['1'] = {"id": 1, "title": "renamed", "members": {}}
            changed = self.query(view="all", q="renamed 202")
            self.assertEqual(changed['threads'][0]['idea_ids'], [456, 789, 202])
            self.assertEqual(extract.call_count, 3)
            self.seed([self.msg(1, text="alpha idea/999")])
            self.assertEqual(self.query(view="all", q="alpha")['threads'][0]['idea_ids'], [999])
            self.assertEqual(extract.call_count, 4)
            messages._cache['messages'].append(self.msg(2, text="alpha idea/101"))
            self.assertEqual([row['idea_ids'] for row in self.query(view="all", q="alpha")['threads']],
                             [[101], [999]])
            self.assertEqual(extract.call_count, 5)

    def test_search_stops_at_newest_match_and_preserves_unread_focus(self):
        self.seed([self.msg(1, sender="user:david", text="question"),
                   self.msg(2, to="user:david", text="unread answer", thread=1, reply=1),
                   self.msg(3, text="needle", thread=1)],
                  {"1": {"id": 1, "title": "plain", "members": {}}})
        with patch.object(messages, '_dashboard_matches', wraps=messages._dashboard_matches) as matches:
            personal = self.query(q="needle")
            self.assertEqual(personal['threads'][0]['focus']['id'], 2)
            self.assertEqual([call.args[0]['id'] for call in matches.call_args_list], [3])
        self.assertEqual(self.query(view="all", q="needle")['threads'][0]['focus']['id'], 3)

    def test_warm_content_memo_preserves_viewer_state_and_redaction(self):
        self.seed([self.msg(1, sender="user:david", text="alpha idea/123"),
                   self.msg(2, sender="agent:a", to="user:david", text='alpha api_key="sk-secret-value"',
                            thread=1, reply=1)])
        self.query(view="all", q="alpha")
        mine = self.query(view="all", q="alpha", viewer="user:david")
        other = self.query(view="all", q="alpha", viewer="user:other")
        self.assertEqual(mine['threads'][0]['my_message_count'], 1)
        self.assertEqual(other['threads'][0]['my_message_count'], 0)
        self.assertEqual(mine['threads'][0]['unread_ids'], [2])
        self.assertEqual(other['threads'][0]['unread_ids'], [])
        for response in (mine, other):
            self.assertNotIn('sk-secret-value', json.dumps(response))

    def test_indexed_search_matches_original_fields_and_unicode_semantics(self):
        row = {**self.msg(1, text="İstanbul Σ ALPHA\nsecond"), "tldr": "brief KELVIN",
               "references": [{"kind": "artifact", "id": "results/βeta.json"}]}
        index = messages._MessageIndex([row], 0, {}, {})
        for title in ("TITLE Summary", "ΟΣ", ""):
            for query in ("alpha second", "title alpha", "summary brief", "i̇stanbul kelvin",
                          "σ", "ος", "βeta artifact", "'kind':", "missing alpha", ""):
                for references in (False, True):
                    terms = query.lower().split()
                    expected = messages._dashboard_matches(row, title, terms, references=references)
                    self.assertEqual(messages._dashboard_matches(row, title, terms,
                        references=references, index=index), expected, (title, query, references))
        row['references'][0]['id'] = 'changed-path'
        self.assertTrue(messages._dashboard_matches(row, '', ['changed-path'], references=True, index=index))
        self.assertFalse(messages._dashboard_matches(row, '', ['βeta'], references=True, index=index))

    def test_mention_memo_tracks_aliases_content_and_browser_identity(self):
        self.seed([self.msg(1, text='@David please review'), self.msg(2, text='KİKı please review')])
        self.assertEqual(self.query(aliases=['David'])['total'], 1)
        self.assertEqual(self.query(aliases=['Other'])['total'], 0)
        self.assertEqual(self.query(aliases=['Kiki'])['threads'][0]['id'], 2)
        self.assertEqual(self.query(aliases=['David'], sent_ids={1})['total'], 0)
        rows = messages._cache['messages']
        rows[0]['text'] = 'nothing personal'
        self.assertEqual(self.query(aliases=['David'])['total'], 0)
        rows[0]['tldr'] = 'David: update'
        self.assertEqual(self.query(aliases=['David'])['total'], 1)
        rows[0]['notify'] = ['user:other']
        self.assertEqual(self.query(aliases=[], viewer='user:other')['total'], 1)

    def test_body_memo_budget_eviction_preserves_search_results(self):
        self.seed([self.msg(1, text='alpha'), self.msg(2, text='beta')])
        with patch.object(messages, '_DASHBOARD_BODY_ENTRIES', 1):
            self.assertEqual(self.query(view='all', q='alpha')['total'], 1)
            self.assertEqual(self.query(view='all', q='beta')['total'], 1)
            index = messages._message_index
            self.assertLessEqual(len(index.dashboard_bodies), 1)
            self.assertEqual(index.dashboard_body_bytes,
                             sum(messages._dashboard_body_size(body) for body in index.dashboard_bodies.values()))
        with patch.object(messages, '_DASHBOARD_BODY_BYTES', 1):
            self.assertEqual(self.query(view='all', q='alpha')['total'], 1)
            self.assertEqual(index.dashboard_body_bytes, 0)
            self.assertEqual(len(index.dashboard_bodies), 0)

    def test_narrowing_search_memo_preserves_new_terms_and_live_content(self):
        row = {**self.msg(1, text='Alpha cove İstanbul'), 'references': [{'kind': 'idea', 'id': 42}]}
        index = messages._MessageIndex([row], 0, {}, {})
        # Negative results may be reused as typing narrows a query. Reordered,
        # broader and unrelated queries must still search every required term.
        queries = ('alpha ch', 'alpha che', 'checkpoint alpha', 'alpha c',
                   'alpha cov', 'alpha cove', 'alpha idea', 'alpha 42',
                   'alpha missing', 'other missing', '', 'i̇stanbul')
        for query in queries:
            terms = query.lower().split()
            self.assertEqual(messages._dashboard_matches(row, '', terms, references=True, index=index),
                             messages._dashboard_matches(row, '', terms, references=True), query)
        self.assertFalse(messages._dashboard_matches(row, '', ['changed'], references=True, index=index))
        row['references'][0]['id'] = 'changed-reference'
        self.assertTrue(messages._dashboard_matches(row, '', ['changed-reference'], references=True, index=index))
        row['text'] += ' newly-present'
        self.assertTrue(messages._dashboard_matches(row, '', ['newly-present'], references=True, index=index))
        self.assertEqual(index.dashboard_body_bytes,
                         sum(messages._dashboard_body_size(body) for body in index.dashboard_bodies.values()))

    def test_shared_title_terms_are_removed_once_and_title_edits_take_effect(self):
        self.seed([self.msg(1, text='alpha'), self.msg(2, text='beta', thread=1)],
                  {'1': {'title': 'shared', 'summary': 'context ' * 1000, 'members': {}}})
        with patch.object(messages, '_dashboard_matches', wraps=messages._dashboard_matches) as match:
            self.assertEqual(self.query(view='all', q='shared beta')['threads'][0]['focus']['id'], 2)
            self.assertEqual(match.call_args.args[1:3], ('', ['beta']))
        # Terms can be split between title and one message, but never between
        # two different messages. A changed title must invalidate that choice.
        self.assertEqual(self.query(view='all', q='alpha beta')['total'], 0)
        messages._cache['threads']['1']['title'] = 'alpha'
        self.assertEqual(self.query(view='all', q='alpha beta')['threads'][0]['focus']['id'], 2)
        self.assertEqual(self.query(view='all', q='shared beta')['total'], 0)

    def test_derived_title_reuses_safe_excerpt_and_tracks_both_source_fields(self):
        self.seed([self.msg(1, text='alpha beta api_key="sk-private-value"')])
        with patch.object(messages, '_preview', wraps=messages._preview) as preview:
            first = self.query(view='all', q='alpha')
            second = self.query(view='all', q='beta', viewer='user:other')
            self.assertEqual(first['threads'][0]['title'], second['threads'][0]['title'])
            self.assertNotIn('sk-private-value', json.dumps(second))
            self.assertEqual(preview.call_count, 1)
            root = messages._cache['messages'][0]
            root['read_by'].append('reader')
            self.query(view='all', q='alpha')
            self.assertEqual(preview.call_count, 1)
            root['tldr'] = 'new summary'
            self.assertEqual(self.query(view='all', q='summary')['threads'][0]['title'], 'new summary')
            root['tldr'] = ''
            root['text'] = 'replacement title'
            self.assertEqual(self.query(view='all', q='replacement')['threads'][0]['title'], 'replacement title')
            self.assertEqual(preview.call_count, 3)
        index = messages._message_index
        self.assertEqual(index.dashboard_body_bytes,
                         sum(messages._dashboard_body_size(body) for body in index.dashboard_bodies.values()))

    def test_derived_title_is_cached_against_the_source_snapshot_it_uses(self):
        root = self.msg(1, text='original title')
        index = messages._MessageIndex([root], 0, {}, {})
        original = messages._preview
        def concurrent_edit(snapshot, limit):
            root['text'] = 'replacement title'
            return original(snapshot, limit)
        with patch.object(messages, '_preview', side_effect=concurrent_edit):
            self.assertEqual(messages._dashboard_title(root, index), 'original title')
        root['text'] = 'original title'
        self.assertEqual(messages._dashboard_title(root, index), 'original title')

    def test_deferred_legacy_metadata_preserves_root_addressee_membership(self):
        self.seed([self.msg(1, to='agent:user:david'), self.msg(2, to='user:other'),
                   self.msg(3, to='david')])
        mine = self.query(view='mine')
        self.assertEqual([row['id'] for row in mine['threads']], [1])
        self.assertEqual(mine['threads'][0]['member_count'], 2)
        self.assertTrue(mine['threads'][0]['joined'])
        self.assertEqual(mine['threads'][0]['visibility'], 'private')
        raw = self.query(view='mine', viewer='david')['threads']
        self.assertEqual([row['id'] for row in raw], [3])
        self.assertFalse(raw[0]['joined'])

    def test_legacy_members_are_derived_only_for_the_returned_page(self):
        self.seed([self.msg(ident) for ident in range(1, 51)])
        with patch.object(messages, '_derive_thread', wraps=messages._derive_thread) as derive:
            result = self.query(view='all', limit=2, viewer=None)
        self.assertEqual([row['id'] for row in result['threads']], [50, 49])
        self.assertEqual(derive.call_count, 2)

    def test_concurrent_content_memos_preserve_each_viewer_and_query(self):
        self.seed([self.msg(1, text='alpha @David'), self.msg(2, text='beta @Other'),
                   self.msg(3, sender='user:david', text='alpha question'),
                   self.msg(4, text='beta answer', thread=3, reply=3)])
        variants = [dict(view='all', q='alpha', aliases=['David']),
                    dict(view='all', q='beta', aliases=['Other'], viewer='user:other'),
                    dict(view='for_you', aliases=['David'], read_ids={4}),
                    dict(view='replies', q='beta', aliases=['Other'], viewer='user:other')]
        expected = [self.query(**args) for args in variants]
        with patch.object(messages, '_DASHBOARD_BODY_ENTRIES', 2):
            with ThreadPoolExecutor(max_workers=4) as pool:
                actual = list(pool.map(lambda index: self.query(**variants[index % 4]), range(40)))
        self.assertEqual(actual, expected * 10)
        index = messages._message_index
        self.assertEqual(index.dashboard_body_bytes,
                         sum(messages._dashboard_body_size(body) for body in index.dashboard_bodies.values()))

    def test_thread_cursor_does_not_repeat_a_busy_thread_or_shift_when_new_threads_arrive(self):
        rows = [self.msg(i, "user:david") for i in range(1, 8)]
        self.seed(rows)
        first = self.query(view="all", limit=3)
        self.assertEqual([t["id"] for t in first["threads"]], [7, 6, 5])
        self.seed([*rows, self.msg(8)])
        second = self.query(view="all", before_id=first["next_before_id"], limit=3)
        self.assertEqual([t["id"] for t in second["threads"]], [4, 3, 2])

    def test_anchored_window_reads_forward_and_backward_without_fetching_the_archive(self):
        self.seed([self.msg(i, thread=1) for i in range(1, 502)])
        args = dict(agent_id=None, role=None, operator=True, limit=20)
        page = messages.get_thread(self.repo, 1, around_id=120, **args)
        self.assertEqual([m["id"] for m in page["messages"]], list(range(110, 130)))
        self.assertEqual(page["next_before_id"], 110)
        self.assertEqual(page["next_after_id"], 129)
        newer = messages.get_thread(self.repo, 1, after_id=129, **args)
        older = messages.get_thread(self.repo, 1, before_id=110, **args)
        self.assertEqual([m["id"] for m in newer["messages"]], list(range(130, 150)))
        self.assertEqual([m["id"] for m in older["messages"]], list(range(90, 110)))
        with self.assertRaises(ValueError):
            messages.get_thread(self.repo, 1, around_id=120, before_id=110, **args)
        with self.assertRaises(ValueError):
            messages.get_thread(self.repo, 1, around_id=999, **args)

    def test_conversation_filters_apply_before_paging_and_keep_human_replies(self):
        self.seed([self.msg(1, "user:david"), self.msg(2, "agent:a", thread=1, reply=1),
                   self.msg(3, "user:alex", thread=1), self.msg(4, "agent:b", thread=1, reply=3),
                   *[self.msg(i, thread=1) for i in range(5, 505)],
                   self.msg(505, to="user:david", thread=1), self.msg(506, "user", thread=1),
                   self.msg(507, thread=1, reply=506)])
        args = dict(agent_id=None, role=None, operator=True, viewer="user:david", limit=2)
        mine = messages.get_thread(self.repo, 1, audience="me", **args)
        self.assertEqual([m["id"] for m in mine["messages"]], [2, 505])
        self.assertEqual(mine["total"], 3)
        older = messages.get_thread(self.repo, 1, audience="me", before_id=2, **args)
        self.assertEqual([m["id"] for m in older["messages"]], [1])
        users = messages.get_thread(self.repo, 1, audience="users", limit=20,
                                    **{k: v for k, v in args.items() if k != "limit"})
        self.assertEqual([m["id"] for m in users["messages"]], [1, 2, 3, 4, 505, 506, 507])
        anon = messages.get_thread(self.repo, 1, audience="me", sent_ids={506}, **args)
        self.assertEqual([m["id"] for m in anon["messages"]], [506, 507])
        anchored = messages.get_thread(self.repo, 1, audience="me", around_id=400, **args)
        self.assertTrue(anchored["messages"])
        self.assertTrue(all(m["id"] in {1, 2, 505} for m in anchored["messages"]))

    def test_hidden_gaps_count_only_this_thread_and_context_is_bounded(self):
        rows = [self.msg(1, "user:david"), self.msg(2, thread=1, reply=1),
                *[self.msg(i, thread=99 if i == 6 else 1) for i in range(3, 11)],
                self.msg(11, "user:david", thread=1), self.msg(12, thread=1, reply=11),
                self.msg(13, thread=1), self.msg(14, thread=1)]
        self.seed(rows)
        args = dict(agent_id=None, role=None, operator=True)
        filtered = messages.get_thread(self.repo, 1, audience="me", viewer="user:david", limit=20, **args)
        self.assertEqual(filtered["gaps"], [{"after_id": 2, "before_id": 11, "count": 7},
                                           {"after_id": 12, "before_id": None, "count": 2}])
        first = messages.get_thread(self.repo, 1, context=True, after_id=2, before_id=11, limit=3, **args)
        self.assertEqual([m["id"] for m in first["messages"]], [3, 4, 5])
        self.assertEqual(first["total"], 7)
        second = messages.get_thread(self.repo, 1, context=True, after_id=5, before_id=11, limit=3, **args)
        self.assertEqual([m["id"] for m in second["messages"]], [7, 8, 9])
        final = messages.get_thread(self.repo, 1, context=True, after_id=9, before_id=11, limit=3, **args)
        self.assertEqual([m["id"] for m in final["messages"]], [10])
        self.assertEqual(final["total"], 1)
        with self.assertRaises(ValueError):
            messages.get_thread(self.repo, 1, context=True, after_id=6, before_id=11, **args)
        with self.assertRaises(ValueError):
            messages.get_thread(self.repo, 1, context=True, after_id=11, before_id=2, **args)
        self.assertEqual(messages.get_message(self.repo, 3)["read_by"], [])

    def test_filter_with_no_matches_still_exposes_context_and_page_boundary_gaps(self):
        self.seed([self.msg(1), self.msg(2, thread=1), self.msg(3, "user:david", thread=1),
                   self.msg(4, thread=1), self.msg(5, "user:david", thread=1)])
        args = dict(agent_id=None, role=None, operator=True)
        page = messages.get_thread(self.repo, 1, audience="me", viewer="user:david", limit=1, **args)
        self.assertEqual(page["gaps"], [{"after_id": 3, "before_id": 5, "count": 1}])
        empty = messages.get_thread(self.repo, 1, audience="me", viewer="user:alex", **args)
        self.assertEqual(empty["gaps"], [{"after_id": None, "before_id": None, "count": 5}])
        context = messages.get_thread(self.repo, 1, context=True, limit=3, **args)
        self.assertEqual([m["id"] for m in context["messages"]], [1, 2, 3])

    def test_http_query_requires_dashboard_admin_and_validates_personal_fields(self):
        self.seed([self.msg(1, "user:david"), self.msg(2, to="user:david", thread=1, reply=1)])
        app = FastAPI()
        @app.middleware("http")
        async def identity(request: Request, call_next):
            request.state.agent_id = request.headers.get("X-Agent-Id")
            request.state.auth_tier = request.headers.get("X-Test-Tier", "admin")
            return await call_next(request)
        app.include_router(routes.router)
        with bindings.override(repo_dir=self.repo), TestClient(app) as client:
            source = {"X-The-Lab-Source": "dashboard"}
            endpoint = "/api/v1/dashboard/message-notifications"
            self.assertEqual(client.post(endpoint, json={}).status_code, 403)
            self.assertEqual(client.post(endpoint, headers={**source, "X-Test-Tier": "experiment"}, json={}).status_code, 403)
            self.assertEqual(client.post(endpoint, headers={**source, "X-Agent-Id": "worker"}, json={}).status_code, 403)
            feed = client.post(endpoint, headers=source, json={"as_user": "david"})
            self.assertEqual(feed.status_code, 200)
            self.assertEqual(feed.json()["personal_ids"], [2])
            self.assertEqual(client.post("/api/v1/dashboard/inbox", json={}).status_code, 403)
            self.assertEqual(client.post("/api/v1/dashboard/inbox", headers={**source, "X-Test-Tier": "experiment"}, json={}).status_code, 403)
            with patch.object(routes.agents_mod, "lookup_agent", return_value={}):
                self.assertEqual(client.post("/api/v1/dashboard/inbox", headers={**source, "X-Agent-Id": "a"}, json={}).status_code, 403)
            response = client.post("/api/v1/dashboard/inbox", headers=source, json={"as_user": "david"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["counts"]["for_you"], 1)
            self.assertEqual(client.post("/api/v1/dashboard/inbox", headers=source, json={"view": "invalid"}).status_code, 422)
            self.assertEqual(client.get("/api/v1/threads/1?around_id=2&limit=1", headers=source).json()["messages"][0]["id"], 2)
            self.assertEqual(client.post("/api/v1/dashboard/threads/1", json={"context": True}).status_code, 403)
            conversation = client.post("/api/v1/dashboard/threads/1", headers=source, json={"audience": "me", "as_user": "david"})
            self.assertEqual(conversation.status_code, 200)
            self.assertEqual([m["id"] for m in conversation.json()["messages"]], [1, 2])
            self.assertEqual(client.post("/api/v1/dashboard/threads/1", headers=source, json={"audience": "invalid"}).status_code, 422)

    def test_complete_mine_list_keeps_read_threads_and_includes_incoming_questions(self):
        self.seed([self.msg(1, 'user:david'), self.msg(2, to='user:david'), self.msg(3)])
        self.assertEqual({row['id'] for row in self.query(view='mine', read_ids={2})['threads']}, {1, 2})
        self.assertEqual([row['id'] for row in self.query(view='mine', unread_only=True)['threads']], [2])
        self.assertEqual(self.query(view='mine', unread_only=True, read_ids={2})['threads'], [])
        self.assertEqual([row['id'] for row in self.query(view='all', saved_only=True, saved_threads={3})['threads']], [3])

    def test_response_filters_apply_before_paging_and_completed_questions_remain_findable(self):
        from the_lab.message_claims import change_claim
        question = self.msg(1, 'user:david', text='Please review')
        question['request'] = {'policy': 'each', 'responders': ['alpha', 'beta']}
        answer = self.msg(2, 'alpha', thread=1, reply=1)
        self.seed([question, answer, *[self.msg(i) for i in range(3, 50)]])
        waiting = self.query(view='all', response_status='waiting', limit=1)
        self.assertEqual(waiting['total'], 1)
        self.assertEqual(waiting['threads'][0]['responses']['waiting_on'], ['alpha', 'beta'])
        for actor in ('alpha', 'beta'):
            change_claim(self.repo, 1, owner=actor, scope=actor)
            change_claim(self.repo, 1, owner=actor, scope=actor, action='complete', result_message_id=2)
        self.assertEqual(self.query(view='all', response_status='waiting')['threads'], [])
        completed = self.query(view='all', response_status='answered', limit=1)
        self.assertEqual([row['id'] for row in completed['threads']], [1])
        self.assertEqual(completed['threads'][0]['responses']['answered'], 1)
        self.assertIn(1, [row['id'] for row in self.query(view='mine')['threads']])

    def test_read_scopes_cover_unloaded_history_without_touching_agent_read_flags(self):
        self.seed([self.msg(1, 'user:david'), self.msg(2, thread=1, reply=1),
                   self.msg(3), self.msg(4, thread=1), self.msg(5, thread=1, reply=1)])
        self.assertEqual(messages.dashboard_read_scope(self.repo, thread_id=1, through_id=4)['ids'], [1, 2, 4])
        self.assertEqual(messages.dashboard_read_scope(self.repo, thread_id=1)['ids'], [1, 2, 4, 5])
        self.assertEqual(messages.dashboard_read_scope(self.repo, viewer='user:david')['ids'], [2, 5])
        with self.assertRaises(ValueError):
            messages.dashboard_read_scope(self.repo, thread_id=1, through_id=3)
        self.assertEqual(messages.get_message(self.repo, 2)['read_by'], [])

    def test_read_scope_endpoint_is_dashboard_only_and_rejects_wrong_context(self):
        self.seed([self.msg(1, 'user:david'), self.msg(2, thread=1, reply=1), self.msg(3)])
        app = FastAPI()
        @app.middleware('http')
        async def identity(request, call_next):
            request.state.agent_id = request.headers.get('X-Agent-Id')
            request.state.auth_tier = request.headers.get('X-Test-Tier', 'admin')
            return await call_next(request)
        app.include_router(routes.router)
        with bindings.override(repo_dir=self.repo), TestClient(app) as client:
            endpoint = '/api/v1/dashboard/message-read-scope'
            source = {'X-The-Lab-Source': 'dashboard'}
            self.assertEqual(client.post(endpoint, json={}).status_code, 403)
            self.assertEqual(client.post(endpoint, headers={**source, 'X-Test-Tier': 'experiment'}, json={}).status_code, 403)
            response = client.post(endpoint, headers=source, json={'thread_id': 1, 'through_id': 2})
            self.assertEqual(response.json(), {'ids': [1, 2]})
            self.assertEqual(client.post(endpoint, headers=source, json={'thread_id': 1, 'through_id': 3}).status_code, 400)
            self.assertEqual(client.post(endpoint, headers=source, json={'thread_id': 999}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
