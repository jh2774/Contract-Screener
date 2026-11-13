"""Settings every test runs under."""
import pytest


@pytest.fixture(autouse=True)
def no_opensanctions_download(monkeypatch):
    """A scheduler call with nothing to screen loads OpenSanctions' bulk files,
    about 1.3 GB (people_sources.py). No test may start that download; the
    tests of it use a stand-in for the files."""
    monkeypatch.setenv("FOCI_OPENSANCTIONS", "off")
