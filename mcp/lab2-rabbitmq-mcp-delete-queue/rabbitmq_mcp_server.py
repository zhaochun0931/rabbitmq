import os
from urllib.parse import quote
import httpx
from mcp.server.mcpserver import MCPServer

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)


# 配置 RabbitMQ Management API（默认 15672 端口）
RMQ_URL = os.getenv("RMQ_URL", "http://127.0.0.1:15672")
RMQ_USER = os.getenv("RMQ_USER", "admin")
RMQ_PASS = os.getenv("RMQ_PASS", "password")

mcp = MCPServer("rabbitmq-monitor")


async def _get(path: str):
    async with httpx.AsyncClient(
        base_url=RMQ_URL, auth=(RMQ_USER, RMQ_PASS), timeout=10.0, trust_env=False
    ) as client:
        resp = await client.get(path)
        resp.raise_for_status()
        return resp.json()


async def _post(path: str, payload: dict):
    async with httpx.AsyncClient(
        base_url=RMQ_URL, auth=(RMQ_USER, RMQ_PASS), timeout=10.0, trust_env=False
    ) as client:
        resp = await client.post(path, json=payload)
        resp.raise_for_status()
        return resp.json()


async def _put(path: str, payload: dict):
    async with httpx.AsyncClient(
        base_url=RMQ_URL, auth=(RMQ_USER, RMQ_PASS), timeout=10.0, trust_env=False
    ) as client:
        resp = await client.put(path, json=payload)
        resp.raise_for_status()
        return resp.status_code


async def _delete(path: str):
    async with httpx.AsyncClient(
        base_url=RMQ_URL, auth=(RMQ_USER, RMQ_PASS), timeout=10.0, trust_env=False
    ) as client:
        resp = await client.delete(path)
        resp.raise_for_status()
        return resp.status_code


@mcp.tool()
async def get_cluster_overview() -> dict:
    """查看 RabbitMQ 集群概览、版本、消息总量与节点状态"""
    overview = await _get("/api/overview")
    nodes = await _get("/api/nodes")
    return {
        "rabbitmq_version": overview.get("rabbitmq_version"),
        "cluster_name": overview.get("cluster_name"),
        "queue_totals": overview.get("queue_totals"),
        "object_totals": overview.get("object_totals"),
        "nodes": [
            {
                "name": n.get("name"),
                "running": n.get("running"),
                "mem_alarm": n.get("mem_alarm"),
                "disk_free_alarm": n.get("disk_free_alarm"),
                "mem_used_mb": round(n.get("mem_used", 0) / 1024 / 1024, 1),
            }
            for n in nodes
        ],
    }


@mcp.tool()
async def list_queues(vhost: str = "") -> list[dict]:
    """列出所有队列及其类型（classic/quorum/stream）、积压、未确认和消费者数量"""
    path = f"/api/queues/{quote(vhost, safe='')}" if vhost else "/api/queues"
    queues = await _get(path)
    return [
        {
            "name": q.get("name"),
            "vhost": q.get("vhost"),
            "type": q.get("type", "classic"),
            "durable": q.get("durable"),
            "state": q.get("state"),
            "messages_ready": q.get("messages_ready", 0),
            "messages_unacked": q.get("messages_unacknowledged", 0),
            "consumers": q.get("consumers", 0),
        }
        for q in queues
    ]


@mcp.tool()
async def list_exchanges() -> list[dict]:
    """列出所有交换机（Exchanges）及类型"""
    exchanges = await _get("/api/exchanges")
    return [
        {"name": e.get("name"), "vhost": e.get("vhost"), "type": e.get("type")}
        for e in exchanges
    ]


