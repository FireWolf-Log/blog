#!/usr/bin/env python3
"""Fail-closed exporter and privacy-leak checker for blog-vault -> Quartz/GitHub Pages.

Security boundaries:
- Scans blog-vault from its repository root with an explicit ignore list for
  non-note system directories and root system files.
- Exports ONLY notes whose `publish_sns` YAML array contains `gh-pages` and
  that carry a valid required `id` (`YYYYMMDD-HHmmss`, Taiwan `+08:00`).
- Rebuilds minimal Quartz frontmatter (`title`, `date`, `publish: true`)
  derived from filename and `id`; strips all internal fields (`publish_sns`,
  `id`, etc.).
- Aborts the entire batch if any public note links to a private note or ignored
  system file, or attempts path traversal.
- Copies ONLY attachments referenced by exported public notes.
- Verifies both staging and Quartz build artifacts for privacy leaks.
- Never prints private note filenames, IDs, or titles to stdout/stderr unless
  `--verbose-private` is explicitly passed (safe for public CI logs).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import yaml

# Top-level system directories in blog-vault that are NOT Obsidian notes.
# Excluded from BOTH export and the private-note leak-check denylist.
IGNORED_TOP_DIRS: frozenset[str] = frozenset(
    {
        "site",
        "scripts",
        "docs",
        "node_modules",
    }
)

# Root-level system Markdown files in blog-vault (case-insensitive match).
# Excluded from BOTH export and the private-note leak-check denylist so terms
# like "README" or "AGENTS" never trigger false positives.
IGNORED_ROOT_FILES: frozenset[str] = frozenset(
    {
        "readme.md",
        "agents.md",
        "memory.md",
        "mvp-iteration-roadmap.md",
        "社群貼文備份系統－需求規格與技術方案.md",
        "claude.md",
        "license.md",
        "changelog.md",
        "plan.md",
    }
)

# Fixed allowlist for `publish_sns` shared with blog-vault (Cloudflare Pages + SNS).
ALLOWED_PLATFORMS: frozenset[str] = frozenset(
    {
        "cf-pages",
        "gh-pages",
        "fb",
        "ig",
        "threads",
        "kemori",
    }
)
GH_PAGES_TARGET = "gh-pages"
ID_PATTERN = re.compile(r"^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})$")
TAIWAN_OFFSET = "+08:00"
DEFAULT_INDEX_TITLE = "FireWolf Notes"

# Strict allowlist of frontmatter keys emitted into Quartz staging.
ALLOWED_FRONTMATTER_KEYS: tuple[str, ...] = (
    "title",
    "date",
)

# Internal fields that must never survive into staging or Quartz output.
FORBIDDEN_INTERNAL_KEYS: frozenset[str] = frozenset(
    {
        "publish_sns",
        "visibility",
        "syndicate",
        "posted",
        "draft",
    }
)

FRONTMATTER_RE = re.compile(
    r"\A---\r?\n(.*?)\r?\n(?:---|\.\.\.)(?:\r?\n|\Z)",
    re.DOTALL,
)
EMPTY_FRONTMATTER_RE = re.compile(r"\A---\r?\n(?:---|\.\.\.)(?:\r?\n|\Z)")

WIKILINK_RE = re.compile(r"(!?)\[\[([^\[\]\n]+)\]\]")
MDLINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)\n]+)\)")
INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+\1")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

EXTERNAL_SCHEMES = ("http://", "https://", "mailto:", "tel:", "data:", "javascript:")


class ExportError(Exception):
    """Raised when an export or leak-check rule fails closed."""


def is_ignored_relpath(rel_path: Path) -> bool:
    """Return True if rel_path belongs to ignored system dirs or root system files."""
    parts = rel_path.parts
    if not parts:
        return True
    # Any dot-prefixed directory or file (.git, .github, .obsidian, .trash, .DS_Store, ...)
    if any(part.startswith(".") for part in parts):
        return True
    if parts[0].lower() in IGNORED_TOP_DIRS:
        return True
    if len(parts) == 1 and parts[0].lower() in IGNORED_ROOT_FILES:
        return True
    return False


def parse_frontmatter(raw_text: str, rel_posix: str) -> tuple[dict[str, Any] | None, str, bool]:
    """Parse YAML frontmatter from raw Markdown text.

    Returns (frontmatter_dict_or_none, body_text, had_parse_error).
    If a file appears to declare `publish_sns` targeting `gh-pages` but its YAML
    is malformed, raises ExportError so broken public posts fail loudly rather
    than silently.
    """
    text = raw_text.lstrip("\ufeff")
    if EMPTY_FRONTMATTER_RE.match(text):
        match = EMPTY_FRONTMATTER_RE.match(text)
        assert match is not None
        return {}, text[match.end() :], False

    match = FRONTMATTER_RE.match(text)
    if not match:
        return None, text, False

    raw_yaml = match.group(1)
    body = text[match.end() :]
    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        if re.search(r"^\s*publish_sns\s*:", raw_yaml, re.MULTILINE) and re.search(
            r"\bgh-pages\b", raw_yaml, re.IGNORECASE
        ):
            raise ExportError(
                f"Malformed YAML frontmatter in gh-pages note '{rel_posix}': {exc}"
            ) from exc
        return None, body, True

    if parsed is None:
        return {}, body, False
    if not isinstance(parsed, dict):
        return None, body, True
    return parsed, body, False


def is_exportable_public(fm: dict[str, Any] | None, rel_posix: str) -> bool:
    """Fail-closed eligibility check: `publish_sns` is a YAML array containing `gh-pages`."""
    if not isinstance(fm, dict):
        return False

    raw_publish_sns = fm.get("publish_sns")
    if raw_publish_sns is None:
        return False

    if isinstance(raw_publish_sns, str):
        if raw_publish_sns.strip().lower() == GH_PAGES_TARGET:
            raise ExportError(
                f"Note '{rel_posix}' sets publish_sns as a string. "
                "Use a YAML array instead, e.g. publish_sns: [gh-pages]."
            )
        return False

    if not isinstance(raw_publish_sns, list):
        return False

    normalized = [
        str(item).strip().lower()
        for item in raw_publish_sns
        if item is not None and str(item).strip()
    ]
    if GH_PAGES_TARGET not in normalized:
        return False

    invalid = sorted({platform for platform in normalized if platform not in ALLOWED_PLATFORMS})
    if invalid:
        allowed_str = ", ".join(sorted(ALLOWED_PLATFORMS))
        raise ExportError(
            f"Public note '{rel_posix}' has unsupported publish_sns target(s): "
            f"{', '.join(invalid)}. Allowed values: {allowed_str}."
        )

    return True


def parse_post_id(raw_id: Any, rel_posix: str) -> tuple[str, str]:
    """Validate required `id` (`YYYYMMDD-HHmmss`) and derive ISO 8601 date (+08:00)."""
    post_id = "" if raw_id is None else str(raw_id).strip()
    match = ID_PATTERN.match(post_id)
    if not match:
        raise ExportError(
            f"Public note '{rel_posix}' has missing or invalid id '{post_id}'. "
            "Expected format: YYYYMMDD-HHmmss (e.g. 20270101-120000)."
        )

    y, m, d, hh, mm, ss = (int(part) for part in match.groups())
    try:
        datetime.datetime(y, m, d, hh, mm, ss)
    except ValueError as exc:
        raise ExportError(
            f"Public note '{rel_posix}' has an out-of-range timestamp id '{post_id}'."
        ) from exc

    iso_date = f"{y:04d}-{m:02d}-{d:02d}T{hh:02d}:{mm:02d}:{ss:02d}{TAIWAN_OFFSET}"
    return post_id, iso_date


def derive_title(post_id: str, rel_path: Path) -> str:
    """Derive Quartz display title from filename stem (or site title for index.md)."""
    if rel_path.as_posix().lower() == "index.md":
        return DEFAULT_INDEX_TITLE

    stem = rel_path.stem.strip()
    if not stem or stem == post_id:
        return post_id

    prefix = f"{post_id}-"
    if stem.startswith(prefix):
        without_prefix = stem[len(prefix) :].strip()
        if without_prefix:
            return without_prefix
    return stem


def build_sanitized_frontmatter(
    fm: dict[str, Any], rel_path: Path
) -> tuple[str, dict[str, Any]]:
    """Validate `id`, derive Quartz frontmatter (`title`, `date`), and inject `publish: true`."""
    rel_posix = rel_path.as_posix()
    post_id, iso_date = parse_post_id(fm.get("id"), rel_posix)
    title = derive_title(post_id, rel_path)
    sanitized: dict[str, Any] = {
        "title": title,
        "date": iso_date,
        "publish": True,
    }
    return post_id, sanitized


def render_markdown(frontmatter: dict[str, Any], body: str) -> str:
    yaml_str = yaml.safe_dump(
        frontmatter,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).rstrip("\n")
    body_clean = body.lstrip("\r\n")
    if body_clean:
        return f"---\n{yaml_str}\n---\n\n{body_clean}"
    return f"---\n{yaml_str}\n---\n"


def strip_code_preserving_lines(body: str) -> list[tuple[int, str]]:
    """Return (1-based line_no, text) with fenced code blocks and inline code blanked."""
    result: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for idx, line in enumerate(body.splitlines(), start=1):
        m = FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                result.append((idx, ""))
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
                result.append((idx, ""))
                continue
        if in_fence:
            result.append((idx, ""))
            continue
        cleaned = INLINE_CODE_RE.sub("", line)
        result.append((idx, cleaned))
    return result


def parse_md_destination(raw_dest: str) -> str:
    """Extract destination path from Markdown link/image parentheses."""
    dest = raw_dest.strip()
    if not dest:
        return ""
    if dest.startswith("<"):
        end = dest.find(">")
        if end != -1:
            return dest[1:end].strip()
    # Strip optional title after whitespace: path "title" or path 'title'
    dest = re.split(r'\s+(?=["\'])', dest, maxsplit=1)[0].strip()
    return dest


def extract_local_links(body: str) -> list[tuple[int, str, bool, str]]:
    """Extract local wikilinks and markdown links outside code blocks.

    Returns list of (line_no, clean_target, is_embed, kind['wiki'|'md']).
    """
    links: list[tuple[int, str, bool, str]] = []
    for line_no, line in strip_code_preserving_lines(body):
        if not line:
            continue
        for match in WIKILINK_RE.finditer(line):
            is_embed = match.group(1) == "!"
            raw_inner = match.group(2).strip()
            target = raw_inner.split("|", 1)[0].strip()
            target = target.split("#", 1)[0].strip()
            if not target:
                continue
            links.append((line_no, unquote(target), is_embed, "wiki"))

        # Remove wikilinks before scanning standard Markdown links so ![[x]] isn't re-matched
        line_wo_wiki = WIKILINK_RE.sub("", line)
        for match in MDLINK_RE.finditer(line_wo_wiki):
            is_embed = match.group(1) == "!"
            dest = parse_md_destination(match.group(3))
            if not dest or dest.startswith("#"):
                continue
            if dest.lower().startswith(EXTERNAL_SCHEMES):
                continue
            dest = dest.split("#", 1)[0].split("?", 1)[0].strip()
            if not dest:
                continue
            links.append((line_no, unquote(dest), is_embed, "md"))
    return links


class VaultIndex:
    """Index of all files in blog-vault for Obsidian-compatible link resolution."""

    def __init__(self, source_root: Path) -> None:
        self.source_root = source_root.resolve()
        self.public_md: set[str] = set()
        self.private_md: set[str] = set()
        self.attachments: set[str] = set()
        self.ignored_files: set[str] = set()

        # Case-insensitive and shortest-path lookup maps
        self._path_lower_map: dict[str, str] = {}
        self._md_stem_map: dict[str, list[str]] = {}
        self._asset_name_map: dict[str, list[str]] = {}

    def register(self, rel_posix: str, category: str) -> None:
        if category == "public_md":
            self.public_md.add(rel_posix)
        elif category == "private_md":
            self.private_md.add(rel_posix)
        elif category == "attachment":
            self.attachments.add(rel_posix)
        elif category == "ignored":
            self.ignored_files.add(rel_posix)
        else:
            raise ValueError(f"Unknown category: {category}")

        self._path_lower_map[rel_posix.lower()] = rel_posix
        p = Path(rel_posix)
        if category in ("public_md", "private_md", "ignored") and p.suffix.lower() == ".md":
            self._md_stem_map.setdefault(p.stem.lower(), []).append(rel_posix)
        elif category == "attachment":
            self._asset_name_map.setdefault(p.name.lower(), []).append(rel_posix)

    def classify(self, rel_posix: str) -> str:
        if rel_posix in self.public_md:
            return "public_md"
        if rel_posix in self.private_md:
            return "private_md"
        if rel_posix in self.attachments:
            return "attachment"
        return "ignored"

    def resolve_link(
        self,
        source_note_rel: str,
        target: str,
        kind: str,
    ) -> tuple[str, str | None]:
        """Resolve a link target from source_note_rel.

        Returns (status, resolved_rel_posix_or_none) where status is one of:
        'public_md', 'private_md', 'attachment', 'ignored', 'traversal', 'unresolved'.
        """
        norm_target = target.replace("\\", "/").strip()
        if not norm_target:
            return "unresolved", None

        note_dir = (self.source_root / source_note_rel).parent

        # Build candidate paths to test inside source_root
        candidates: list[Path] = []
        if norm_target.startswith("/"):
            stripped = norm_target.lstrip("/")
            candidates.append(self.source_root / stripped)
        elif norm_target.startswith("./") or norm_target.startswith("../"):
            candidates.append(note_dir / norm_target)
        else:
            # Try relative to current note folder first, then vault root
            candidates.append(note_dir / norm_target)
            candidates.append(self.source_root / norm_target)

        # Also try adding .md if target has no extension
        expanded: list[Path] = []
        for cand in candidates:
            expanded.append(cand)
            if not cand.suffix:
                expanded.append(cand.with_suffix(".md"))

        for cand in expanded:
            resolved = cand.resolve()
            if not resolved.is_relative_to(self.source_root):
                return "traversal", None
            rel_posix = resolved.relative_to(self.source_root).as_posix()
            hit = self._path_lower_map.get(rel_posix.lower())
            if hit is not None:
                return self.classify(hit), hit

        # Obsidian shortest-path resolution (especially for wikilinks without folder prefix)
        if "/" not in norm_target:
            target_lower = norm_target.lower()
            stem_key = target_lower[:-3] if target_lower.endswith(".md") else target_lower
            md_hits = self._md_stem_map.get(stem_key, [])
            if md_hits:
                # Fail closed: if ANY match with this stem is private or ignored, report it
                for hit in md_hits:
                    if hit in self.private_md:
                        return "private_md", hit
                for hit in md_hits:
                    if hit in self.public_md:
                        return "public_md", hit
                return "ignored", md_hits[0]

            asset_hits = self._asset_name_map.get(target_lower, [])
            if asset_hits:
                return "attachment", asset_hits[0]
        elif kind == "wiki":
            # Wikilink with partial subpath like folder/note
            t_low = norm_target.lower()
            for suffix in ("", ".md"):
                hit = self._path_lower_map.get(t_low + suffix)
                if hit is not None:
                    return self.classify(hit), hit

        return "unresolved", None


def collect_private_strings(fm: dict[str, Any] | None, rel_path: Path) -> tuple[list[str], str]:
    """Collect private note IDs/titles/aliases and filename stem for leak checking."""
    tokens: list[str] = []
    if isinstance(fm, dict):
        raw_id = fm.get("id")
        if raw_id is not None:
            id_str = str(raw_id).strip()
            if id_str:
                tokens.append(id_str)
        title = fm.get("title")
        if isinstance(title, str) and title.strip():
            tokens.append(title.strip())
        aliases = fm.get("aliases")
        if isinstance(aliases, str) and aliases.strip():
            tokens.append(aliases.strip())
        elif isinstance(aliases, list):
            for item in aliases:
                if isinstance(item, str) and item.strip():
                    tokens.append(item.strip())
    return tokens, rel_path.stem


def export_vault(
    source_dir: Path,
    staging_dir: Path,
    manifest_path: Path,
    verbose_private: bool = False,
    summary_file: Path | None = None,
) -> dict[str, Any]:
    """Export eligible public notes and referenced attachments into staging_dir."""
    source_root = source_dir.resolve()
    if not source_root.is_dir():
        raise ExportError(f"Source directory does not exist: {source_root}")

    index = VaultIndex(source_root)
    public_entries: list[dict[str, Any]] = []
    seen_public_ids: dict[str, str] = {}
    private_paths: list[str] = []
    private_titles_set: set[str] = set()
    private_stems_set: set[str] = set()
    ignored_count = 0

    all_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(source_root):
        rel_dir = Path(dirpath).relative_to(source_root)
        # Prune heavy ignored/build directories while keeping top-level ignored files indexed.
        pruned_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in {".git", "node_modules", ".astro"}:
                continue
            if rel_dir.parts == ("site",) and d == "dist":
                continue
            pruned_dirs.append(d)
        dirnames[:] = pruned_dirs
        for fname in sorted(filenames):
            all_files.append(Path(dirpath) / fname)

    for file_path in sorted(all_files):
        rel_path = file_path.relative_to(source_root)
        rel_posix = rel_path.as_posix()

        if is_ignored_relpath(rel_path):
            ignored_count += 1
            index.register(rel_posix, "ignored")
            continue

        if file_path.suffix.lower() != ".md":
            index.register(rel_posix, "attachment")
            continue

        raw_text = file_path.read_text(encoding="utf-8")
        fm, body, _ = parse_frontmatter(raw_text, rel_posix)

        if is_exportable_public(fm, rel_posix):
            assert fm is not None
            post_id, sanitized_fm = build_sanitized_frontmatter(fm, rel_path)
            if post_id in seen_public_ids:
                raise ExportError(
                    f"Duplicate public post id '{post_id}' in '{rel_posix}' and '{seen_public_ids[post_id]}'."
                )
            seen_public_ids[post_id] = rel_posix
            index.register(rel_posix, "public_md")
            public_entries.append(
                {
                    "id": post_id,
                    "path": rel_posix,
                    "stem": rel_path.stem,
                    "title": str(sanitized_fm["title"]),
                    "frontmatter": sanitized_fm,
                    "body": body,
                }
            )
        else:
            index.register(rel_posix, "private_md")
            private_paths.append(rel_posix)
            titles, stem = collect_private_strings(fm, rel_path)
            for t in titles:
                private_titles_set.add(t)
            if stem:
                private_stems_set.add(stem)

    if not public_entries:
        raise ExportError(
            "No public notes (publish_sns containing 'gh-pages') found to export; aborting."
        )

    public_paths = {entry["path"] for entry in public_entries}
    if "index.md" not in public_paths:
        raise ExportError(
            "Required homepage 'index.md' with 'publish_sns' containing 'gh-pages' "
            "was not found at blog-vault root."
        )

    # Scan links in every public note; abort entire batch on any disallowed link
    link_violations: list[str] = []
    referenced_attachments: set[str] = set()

    for entry in public_entries:
        src_rel = entry["path"]
        for line_no, target, _is_embed, kind in extract_local_links(entry["body"]):
            status, resolved = index.resolve_link(src_rel, target, kind)
            if status == "private_md":
                if verbose_private:
                    link_violations.append(
                        f"{src_rel}:{line_no}: links to private note '{resolved}' (via '{target}')"
                    )
                else:
                    link_violations.append(
                        f"{src_rel}:{line_no}: links to a non-public note "
                        "(target redacted in CI logs; run locally with --verbose-private to inspect)"
                    )
            elif status == "ignored":
                link_violations.append(
                    f"{src_rel}:{line_no}: links to ignored repository system file '{resolved}'"
                )
            elif status == "traversal":
                link_violations.append(
                    f"{src_rel}:{line_no}: link attempts path traversal outside vault root"
                )
            elif status == "attachment" and resolved is not None:
                referenced_attachments.add(resolved)

    if link_violations:
        details = "\n  - ".join(link_violations)
        raise ExportError(
            f"Disallowed links detected in public notes ({len(link_violations)}):\n  - {details}"
        )

    # Exclude any private stem/title that happens to exactly equal an exported public title/stem
    public_titles_lower = {e["title"].lower() for e in public_entries}
    public_stems_lower = {e["stem"].lower() for e in public_entries}
    filtered_private_titles = sorted(
        t for t in private_titles_set if t.lower() not in public_titles_lower
    )
    filtered_private_stems = sorted(
        s for s in private_stems_set if s.lower() not in public_stems_lower
    )

    # Write clean staging directory
    staging_root = staging_dir.resolve()
    if staging_root.exists():
        shutil.rmtree(staging_root)
    staging_root.mkdir(parents=True, exist_ok=True)

    for entry in public_entries:
        dest_file = staging_root / entry["path"]
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_text(
            render_markdown(entry["frontmatter"], entry["body"]),
            encoding="utf-8",
        )

    for att_rel in sorted(referenced_attachments):
        src_att = source_root / att_rel
        dest_att = staging_root / att_rel
        dest_att.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_att, dest_att)

    unreferenced_attachments = sorted(index.attachments - referenced_attachments)

    manifest = {
        "public_notes": [
            {"path": e["path"], "title": e["title"], "stem": e["stem"]}
            for e in public_entries
        ],
        "referenced_attachments": sorted(referenced_attachments),
        "unreferenced_attachments": unreferenced_attachments,
        "ignored_files_count": ignored_count,
        "private_notes_count": len(private_paths),
        "private_paths": sorted(private_paths),
        "private_stems": filtered_private_stems,
        "private_titles": filtered_private_titles,
    }

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Print public-safe summary (never prints private note names/titles)
    report_lines = [
        "### Quartz Export Report",
        f"- Exported public notes: **{len(public_entries)}**",
        f"- Copied referenced attachments: **{len(referenced_attachments)}**",
        f"- Withheld private notes (checked in leak check): **{len(private_paths)}**",
        f"- Excluded unreferenced attachments: **{len(unreferenced_attachments)}**",
        f"- Ignored system files: **{ignored_count}**",
        "",
        "#### Exported Public Notes",
    ]
    for e in public_entries:
        report_lines.append(f"- `{e['path']}` — {e['title']}")
    if referenced_attachments:
        report_lines.append("")
        report_lines.append("#### Copied Attachments")
        for att in sorted(referenced_attachments):
            report_lines.append(f"- `{att}`")

    report_text = "\n".join(report_lines) + "\n"
    print(report_text)

    if summary_file is not None:
        with summary_file.open("a", encoding="utf-8") as fh:
            fh.write(report_text + "\n")

    return manifest


def _contains_term(haystack: str, term: str, *, is_stem: bool = False) -> bool:
    """Check if term appears in haystack with boundary awareness for ASCII words."""
    if not term:
        return False
    # For pure ASCII alphanumeric stems (no hyphen/underscore/space), require word boundaries
    # to avoid false positives like 'note' inside 'footnote'.
    if is_stem and re.fullmatch(r"[A-Za-z0-9]+", term):
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", re.IGNORECASE)
        return pattern.search(haystack) is not None
    return term.lower() in haystack.lower()


def _strip_html_scripts_and_styles(html_text: str) -> str:
    """Remove <script> and <style> blocks from HTML while preserving head/meta/body."""
    cleaned = re.sub(r"<script\b[^>]*>.*?</script>", " ", html_text, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<style\b[^>]*>.*?</style>", " ", cleaned, flags=re.IGNORECASE | re.DOTALL)
    return cleaned


def _format_violation(
    rel_file: str,
    category: str,
    secret_term: str | None,
    verbose_private: bool,
) -> str:
    if verbose_private and secret_term is not None:
        return f"{rel_file}: {category} matched '{secret_term}'"
    return f"{rel_file}: {category} (details redacted; re-run locally with --verbose-private)"


def check_staging(
    staging_dir: Path,
    manifest_path: Path,
    verbose_private: bool = False,
) -> None:
    """Verify staging directory contains only sanitized public notes and no leaks."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    staging_root = staging_dir.resolve()
    if not staging_root.is_dir():
        raise ExportError(f"Staging directory does not exist: {staging_root}")

    expected_notes = {item["path"] for item in manifest["public_notes"]}
    expected_attachments = set(manifest["referenced_attachments"])
    private_titles: list[str] = manifest["private_titles"]
    private_stems: list[str] = manifest["private_stems"]
    allowed_keys = set(ALLOWED_FRONTMATTER_KEYS) | {"publish"}

    violations: list[str] = []
    seen_files: set[str] = set()

    for file_path in sorted(p for p in staging_root.rglob("*") if p.is_file()):
        rel_posix = file_path.relative_to(staging_root).as_posix()
        seen_files.add(rel_posix)

        if file_path.suffix.lower() == ".md":
            if rel_posix not in expected_notes:
                violations.append(f"{rel_posix}: unexpected_markdown_in_staging")
                continue

            text = file_path.read_text(encoding="utf-8")
            fm, body, had_error = parse_frontmatter(text, rel_posix)
            if had_error or fm is None:
                violations.append(f"{rel_posix}: invalid_staging_frontmatter")
                continue

            extra_keys = set(fm.keys()) - allowed_keys
            if extra_keys:
                violations.append(
                    f"{rel_posix}: forbidden_frontmatter_keys ({', '.join(sorted(extra_keys))})"
                )
            if fm.get("publish") is not True:
                violations.append(f"{rel_posix}: missing_publish_true")

            for title in private_titles:
                if _contains_term(text, title, is_stem=False):
                    violations.append(
                        _format_violation(rel_posix, "private_title_leak", title, verbose_private)
                    )
            for stem in private_stems:
                if _contains_term(body, stem, is_stem=True):
                    violations.append(
                        _format_violation(rel_posix, "private_stem_leak", stem, verbose_private)
                    )
        else:
            if rel_posix not in expected_attachments:
                violations.append(f"{rel_posix}: unexpected_attachment_in_staging")

    missing_notes = expected_notes - seen_files
    for missing in sorted(missing_notes):
        violations.append(f"{missing}: expected_public_note_missing")

    if violations:
        details = "\n  - ".join(violations)
        raise ExportError(f"Staging leak check FAILED ({len(violations)} issues):\n  - {details}")

    print(
        f"Staging leak check PASSED: {len(expected_notes)} public notes, "
        f"{len(expected_attachments)} attachments, "
        f"{manifest['private_notes_count']} private notes verified absent."
    )


