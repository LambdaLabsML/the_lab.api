"""The experiment filter language and saved filters (the_lab/filters.py)."""
import json
import tempfile
import unittest
from pathlib import Path

from the_lab import filters as F

EXPS = [
    {"id": 1, "label": "10.1", "idea_id": 10, "status": "completed", "tags": ["smoke"],
     "description": "Sampling arm A", "metrics": {"score": 12.5, "sub": {"hits": 3}},
     "meta": {"MAX_WALL_SECONDS": 1800, "SEED": 0, "MODE": "loose"}},
    {"id": 2, "label": "11.1", "idea_id": 11, "status": "completed", "tags": [],
     "description": "long run", "metrics": {"score": 25.0},
     "meta": {"MAX_WALL_SECONDS": "9000", "SEED": 1, "MODE": "strict"}},
    {"id": 3, "label": "12.1", "idea_id": 12, "status": "running", "tags": ["bench"],
     "description": "long run B", "metrics": {},
     "meta": {"MAX_WALL_SECONDS": 10800, "SEED": 5}},
    {"id": 4, "label": "1050.1", "idea_id": 13, "status": "failed", "tags": None,
     "description": None, "metrics": None, "meta": None},
]
IDEAS = [{"id": 10, "parent_ids": []}, {"id": 11, "parent_ids": [10]},
         {"id": 12, "parent_ids": [11]}, {"id": 13, "parent_ids": []}]


def sel(expr, saved=None, exclude=None):
    ctx = F.Context(children=F.idea_children(IDEAS),
                    saved=lambda name: (saved or {}).get(name))
    pred = F.compile_expr(expr, ctx, exclude=exclude)
    return [e["label"] for e in EXPS if pred(e)]


class FilterLanguageTests(unittest.TestCase):
    def test_meta_numeric_comparison_including_numeric_strings(self):
        self.assertEqual(sel("meta.MAX_WALL_SECONDS >= 9000"), ["11.1", "12.1"])
        self.assertEqual(sel("META.max_wall_seconds < 9000"), ["10.1"])   # case-insensitive

    def test_empty_expression_selects_everything(self):
        self.assertEqual(len(sel("")), 4)

    def test_boolean_logic_and_parentheses(self):
        self.assertEqual(sel("status = completed and (tag = smoke or metric.score > 20)"), ["10.1", "11.1"])
        self.assertEqual(sel("not status = completed"), ["12.1", "1050.1"])
        self.assertEqual(sel("status = running || status == failed"), ["12.1", "1050.1"])
        self.assertEqual(sel("!(status = completed) && tag = bench"), ["12.1"])

    def test_tags(self):
        self.assertEqual(sel("tag = smoke"), ["10.1"])
        self.assertEqual(sel("tag != smoke"), ["11.1", "12.1", "1050.1"])
        self.assertEqual(sel("tag in [smoke, bench]"), ["10.1", "12.1"])
        self.assertEqual(sel("tags exists"), ["10.1", "12.1"])

    def test_idea_and_descendants(self):
        self.assertEqual(sel("idea under 10"), ["10.1", "11.1", "12.1"])
        self.assertEqual(sel("idea = 13"), ["1050.1"])

    def test_labels_keep_their_text(self):
        self.assertEqual(sel("label = 1050.1"), ["1050.1"])
        self.assertEqual(sel("label not in [10.1, 11.1]"), ["12.1", "1050.1"])

    def test_missing_fields_and_exists(self):
        self.assertEqual(sel("meta.SEED missing"), ["1050.1"])
        self.assertEqual(sel("meta.MODE exists"), ["10.1", "11.1"])
        self.assertEqual(sel("meta.MODE != strict"), ["10.1"])   # absent never compares

    def test_contains_and_strings(self):
        self.assertEqual(sel('description ~ "LONG run"'), ["11.1", "12.1"])
        self.assertEqual(sel("description !~ long"), ["10.1"])
        self.assertEqual(sel("meta.MODE = 'loose'"), ["10.1"])

    def test_nested_metrics(self):
        self.assertEqual(sel("metric.sub.hits = 3"), ["10.1"])
        self.assertEqual(sel("metrics.score >= 12.5"), ["10.1", "11.1"])

    def test_saved_filter_references_and_exclusions(self):
        saved = {"long": {"id": "f1", "expr": "meta.MAX_WALL_SECONDS >= 9000", "exclude": ["12.1"]}}
        self.assertEqual(sel("@long", saved), ["11.1"])
        self.assertEqual(sel("@long or tag = smoke", saved), ["10.1", "11.1"])
        self.assertEqual(sel("", exclude=["10.1", "11.1"]), ["12.1", "1050.1"])

    def test_errors_are_reported_with_position(self):
        for bad in ("meta.X >=", "status = ", "foo = 1", "(status = running", "tag in [a b]",
                    "idea under x", "meta.X ?? 3", "status running"):
            with self.subTest(bad=bad):
                with self.assertRaises(F.FilterError):
                    sel(bad)
        with self.assertRaises(F.FilterError) as cm:
            sel("@nope")
        self.assertIn("unknown saved filter", str(cm.exception))

    def test_self_reference_is_rejected(self):
        saved = {"a": {"id": "f1", "expr": "@b"}, "b": {"id": "f2", "expr": "@a"}}
        with self.assertRaises(F.FilterError):
            sel("@a", saved)


