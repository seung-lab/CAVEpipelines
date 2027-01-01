"""How many workers the graph's Bigtable can feed, by what Google says of its nodes."""

import io
import json

import pytest

from cave_pipeline import bigtable


@pytest.fixture
def google(monkeypatch):
    """Answers each request with what it is given, and keeps what was asked."""
    asked = []

    def answers(*clusters):
        def urlopen(request, timeout):
            asked.append((request.full_url, dict(request.header_items())))
            return io.BytesIO(json.dumps({"clusters": clusters}).encode())

        monkeypatch.setattr(bigtable.urllib.request, "urlopen", urlopen)
        return asked

    monkeypatch.setattr(bigtable.gke, "token_source", lambda key: lambda: f"by {key}")
    return answers


@pytest.fixture
def cfg(cfg, monkeypatch):
    monkeypatch.setattr(type(cfg), "credentials", lambda self: "the key")
    return cfg


SET = {"serveNodes": 4}
SCALED = {
    "serveNodes": 1,
    "clusterConfig": {
        "clusterAutoscalingConfig": {
            "autoscalingLimits": {"minServeNodes": 1, "maxServeNodes": 10}
        }
    },
}


@pytest.mark.parametrize(
    "clusters, nodes",
    [([SET], 4), ([SCALED], 10), ([SCALED, SET], 10), ([{"serveNodes": 900}], None)],
)
def test_workers_go_by_the_nodes_that_can_be_there(cfg, google, clusters, nodes):
    asked = google(*clusters)
    most = bigtable.A_NODE * nodes if nodes else bigtable.MOST
    assert bigtable.feeds(cfg) == most
    ((url, headers),) = asked
    assert url.endswith("/v2/projects/proj/instances/inst/clusters")
    assert headers["Authorization"] == "Bearer by the key"


def test_nothing_fails_where_google_does_not_tell(cfg, google, monkeypatch):
    said = []
    monkeypatch.setattr(bigtable, "note", said.append)
    google()  # no cluster
    assert bigtable.feeds(cfg) == bigtable.MOST

    def refused(request, timeout):
        raise OSError("HTTP Error 403: Forbidden")

    monkeypatch.setattr(bigtable.urllib.request, "urlopen", refused)
    assert bigtable.feeds(cfg) == bigtable.MOST
    monkeypatch.setattr(bigtable.gke, "token_source", lambda key: None)  # no key
    assert bigtable.feeds(cfg) == bigtable.MOST
    assert len(said) == 3 and "403" in said[1]
