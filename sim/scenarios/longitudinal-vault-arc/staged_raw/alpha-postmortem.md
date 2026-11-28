# Project Alpha Load-Test Postmortem

During the Q3 soak test at 25,000 events/sec, the 2-second checkpoint flush stalled shard writers and pushed p99 ingestion latency to 380 ms (contradicting the architecture spec's sub-50 ms expectation). Reducing flush batch size to 250 ms restored p99 latency to 44 ms.
