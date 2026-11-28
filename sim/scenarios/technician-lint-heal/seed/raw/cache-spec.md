# Edge Cache Eviction & Policy Spec

- Eviction algorithm: W-TinyLFU with 1% admission window and 99% main SLRU space.
- Default object TTL: 60 seconds, capped at 300 seconds for immutable static assets.
