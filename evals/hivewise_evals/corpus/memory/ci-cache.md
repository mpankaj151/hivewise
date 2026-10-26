---
name: CI cache
description: How CI caches wheels
type: project
---

The CI pipeline caches Python wheels keyed on the hash of uv.lock. A cache miss adds about three minutes to a run.
