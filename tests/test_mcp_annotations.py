"""Verify all @mcp.tool definitions in memd/server.py declare explicit ToolAnnotations."""

import ast
from pathlib import Path

SERVER_PATH = Path(__file__).resolve().parent.parent / "memd" / "server.py"


def _parse_server() -> ast.Module:
    return ast.parse(SERVER_PATH.read_text(encoding="utf-8"))


def _mcp_tool_annotations() -> dict[str, dict[str, object]]:
    tree = _parse_server()
    found: dict[str, dict[str, object]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and isinstance(dec.func.value, ast.Name)
                and dec.func.value.id == "mcp"
                and dec.func.attr == "tool"
            ):
                ann_kw = next((kw for kw in dec.keywords if kw.arg == "annotations"), None)
                assert ann_kw is not None, f"{node.name} is missing annotations=..."
                assert isinstance(ann_kw.value, ast.Call) and isinstance(ann_kw.value.func, ast.Name)
                assert ann_kw.value.func.id == "_ann", f"{node.name} must use _ann(...) helper"
                assert ann_kw.value.args and isinstance(ann_kw.value.args[0], ast.Constant)
                kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in ann_kw.value.keywords if kw.arg}
                found[node.name] = {"title": ann_kw.value.args[0].value, **kwargs}
    return found


def test_ann_helper_sets_all_tool_annotations_explicitly():
    tree = _parse_server()
    ann_fn = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_ann"),
        None,
    )
    assert ann_fn is not None, "_ann helper not found"

    # All four keyword-only boolean flags must default to False
    kwonly = {arg.arg: ast.literal_eval(default) for arg, default in zip(ann_fn.args.kwonlyargs, ann_fn.args.kw_defaults, strict=True) if default is not None}
    assert kwonly == {"read_only": False, "destructive": False, "idempotent": False, "open_world": False}

    # Returned ToolAnnotations(...) call must pass all five explicit fields
    ret = next((n for n in ast.walk(ann_fn) if isinstance(n, ast.Return)), None)
    assert ret is not None and isinstance(ret.value, ast.Call)
    assert isinstance(ret.value.func, ast.Name) and ret.value.func.id == "ToolAnnotations"
    passed = {kw.arg for kw in ret.value.keywords if kw.arg}
    assert passed == {"title", "read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint"}


def test_all_mcp_tools_have_explicit_annotations():
    tools = _mcp_tool_annotations()
    assert len(tools) == 18
    assert all(name.startswith("memd_") for name in tools)

    allowed_keys = {"title", "read_only", "destructive", "idempotent", "open_world"}
    read_only = {
        "memd_search",
        "memd_get",
        "memd_neighbors",
        "memd_list",
        "memd_dream_report",
        "memd_doc_search",
        "memd_doc_get",
        "memd_doc_list",
    }
    destructive = {"memd_forget", "memd_doc_forget", "memd_review_inbox"}
    idempotent = read_only | {"memd_inbox_done"}
    open_world = {"memd_ingest_url"}

    for name, ann in tools.items():
        assert set(ann) <= allowed_keys, (name, set(ann) - allowed_keys)
        assert isinstance(ann["title"], str) and ann["title"]
        assert ann.get("read_only", False) is (name in read_only), name
        assert ann.get("destructive", False) is (name in destructive), name
        assert ann.get("idempotent", False) is (name in idempotent), name
        assert ann.get("open_world", False) is (name in open_world), name
