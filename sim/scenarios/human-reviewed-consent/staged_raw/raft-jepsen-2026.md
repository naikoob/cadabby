# Jepsen Raft Lease Audit (June 2026)

Under asymmetric network partitions combined with 140 ms clock skew, linearizable lease reads returned stale values on the deposed leader for up to 140 ms unless `ReadIndex` quorum round-trips were enabled.
