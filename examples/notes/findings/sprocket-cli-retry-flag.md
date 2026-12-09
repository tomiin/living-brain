---
name: Sprocket CLI retry flag
status: verified
tags: sprocket, cli, network
versions: sprocket 0.9.3, node 22.4.0
---

# Sprocket CLI retry flag

Checked 2026-05-20 by reading the Sprocket CLI source and running it.

`sprocket push --retry 3` retries only on HTTP 503. It does not retry on timeouts. For timeouts,
wrap the call in a shell loop instead.
