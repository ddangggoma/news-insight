"""LM Studio is off by default since 2026-12-07 (user decision): nothing calls it unless
LOCAL_MODELS=true."""

from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException
from typer.testing import CliRunner

from news_insight import cli, config
from news_insight.cards import engines
from news_insight.cards.engines import EngineOutput, Quota
from news_insight.config import Settings
from news_insight.deals import extract
from news_insight.deals.extract import ScanStats
from news_insight.ops import checks, host
from news_insight.public import routes
from news_insight.stories import semantic
from news_insight.taxonomy import embeddings

runner = CliRunner()
OFF = Settings(_env_file=None)


def no_local(*_args: object, **_kwargs: object) -> object:
    raise AssertionError("LM Studio must not be called while local models are off")


@pytest.fixture
def off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "get_settings", lambda: OFF)
    monkeypatch.setattr(cli, "get_settings", lambda: OFF)
    monkeypatch.setattr(semantic, "lm_studio_embed", no_local)
    monkeypatch.setattr(routes.ask_service, "lm_studio_chat", no_local)
    monkeypatch.setattr(cli, "session_scope", no_local)


def test_local_models_are_off_by_default() -> None:
    assert OFF.local_models is False
    assert Settings(_env_file=None, local_models=True).local_models is True


def test_embedder_refuses_without_calling_lm_studio(off: None) -> None:
    embed = embeddings.embedder()
    with pytest.raises(embeddings.EmbeddingUnavailable, match="local models are off"):
        embed(["위성 직접통신"])


def test_ask_answers_503_without_calling_lm_studio(off: None) -> None:
    with pytest.raises(HTTPException) as raised:
        routes.ask_engines()
    assert raised.value.status_code == 503
    assert raised.value.detail == "local models are off"


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["cards", "triage"], "triage skipped: local models are off"),
        (["cards", "embed"], "card embeddings skipped: local models are off"),
        (["stories", "semantic"], "stories semantic skipped: local models are off"),
    ],
)
def test_local_model_commands_skip_cleanly(off: None, args: list[str], said: str) -> None:
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert said in result.output


def test_qwen_only_card_run_is_refused(off: None) -> None:
    result = runner.invoke(cli.app, ["cards", "run", "--qwen-only"])
    assert result.exit_code == 1
    assert "local models are off" in result.output


def test_host_snapshot_skips_the_qwen_probe() -> None:
    snapshot = host.collect(
        lm_url=None,
        lm_model="qwen/qwen3.8-27b",
        now=datetime(2026, 12, 7, tzinfo=UTC),
        runner=lambda *a, **k: type("R", (), {"stdout": ""})(),
        http=no_local,
    )
    assert "qwen" not in snapshot
    assert all(f.key != "qwen_unloaded" for f in checks.check_host(snapshot))


class FakeAgy:
    """Stands in for cards.engines.AgyEngine: quota from `usage`, deals from `ask`."""

    prompts: list[str] = []

    def __init__(self, *, executable: str, model: str, timeout_seconds: int) -> None:
        self.model = model

    def usage(self) -> Quota:
        return Quota(weekly=80, five_hour=90)

    def ask(self, prompt: str, schema: dict[str, Any]) -> EngineOutput:
        FakeAgy.prompts.append(prompt)
        return EngineOutput(raw={"results": []}, model=self.model)


class SpentAgy(FakeAgy):
    def usage(self) -> Quota:
        return Quota(weekly=5, five_hour=90)


def test_deals_use_antigravity_when_local_models_are_off(
    off: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def scan(session: Any, chat: Any, *, model: str, now: Any, limit: int, batch_size: int):
        seen.update(model=model, batch_size=batch_size, answer=chat("system", "[]", {}))
        return ScanStats(read=1)

    monkeypatch.setattr(engines, "AgyEngine", FakeAgy)
    monkeypatch.setattr(extract, "scan", scan)
    monkeypatch.setattr(extract, "lm_studio_chat", no_local)
    monkeypatch.setattr(cli, "session_scope", lambda: nullcontext(_Session()))
    result = runner.invoke(cli.app, ["cards", "deals"])
    assert result.exit_code == 0, result.output
    assert seen == {
        "model": OFF.card_agy_model,
        "batch_size": extract.AGY_BATCH,
        "answer": {"results": []},
    }
    assert "입력:\n[]" in FakeAgy.prompts[-1]


def test_deals_wait_while_antigravity_is_at_its_reserve(
    off: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engines, "AgyEngine", SpentAgy)
    monkeypatch.setattr(extract, "scan", no_local)
    result = runner.invoke(cli.app, ["cards", "deals"])
    assert result.exit_code == 0, result.output
    assert "Antigravity at its reserve" in result.output


class _Session:
    def begin_nested(self) -> "_Session":
        return self

    def commit(self) -> None: ...

    def rollback(self) -> None: ...
