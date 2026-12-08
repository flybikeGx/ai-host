"""Chat interaction tools for web conversations: ask_user and todo_write.

Both tools are stateless on the server side. The web UI renders them from the
persisted ``tool.call`` events of the turn: ``ask_user`` becomes a question
card whose answer is sent as the user's next message, and the latest
``todo_write`` becomes the conversation's task list. A web turn is one dsh
process, so ``ask_user`` never blocks waiting for the browser; the model is
told to end the turn and continue when the answer arrives.

Only interactive web conversations mount this server. Unattended Runs and cron
work have no one to answer and never receive it.
"""
from __future__ import annotations

import asyncio
import json

import jsonschema
import yaml
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

SERVER_NAME = "interact"
TOOL_PREFIX = f"mcp__{SERVER_NAME}__"
# dsh's builtin todo tool would compete with todo_write and is not rendered by
# the web UI, so interactive chats replace it with this server's version.
REPLACED_ROWS = ("tool-todo",)

TEXT = {"type": "string", "minLength": 1, "maxLength": 300}
ASK_USER_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["questions"],
    "properties": {"questions": {
        "type": "array", "minItems": 1, "maxItems": 4,
        "items": {
            "type": "object", "additionalProperties": False, "required": ["question", "options"],
            "properties": {
                "id": {"type": "string", "maxLength": 64},
                "header": {"type": "string", "maxLength": 24,
                           "description": "很短的标签，例如“部署方式”。"},
                "question": {**TEXT, "maxLength": 500, "description": "完整、可独立理解的问题。"},
                "multi_select": {"type": "boolean", "description": "允许多选时为 true，默认单选。"},
                "options": {
                    "type": "array", "minItems": 2, "maxItems": 6,
                    "items": {"type": "object", "additionalProperties": False, "required": ["label"],
                              "properties": {"label": {**TEXT, "maxLength": 60},
                                             "description": {"type": "string", "maxLength": 300}}},
                    "description": "互斥选项。推荐项放第一位并在 label 后加“（推荐）”。不要加“其他”，界面会自动提供自由输入。",
                },
            },
        },
    }},
}
TODO_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["todos"],
    "properties": {"todos": {
        "type": "array", "maxItems": 30,
        "items": {"type": "object", "additionalProperties": False, "required": ["content", "status"],
                  "properties": {"content": {**TEXT, "description": "祈使句描述的步骤，例如“运行测试”。"},
                                 "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                                 "active_form": {"type": "string", "maxLength": 300,
                                                 "description": "进行中时显示的文字，例如“正在运行测试”。"}}},
    }},
}
TOOLS = {
    "ask_user": (
        "在网页中向用户弹出选择题，用于确实需要用户做决定、且无法从上下文或合理默认值得出的情况"
        "（例如在几种方案之间取舍、确认有风险的操作）。每次最多 4 个问题，每题 2–6 个选项；界面自动提供“其他”自由输入。"
        "调用后立即结束本轮回复，不要替用户作答或继续执行依赖答案的步骤；用户的选择会作为下一条消息发来。",
        ASK_USER_SCHEMA),
    "todo_write": (
        "维护本对话在网页中显示的任务清单。用于 3 步以上的多步骤任务：开始时列出步骤，"
        "每完成或开始一步就用完整清单覆盖更新（同一时刻只保留一个 in_progress）。简单问答不要使用。",
        TODO_SCHEMA),
}

PROMPT = """## 网页交互工具

本对话在网页中进行，你有 `interact` 服务的两个工具：
- `ask_user`：需要用户在几个明确选项之间做决定时使用，界面会显示可点击的选项卡片。调用后立即结束本轮，等待用户回复；不要在同一轮里猜测答案继续执行。
- `todo_write`：多步骤任务（3 步以上）开始时列出任务清单，并在每一步开始或完成时用完整清单更新状态。

"""


def call(name: str, arguments: dict) -> dict:
    if name not in TOOLS:
        raise ValueError(f"未知工具：{name}")
    jsonschema.validate(arguments, TOOLS[name][1])
    if name == "ask_user":
        return {"status": "shown", "questions": len(arguments["questions"]),
                "next": "问题已显示给用户。现在结束本轮回复，不要替用户作答；用户的选择会作为下一条消息发送。"}
    todos = arguments["todos"]
    if sum(1 for item in todos if item["status"] == "in_progress") > 1:
        raise ValueError("同一时刻只能有一个 in_progress 任务")
    counts = {status: sum(1 for item in todos if item["status"] == status)
              for status in ("pending", "in_progress", "completed")}
    return {"status": "updated", "total": len(todos), **counts}


def attach(patch) -> str:
    """Mount this server into a chat turn's dsh patch and return its prompt section."""
    import sys
    from pathlib import Path

    from .engines import PatchDumper, PatchLoader

    rows = yaml.load(patch.read_text(encoding="utf-8"), Loader=PatchLoader) or []
    disabled = {row.get("id") for row in rows if row.get("disabled")}
    rows.extend({"id": row_id, "disabled": True} for row_id in REPLACED_ROWS if row_id not in disabled)
    rows.append({"insert": [{"id": "agent-base-interact", "name": "@deepseek-ai/dsh-mcp-client", "config": {
        "serverName": SERVER_NAME, "transport": "stdio", "command": sys.executable,
        "args": ["-m", "agent_base.interact_server"],
        "env": {"PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        "startupTimeoutMs": 30000, "failOnStartupError": True}}]})
    patch.write_text(yaml.dump(rows, Dumper=PatchDumper, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return PROMPT


async def serve():
    server = Server("agent-base-interact")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, description=description, inputSchema=schema)
                for name, (description, schema) in TOOLS.items()]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        try:
            result = call(name, arguments or {})
        except jsonschema.ValidationError as error:
            raise ValueError(f"参数不符合要求：{error.message}") from error
        return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main():
    asyncio.run(serve())


if __name__ == "__main__":
    main()
