package main

import (
	"context"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	amqp "github.com/rabbitmq/amqp091-go"
)

const (
	// 默认填入你的 3 个节点地址，也支持通过环境变量 AMQP_URIS 逗号分隔传入
	defaultAmqpURIs = "amqp://admin:password@rabbit1:5672/,amqp://admin:password@rabbit2:5672/,amqp://admin:password@rabbit3:5672/"
	queueCount      = 1000
	maxConcurrency  = 60 // 总并发 Worker 数（建议设为节点数的倍数，如 3 节点设 60，即每节点 20 个 Worker）
	publishDelay    = 0
)

func main() {
	urisEnv := os.Getenv("AMQP_URIS")
	if urisEnv == "" {
		urisEnv = defaultAmqpURIs
	}
	uris := strings.Split(urisEnv, ",")

	// 1. 为每个节点建立独立的 TCP Connection，组成连接池
	conns := make([]*amqp.Connection, 0, len(uris))
	for _, uri := range uris {
		uri = strings.TrimSpace(uri)
		if uri == "" {
			continue
		}
		conn, err := amqp.Dial(uri)
		if err != nil {
			log.Fatalf("无法连接到节点 %s: %v", uri, err)
		}
		defer conn.Close()
		conns = append(conns, conn)
		log.Printf("已成功连接节点: %s", uri)
	}

	nodeCount := len(conns)
	if nodeCount == 0 {
		log.Fatal("未配置有效的 RabbitMQ 节点地址")
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	// 2. 轮询向 3 个节点创建 1000 个 Quorum Queue，并指定 client-local 策略
	// 效果：queue.0, 3, 6... 的 Leader 在节点0；queue.1, 4, 7... 的 Leader 在节点1；以此类推
	startTime := time.Now()
	log.Printf("开始在 %d 个节点上均衡创建 %d 个 Quorum Queue...", nodeCount, queueCount)
	createQueues(conns)
	log.Printf("队列创建完成，耗时: %v", time.Since(startTime))

	// 3. 持续并发写入：每个队列的消息严格走其 Leader 所在节点的直连 Connection
	log.Printf("开始持续写入消息（并发 Worker 数: %d，按 Ctrl+C 停止）...", maxConcurrency)
	continuousPublish(ctx, conns)
	log.Println("程序已安全退出。")
}

func createQueues(conns []*amqp.Connection) {
	var wg sync.WaitGroup
	sem := make(chan struct{}, maxConcurrency)
	nodeCount := len(conns)

	// 关键参数："client-local" 强制让接收声明请求的节点成为该 Quorum Queue 的 Raft Leader
	args := amqp.Table{
		"x-queue-type":          "quorum",
		"x-queue-leader-locator": "client-local",
	}

	for i := 0; i < queueCount; i++ {
		wg.Add(1)
		sem <- struct{}{}

		go func(idx int) {
			defer wg.Done()
			defer func() { <-sem }()

			// 按取模分配节点：第 idx 个队列就在第 idx % nodeCount 个节点上创建
			targetConn := conns[idx%nodeCount]
			ch, err := targetConn.Channel()
			if err != nil {
				log.Printf("打开 Channel 失败: %v", err)
				return
			}
			defer ch.Close()

			qName := fmt.Sprintf("quorum.queue.%d", idx)
			_, err = ch.QueueDeclare(
				qName,
				true,  // durable
				false, // autoDelete
				false, // exclusive
				false, // noWait
				args,
			)
			if err != nil {
				log.Printf("创建队列 %s 失败: %v", qName, err)
			}
		}(i)
	}
	wg.Wait()
}

func continuousPublish(ctx context.Context, conns []*amqp.Connection) {
	var wg sync.WaitGroup
	var totalSent atomic.Uint64
	var totalConfirmed atomic.Uint64
	nodeCount := len(conns)

	// 后台吞吐量监控
	go func() {
		ticker := time.NewTicker(2 * time.Second)
		defer ticker.Stop()
		var lastConfirmed uint64

		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				currConfirmed := totalConfirmed.Load()
				currSent := totalSent.Load()
				rate := (currConfirmed - lastConfirmed) / 2
				lastConfirmed = currConfirmed
				log.Printf("[集群压测监控] 已发送: %d | 已落盘确认: %d | 实时总速率: %d msg/s", currSent, currConfirmed, rate)
			}
		}
	}()

	// 启动 Worker 池，将 Worker 均匀绑定到 3 个节点的 Connection 上
	for w := 0; w < maxConcurrency; w++ {
		wg.Add(1)
		go func(workerID int) {
			defer wg.Done()

			// 当前 Worker 专属绑定的节点索引（0, 1, 或 2）
			nodeIdx := workerID % nodeCount
			targetConn := conns[nodeIdx]

			ch, err := targetConn.Channel()
			if err != nil {
				log.Printf("Worker %d (节点 %d) 打开 Channel 失败: %v", workerID, nodeIdx, err)
				return
			}
			defer ch.Close()

			if err := ch.Confirm(false); err != nil {
				log.Printf("Worker %d 开启 Confirm 模式失败: %v", workerID, err)
				return
			}

			confirms := ch.NotifyPublish(make(chan amqp.Confirmation, 200))
			inflight := make(chan struct{}, 200)

			go func() {
				for confirmed := range confirms {
					<-inflight
					if confirmed.Ack {
						totalConfirmed.Add(1)
					} else {
						log.Printf("Worker %d 收到消息 Nack", workerID)
					}
				}
			}()

			// 只轮询属于当前节点（nodeIdx）的那些队列！
			// 例如：绑定 rabbit1 (nodeIdx=0) 的 Worker 只发 quorum.queue.0, 3, 6, 9...
			qIdx := nodeIdx
			var msgSeq uint64

			for {
				select {
				case <-ctx.Done():
					return
				case inflight <- struct{}{}:
					qName := fmt.Sprintf("quorum.queue.%d", qIdx)
					body := fmt.Sprintf("Node-%d Worker-%d Msg-%d -> %s", nodeIdx, workerID, msgSeq, qName)

					pubCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
					err := ch.PublishWithContext(pubCtx,
						"",
						qName,
						false,
						false,
						amqp.Publishing{
							DeliveryMode: amqp.Persistent,
							ContentType:  "text/plain",
							Body:         []byte(body),
						},
					)
					cancel()

					if err != nil {
						<-inflight
						if ctx.Err() == nil {
							log.Printf("Worker %d 发送到 %s 失败: %v", workerID, qName, err)
							time.Sleep(500 * time.Millisecond)
						}
						continue
					}

					totalSent.Add(1)
					msgSeq++

					// 步长为 nodeCount，保证永远只命中 Leader 在本节点的队列
					qIdx += nodeCount
					if qIdx >= queueCount {
						qIdx = nodeIdx
					}

					if publishDelay > 0 {
						select {
						case <-ctx.Done():
							return
						case <-time.After(publishDelay):
						}
					}
				}
			}
		}(w)
	}

	wg.Wait()
}
