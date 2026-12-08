"""Web chat interaction tools: ask_user / todo_write and their patch mount."""
import jsonschema
import pytest
import yaml

from agent_base import interact_server
from agent_base.engines import PatchLoader, dsh_patch
from agent_base.guardian import GUARDIAN_DISABLED_ROWS

QUESTION = {"question": "部署到哪个环境？", "header": "环境",
            "options": [{"label": "测试（推荐）"}, {"label": "生产", "description": "需要审批"}]}


def test_ask_user_validates_and_tells_the_model_to_end_the_turn():
    result = interact_server.call("ask_user", {"questions": [QUESTION]})
    assert result["status"] == "shown" and result["questions"] == 1
    assert "结束本轮" in result["next"]
    with pytest.raises(jsonschema.ValidationError):
        interact_server.call("ask_user", {"questions": [{**QUESTION, "options": [{"label": "唯一"}]}]})
    with pytest.raises(jsonschema.ValidationError):
        interact_server.call("ask_user", {"questions": [QUESTION] * 5})


def test_todo_write_counts_and_allows_one_active_step():
    todos = [{"content": "读代码", "status": "completed"},
             {"content": "改代码", "status": "in_progress", "active_form": "正在改代码"},
             {"content": "跑测试", "status": "pending"}]
    assert interact_server.call("todo_write", {"todos": todos}) == {
        "status": "updated", "total": 3, "pending": 1, "in_progress": 1, "completed": 1}
    with pytest.raises(ValueError, match="in_progress"):
        interact_server.call("todo_write", {"todos": [{**todos[1]}, {**todos[1], "content": "另一个"}]})
    with pytest.raises(jsonschema.ValidationError):
        interact_server.call("todo_write", {"todos": [{"content": "x", "status": "done"}]})


def load(patch):
    return yaml.load(patch.read_text(encoding="utf-8"), Loader=PatchLoader)


def test_attach_mounts_server_and_replaces_builtin_todo_once(tmp_path):
    runtime = {"model": "fixture-model", "effort": "high"}
    patch = dsh_patch(runtime, tmp_path)
    prompt = interact_server.attach(patch)
    assert "ask_user" in prompt and "todo_write" in prompt
    rows = load(patch)
    servers = [item["config"]["serverName"] for row in rows for item in row.get("insert", [])]
    assert servers == ["interact"]
    assert [row["id"] for row in rows if row.get("disabled")] == ["tool-todo"]

    # A patch that already disables every builtin row (Default Agent) is not duplicated.
    patch.write_text(yaml.dump([{"id": row_id, "disabled": True} for row_id in GUARDIAN_DISABLED_ROWS]))
    interact_server.attach(patch)
    disabled = [row["id"] for row in load(patch) if row.get("disabled")]
    assert disabled.count("tool-todo") == 1