def _slug_variants(rel_md_path: str) -> set[str]:
    """Return possible Quartz output path forms (without extension) for a markdown path."""
    no_ext = rel_md_path[:-3] if rel_md_path.lower().endswith(".md") else rel_md_path
    variants = {
        no_ext.lower(),
        no_ext.replace(" ", "-").lower(),
    }
    return variants


def check_artifact(
    artifact_dir: Path,
    manifest_path: Path,
    verbose_private: bool = False,
) -> None:
    """Verify Quartz built artifact directory for privacy leaks and completeness."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifact_root = artifact_dir.resolve()
    if not artifact_root.is_dir():
        raise ExportError(f"Artifact directory does not exist: {artifact_root}")

    private_paths: list[str] = manifest["private_paths"]
    private_titles: list[str] = manifest["private_titles"]
    private_stems: list[str] = manifest["private_stems"]
    unreferenced_attachments: list[str] = manifest["unreferenced_attachments"]
    public_notes: list[dict[str, str]] = manifest["public_notes"]

    private_path_variants: dict[str, str] = {}
    for p in private_paths:
        for v in _slug_variants(p):
            private_path_variants[v] = p

    unreferenced_lower = {a.lower(): a for a in unreferenced_attachments}

    violations: list[str] = []
    html_rel_paths_lower: set[str] = set()

    for file_path in sorted(p for p in artifact_root.rglob("*") if p.is_file()):
        rel_posix = file_path.relative_to(artifact_root).as_posix()
        rel_lower = rel_posix.lower()

        # 1. Check for unreferenced attachments present in artifact
        if rel_lower in unreferenced_lower:
            violations.append(
                _format_violation(
                    rel_posix,
                    "unreferenced_attachment_in_artifact",
                    unreferenced_lower[rel_lower],
                    verbose_private,
                )
            )
            continue

        # 2. Check if output HTML path matches any private note path
        if rel_lower.endswith(".html"):
            html_rel_paths_lower.add(rel_lower)
            candidate_slug = rel_lower[:-5]
            if candidate_slug.endswith("/index"):
                candidate_slug = candidate_slug[: -len("/index")]
            if candidate_slug in private_path_variants:
                violations.append(
                    _format_violation(
                        rel_posix,
                        "private_page_rendered",
                        private_path_variants[candidate_slug],
                        verbose_private,
                    )
                )

        # 3. Inspect contentIndex.json structurally
        if rel_lower.endswith("contentindex.json"):
            try:
                content_index = json.loads(file_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                violations.append(f"{rel_posix}: unreadable_content_index ({exc})")
                continue

            if isinstance(content_index, dict):
                for slug_key, entry in content_index.items():
                    if str(slug_key).lower() in private_path_variants:
                        violations.append(
                            _format_violation(
                                rel_posix,
                                "private_slug_in_content_index",
                                str(slug_key),
                                verbose_private,
                            )
                        )
                    if isinstance(entry, dict):
                        for forbidden in FORBIDDEN_INTERNAL_KEYS:
                            if forbidden in entry:
                                violations.append(
                                    f"{rel_posix}: internal_field_in_content_index ({forbidden})"
                                )
                        entry_blob = json.dumps(entry, ensure_ascii=False)
                        for title in private_titles:
                            if _contains_term(entry_blob, title, is_stem=False):
                                violations.append(
                                    _format_violation(
                                        rel_posix,
                                        "private_title_in_content_index",
                                        title,
                                        verbose_private,
                                    )
                                )
                        for stem in private_stems:
                            if _contains_term(entry_blob, stem, is_stem=True):
                                violations.append(
                                    _format_violation(
                                        rel_posix,
                                        "private_stem_in_content_index",
                                        stem,
                                        verbose_private,
                                    )
                                )
            continue

        # 4. Scan HTML, RSS (index.xml), Sitemap (sitemap.xml), and JSON/TXT outputs
        suffix = file_path.suffix.lower()
        if suffix in {".html", ".xml", ".json", ".txt"}:
            try:
                raw = file_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            scan_text = _strip_html_scripts_and_styles(raw) if suffix == ".html" else raw

            for title in private_titles:
                if _contains_term(scan_text, title, is_stem=False):
                    violations.append(
                        _format_violation(rel_posix, "private_title_leak", title, verbose_private)
                    )
            for stem in private_stems:
                if _contains_term(scan_text, stem, is_stem=True):
                    violations.append(
                        _format_violation(rel_posix, "private_stem_leak", stem, verbose_private)
                    )

            # Ensure internal frontmatter property labels didn't render into Quartz note properties
            if suffix == ".html":
                for forbidden in sorted(FORBIDDEN_INTERNAL_KEYS):
                    if re.search(
                        rf'data-property-key=["\']{forbidden}["\']',
                        scan_text,
                        re.IGNORECASE,
                    ):
                        violations.append(
                            f"{rel_posix}: internal_property_rendered ({forbidden})"
                        )

    # 5. Sanity-check that every exported public note was actually rendered
    for note in public_notes:
        variants = _slug_variants(note["path"])
        found = any(
            (f"{v}.html" in html_rel_paths_lower) or (f"{v}/index.html" in html_rel_paths_lower)
            for v in variants
        )
        if not found:
            violations.append(f"{note['path']}: expected_public_page_not_rendered")

    if violations:
        details = "\n  - ".join(violations)
        raise ExportError(f"Artifact leak check FAILED ({len(violations)} issues):\n  - {details}")

    print(
        f"Artifact leak check PASSED: {len(public_notes)} public pages rendered, "
        f"{manifest['private_notes_count']} private notes & "
        f"{len(unreferenced_attachments)} unreferenced attachments verified absent."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fail-closed Quartz exporter and privacy-leak checker."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_export = sub.add_parser("export", help="Export public notes from blog-vault to staging.")
    p_export.add_argument("--source", required=True, type=Path, help="Path to blog-vault root.")
    p_export.add_argument("--staging", required=True, type=Path, help="Output staging directory.")
    p_export.add_argument(
        "--manifest", required=True, type=Path, help="Manifest JSON output path (outside staging)."
    )
    p_export.add_argument(
        "--summary-file", type=Path, default=None, help="Optional Markdown summary file (e.g. GITHUB_STEP_SUMMARY)."
    )
    p_export.add_argument(
        "--verbose-private",
        action="store_true",
        help="Show private note names on errors (LOCAL DEBUGGING ONLY; never use in public CI).",
    )

    p_stage = sub.add_parser("check-staging", help="Run leak check on staging directory.")
    p_stage.add_argument("--staging", required=True, type=Path)
    p_stage.add_argument("--manifest", required=True, type=Path)
    p_stage.add_argument("--verbose-private", action="store_true")

    p_art = sub.add_parser("check-artifact", help="Run leak check on Quartz build artifact.")
    p_art.add_argument("--artifact", required=True, type=Path)
    p_art.add_argument("--manifest", required=True, type=Path)
    p_art.add_argument("--verbose-private", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "export":
            export_vault(
                source_dir=args.source,
                staging_dir=args.staging,
                manifest_path=args.manifest,
                verbose_private=args.verbose_private,
                summary_file=args.summary_file,
            )
        elif args.command == "check-staging":
            check_staging(
                staging_dir=args.staging,
                manifest_path=args.manifest,
                verbose_private=args.verbose_private,
            )
        elif args.command == "check-artifact":
            check_artifact(
                artifact_dir=args.artifact,
                manifest_path=args.manifest,
                verbose_private=args.verbose_private,
            )
    except ExportError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
