---
type: synthesis
title: KV Store Throughput
description: Sustained throughput and p99 latency benchmarks for the embedded KV store.
status: active
tags:
  - storage
  - benchmark
sources:
  - raw/kv-bench-2025.md
---
# KV Store Throughput

In the March 2025 benchmark ([2025 Report](../raw/kv-bench-2025.md)), the KV store achieved 120,000 ops/sec with a 4.2 ms p99 latency under an 80/20 read/write workload (`fsync=off`).

See also [[storage-moc]].
