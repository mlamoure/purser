"""``/live``: subscribe to any REST read (issue #1331, DESIGN §10 "Live reads").

A subscription is exactly a GET operation in ``openapi.json``; its snapshot
and updates come from the same route handler, serializer and read
authorization as that GET. Each GET route declares the coarse topics it reads
with :func:`purser.live.topics.live` (or is marked not live with
:func:`purser.live.topics.not_live`); writes publish their topics on the
existing encrypted per-transaction notice.
"""
