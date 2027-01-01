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

        # Public homepage + public note + referenced attachment
        write_file(
            self.vault / "index.md",
            "---\n"
            "title: Synthetic Home\n"
            "date: 2027-01-01\n"
            "visibility: public\n"
            "---\n\n"
            "Welcome! Read [[public-post]] and see README notes.\n",
        )
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "title: Public Synthetic Post\n"
            "date: 2027-01-01\n"
            "created: 2026-12-31\n"
            "tags:\n  - demo\n"
            "aliases:\n  - Demo Post\n"
            "description: Public test description\n"
            "visibility: public\n"
            "syndicate:\n  enabled: false\n"
            "posted:\n  fb: https://example.com/1\n"
            "custom_secret_field: should-be-stripped\n"
            "---\n\n"
            "Public body with attachment ![[assets/pub-img.svg]] and markdown ![alt](assets/pub-img.svg).\n\n"
            "Code block example should not trigger link error:\n\n"
            "```markdown\n"
            "[[secret-canary]]\n"
            "```\n\n"
            "Inline code `[[secret-canary]]` is also ignored.\n",
        )
        write_file(self.vault / "assets" / "pub-img.svg", "<svg>ok</svg>")

        # Private notes (explicit private, unmarked, draft: true) + unreferenced attachment
        write_file(
            self.vault / "secret-canary.md",
            "---\n"
            "title: Top Secret Canary 9988\n"
            "date: 2027-01-01\n"
            "visibility: private\n"
            "aliases:\n  - Hidden Alias 9988\n"
            "---\n\n"
            "Secret body ![[assets/priv-img.svg]].\n",
        )
        write_file(self.vault / "assets" / "priv-img.svg", "<svg>secret</svg>")
        write_file(self.vault / "unmarked-note.md", "No frontmatter at all.")
        write_file(
            self.vault / "draft-override.md",
            "---\n"
            "title: Public But Draft 7766\n"
            "date: 2027-01-01\n"
            "visibility: public\n"
            "draft: true\n"
            "---\n\n"
            "Should not be exported.\n",
        )

    def test_happy_path_export_and_staging_check(self) -> None:
        self._create_base_vault()
        manifest = en.export_vault(self.vault, self.staging, self.manifest)

        # Only public notes exported
        staged_files = sorted(
            p.relative_to(self.staging).as_posix()
            for p in self.staging.rglob("*")
            if p.is_file()
        )
        self.assertEqual(staged_files, ["assets/pub-img.svg", "index.md", "public-post.md"])

        # Frontmatter strictly sanitized with allowlist + publish: true
        raw_post = (self.staging / "public-post.md").read_text(encoding="utf-8")
        fm, _, err = en.parse_frontmatter(raw_post, "public-post.md")
        self.assertFalse(err)
        assert fm is not None
        self.assertEqual(
            set(fm.keys()),
            {"title", "date", "created", "tags", "aliases", "description", "publish"},
        )
        self.assertTrue(fm["publish"])
        self.assertNotIn("visibility", fm)
        self.assertNotIn("syndicate", fm)
        self.assertNotIn("posted", fm)
        self.assertNotIn("custom_secret_field", fm)

        # Ignored system docs are NOT in private denylist (so mentioning README in index.md passes)
        self.assertEqual(manifest["private_notes_count"], 3)
        self.assertNotIn("README", manifest["private_stems"])
        self.assertNotIn("AGENTS", manifest["private_stems"])

        # Note: public-post mentions [[secret-canary]] inside code block — check-staging checks body
        # Replace code-block mention of secret-canary with non-private name to verify clean pass
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "title: Public Synthetic Post\n"
            "date: 2027-01-01\n"
            "visibility: public\n"
            "syndicate:\n  enabled: false\n"
            "---\n\n"
            "Clean body with ![[assets/pub-img.svg]] and README mention.\n",
        )
        en.export_vault(self.vault, self.staging, self.manifest)
        en.check_staging(self.staging, self.manifest)

    def test_wikilink_to_private_note_aborts_and_redacts_in_ci(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "title: Public Synthetic Post\n"
            "date: 2027-01-01\n"
            "visibility: public\n"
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
            "title: Public Synthetic Post\n"
            "date: 2027-01-01\n"
            "visibility: public\n"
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
            "title: Public Synthetic Post\n"
            "date: 2027-01-01\n"
            "visibility: public\n"
            "---\n\n"
            "Should not link to [[AGENTS]].\n",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("AGENTS.md", str(ctx.exception))

    def test_missing_title_or_date_fails_closed(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "title: No Date Note\n"
            "visibility: public\n"
            "---\n\n"
            "Body.\n",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("date", str(ctx.exception))

    def test_missing_public_index_fails_closed(self) -> None:
        self._create_base_vault()
        (self.vault / "index.md").unlink()
        with self.assertRaises(en.ExportError) as ctx:
            en.export_vault(self.vault, self.staging, self.manifest)
        self.assertIn("index.md", str(ctx.exception))

    def test_staging_check_catches_injected_internal_field_and_private_title(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "title: Public Synthetic Post\n"
            "date: 2027-01-01\n"
            "visibility: public\n"
            "---\n\n"
            "Clean body.\n",
        )
        en.export_vault(self.vault, self.staging, self.manifest)

        # Inject forbidden field into staging file
        write_file(
            self.staging / "public-post.md",
            "---\n"
            "title: Public Synthetic Post\n"
            "date: 2027-01-01\n"
            "publish: true\n"
            "visibility: public\n"
            "---\n\n"
            "Leaked Top Secret Canary 9988.\n",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.check_staging(self.staging, self.manifest, verbose_private=False)
        msg = str(ctx.exception)
        self.assertIn("forbidden_frontmatter_keys", msg)
        self.assertIn("private_title_leak", msg)
        self.assertNotIn("Top Secret Canary 9988", msg)

    def test_artifact_check_passes_clean_and_catches_leaks(self) -> None:
        self._create_base_vault()
        write_file(
            self.vault / "public-post.md",
            "---\n"
            "title: Public Synthetic Post\n"
            "date: 2027-01-01\n"
            "visibility: public\n"
            "---\n\n"
            "Clean body with ![[assets/pub-img.svg]].\n",
        )
        en.export_vault(self.vault, self.staging, self.manifest)

        # Create clean mock Quartz build output
        write_file(self.artifact / "index.html", "<html><body>Synthetic Home</body></html>")
        write_file(
            self.artifact / "public-post.html",
            "<html><body>Public Synthetic Post</body></html>",
        )
        write_file(self.artifact / "assets" / "pub-img.svg", "<svg>ok</svg>")
        write_file(
            self.artifact / "static" / "contentIndex.json",
            json.dumps(
                {
                    "index": {"title": "Synthetic Home", "content": "Welcome"},
                    "public-post": {"title": "Public Synthetic Post", "content": "Clean body"},
                }
            ),
        )
        write_file(self.artifact / "index.xml", "<rss><item><title>Public Synthetic Post</title></item></rss>")
        write_file(self.artifact / "sitemap.xml", "<urlset><url><loc>https://example.com/</loc></url></urlset>")

        # Clean artifact passes
        en.check_artifact(self.artifact, self.manifest)

        # Leak private alias into RSS -> must fail
        write_file(
            self.artifact / "index.xml",
            "<rss><item><title>Hidden Alias 9988</title></item></rss>",
        )
        with self.assertRaises(en.ExportError) as ctx:
            en.check_artifact(self.artifact, self.manifest, verbose_private=False)
        self.assertIn("index.xml", str(ctx.exception))
        self.assertNotIn("Hidden Alias 9988", str(ctx.exception))

        # Restore RSS, leak unreferenced attachment -> must fail
        write_file(self.artifact / "index.xml", "<rss></rss>")
        write_file(self.artifact / "assets" / "priv-img.svg", "<svg>secret</svg>")
        with self.assertRaises(en.ExportError) as ctx_att:
            en.check_artifact(self.artifact, self.manifest)
        self.assertIn("unreferenced_attachment_in_artifact", str(ctx_att.exception))


if __name__ == "__main__":
    unittest.main()
