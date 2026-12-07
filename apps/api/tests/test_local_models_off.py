"""LM Studio is off by default since 2026-12-07 (user decision): nothing calls it unless
LOCAL_MODELS=true."""

from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from news_insight import cli, config
from news_insight.config import Settings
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
        (["cards", "deals"], "deals: skipped, local models are off"),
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


@pytest.mark.db
def test_deal_stall_is_not_checked_while_local_models_are_off(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    stalled = checks.Finding("deals_stalled", checks.Severity.WARNING, "stalled", "")
    monkeypatch.setattr(checks, "check_deals", lambda session, now: [stalled])
    now = datetime(2026, 12, 7, tzinfo=UTC)

    monkeypatch.setattr(config, "get_settings", lambda: OFF)
    keys = {f.key for f in checks.run_checks(db_session, now=now, queue_length=0)}
    assert "deals_stalled" not in keys

    on = Settings(_env_file=None, local_models=True)
    monkeypatch.setattr(config, "get_settings", lambda: on)
    keys = {f.key for f in checks.run_checks(db_session, now=now, queue_length=0)}
    assert "deals_stalled" in keys
