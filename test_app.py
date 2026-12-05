"""Offline checks for QueryMind's non-LLM logic. Run: python -m unittest test_app"""
import tempfile
import unittest
from pathlib import Path

import app


class ParseReply(unittest.TestCase):
    def test_sql_and_explanation(self):
        sql, why, ask = app.parse_reply("```sql\nSELECT 1;\n```\nEXPLANATION: Returns one.")
        self.assertEqual((sql, why, ask), ("SELECT 1", "Returns one.", ""))

    def test_clarification(self):
        self.assertEqual(app.parse_reply("CLARIFY: Revenue gross or net?"), ("", "", "Revenue gross or net?"))

    def test_bare_sql_without_block(self):
        self.assertEqual(app.parse_reply("SELECT 2\nEXPLANATION: two")[0], "SELECT 2")

    def test_sql_block_wins_over_stray_clarify(self):
        self.assertEqual(app.parse_reply("CLARIFY: x\n```sql\nSELECT 3\n```")[0], "SELECT 3")


class ResultsMatch(unittest.TestCase):
    def test_extra_columns_and_order_allowed(self):
        self.assertTrue(app.results_match([("USA", 6)], [(6, "USA", "extra")]))

    def test_float_rounding(self):
        self.assertTrue(app.results_match([(47.25,)], [(47.2500000001,)]))

    def test_wrong_value_or_row_count(self):
        self.assertFalse(app.results_match([(6,)], [(7,)]))
        self.assertFalse(app.results_match([(1,), (2,)], [(1,)]))


class Memory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig = app.DATA_DIR, app.MEMORY_DB
        app.DATA_DIR = Path(self.tmp.name)
        app.MEMORY_DB = app.DATA_DIR / "memory.db"

    def tearDown(self):
        app.DATA_DIR, app.MEMORY_DB = self.orig
        self.tmp.cleanup()

    def test_similar_examples_ranked_and_filtered(self):
        app.save_example("s", "total revenue by country", "SELECT 1")
        app.save_example("s", "how many books per genre", "SELECT 2")
        app.save_example("other", "total revenue by country", "SELECT 3")
        found = app.similar_examples("s", "What is the total revenue for each country?")
        self.assertEqual(found, [("total revenue by country", "SELECT 1")])

    def test_forget_and_glossary(self):
        app.save_example("s", "q one", "SELECT 1")
        app.forget_example("s", "q one")
        self.assertEqual(app.similar_examples("s", "q one"), [])
        app.set_glossary("s", "active = ordered in 90 days")
        self.assertEqual(app.get_glossary("s"), "active = ordered in 90 days")


class SourceKey(unittest.TestCase):
    def test_password_not_part_of_key(self):
        a = app.source_key("x", "postgresql://u:secret1@h:5432/db")
        b = app.source_key("x", "postgresql://u:secret2@h:5432/db")
        self.assertEqual(a, b)
        self.assertNotIn("secret", a)
        self.assertEqual(app.source_key("library"), "sample:library")


class Validate(unittest.TestCase):
    def test_blocks_writes_and_file_reads(self):
        self.assertIsNotNone(app.validate("DELETE FROM x"))
        self.assertIsNotNone(app.validate("SELECT pg_read_file('/etc/passwd')"))
        self.assertIsNone(app.validate("SELECT 'delete' AS word"))


class ChatHistory(unittest.TestCase):
    def test_history_turns_reach_the_model(self):
        seen = []
        original = app.call_llm
        app.call_llm = lambda messages: seen.extend(messages) or "```sql\nSELECT COUNT(*) FROM books\n```\nEXPLANATION: Counts books."
        try:
            app.build_databases()
            r = app.run_query("and members?", "library", use_memory=False, history=[
                {"question": "how many books?", "sql": "SELECT COUNT(*) FROM books"},
                {"question": "the best ones", "clarification": "Best by loans or rating?"}])
        finally:
            app.call_llm = original
        self.assertTrue(r["success"])
        self.assertEqual([m["role"] for m in seen], ["system", "user", "assistant", "user", "assistant", "user"])
        self.assertIn("CLARIFY: Best by loans", seen[4]["content"])
        self.assertEqual(seen[-1]["content"], "and members?")


class PrivateSchema(unittest.TestCase):
    def test_no_rows_in_private_schema(self):
        app.build_databases()
        full, _, _ = app.schema_text("library")
        private, tables, _ = app.schema_text("library", samples=False)
        self.assertIn("example rows", full)
        self.assertNotIn("example rows", private)
        self.assertIn("books", tables)


if __name__ == "__main__":
    unittest.main()
