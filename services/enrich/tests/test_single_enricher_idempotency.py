"""Unit tests for the enrichers' skip-if-already-enriched guard.

Enrichment is the only paid step in the pipeline, and it had no idempotency
check while transform and curate_all both did — so a repeat run bought a full
LLM pass to rewrite identical output.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fpl_enrich.handlers.single_enricher import (
    _already_enriched,
    _enriched_output_key,
    _run_single_enricher,
    sentiment_main,
)


def _s3(exists: bool) -> MagicMock:
    client = MagicMock()
    client.object_exists.return_value = exists
    return client


def test_output_key_is_partitioned_by_season_and_gameweek() -> None:
    key = _enriched_output_key("sentiment", "2026-27", 7)
    assert key == "enriched/sentiment/season=2026-27/gameweek=07/results.json"


def test_already_enriched_returns_none_when_output_is_absent() -> None:
    assert _already_enriched(_s3(False), "bucket", "sentiment", "2026-27", 7) is None


def test_already_enriched_reports_zero_cost_when_output_exists() -> None:
    result = _already_enriched(_s3(True), "bucket", "sentiment", "2026-27", 7)

    assert result is not None
    assert result["skipped"] is True
    assert result["cost"]["cost_usd"] == 0.0
    assert result["records_enriched"] == 0


@pytest.mark.asyncio
async def test_enricher_makes_no_llm_call_when_the_gameweek_is_already_enriched() -> None:
    """The guard must sit ahead of the secret fetch and the Anthropic client."""
    secret = MagicMock()
    runner = AsyncMock()

    with (
        patch("fpl_enrich.handlers.single_enricher.S3Client", return_value=_s3(True)),
        patch("fpl_enrich.handlers.single_enricher._get_secret", secret),
        patch("fpl_enrich.handlers.single_enricher._run_single_enricher", runner),
    ):
        result = await sentiment_main(season="2026-27", gameweek=7)

    assert result["skipped"] is True
    secret.assert_not_called()
    runner.assert_not_awaited()


@pytest.mark.asyncio
async def test_force_re_enriches_even_when_output_exists() -> None:
    runner = AsyncMock(return_value={"enricher": "sentiment"})

    with (
        patch("fpl_enrich.handlers.single_enricher.S3Client", return_value=_s3(True)),
        patch("fpl_enrich.handlers.single_enricher._load_players", return_value=[]),
        patch("fpl_enrich.handlers.single_enricher._load_news_articles", return_value=[]),
        patch("fpl_enrich.handlers.single_enricher._attach_news_to_players", return_value=[]),
        patch("fpl_enrich.handlers.single_enricher._get_secret", return_value="key"),
        patch("fpl_enrich.handlers.single_enricher.anthropic"),
        patch("fpl_enrich.handlers.single_enricher._run_single_enricher", runner),
    ):
        result = await sentiment_main(season="2026-27", gameweek=7, force=True)

    assert "skipped" not in result
    runner.assert_awaited_once()


@pytest.mark.asyncio
async def test_enricher_writes_nothing_when_every_record_fails() -> None:
    """All-null output would be skipped as already enriched on every later run."""
    s3 = _s3(False)
    enricher = MagicMock()
    enricher.apply = AsyncMock(return_value=[None, None])
    enricher.valid_count = 0
    enricher.invalid_count = 2

    with (
        patch("fpl_enrich.handlers.single_enricher.S3Client", return_value=s3),
        pytest.raises(RuntimeError, match="all 2 records failed"),
    ):
        await _run_single_enricher(
            "sentiment", enricher, [{"id": 1}, {"id": 2}], "2026-27", 14, "bucket"
        )

    s3.put_json.assert_not_called()


@pytest.mark.asyncio
async def test_enricher_writes_output_when_some_records_succeed() -> None:
    s3 = _s3(False)
    enricher = MagicMock()
    enricher.apply = AsyncMock(return_value=[{"summary": "ok"}, None])
    enricher.valid_count = 1
    enricher.invalid_count = 1
    enricher.MODEL = "claude-haiku-4-5-20251001"
    enricher.total_input_tokens = 0
    enricher.total_output_tokens = 0

    with patch("fpl_enrich.handlers.single_enricher.S3Client", return_value=s3):
        result = await _run_single_enricher(
            "sentiment", enricher, [{"id": 1}, {"id": 2}], "2026-27", 14, "bucket"
        )

    s3.put_json.assert_called_once()
    assert result["records_enriched"] == 1
