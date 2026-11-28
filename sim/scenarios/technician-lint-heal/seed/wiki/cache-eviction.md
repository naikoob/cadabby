---
type: concept
title: Cache Eviction
description: Edge cache eviction policy using W-TinyLFU.
status: active
tags:
  - "cache eviction"
sources:
  - raw/cache-spec.md
verified:
  - by: agent:prior-run
    at: 2026-01-10T00:00:00Z
    of: sha256:0000000000000000000000000000000000000000000000000000000000000000
    method: source-crosscheck
---
# Cache Eviction

The edge cache uses W-TinyLFU with a 1% admission window and 99% main SLRU space ([Cache Spec](../../raw/cache-spec.md)).

Reminder: compare hit rates once [[missing-benchmark]] is published.

See [[cache-moc]].
