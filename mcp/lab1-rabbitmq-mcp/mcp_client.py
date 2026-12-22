import asyncio
import json
import os
import re
import sys

# 优先使用 gnureadline 解决 macOS 下中文提示词与方向键（^[[A）兼容问题
try:
    import gnureadline as readline
except ImportError:
    import readline

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# ========== 配置区 ==========
LLM_URL = "http://127.0.0.1:8080/v1/chat/completions"  # 若 mlx-vlm 跑在 8081 就改成 8081
LLM_MODEL = "mlx-community/gemma-4-12b-it-4bit"

MCP_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rabbitmq_mcp_server.py")
RMQ_ENV = {
    **os.environ,
    "RMQ_URL": os.getenv("RMQ_URL", "http://127.0.0.1:15672"),
    "RMQ_USER": os.getenv("RMQ_USER", "admin"),
    "RMQ_PASS": os.getenv("RMQ_PASS", "password"),
}
# ============================


def clean_reply(text: str) -> str:
    # 兼容 <|channel|>thought 和 <|channel>thought 等多种变体
    text = re.sub(r"<\|?channel\|?>thought.*?<\|?channel\|?>", "", text or "", flags=re.S)
    text = re.sub(r"<\|?channel\|?>thought", "", text)
    text = text.replace("<channel|>", "").replace("<|channel|>", "").replace("<audio|>", "")
    # 去掉单独成行的 thought 或开头连续的 thought
    text = re.sub(r"^(?:\s*thought\s*)+", "", text, flags=re.I)
    return text.strip()


def mcp_tools_to_openai(tools) -> list[dict]:
    """把 MCP Tool 定义转换为 OpenAI tools 格式（兼容 mcp 1.x 和 2.x）"""
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description or "",
                "parameters": (
                    getattr(t, "input_schema", None)
                    or getattr(t, "inputSchema", None)
                    or {"type": "object", "properties": {}}
                ),
            },
        }
        for t in tools
    ]


async def call_llm(messages: list, tools: list) -> dict:
    async with httpx.AsyncClient(timeout=120.0, trust_env=False) as client:
        r = await client.post(
            LLM_URL,
            json={
                "model": LLM_MODEL,
                "messages": messages,
                "tools": tools,
                "tool_choice": "auto",
                "temperature": 0.3,
                "repetition_penalty": 1.15,  # 防止陷入 thought 复读机循环
                "max_tokens": 512,
            },
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]


async def main():
    server_params = StdioServerParameters(
        command=sys.executable,
        args=[MCP_SCRIPT],
        env=RMQ_ENV,
    )

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools_resp = await session.list_tools()
            openai_tools = mcp_tools_to_openai(tools_resp.tools)

            print("✅ 已连接 RabbitMQ MCP Server，可用工具：")
            for t in tools_resp.tools:
                print(f"  - {t.name}: {t.description}")
            print("\n输入问题开始对话（输入 exit 或 quit 退出）：\n")

            messages = [
                {
                    "role": "system",
                    "content": (
                        "你是一个 RabbitMQ 运维助手，可以通过工具实时查询集群状态、队列、交换机、告警和消息。"
                        "调用 consume_messages 前必须先向用户确认，用户同意后才能传入 confirm=True。"
                        "请用简洁的中文直接回答，不要输出 thought 或思考过程。"
                    ),
                }
            ]

            while True:
                try:
                    user_input = input("你: ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not user_input:
                    continue
                if user_input.lower() in {"exit", "quit", "q"}:
                    break

                messages.append({"role": "user", "content": user_input})

                try:
                    # 最多允许连续调用 5 次工具（防止死循环）
                    for _ in range(5):
                        msg = await call_llm(messages, openai_tools)
                        tool_calls = msg.get("tool_calls") or []

                        if not tool_calls:
                            reply = clean_reply(msg.get("content", ""))
                            print(f"\nAI: {reply}\n")
                            messages.append({"role": "assistant", "content": reply})
                            break

                        messages.append(msg)
                        for tc in tool_calls:
                            name = tc["function"]["name"]
                            raw_args = tc["function"].get("arguments") or "{}"
                            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                            print(f"  [调用 MCP 工具] {name}({args})")

                            result = await session.call_tool(name, args)
                            result_text = "\n".join(
                                c.text for c in result.content if hasattr(c, "text")
                            )
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.get("id", name),
                                    "content": result_text,
                                }
                            )
                except Exception as e:
                    print(f"\n[错误] {type(e).__name__}: {e}\n")


if __name__ == "__main__":
    asyncio.run(main())
