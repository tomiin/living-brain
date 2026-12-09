# Gizmo DB lock timeout on network drives

Verified 2026-04-02 on gizmo-db 2.0.1, python 3.11.

Gizmo DB uses file locks. On a network drive the lock call can hang for 30 seconds and then fail
with `LockTimeout`. Moving the database file to a local disk fixed it. Tested three times.

Rule: keep the database on local disk, and keep only the Markdown notes on shared storage.