@mcp.tool()
async def get_alerts() -> list[str]:
    """检查 RabbitMQ 实时健康状态与积压告警（节点异常、内存/磁盘告警、有消息无消费者）"""
    overview = await get_cluster_overview()
    queues = await list_queues()
    alerts = []

    for n in overview.get("nodes", []):
        if not n.get("running", True):
            alerts.append(f"⚠️ 节点 `{n['name']}` 未在运行")
        if n.get("mem_alarm"):
            alerts.append(f"⚠️ 节点 `{n['name']}` 触发内存告警 ({n['mem_used_mb']} MB)")
        if n.get("disk_free_alarm"):
            alerts.append(f"⚠️ 节点 `{n['name']}` 触发磁盘空间告警")

    for q in queues:
        if q.get("state") and q["state"] != "running":
            alerts.append(f"⚠️ 队列 `{q['name']}` 状态异常：{q['state']}")
        if q["messages_ready"] > 0 and q["consumers"] == 0:
            alerts.append(
                f"⚠️ 队列 `{q['name']}` 有 {q['messages_ready']} 条消息等待处理，但当前无消费者"
            )
    return alerts or ["✅ 当前集群与所有队列运行正常，无告警。"]


@mcp.tool()
async def create_queue(
    queue_name: str,
    vhost: str = "/",
    queue_type: str = "quorum",
    durable: bool = True,
) -> dict:
    """在 RabbitMQ 中创建一个新队列（支持 classic / quorum / stream）"""
    v = quote(vhost, safe="")
    q = quote(queue_name, safe="")
    payload = {
        "durable": durable,
        "auto_delete": False,
        "arguments": {"x-queue-type": queue_type},
    }
    status_code = await _put(f"/api/queues/{v}/{q}", payload)
    return {
        "status": "created" if status_code == 201 else "exists",
        "queue_name": queue_name,
        "vhost": vhost,
        "type": queue_type,
        "durable": durable,
    }


@mcp.tool()
async def delete_queue(
    queue_name: str, vhost: str = "/", confirm: bool = False
) -> dict:
    """【危险操作】永久删除指定的 RabbitMQ 队列及其内部所有消息。除非用户明确确认删除，否则必须保持 confirm=False。"""
    if not confirm:
        return {
            "status": "blocked",
            "warning": (
                f"⚠️ 危险操作提醒：即将永久删除队列 `{queue_name}` 及其内部所有消息（无法撤销）。"
                f"请先向用户确认，用户同意后再以 confirm=True 重新调用此工具。"
            ),
        }

    v = quote(vhost, safe="")
    q = quote(queue_name, safe="")
    await _delete(f"/api/queues/{v}/{q}")
    return {
        "status": "deleted",
        "queue_name": queue_name,
        "vhost": vhost,
    }


@mcp.tool()
async def peek_messages(queue_name: str, vhost: str = "/", count: int = 5) -> list[dict]:
    """只读查看队列中的消息内容，不会消费或删除消息（ack_requeue_true）"""
    v = quote(vhost, safe="")
    q = quote(queue_name, safe="")
    msgs = await _post(
        f"/api/queues/{v}/{q}/get",
        {
            "count": count,
            "ackmode": "ack_requeue_true",
            "encoding": "auto",
            "truncate": 50000,
        },
    )
    return [
        {
            "payload": m.get("payload"),
            "routing_key": m.get("routing_key"),
            "exchange": m.get("exchange"),
            "payload_bytes": m.get("payload_bytes"),
        }
        for m in msgs
    ]


@mcp.tool()
async def consume_messages(
    queue_name: str, vhost: str = "/", count: int = 1, confirm: bool = False
) -> dict:
    """【危险操作】真正消费并永久移除队列中的消息（ack_requeue_false）。除非用户明确确认消费，否则必须保持 confirm=False。"""
    if not confirm:
        return {
            "status": "blocked",
            "warning": (
                f"⚠️ 危险操作提醒：即将从队列 `{queue_name}` 永久消费移除 {count} 条消息（无法撤销）。"
                f"请先向用户确认，用户同意后再以 confirm=True 重新调用此工具。"
            ),
        }

    v = quote(vhost, safe="")
    q = quote(queue_name, safe="")
    msgs = await _post(
        f"/api/queues/{v}/{q}/get",
        {
            "count": count,
            "ackmode": "ack_requeue_false",
            "encoding": "auto",
            "truncate": 50000,
        },
    )
    return {
        "status": "consumed",
        "count": len(msgs),
        "messages": [
            {
                "payload": m.get("payload"),
                "routing_key": m.get("routing_key"),
                "exchange": m.get("exchange"),
            }
            for m in msgs
        ],
    }


if __name__ == "__main__":
    mcp.run()
