from __future__ import annotations

import hashlib
from pathlib import Path

from evolva.project.manifest import ProjectSpec
from evolva.project.scanner import scan_anchor_report, scan_file_anchors, scan_surfaces


def _spec(root: Path, surfaces: dict[str, list[str]], safety: dict | None = None) -> ProjectSpec:
    return ProjectSpec(id="anchor-demo", name="Anchor Demo", root=root, surfaces=surfaces, safety=safety or {})


def _anchor_for(root: Path, rel_path: str, key: str = "prompt"):
    spec = _spec(root, {key: [rel_path]})
    files = scan_surfaces(spec)
    assert len(files) == 1
    return scan_file_anchors(files[0])


def test_markdown_headings_include_line_ranges_slugs_and_hash(tmp_path: Path):
    (tmp_path / "prompt.md").write_text(
        "\n".join(
            [
                "---",
                "title: Intro",
                "---",
                "# Hello World",
                "text a",
                "",
                "## Sub *bold*",
                "text b",
                "# Hello World",
                "text c",
            ]
        ),
        encoding="utf-8",
    )

    anchors = _anchor_for(tmp_path, "prompt.md")

    # Frontmatter is skipped; duplicate headings get a numeric slug suffix.
    assert [item.selector for item in anchors] == ["h1#hello-world", "h2#sub-bold", "h1#hello-world-2"]
    assert [(item.line_start, item.line_end) for item in anchors] == [(4, 6), (7, 8), (9, 10)]
    assert [item.level for item in anchors] == [1, 2, 1]
    first_section = "\n".join(["# Hello World", "text a", ""])
    assert anchors[0].content_hash == "sha256:" + hashlib.sha256(first_section.encode()).hexdigest()


def test_headings_inside_fenced_code_are_ignored(tmp_path: Path):
    (tmp_path / "prompt.md").write_text(
        "\n".join(["# Top", "```bash", "# not a heading", "```", "## After", "body"]),
        encoding="utf-8",
    )

    anchors = _anchor_for(tmp_path, "prompt.md")

    assert [item.title for item in anchors] == ["Top", "After"]
    assert [item.line_start for item in anchors] == [1, 5]


def test_markdown_without_headings_falls_back_to_paragraphs(tmp_path: Path):
    (tmp_path / "notes.md").write_text("alpha line\nbeta line\n\ngamma\n", encoding="utf-8")

    anchors = _anchor_for(tmp_path, "notes.md")

    assert [item.selector for item in anchors] == ["para:1", "para:2"]
    assert anchors[0].line_start == 1
    assert anchors[0].line_end == 2
    assert anchors[0].title == "alpha line"
    assert anchors[1].line_start == 4
    assert anchors[1].line_end == 4


def test_non_markdown_file_uses_paragraph_blocks(tmp_path: Path):
    (tmp_path / "agent.txt").write_text("line one\nline two\n\n\nline four\n", encoding="utf-8")

    anchors = _anchor_for(tmp_path, "agent.txt", key="prompt")

    assert [item.slug for item in anchors] == ["para-1", "para-2"]
    assert (anchors[0].line_start, anchors[0].line_end) == (1, 2)
    assert (anchors[1].line_start, anchors[1].line_end) == (5, 5)
    assert anchors[0].level is None


def test_scan_report_skips_denied_and_duplicate_paths(tmp_path: Path):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "a.md").write_text("# A\nbody\n", encoding="utf-8")
    (tmp_path / "prompts" / "secret.md").write_text("# Secret\nnope\n", encoding="utf-8")
    spec = _spec(
        tmp_path,
        {"prompt": ["prompts/*.md"], "alias": ["prompts/a.md"]},
        # deny_paths match a single path segment (PathGuard semantics), so the
        # file is skipped by its basename, not the full relative path.
        {"deny_paths": ["secret.md"]},
    )

    report = scan_anchor_report(spec)

    paths = [item["path"] for item in report["files"]]
    assert paths == ["prompts/a.md"]
    assert report["anchor_count"] == 1
    assert report["truncated"] is False
    assert report["files"][0]["anchors"][0]["selector"] == "h1#a"


def test_scan_report_truncates_deterministically(tmp_path: Path):
    (tmp_path / "a.md").write_text("# A\nbody\n\n# B\nbody\n\n# C\nbody\n", encoding="utf-8")

    report = scan_anchor_report(_spec(tmp_path, {"prompt": ["a.md"]}), max_anchors=2)

    assert report["truncated"] is True
    assert report["anchor_count"] == 2
    assert [item["title"] for item in report["files"][0]["anchors"]] == ["A", "B"]


def test_scan_report_skips_oversized_and_non_utf8_files(tmp_path: Path):
    (tmp_path / "big.md").write_text("# Big\n" + "x" * 200, encoding="utf-8")
    (tmp_path / "bad.md").write_bytes(b"\xff\xfe\x00bad")
    spec = _spec(tmp_path, {"prompt": ["big.md", "bad.md"]})

    report = scan_anchor_report(spec, max_bytes=50)

    assert report["files"] == []
    assert report["anchor_count"] == 0
