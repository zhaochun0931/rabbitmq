import asyncio
import os
import signal
import time
import aio_pika

# 默认配置 3 个节点地址，也支持通过环境变量 AMQP_URIS（逗号分隔）传入
DEFAULT_AMQP_URIS = "amqp://admin:password@rabbit1:5672/,amqp://admin:password@rabbit2:5672/,amqp://admin:password@rabbit3:5672/"
QUEUE_COUNT = 1000
CONCURRENCY = 60          # 总并发 Worker 数（建议为节点数的倍数，如 3 节点设 60，即每节点 20 个并发 Channel）
INFLIGHT_PER_WORKER = 200 # 每个 Worker 最多允许 200 条未确认消息（滑动窗口流控，防止内存暴涨）
PUBLISH_DELAY = 0         # 每批发送间隔秒数（0 表示全速压测）


class Stats:
    def __init__(self):
        self.sent = 0
        self.confirmed = 0


async def create_queues(connections: list[aio_pika.RobustConnection]):
    """均衡地在 3 个节点上创建 1000 个 Quorum Queue，并指定 Leader 留在创建节点本地"""
    node_count = len(connections)
    sem = asyncio.Semaphore(CONCURRENCY)

    async def _declare(idx: int):
        async with sem:
            node_idx = idx % node_count
            conn = connections[node_idx]
            async with conn.channel() as channel:
                q_name = f"quorum.queue.{idx}"
                await channel.declare_queue(
                    q_name,
                    durable=True,
                    arguments={
                        "x-queue-type": "quorum",
                        # 关键参数：让接收声明请求的节点直接成为该队列的 Raft Leader
                        "x-queue-leader-locator": "client-local",
                    },
                )

    await asyncio.gather(*[_declare(i) for i in range(QUEUE_COUNT)])


async def worker_loop(
    worker_id: int,
    node_idx: int,
    conn: aio_pika.RobustConnection,
    node_count: int,
    stats: Stats,
    stop_event: asyncio.Event,
):
    """单个 Worker 复用长连接 Channel，持续向所属节点的队列写入消息"""
    # 每个 Worker 分配一个独立的长连接 Channel（默认已开启 publisher_confirms）
    async with conn.channel() as channel:
        # 滑动窗口流控信号量：限制当前 Channel 最多 200 条在途未确认消息
        inflight_sem = asyncio.Semaphore(INFLIGHT_PER_WORKER)

        async def _publish_one(q_name: str, body: bytes):
            try:
                msg = aio_pika.Message(
                    body=body,
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                )
                # await publish 会等待 RabbitMQ 的 Raft 落盘 Confirm 确认
                await channel.default_exchange.publish(msg, routing_key=q_name)
                stats.confirmed += 1
            except Exception as e:
                if not stop_event.is_set():
                    print(f"[Worker-{worker_id}] 发送到 {q_name} 失败: {e}")
            finally:
                inflight_sem.release()

        # 错开每个 Worker 的起始队列索引，避免同一节点上的 20 个 Worker 扎堆写同一个队列
        worker_rank_in_node = worker_id // node_count
        q_idx = (node_idx + worker_rank_in_node * node_count) % QUEUE_COUNT
        msg_seq = 0
        pending_tasks: set[asyncio.Task] = set()

        while not stop_event.is_set():
            # 获取一个滑动窗口名额（如果未确认消息达到 200 条，此处会自动背压等待）
            await inflight_sem.acquire()

            if stop_event.is_set():
                inflight_sem.release()
                break

            q_name = f"quorum.queue.{q_idx}"
            body = f"Node-{node_idx} Worker-{worker_id} Msg-{msg_seq} -> {q_name}".encode()

            stats.sent += 1
            msg_seq += 1

            # 异步派发发送任务，不阻塞当前循环，实现流水线高并发
            task = asyncio.create_task(_publish_one(q_name, body))
            pending_tasks.add(task)
            task.add_done_callback(pending_tasks.discard)

            # 步长为 node_count，保证永远只发往 Leader 在本节点的队列（100% 零转发）
            q_idx += node_count
            if q_idx >= QUEUE_COUNT:
                q_idx = node_idx

            if PUBLISH_DELAY > 0:
                await asyncio.sleep(PUBLISH_DELAY)

        # 退出前等待当前 Channel 上所有在途消息确认完毕
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)


async def monitor_loop(stats: Stats, stop_event: asyncio.Event):
    """每 2 秒打印一次实时吞吐量监控"""
    last_confirmed = 0
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            curr_confirmed = stats.confirmed
            rate = (curr_confirmed - last_confirmed) // 2
            last_confirmed = curr_confirmed
            print(
                f"[集群压测监控] 已发送: {stats.sent} | "
                f"已落盘确认: {curr_confirmed} | 实时总速率: {rate} msg/s"
            )


async def main():
    uris_env = os.getenv("AMQP_URIS", DEFAULT_AMQP_URIS)
    uris = [u.strip() for u in uris_env.split(",") if u.strip()]

    # 1. 建立到 3 个节点的独立长连接
    connections: list[aio_pika.RobustConnection] = []
    for uri in uris:
        conn = await aio_pika.connect_robust(uri)
        connections.append(conn)
        print(f"已成功连接节点: {uri}")

    node_count = len(connections)
    if node_count == 0:
        raise RuntimeError("未配置有效的 RabbitMQ 节点地址")

    # 注册优雅退出信号（Ctrl+C / docker stop）
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass  # Windows 兼容

    try:
        # 2. 均衡创建 1000 个 Quorum Queue
        start_time = time.time()
        print(f"开始在 {node_count} 个节点上均衡创建 {QUEUE_COUNT} 个 Quorum Queue...")
        await create_queues(connections)
        print(f"队列创建完成，耗时: {time.time() - start_time:.2f} 秒")

        # 3. 启动持续压测与监控
        print(f"开始持续写入消息（并发 Worker 数: {CONCURRENCY}，按 Ctrl+C 停止）...")
        stats = Stats()
        monitor_task = asyncio.create_task(monitor_loop(stats, stop_event))

        worker_tasks = [
            asyncio.create_task(
                worker_loop(
                    worker_id=w,
                    node_idx=w % node_count,
                    conn=connections[w % node_count],
                    node_count=node_count,
                    stats=stats,
                    stop_event=stop_event,
                )
            )
            for w in range(CONCURRENCY)
        ]

        await asyncio.gather(*worker_tasks)
        await monitor_task
    finally:
        for conn in connections:
            await conn.close()
        print("程序已安全退出。")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
