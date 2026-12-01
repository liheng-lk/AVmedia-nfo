"""Tests for metadata lookup certainty used by Stage 1 classification."""

from avmedia.config import ScraperConfig
from avmedia.scraper.aggregator import MetadataAggregator
from avmedia.scraper.models import MovieMetadata


class FakeProvider:
    def __init__(self, *, result=None, uncertain=False, name="fake"):
        self.name = name
        self.result = result
        self.uncertain = uncertain
        self.last_request_uncertain = False

    def scrape(self, code, category="standard"):
        self.last_request_uncertain = self.uncertain
        return self.result


def test_aggregator_distinguishes_not_found_from_transport_error():
    config = ScraperConfig()
    not_found = MetadataAggregator(config, providers=[FakeProvider()])
    assert not_found.scrape_with_status("SSIS-999", "standard") == (None, "not_found")

    uncertain = MetadataAggregator(config, providers=[FakeProvider(uncertain=True)])
    assert uncertain.scrape_with_status("SSIS-999", "standard") == (None, "error")


def test_aggregator_returns_matched_metadata_even_if_other_provider_is_uncertain():
    config = ScraperConfig()
    metadata = MovieMetadata(code="SSIS-123", title="测试作品", source="fake")
    aggregator = MetadataAggregator(config, providers=[
        FakeProvider(uncertain=True, name="unavailable"),
        FakeProvider(result=metadata, name="available"),
    ])
    result, status = aggregator.scrape_with_status("SSIS-123", "standard")
    assert status == "matched"
    assert result is metadata


def test_aggregator_fails_closed_when_no_provider_is_enabled():
    aggregator = MetadataAggregator(ScraperConfig(), providers=[])
    assert aggregator.scrape_with_status("SSIS-123") == (None, "error")
