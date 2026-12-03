"""``client.sources``: the uploaded and synced files, and deleting activities through them.

The transport is faked at ``Client._request``, as in ``tests/test_resources.py``, so each test
sees exactly what would go on the wire.
"""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

import sweatstack
from sweatstack import SourceResponse, SourceStatus, WriterKind
from sweatstack.client import Client

AWARE = datetime(2026, 12, 1, 8, 0, tzinfo=timezone(timedelta(hours=1)))


@pytest.fixture
def client():
    return Client(api_key="test-token", url="https://test.sweatstack.no")


def _response(body=None):
    response = MagicMock()
    response.json.return_value = body
    return response


def _source(source_id: str = "src_123", **fields) -> dict:
    return {
        "id": source_id,
        "type": "fit",
        "filename": "ride.fit",
        "status": "processed",
        "activity_ids": ["act_1", "act_2"],
        "created_at": "2026-12-01T07:00:00Z",
        "writer": "athlete",
        **fields,
    }


class TestRetrieve:
    def test_gets_the_source_by_id(self, client):
        with patch.object(client, "_request", return_value=_response(_source())) as request:
            source = client.sources.retrieve("src_123")
        assert request.call_args.args == ("get", "/api/v1/sources/src_123")
        assert isinstance(source, SourceResponse)
        assert source.activity_ids == ["act_1", "act_2"]


class TestDelete:
    def test_deletes_the_source_by_id(self, client):
        with patch.object(client, "_request", return_value=_response()) as request:
            result = client.sources.delete("src_123")
        assert request.call_args.args == ("delete", "/api/v1/sources/src_123")
        assert request.call_args.kwargs == {}
        assert result is None

    def test_delete_relayed_addresses_the_source_by_external_id(self, client):
        with patch.object(client, "_request", return_value=_response()) as request:
            result = client.sources.delete_relayed(external_id="1001")
        assert request.call_args.args == ("delete", "/api/v1/sources")
        assert request.call_args.kwargs == {"params": {"external_id": "1001"}}
        assert result is None

    def test_external_id_is_keyword_only(self, client):
        with pytest.raises(TypeError):
            client.sources.delete_relayed("1001")  # type: ignore[misc]


class TestList:
    def test_sends_no_filters_by_default(self, client):
        with patch.object(client, "_request", return_value=_response([_source()])) as request:
            sources = client.sources.list()
        assert request.call_args.args == ("get", "/api/v1/sources")
        assert request.call_args.kwargs["params"] == {"limit": 50, "offset": 0}
        assert [s.id for s in sources] == ["src_123"]

    def test_sends_every_filter_by_its_wire_name(self, client):
        with patch.object(client, "_request", return_value=_response([])) as request:
            client.sources.list(
                status=SourceStatus.processing,
                writer=WriterKind.application,
                platform="strava",
                created_after=AWARE,
                created_before=AWARE + timedelta(days=1),
            )
        assert request.call_args.kwargs["params"] == {
            "status": "processing",
            "writer": "application",
            "platform": "strava",
            "created_after": "2026-12-01T08:00:00+01:00",
            "created_before": "2026-12-02T08:00:00+01:00",
            "limit": 50,
            "offset": 0,
        }

    def test_enum_filters_accept_strings(self, client):
        with patch.object(client, "_request", return_value=_response([])) as request:
            client.sources.list(status="failed", writer="sweatstack")
        params = request.call_args.kwargs["params"]
        assert (params["status"], params["writer"]) == ("failed", "sweatstack")

    def test_limit_pages_through_the_endpoint(self, client):
        pages = [[_source(f"src_{i}") for i in range(n)] for n in (50, 50, 20)]
        with patch.object(
            client, "_request", side_effect=[_response(page) for page in pages]
        ) as request:
            sources = client.sources.list(limit=120, offset=10)
        assert len(sources) == 120
        assert [call.kwargs["params"] for call in request.call_args_list] == [
            {"limit": 50, "offset": 10},
            {"limit": 50, "offset": 60},
            {"limit": 20, "offset": 110},
        ]

    @pytest.mark.parametrize("param", ["created_after", "created_before"])
    def test_a_naive_datetime_fails_before_any_request(self, client, param):
        with patch.object(client, "_request") as request:
            with pytest.raises(ValueError, match=param):
                client.sources.list(**{param: datetime(2026, 12, 1)})
        request.assert_not_called()

    @pytest.mark.parametrize("param", ["created_after", "created_before"])
    def test_a_date_fails_before_any_request(self, client, param):
        with patch.object(client, "_request") as request:
            with pytest.raises(TypeError, match=param):
                client.sources.list(**{param: date(2026, 12, 1)})
        request.assert_not_called()


def test_the_module_level_interface_has_sources():
    assert isinstance(sweatstack.sources, type(Client.__new__(Client).sources))
