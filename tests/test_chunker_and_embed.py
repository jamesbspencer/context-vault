"""Tests for memd.chunker and memd.embed (fake embedder)."""

from memd import chunker, embed


def test_clean_strips_control_and_zero_width_chars():
    raw = "hello\x00\u200b\u202eworld\r\nline2\tindented"
    assert chunker.clean(raw) == "helloworld\nline2\tindented"


def test_chunk_markdown_tracks_headings_and_keeps_fences():
    md = "# Guide\n\n## Setup\n\n```python\n# not a heading\nprint(1)\n```\n\nParagraph text."
    chunks = chunker.chunk_markdown(md)
    assert len(chunks) == 1
    assert chunks[0].heading_path == "Guide › Setup"
    assert "# not a heading" in chunks[0].text


def test_chunk_markdown_splits_oversized_paragraphs():
    long_para = " ".join(f"word{i}" for i in range(600))
    chunks = chunker.chunk_markdown(f"# Big\n\n{long_para}", target=100, overlap=20)
    assert len(chunks) > 1
    assert all(c.heading_path == "Big" for c in chunks)


def test_fake_embedder_deterministic_and_384_dim():
    emb = embed.create("fake", "unused", None)
    v1 = emb.query("hello world")
    v2 = emb.query("hello world")
    assert len(v1) == embed.DIM == 384
    assert v1 == v2
    assert len(emb.passages(["a", "b"])) == 2
