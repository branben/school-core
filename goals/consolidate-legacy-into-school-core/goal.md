# Goal: Consolidate legacy src/ modules into school_core

The objective: consolidate the remaining legacy modules (src/core, src/crew, src/tools, src/sensors, src/review, src/bridge, src/math, plus root-level entire_review.py and agentmail_poller.py) into src/school_core/ as subpackages, repoint all bare and src.-prefixed imports, remove the legacy re-export shims in director/__init__.py, delete the legacy directories, and leave the test suite green. Delivered as a single squashed commit.

See `facts.md` for the shared understanding of done conditions.
See `plan.md` for the execution plan (10 phases).

## Done condition
All legacy dirs and the two root files are deleted; every import resolves to school_core.*; full pytest suite green; ruff clean; one squashed commit.
