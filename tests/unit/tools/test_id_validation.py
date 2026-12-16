import ast
from pathlib import Path

import pytest

import cutover_mcp.tools
from cutover_mcp.clients.api import InvalidIDError
from cutover_mcp.tools import custom_fields, data_sources, runbooks, streams, tasks

TOOLS_DIR = Path(cutover_mcp.tools.__file__).parent


def _is_core_path(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and "core/" in node.value


def _built_core_paths(tree: ast.AST) -> list[int]:
    """Line numbers where a string holding ``core/`` is put together at run time:
    an f-string, ``+``, ``%`` or ``.format()``."""
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            built = any(_is_core_path(part) for part in node.values)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            built = _is_core_path(node.left) or _is_core_path(node.right)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
            built = _is_core_path(node.func.value)
        else:
            built = False
        if built:
            lines.append(node.lineno)
    return lines


def test_no_tool_builds_an_api_path_by_formatting_or_concatenation():
    """An ID reaches a path only through api_path, which validates it."""
    offenders = [
        f"{source.name}:{line}"
        for source in sorted(TOOLS_DIR.glob("*.py"))
        for line in _built_core_paths(ast.parse(source.read_text()))
    ]

    assert offenders == []


@pytest.mark.parametrize(
    "code",
    [
        'f"core/runbooks/{runbook_id}"',
        '"core/runbooks/" + runbook_id',
        '"core/runbooks/%s" % runbook_id',
        '"core/runbooks/{}".format(runbook_id)',
    ],
)
def test_the_path_guard_flags_each_way_of_building_a_string(code):
    assert _built_core_paths(ast.parse(code)) == [1]


def test_the_path_guard_allows_api_path_and_plain_literals():
    assert _built_core_paths(ast.parse('api_path("core/runbooks/{}", runbook_id)\npath = "core/runbooks"')) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["../workspaces", "1/tasks", "1?x=1", "1#x", "%2e%2e%2fworkspaces"])
@pytest.mark.parametrize(
    "call",
    [
        lambda bad: runbooks.get_runbook_by_id(bad),
        lambda bad: runbooks.get_runbook_template_copies(bad),
        lambda bad: runbooks.manage_runbook(bad, "start"),
        lambda bad: streams.get_stream("1", bad),
        lambda bad: tasks.delete_task(bad, "2"),
        lambda bad: tasks.start_task("1", bad),
        lambda bad: custom_fields.archive_custom_field(bad),
        lambda bad: data_sources.archive_data_source(bad),
    ],
)
async def test_tools_refuse_an_id_with_path_syntax_before_calling_the_api(mock_client_manager, call, bad_id):
    with pytest.raises(InvalidIDError):
        await call(bad_id)

    mock_client_manager.request.assert_not_called()
