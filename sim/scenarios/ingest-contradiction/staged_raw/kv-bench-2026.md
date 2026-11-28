# KV Store Durability Benchmark (October 2026)

Re-running the identical 80% read / 20% write 1 KB workload with crash-safe durability (`fsync=on`) contradicts the earlier 120,000 ops/sec headline figure:

- Sustained throughput: 84,000 ops/sec (30% lower than the March 2025 `fsync=off` run).
- Tail latency (p99): 7.8 ms.
- Finding: Production deployments must budget against 84,000 ops/sec, not 120,000 ops/sec.
