# KV Store Benchmark Report (March 2025)

- Workload: 80% reads / 20% writes, 1 KB values, 8 client threads.
- Sustained throughput: 120,000 ops/sec.
- Tail latency (p99): 4.2 ms.
- Configuration note: WAL group commit used asynchronous flush (`fsync=off`).