class FilterEdgeTests(unittest.TestCase):
    def pred(self, expr, *, saved=None, children=None):
        return F.compile_expr(expr, F.Context(children=children or {}, saved=lambda name: (saved or {}).get(name)))

    def test_tuple_ast_and_reference_names(self):
        node = F.parse("@first or (not @second and @first)")
        self.assertEqual(node, ("or", ("ref", "first"), ("and", ("not", ("ref", "second")), ("ref", "first"))))
        self.assertEqual(F.refs(node), {"first", "second"})
        self.assertEqual(F.parse("  "), ("all",))

    def test_dotted_key_precedence_and_case_fallback(self):
        cases = [
            ({"a.b": 1, "a": {"b": 2}}, "meta.a.b = 1", True),
            ({"A.B": 1, "a": {"b": 2}}, "meta.a.b = 2", True),
            ({"A.B": 1}, "meta.a.b = 1", True),
            ({"A": {"B": 2}}, "meta.a.b = 2", True),
            ({"a": {}, "A": {"b": 2}, "A.B": 3}, "meta.a.b missing", True),
            ({"a": 0}, "meta.a.b missing", True),
        ]
        for meta, expr, expected in cases:
            with self.subTest(meta=meta, expr=expr):
                self.assertEqual(self.pred(expr)({"meta": meta}), expected)

    def test_missing_null_and_empty_values_keep_distinct_meanings(self):
        record = {"meta": {"null": None, "empty": "", "zero": 0, "false": False}, "description": None, "idea_id": None}
        cases = {
            "meta.null exists": True, "meta.null = null": True,
            "meta.absent != null": False, "meta.absent !~ x": False,
            "meta.absent not in [x]": True, "meta.absent in []": False,
            "meta.empty exists": True, "meta.zero exists": True,
            "meta.false = false": True, "description missing": True,
            "idea exists": True, "idea = null": True,
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(self.pred(expr)(record), expected)

    def test_numeric_boolean_and_text_coercion(self):
        cases = [
            ({"x": " 02 "}, "meta.x = 2", True),
            ({"x": "02"}, "meta.x in [1, 2]", True),
            ({"x": "TRUE"}, "meta.x = true", True),
            ({"x": 1}, "meta.x = true", False),
            ({"x": False}, "meta.x = 0", True),
            ({"x": True}, "meta.x > false", False),
            ({"x": {"b": 2, "a": 1}}, "meta.x ~ '\"a\": 1'", True),
            ({"x": ["AbC"]}, "meta.x ~ abc", True),
            ({"x": "Straße"}, "meta.x ~ STRASSE", False),
        ]
        for meta, expr, expected in cases:
            with self.subTest(meta=meta, expr=expr):
                self.assertEqual(self.pred(expr)({"meta": meta}), expected)

    def test_tags_use_text_membership_and_any_comparisons(self):
        record = {"tags": [2, "smoke", "BENCH"]}
        for expr, expected in {"tag = 2": True, "tag = bench": False,
                               "tag in [2, bench]": True, "tag ~ bench": True,
                               "tag !~ smoke": True, "tag != smoke": False,
                               "tag in []": False, "tag not in []": True}.items():
            with self.subTest(expr=expr):
                self.assertEqual(self.pred(expr)(record), expected)
        self.assertFalse(self.pred("tag !~ smoke")({"tags": []}))
        self.assertTrue(self.pred("tag != smoke")({"tags": []}))

    def test_label_fallback_and_exclusion_text(self):
        ctx = F.Context({}, lambda name: None)
        pred = F.compile_expr("label = 42", ctx)
        self.assertTrue(pred({"id": 42}))
        self.assertTrue(pred({"id": 42, "label": ""}))
        self.assertFalse(F.compile_expr("", ctx, exclude=["42"])({"id": 42}))

    def test_descendants_handle_cycles_diamonds_and_unknown_roots(self):
        children = {1: [2, 3], 2: [4], 3: [4], 4: [1]}
        pred = self.pred("idea under 1", children=children)
        self.assertEqual([pred({"idea_id": i}) for i in range(1, 6)], [True] * 4 + [False])
        self.assertTrue(self.pred("idea under 99", children=children)({"idea_id": 99}))
        self.assertFalse(pred({}))

    def test_idea_records_keep_valid_edges_among_malformed_legacy_rows(self):
        ideas = [{}, {"parent_ids": None}, {"id": 1}, {"id": 2, "parent_ids": []},
                 {"id": 3, "parent_ids": (1, 2)}, {"id": 4, "parent_ids": [1]},
                 {"id": "child", "parent_ids": [1]}, {"id": 5, "parent_ids": 1},
                 {"id": 6, "parent_ids": "1"}, {"id": 7, "parent_ids": {1: "bad"}},
                 {"id": 8, "parent_ids": [1, "parent", None, 2]}]
        self.assertEqual(F.idea_children(ideas), {1: [3, 4, 8], 2: [3, 8]})

    def test_lazy_ancestry_is_resolved_once_across_saved_predicates(self):
        calls = []
        def load_children():
            calls.append(True)
            return {1: [2]}
        saved = {"child": {"id": "f1", "expr": "idea under 1"}}
        ctx = F.Context(load_children, saved.get)
        plain = F.compile_expr("status = completed", ctx)
        self.assertTrue(plain({"status": "completed"}))
        self.assertEqual(calls, [])
        pred = F.compile_expr("@child and idea under 2", ctx)
        self.assertEqual(calls, [True])
        self.assertTrue(pred({"idea_id": 2}))
        self.assertTrue(pred({"idea_id": 2}))
        self.assertEqual(calls, [True])

    def test_saved_references_are_checked_before_evaluation(self):
        with self.assertRaisesRegex(F.FilterError, "unknown saved filter"):
            self.pred("status = completed or @missing")
        saved = {"a": {"id": "same", "expr": "@alias"}, "alias": {"id": "same", "expr": ""}}
        with self.assertRaisesRegex(F.FilterError, "refers to itself"):
            self.pred("@a", saved=saved)

    def test_saved_reference_depth_boundary(self):
        saved = {f"f{i}": {"id": str(i), "expr": f"@f{i + 1}"} for i in range(F.MAX_REF_DEPTH)}
        saved[f"f{F.MAX_REF_DEPTH - 1}"]["expr"] = ""
        self.assertTrue(self.pred("@f0", saved=saved)({}))
        saved[f"f{F.MAX_REF_DEPTH - 1}"]["expr"] = f"@f{F.MAX_REF_DEPTH}"
        saved[f"f{F.MAX_REF_DEPTH}"] = {"id": "last", "expr": ""}
        with self.assertRaisesRegex(F.FilterError, "too deeply"):
            self.pred("@f0", saved=saved)

    def test_expression_limit_and_error_positions(self):
        self.assertEqual(F.parse(" " * F.MAX_EXPR_LEN), ("all",))
        with self.assertRaisesRegex(F.FilterError, "longer than"):
            F.parse(" " * (F.MAX_EXPR_LEN + 1))
        for expr, pos in [("status =", 8), ("tag in [a,]", 10), ("status ? x", 7), ("tag under 1", 4)]:
            with self.subTest(expr=expr):
                with self.assertRaises(F.FilterError) as error:
                    F.parse(expr)
                self.assertEqual(error.exception.pos, pos)


class SavedFilterStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)

    def test_create_get_update_archive(self):
        rec = F.create_filter(self.repo, name="long", expr="meta.MAX_WALL_SECONDS >= 9000",
                              owner="user:david", shared=True)
        self.assertEqual(F.get_filter(self.repo, "LONG")["id"], rec["id"])
        self.assertEqual(F.get_filter(self.repo, "@long")["id"], rec["id"])
        spaced = F.create_filter(self.repo, name="legacy hidden", expr="", owner="user:david")
        self.assertEqual(F.get_filter(self.repo, "@legacy_hidden")["id"], spaced["id"])
        upd = F.update_filter(self.repo, rec["id"], exclude=["11.1", "11.1"], description="9000 s+")
        self.assertEqual(upd["exclude"], ["11.1"])
        F.update_filter(self.repo, rec["id"], archived=True)
        self.assertIsNone(F.get_filter(self.repo, "long"))
        self.assertEqual(len(F.list_filters(self.repo, include_archived=True)), 2)  # long (archived) + legacy hidden

    def test_older_partial_records_and_unknown_fields_survive_updates(self):
        path = self.repo / ".the_lab" / "filters.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"filters": [{"id": "old", "extension": {"keep": True}}]}))
        self.assertEqual(F.get_filter(self.repo, "old"), {"id": "old", "extension": {"keep": True}})
        updated = F.update_filter(self.repo, "old", description="updated", owner="ignored")
        self.assertEqual(updated["extension"], {"keep": True})
        self.assertNotIn("owner", updated)

    def test_invalid_persisted_fields_are_rejected_at_the_boundary(self):
        path = self.repo / ".the_lab" / "filters.json"
        path.parent.mkdir()
        for record in [{}, {"id": 1}, {"id": "f", "name": None},
                       {"id": "f", "expr": []}, {"id": "f", "exclude": [1]},
                       {"id": "f", "shared": "yes"}, {"id": "f", "archived": 0},
                       {"id": "f", "copied_from": 1}]:
            with self.subTest(record=record):
                path.write_text(json.dumps({"filters": [record]}))
                with self.assertRaises(ValueError):
                    F.list_filters(self.repo)
        for content in [[], {"filters": "wrong"}]:
            with self.subTest(content=content):
                path.write_text(json.dumps(content))
                with self.assertRaises(ValueError):
                    F.list_filters(self.repo)

    def test_failed_updates_leave_the_saved_record_unchanged(self):
        first = F.create_filter(self.repo, name="first", expr="", owner="u")
        F.create_filter(self.repo, name="second", expr="", owner="u")
        for changes in [{"name": "SECOND"}, {"expr": "status ="}]:
            with self.subTest(changes=changes):
                with self.assertRaises(F.FilterError):
                    F.update_filter(self.repo, first["id"], **changes)
                self.assertEqual(F.get_filter(self.repo, first["id"]), first)
        with self.assertRaises(KeyError):
            F.update_filter(self.repo, "missing", name="new")

    def test_names_are_unique_and_validated_and_expressions_checked(self):
        F.create_filter(self.repo, name="long", expr="", owner="user:david")
        with self.assertRaises(F.FilterError):
            F.create_filter(self.repo, name="Long", expr="", owner="user:alice")
        with self.assertRaises(F.FilterError):
            F.create_filter(self.repo, name="", expr="", owner="user:david")
        with self.assertRaises(F.FilterError):
            F.create_filter(self.repo, name="bad", expr="status =", owner="user:david")


if __name__ == "__main__":
    unittest.main()
