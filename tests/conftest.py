import pytest

from app import ROOT
from app.config import AppConfig, Secrets, load_config
from app.context import Ctx
from app.db import connect
from app.llm.fake import FakeLLM

MODELS = {"cheap": "m-cheap", "strong": "m-strong"}


@pytest.fixture
def secrets():
    return Secrets(telegram_bot_token="123:SECRET", owner_chat_id=42, gigachat_credentials="giga-SECRET")


@pytest.fixture
def conn():
    c = connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def ctx(tmp_path, secrets):
    cfg = load_config(ROOT / "config.example.yaml").model_copy(update={
        "db_path": str(tmp_path / "a.db"), "users_dir": str(tmp_path / "users")})
    c = Ctx.build(cfg, secrets, llm=FakeLLM(models=MODELS))
    yield c
    c.conn.close()


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch):
    from app.sources import browser
    monkeypatch.setattr(browser, "_available", False)
    monkeypatch.setattr(browser, "_why_unavailable", "тесты")
