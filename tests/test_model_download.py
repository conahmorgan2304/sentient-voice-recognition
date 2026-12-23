"""The engine's model download: only known files are accepted, and a moved or changed copy isn't the end of it."""
from hashlib import sha256
from io import BytesIO
import re

import download_models as dm
import pytest

GOOD, REBUILT, TAMPERED = b"model", b"model re-exported", b"something else"


def digest(data):
    return sha256(data).hexdigest()


@pytest.fixture
def web(monkeypatch, tmp_path):
    """Two sources for one model; returns what each address serves and the addresses asked for."""
    served, asked = {}, []

    def urlopen(url, timeout):
        asked.append(url)
        if isinstance(body := served[url], Exception):
            raise body
        return BytesIO(body)

    sources = (("https://first/m", digest(GOOD)), ("https://second/m", digest(REBUILT)))
    monkeypatch.setattr(dm, "urlopen", urlopen)
    monkeypatch.setattr(dm, "MODEL_DIR", tmp_path / "models")
    monkeypatch.setattr(dm, "MODELS", (("m.onnx", 100, sources),))
    return served, asked


def saved():
    return dm.MODEL_DIR / "m.onnx"


def test_the_first_source_is_enough(web):
    served, asked = web
    served["https://first/m"] = GOOD
    dm.main()
    assert saved().read_bytes() == GOOD
    assert asked == ["https://first/m"]


@pytest.mark.parametrize("broken", [TAMPERED, b"x" * 101, OSError("gone")])
def test_a_bad_first_source_falls_back_to_the_second(web, broken):
    served, _ = web
    served.update({"https://first/m": broken, "https://second/m": REBUILT})
    dm.main()
    assert saved().read_bytes() == REBUILT


def test_a_file_nobody_vouched_for_is_never_kept(web):
    served, _ = web
    served.update({"https://first/m": TAMPERED, "https://second/m": TAMPERED})
    with pytest.raises(ValueError, match="m.onnx") as err:
        dm.main()
    assert digest(TAMPERED) in str(err.value)  # says what arrived, so a changed file is easy to report
    assert not saved().exists()


def test_every_model_has_two_sources_and_one_that_cannot_change():
    for name, _, sources in dm.MODELS:
        assert len(sources) >= 2, name
        assert any(re.search(r"/resolve/[0-9a-f]{40}/", url) for url, _ in sources), name
        assert all(re.fullmatch(r"[0-9a-f]{64}", known) for _, known in sources), name
