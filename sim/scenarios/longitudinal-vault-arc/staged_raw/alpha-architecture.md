# Project Alpha Architecture Spec

- Queue transport: Partitioned local ring buffer (64 shards).
- Expected p99 ingestion latency: under 50 ms at 25,000 events/sec.
- Durability: Periodic checkpoint flush every 2 seconds.
