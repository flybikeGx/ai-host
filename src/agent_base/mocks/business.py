"""本地业务 mock：工单 / 报表 / 运维，用于演示服务可见性与试调用。

这些是轻量 streamable-http MCP 服务，和 ``mocks.mcp`` 的 echo/add 一样只服务
本机演示与测试，不承载真实业务数据。
"""
from __future__ import annotations

import itertools
import time

from mcp.server.fastmcp import FastMCP

_TICKETS = [
    {"ticket_id": "TCK-1001", "title": "支付回调超时", "status": "open", "owner": "支付组"},
    {"ticket_id": "TCK-1002", "title": "报表导出失败", "status": "open", "owner": "数据组"},
    {"ticket_id": "TCK-1003", "title": "登录页样式错位", "status": "closed", "owner": "前端组"},
]
_SEQUENCE = itertools.count(2001)


def create_ticket_mcp() -> FastMCP:
    mcp = FastMCP("ticket-mock")

    @mcp.tool()
    def ticket_search(query: str = "", status: str = "") -> dict:
        """按关键词或状态查询工单；空条件返回最近工单。"""
        items = [ticket for ticket in _TICKETS
                 if (not query or query.lower() in ticket["title"].lower())
                 and (not status or ticket["status"] == status)]
        return {"items": items[:20], "total": len(items)}

    @mcp.tool()
    def ticket_create(title: str, body: str = "", owner: str = "未分配") -> dict:
        """创建一张模拟工单。"""
        ticket = {"ticket_id": f"TCK-{next(_SEQUENCE)}", "title": title,
                  "status": "open", "owner": owner, "body": body,
                  "created_at": time.time()}
        _TICKETS.append(ticket)
        return {"accepted": True, "ticket": ticket}

    return mcp


def create_report_mcp() -> FastMCP:
    mcp = FastMCP("report-mock")

    @mcp.tool()
    def report_query(metric: str, period: str = "7d") -> dict:
        """查询一个模拟指标。"""
        base = {"orders": 1280, "revenue": 89320.5, "errors": 17}.get(metric, 42)
        return {"metric": metric, "period": period, "value": base,
                "series": [{"day": day, "value": base + day * 3} for day in range(1, 8)]}

    @mcp.tool()
    def report_export(metric: str, period: str = "7d") -> dict:
        """导出一份模拟报表，返回临时下载地址。"""
        return {"accepted": True, "url": f"https://reports.example.invalid/{metric}-{period}.csv"}

    return mcp


def create_ops_mcp() -> FastMCP:
    mcp = FastMCP("ops-mock")

    @mcp.tool()
    def ops_health(service: str = "pay-gateway") -> dict:
        """查看一个模拟服务的健康状态。"""
        return {"service": service, "status": "healthy", "checked_at": time.time()}

    @mcp.tool()
    def ops_restart(service: str) -> dict:
        """提交一次模拟重启请求。"""
        return {"accepted": True, "service": service, "requested_at": time.time()}

    return mcp


def ticket_http_app():
    return create_ticket_mcp().streamable_http_app()


def report_http_app():
    return create_report_mcp().streamable_http_app()


def ops_http_app():
    return create_ops_mcp().streamable_http_app()
