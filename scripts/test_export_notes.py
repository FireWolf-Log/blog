#!/usr/bin/env python3
"""Unit tests for export_notes.py using synthetic fixtures only."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import export_notes as en


def write_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class ExportNotesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.staging = self.root / "staging"
        self.artifact = self.root / "public"
        self.manifest = self.root / "manifest.json"
        self.vault.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_base_vault(self) -> None:
        # System files & dirs that MUST be ignored (neither exported nor leak-denylisted)
        write_file(self.vault / "README.md", "# Repo README\n")
        write_file(self.vault / "AGENTS.md", "# Agent Rules\n")
        write_file(self.vault / "MEMORY.md", "# Memory Log\n")
        write_file(self.vault / "docs" / "spec.md", "# Internal Spec\n")
        write_file(self.vault / "site" / "index.md", "# Astro Site\n")
        write_file(self.vault / ".obsidian" / "workspace.json", "{}")
        write_file(self.vault / ".trash" / "deleted.md", "trashed note")

        # Public homepage + public notes + referenced attachment
        write_file(
            self.vault / "index.md",
            "---\n"
            "id: 20270101-100000\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Welcome! Read [[public-post]] and see README notes.\n",
        )
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100500\n"
            "publish_sns: [cf-pages, gh-pages]\n"
            "---\n\n"
            "Public body with attachment ![[assets/pub-img.svg]] and markdown ![alt](assets/pub-img.svg).\n\n"
            "Code block example should not trigger link error:\n\n"
            "```markdown\n"
            "[[secret-canary]]\n"
            "```\n\n"
            "Inline code `[[secret-canary]]` is also ignored.\n",
        )
        write_file(self.vault / "assets" / "pub-img.svg", "<svg>ok</svg>")

        # Non-gh-pages notes (cf-pages only, fb only, unmarked) + unreferenced attachment
        write_file(
            self.vault / "cf-only-post.md",
            "---\n"
            "id: 20270101-101000\n"
            "publish_sns: [cf-pages]\n"
            "---\n\n"
            "Cloudflare Pages only note.\n",
        )
        write_file(
            self.vault / "secret-canary.md",
            "---\n"
            "id: 20270101-101500\n"
            "publish_sns: [fb]\n"
            "---\n\n"
            "Secret body ![[assets/priv-img.svg]].\n",
        )
        write_file(self.vault / "assets" / "priv-img.svg", "<svg>secret</svg>")
        write_file(self.vault / "unmarked-note.md", "No frontmatter at all.")

    def test_happy_path_export_and_staging_check(self) -> None:
        self._create_base_vault()
        manifest = en.export_vault(self.vault, self.staging, self.manifest)

        # Only gh-pages public notes exported
        staged_files = sorted(
            p.relative_to(self.staging).as_posix()
            for p in self.staging.rglob("*")
            if p.is_file()
        )
        self.assertEqual(staged_files, ["assets/pub-img.svg", "index.md", "public-post.md"])

        # Frontmatter strictly contains derived title, derived ISO date (+08:00), and publish: true
        raw_post = (self.staging / "public-post.md").read_text(encoding="utf-8")
        fm, _, err = en.parse_frontmatter(raw_post, "public-post.md")
        self.assertFalse(err)
        assert fm is not None
        self.assertEqual(set(fm.keys()), {"title", "date", "publish"})
        self.assertEqual(fm["title"], "public-post")
        self.assertEqual(fm["date"], "2027-01-01T10:05:00+08:00")
        self.assertTrue(fm["publish"])
        self.assertNotIn("publish_sns", fm)
        self.assertNotIn("id", fm)

        # index.md gets site title FireWolf Notes
        raw_index = (self.staging / "index.md").read_text(encoding="utf-8")
        index_fm, _, index_err = en.parse_frontmatter(raw_index, "index.md")
        self.assertFalse(index_err)
        assert index_fm is not None
        self.assertEqual(index_fm["title"], "FireWolf Notes")
        self.assertEqual(index_fm["date"], "2027-01-01T10:00:00+08:00")

        # Ignored system docs are NOT in private denylist; cf-only, fb-only, unmarked ARE
        self.assertEqual(manifest["private_notes_count"], 3)
        self.assertNotIn("README", manifest["private_stems"])
        self.assertNotIn("AGENTS", manifest["private_stems"])
        self.assertIn("20270101-101500", manifest["private_titles"])

        # Clean body without private-stem mention in code blocks passes staging check
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100500\n"
            "publish_sns: [cf-pages, gh-pages]\n"
            "---\n\n"
            "Clean body with ![[assets/pub-img.svg]] and README mention.\n",
        )
        en.export_vault(self.vault, self.staging, self.manifest)
        en.check_staging(self.staging, self.manifest)

    def test_id_prefix_stripped_from_derived_title(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "20270101-102000-prefixed-note.md",
            "---\n"
            "id: 20270101-102000\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Body.\n",
        )
        en.export_vault(self.vault, self.staging, self.manifest)
        raw = (self.staging / "20270101-102000-prefixed-note.md").read_text(encoding="utf-8")
        fm, _, _ = en.parse_frontmatter(raw, "20270101-102000-prefixed-note.md")
        assert fm is not None
        self.assertEqual(fm["title"], "prefixed-note")

    def test_wikilink_to_private_note_aborts_and_redacts_in_ci(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100500\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Accidental link to [[secret-canary]].\n",
        )

        # Default (CI-safe): error must NOT leak private note filename/title
        with self.assertRaises(en.ExportError) as ctx:
            en.export_vault(self.vault, self.staging, self.manifest, verbose_private=False)
        self.assertIn("public-post.md", str(ctx.exception))
        self.assertNotIn("secret-canary", str(ctx.exception))

        # Verbose (local): shows offending target
        with self.assertRaises(en.ExportError) as ctx_verbose:
            en.export_vault(self.vault, self.staging, self.manifest, verbose_private=True)
        self.assertIn("secret-canary", str(ctx_verbose.exception))

    def test_markdown_link_to_private_note_aborts(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100500\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Markdown link [bad](./secret-canary.md).\n",
        )
        with self.assertRaises(en.ExportError):
            en.export_vault(self.vault, self.staging, self.manifest)

    def test_link_to_ignored_system_file_aborts(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100500\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Should not link to [[AGENTS]].\n",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("AGENTS.md", str(ctx.exception))

    def test_missing_or_invalid_id_fails_closed(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Missing id.\n",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("invalid id", str(ctx.exception))

        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270230-120000\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Impossible calendar date.\n",
        )
        with self.assertRaises(en.ExportError) as ctx2:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("out-of-range", str(ctx2.exception))

    def test_duplicate_public_id_fails_closed(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100000\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Same id as index.md.\n",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("Duplicate public post id", str(ctx.exception))

    def test_string_or_unsupported_publish_sns_fails_closed(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100500\n"
            "publish_sns: gh-pages\n"
            "---\n\n"
            "String instead of list.\n",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("YAML array", str(ctx.exception))

        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100500\n"
            "publish_sns: [gh-pages, blog]\n"
            "---\n\n"
            "Retired target blog.\n",
        )
        with self.assertRaises(en.ExportError) as ctx2:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("unsupported publish_sns", str(ctx2.exception))

    def test_missing_public_index_fails_closed(self) -> None:
        self._create_base_vault()
        (self.vault / "index.md").unlink()
        with self.assertRaises(en.ExportError) as ctx:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("index.md", str(ctx.exception))

    def test_staging_check_catches_injected_internal_field_and_private_id(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100500\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Clean body.\n",
        )
        en.export_vault(self.vault, self.staging, self.manifest)

        # Inject forbidden field and private id into staging file
        write_file(
            self.staging / "public-post.md",
            "---\n"
            "title: public-post\n"
            "date: 2027-01-01T10:05:00+08:00\n"
            "publish: true\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Leaked private id 20270101-101500.\n",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.check_staging(self.staging, self.manifest, verbose_private=False)
        msg = str(ctx.exception)
        self.assertIn("forbidden_frontmatter_keys", msg)
        self.assertIn("private_title_leak", msg)
        self.assertNotIn("20270101-101500", msg)

    def test_artifact_check_passes_clean_and_catches_leaks(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "id: 20270101-100500\n"
            "publish_sns: [gh-pages]\n"
            "---\n\n"
            "Clean body with ![[assets/pub-img.svg]].\n",
        )
        en.export_vault(self.vault, self.staging, self.manifest)

        # Create clean mock Quartz build output
        write_file(self.artifact / "index.html", "<html><body>FireWolf Notes</body></html>")
        write_file(
            self.artifact / "public-post.html",
            "<html><body>public-post</body></html>",
        )
        write_file(self.artifact / "assets" / "pub-img.svg", "<svg>ok</svg>")
        write_file(
            self.artifact / "static" / "contentIndex.json",
            json.dumps(
                {
                    "index": {"title": "FireWolf Notes", "content": "Welcome"},
                    "public-post": {"title": "public-post", "content": "Clean body"},
                }
            ),
        )
        write_file(self.artifact / "index.xml", "<rss><item><title>public-post</title></item></rss>")
        write_file(self.artifact / "sitemap.xml", "<urlset><url><loc>https://example.com/</loc></url></urlset>")

        # Clean artifact passes
        en.check_artifact(self.artifact, self.manifest)

        # Leak private id into RSS -> must fail and redact in CI mode
        write_file(
            self.artifact / "index.xml",
            "<rss><item><title>20270101-101500</title></item></rss>",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.check_artifact(self.artifact, self.manifest, verbose_private=False)
        self.assertIn("index.xml", str(ctx.exception))
        self.assertNotIn("20270101-101500", str(ctx.exception))

        # Restore RSS, leak unreferenced attachment -> must fail
        write_file(self.artifact / "index.xml", "<rss></rss>")
        write_file(self.artifact / "assets" / "priv-img.svg", "<svg>secret</svg>")
        with self.assertRaises(en.ExportError) as ctx_att:
            en.check_artifact(self.artifact, self.manifest)
        self.assertIn("unreferenced_attachment_in_artifact", str(ctx_att.exception))


if __name__ == "__main__":
    unittest.main()
