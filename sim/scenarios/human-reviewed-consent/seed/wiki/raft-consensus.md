---
type: concept
title: Raft Consensus
description: Leader-based state machine replication protocol.
status: active
tags:
  - distributed
  - consensus
sources:
  - raw/raft-2025.md
---
# Raft Consensus

Raft elects a single leader per term via majority quorum and uses randomized election timeouts of 150-300 ms ([2025 Summary](../raw/raft-2025.md)).

See [[distributed-moc]].
