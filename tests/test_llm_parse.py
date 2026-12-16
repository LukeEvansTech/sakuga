"""Reading the model's answer."""

import pytest
from sakuga.llm import _parse


@pytest.mark.parametrize(
    "text, want",
    [
        ('{"kind": "cel", "notes": "ok"}', {"kind": "cel", "notes": "ok"}),
        # Seen live on 2026-12-16, in one answer of ten: complete, then a stray comma and quote.
        ('{"kind":"print","notes":"A sheet.","}', {"kind": "print", "notes": "A sheet."}),
        ('{"kind": "reproduction","}', None),  # no flags: asked again, never taken as it is
        ('{"notes": "ends in a comma,"}', {"notes": "ends in a comma,"}),
        ('{"kind": "cel", "notes": "cut o', None),
        ("no answer", None),
    ],
)
def test_a_complete_answer_with_a_stray_ending_is_read(text, want):
    assert _parse(text) == want
