import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from proton import Message
from proton.handlers import MessagingHandler
from proton.reactor import Container


def ensure_queue_exists(broker_url: str, target_address: str, mgmt_port: int = 15672):
    """通过 RabbitMQ HTTP API 确保目标队列存在（仅当目标为 /queues/<name> 时生效）"""
    if not target_address.startswith("/queues/"):
        return

    queue_name = target_address.split("/queues/", 1)[1]
    parsed = urllib.parse.urlparse(broker_url)
    host = parsed.hostname or "localhost"
    user = urllib.parse.unquote(parsed.username or "guest")
    password = urllib.parse.unquote(parsed.password or "guest")

    # 默认 vhost '/' 在 URL 中需编码为 %2F
    encoded_queue = urllib.parse.quote(queue_name, safe="")
    api_url = f"http://{host}:{mgmt_port}/api/queues/%2F/{encoded_queue}"

    body = json.dumps({"durable": True, "auto_delete": False}).encode("utf-8")
    auth_str = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")

    req = urllib.request.Request(
        api_url,
        data=body,
        method="PUT",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Basic {auth_str}",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status in (201, 204):
                print(f"[初始化] 队列 '{queue_name}' 已就绪 (HTTP {resp.status})")
    except urllib.error.URLError as e:
        print(f"[提示] 跳过自动建队列（未连通管理端口 {mgmt_port}: {e.reason}），将直接尝试连接...")


class Amqp10Sender(MessagingHandler):
    def __init__(self, url: str, address: str, messages: list[dict]):
        super().__init__()
        self.url = url
        self.address = address
        self.messages = messages
        self.sent = 0
        self.confirmed = 0
        self.total = len(messages)

    def on_start(self, event):
        # 关闭默认无限重连，出错时立即暴露问题
        conn = event.container.connect(self.url, reconnect=False)
        event.container.create_sender(conn, target=self.address)

    def on_sendable(self, event):
        while event.sender.credit and self.sent < self.total:
            payload = self.messages[self.sent]
            body_str = json.dumps(payload, ensure_ascii=False)
            msg = Message(
                id=f"msg-{self.sent + 1}",
                body=body_str.encode("utf-8"),  # 编码为字节流
                content_type="application/json",
                inferred=True,  # 使用原生 AMQP Data 节，避免产生二进制类型前缀
                durable=True,
                properties={"source": "python-proton-client", "seq": self.sent + 1},
            )
            event.sender.send(msg)
            self.sent += 1
            print(f"[已发送] ID={msg.id}, Body={body_str}")

    def on_accepted(self, event):
        self.confirmed += 1
        print(f"[已确认] 累计确认 {self.confirmed}/{self.total}")
        if self.confirmed == self.total:
            print("所有消息发送并确认完毕，关闭连接。")
            event.connection.close()

    def on_rejected(self, event):
        print(f"[消息被拒] {event.delivery.remote.condition}")
        event.connection.close()

    def on_link_error(self, event):
        # 捕获队列不存在 (amqp:not-found) 或权限不足等链路错误
        cond = event.link.remote_condition
        print(f"[链路错误] 目标地址 '{self.address}' 被服务端拒绝: {cond}")
        event.connection.close()

    def on_connection_error(self, event):
        # 捕获用户名密码错误等认证异常
        cond = event.connection.remote_condition
        print(f"[连接错误] 认证或连接失败: {cond}")
        event.connection.close()

    def on_transport_error(self, event):
        print(f"[传输错误] 网络层异常: {event.transport.condition}")


if __name__ == "__main__":
    BROKER_URL = "amqp://admin:password@rabbit1:5672"
    TARGET_ADDRESS = "/queues/test_amqp10_queue"

    test_data = [
        {"order_id": 1001, "amount": 99.5, "status": "created"},
        {"order_id": 1002, "amount": 240.0, "status": "paid"},
        {"order_id": 1003, "amount": 15.0, "status": "shipped"},
    ]

    # 1. 发送前自动确保队列存在（若使用 /exchanges/... 则自动跳过）
    ensure_queue_exists(BROKER_URL, TARGET_ADDRESS)

    # 2. 启动 AMQP 1.0 发送客户端
    Container(Amqp10Sender(BROKER_URL, TARGET_ADDRESS, test_data)).run()
