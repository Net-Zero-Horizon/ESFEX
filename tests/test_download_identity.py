"""ESFEX's downloads name the program to the servers, never a person."""

import re
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("overpy")

import esfex  # noqa: E402
from esfex.visualization.workflows import grid_mapping_fetchers as gf  # noqa: E402

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}")


class _SentError(Exception):
    pass


@pytest.mark.parametrize("method, fetch", [
    ("get", lambda: gf._http_get_with_retry("https://example.com/plants.csv")),
    ("post", lambda: gf.OSMGridFetcher((35.0, 139.0, 35.1, 139.1))._fetch()),
])
def test_requests_carry_the_program_and_no_address(monkeypatch, tmp_path, method, fetch):
    import requests

    sent = []

    def send(url, *args, headers=None, **kwargs):
        sent.append(headers["User-Agent"])
        raise _SentError

    monkeypatch.setenv("ESFEX_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(gf.OSMGridFetcher, "_tile_cache_path", lambda self, tile: None)
    monkeypatch.setattr(requests, method, send)
    with pytest.raises(_SentError):
        fetch()
    assert sent and all(ua.startswith("ESFEX") and not EMAIL.search(ua) for ua in sent)


def test_the_code_holds_no_email_address():
    root = Path(esfex.__file__).parent
    found = {f"{p.relative_to(root)}: {m}"
             for ext in ("*.py", "*.jl") for p in root.rglob(ext)
             for m in EMAIL.findall(p.read_text(encoding="utf-8", errors="ignore"))
             if not m.endswith("@example.com")}
    assert not found
