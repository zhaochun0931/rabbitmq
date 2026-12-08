import json
from proton.handlers import MessagingHandler
from proton.reactor import Container


class Amqp10Receiver(MessagingHandler):
    def __init__(self, url: str, address: str, prefetch: int = 10):
        # prefetch 参数直接对应 AMQP 1.0 的初始 link-credit 大小
        super().__init__(prefetch=prefetch, auto_accept=True)
        self.url = url
        self.address = address

    def on_start(self, event):
        conn = event.container.connect(self.url, reconnect=False)
        event.container.create_receiver(conn, source=self.address)
        print(f"[监听中] 等待接收来自 {self.address} 的消息... (按 Ctrl+C 退出)")

    def on_message(self, event):
        msg = event.message

        # 兼容处理 memoryview / bytes (AMQP Data 节) 与 str (AMQP Value 节)
        if isinstance(msg.body, (memoryview, bytes, bytearray)):
            body_text = bytes(msg.body).decode("utf-8")
        else:
            body_text = str(msg.body)

        # 如果是 JSON 格式，可进一步反序列化为字典
        try:
            body_data = json.loads(body_text)
        except json.JSONDecodeError:
            body_data = body_text

        print("-" * 40)
        print(f"消息 ID   : {msg.id}")
        print(f"内容类型  : {msg.content_type}")
        print(f"自定义属性: {msg.properties}")
        print(f"消息体    : {body_data}")

    def on_link_error(self, event):
        cond = event.link.remote_condition
        print(f"[链路错误] 目标地址 '{self.address}' 被服务端拒绝: {cond}")
        event.connection.close()

    def on_connection_error(self, event):
        cond = event.connection.remote_condition
        print(f"[连接错误] 认证或连接失败: {cond}")
        event.connection.close()

    def on_transport_error(self, event):
        print(f"[传输错误] {event.transport.condition}")


if __name__ == "__main__":
    BROKER_URL = "amqp://admin:password@rabbit1:5672"
    SOURCE_ADDRESS = "/queues/test_amqp10_queue"

    try:
        Container(Amqp10Receiver(BROKER_URL, SOURCE_ADDRESS, prefetch=5)).run()
    except KeyboardInterrupt:
        print("\n客户端已停止。")
