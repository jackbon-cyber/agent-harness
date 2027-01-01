import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_harness.config import Settings  # noqa: E402
from agent_harness.model import FakeModel  # noqa: E402
from agent_harness.runtime import HarnessFacade  # noqa: E402
from agent_harness.server import build_app, build_registry  # noqa: E402
from agent_harness.session import SessionStore  # noqa: E402


@pytest.fixture()
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "data", max_rounds=4)


@pytest.fixture()
def registry(settings):
    return build_registry(settings)


@pytest.fixture()
def fake_model():
    return FakeModel()


@pytest.fixture()
def store(settings):
    return SessionStore(settings.data_dir)


@pytest.fixture()
def facade(settings, registry, store, fake_model):
    return HarnessFacade(settings, registry, store=store, model=fake_model)


@pytest.fixture()
def app(settings, fake_model, tmp_path):
    s = Settings(data_dir=tmp_path / "appdata", max_rounds=4)
    return build_app(s, model=fake_model)
