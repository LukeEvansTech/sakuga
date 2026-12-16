"""A photo that fails for a moment is asked for once more; one that is not there is not."""

import io
import urllib.error

import pytest
from sakuga import images

URL = "https://example.invalid/a.jpg"


def refuse(code):
    return urllib.error.HTTPError(URL, code, "no", {}, None)


@pytest.mark.parametrize(
    "answers, read",
    [
        ([TimeoutError(), b"photo"], b"photo"),
        ([refuse(503), b"photo"], b"photo"),
        ([refuse(503), refuse(503)], None),
        ([refuse(404)], None),
    ],
)
def test_one_more_try_unless_it_is_gone(monkeypatch, answers, read):
    left = list(answers)

    def urlopen(_req, timeout=0):
        del timeout
        got = left.pop(0)
        if isinstance(got, Exception):
            raise got
        return io.BytesIO(got)

    monkeypatch.setattr(images.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(images.time, "sleep", lambda _s: None)
    if read:
        assert images.fetch(URL) == read
    else:
        with pytest.raises(urllib.error.HTTPError):
            images.fetch(URL)
    assert not left
