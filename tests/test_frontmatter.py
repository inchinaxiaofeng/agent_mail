from __future__ import annotations

from pathlib import Path
import sys
import unittest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agent_mail.frontmatter import dump_frontmatter, parse_frontmatter


class TestFrontmatter(unittest.TestCase):
    def test_scalar_types_and_string_preservation_roundtrip(self) -> None:
        meta = {
            "plain": "hello-world",
            "empty_str": "",
            "bool_true": True,
            "bool_false": False,
            "null_val": None,
            "int_pos": 123,
            "int_zero": 0,
            "int_neg": -42,
            # String literals that look like YAML booleans, nulls, or numbers
            "str_true": "true",
            "str_false": "false",
            "str_true_upper": "TRUE",
            "str_null": "null",
            "str_tilde": "~",
            "str_yes": "yes",
            "str_no": "no",
            "str_on": "on",
            "str_off": "off",
            "str_int": "123",
            "str_zero": "0",
            "str_neg": "-42",
            "str_float": "3.14",
            "str_octal": "007",
            "str_hex": "0x1A",
        }
        body = "Simple markdown body.\n"
        dumped = dump_frontmatter(meta, body)
        parsed_meta, parsed_body = parse_frontmatter(dumped)

        self.assertEqual(parsed_meta, meta)
        self.assertEqual(parsed_body, body)

        # Verify exact Python types (remember bool is a subclass of int in Python)
        self.assertIs(parsed_meta["bool_true"], True)
        self.assertIs(parsed_meta["bool_false"], False)
        self.assertIsNone(parsed_meta["null_val"])
        self.assertIs(type(parsed_meta["int_pos"]), int)
        self.assertIs(type(parsed_meta["int_zero"]), int)
        self.assertIs(type(parsed_meta["int_neg"]), int)

        for str_key in (
            "empty_str",
            "str_true",
            "str_false",
            "str_true_upper",
            "str_null",
            "str_tilde",
            "str_yes",
            "str_no",
            "str_on",
            "str_off",
            "str_int",
            "str_zero",
            "str_neg",
            "str_float",
            "str_octal",
            "str_hex",
        ):
            self.assertIs(type(parsed_meta[str_key]), str, msg=f"{str_key} must stay str")

    def test_special_characters_quotes_and_padded_whitespace(self) -> None:
        meta = {
            "colon": "Re: auth: v2: migration",
            "hash": "Fix issue #123 # urgent",
            "double_quotes": 'He said "hello, world"',
            "single_quotes": "It's working 'as expected'",
            "both_quotes": """Mix of "double" and 'single' quotes""",
            "backslash": r"C:\Users\dev\repo\file.py",
            "leading_space": "   leading spaces",
            "trailing_space": "trailing spaces   ",
            "both_spaces": "  padded on both sides  ",
            "tab_char": "col1\tcol2",
            "leading_dash": "-leading-dash",
            "leading_question": "?query",
            "leading_colon": ":colon-start",
            "brackets": "[not, a, list]",
            "braces": "{key: value}",
            "unicode": "计划评审: auth-v2 #1 (中文)",
        }
        body = "Body with details.\n"
        dumped = dump_frontmatter(meta, body)
        parsed_meta, parsed_body = parse_frontmatter(dumped)

        self.assertEqual(parsed_meta, meta)
        self.assertEqual(parsed_body, body)

    def test_empty_and_multiline_lists_roundtrip(self) -> None:
        meta = {
            "empty_list": [],
            "simple_list": ["agy", "cc", "codex"],
            "tricky_list": [
                "plain",
                "with: colon",
                "issue #42",
                'quoted "value"',
                "it's ok",
                "  padded item  ",
                "true",
                "123",
                "-dash-item",
                True,
                False,
                42,
                None,
                "",
            ],
        }
        dumped = dump_frontmatter(meta, "List body\n")
        self.assertIn("empty_list: []\n", dumped)
        self.assertIn("simple_list:\n  - agy\n  - cc\n  - codex\n", dumped)

        parsed_meta, parsed_body = parse_frontmatter(dumped)
        self.assertEqual(parsed_meta, meta)
        self.assertEqual(parsed_body, "List body\n")
        self.assertIs(type(parsed_meta["tricky_list"][6]), str)
        self.assertIs(type(parsed_meta["tricky_list"][7]), str)
        self.assertIs(parsed_meta["tricky_list"][9], True)
        self.assertIs(parsed_meta["tricky_list"][10], False)
        self.assertIs(type(parsed_meta["tricky_list"][11]), int)
        self.assertIsNone(parsed_meta["tricky_list"][12])
        self.assertEqual(parsed_meta["tricky_list"][13], "")

    def test_inline_list_and_comments_parsing(self) -> None:
        raw = (
            "---\n"
            "# Header comment\n"
            "empty: []\n"
            'inline: [alpha, "beta, gamma", \'it\'\'s\', "true", true, "123", 123, null]\n'
            "block:\n"
            "  # comment inside list\n"
            "  - first\n"
            "  - 'second: item'\n"
            "nullable:\n"
            "next_key: value\n"
            "---\n"
            "\n"
            "Paragraph\n"
        )
        meta, body = parse_frontmatter(raw)
        self.assertEqual(meta["empty"], [])
        self.assertEqual(
            meta["inline"],
            ["alpha", "beta, gamma", "it's", "true", True, "123", 123, None],
        )
        self.assertIs(type(meta["inline"][3]), str)
        self.assertIs(meta["inline"][4], True)
        self.assertIs(type(meta["inline"][5]), str)
        self.assertIs(type(meta["inline"][6]), int)
        self.assertEqual(meta["block"], ["first", "second: item"])
        self.assertIsNone(meta["nullable"])
        self.assertEqual(meta["next_key"], "value")
        self.assertEqual(body, "Paragraph\n")

    def test_horizontal_rules_inside_body_untouched(self) -> None:
        meta = {
            "id": "01JTESTMESSAGE000000000001",
            "subject": "Design doc with horizontal rules",
            "tags": ["rfc", "auth"],
        }
        body = (
            "# Overview\n"
            "\n"
            "First section.\n"
            "\n"
            "---\n"
            "\n"
            "Second section after horizontal rule.\n"
            "\n"
            "```yaml\n"
            "---\n"
            "nested: true\n"
            "---\n"
            "```\n"
            "\n"
            "---\n"
            "Final line.\n"
        )
        dumped = dump_frontmatter(meta, body)
        parsed_meta, parsed_body = parse_frontmatter(dumped)
        self.assertEqual(parsed_meta, meta)
        self.assertEqual(parsed_body, body)

    def test_empty_body_and_non_frontmatter_and_crlf(self) -> None:
        # Empty body
        dumped = dump_frontmatter({"k": "v"}, "")
        meta, body = parse_frontmatter(dumped)
        self.assertEqual(meta, {"k": "v"})
        self.assertEqual(body, "")

        # CRLF normalization
        crlf_doc = "---\r\na: 1\r\nb: \"two: 2\"\r\n---\r\n\r\nLine 1\r\n---\r\nLine 2\r\n"
        meta2, body2 = parse_frontmatter(crlf_doc)
        self.assertEqual(meta2, {"a": 1, "b": "two: 2"})
        self.assertEqual(body2, "Line 1\n---\nLine 2\n")

        # No frontmatter at all
        plain = "# Just markdown\n\n---\nSection 2\n"
        meta3, body3 = parse_frontmatter(plain)
        self.assertEqual(meta3, {})
        self.assertEqual(body3, plain)

        # Unclosed frontmatter
        unclosed = "---\nkey: value\nno closing delimiter\n"
        meta4, body4 = parse_frontmatter(unclosed)
        self.assertEqual(meta4, {})
        self.assertEqual(body4, unclosed)


if __name__ == "__main__":
    unittest.main()
