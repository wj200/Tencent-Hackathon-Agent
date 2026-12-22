"""CHANNEL-1: sends are spaced out by the gateway.

The rest of the suite runs with the spacing set to zero (see
no_send_throttle_wait in conftest.py), so this is what proves it works."""

import asyncio
import time

from app.channels import outbound


async def test_concurrent_sends_are_spaced_out(monkeypatch):
    monkeypatch.setattr(outbound, "THROTTLE_SECONDS", 0.2)
    monkeypatch.setattr(outbound, "_last_send_at", 0.0)
    sent_at = []

    async def _send():
        await outbound._throttle()
        sent_at.append(time.monotonic())

    await asyncio.gather(_send(), _send(), _send())

    gaps = [later - earlier for earlier, later in zip(sent_at, sent_at[1:], strict=False)]
    assert len(gaps) == 2
    assert all(gap >= 0.19 for gap in gaps), gaps


def test_production_spacing_is_three_seconds():
    """docs/03: one message every three seconds."""
    assert outbound.THROTTLE_SECONDS == 3.0
