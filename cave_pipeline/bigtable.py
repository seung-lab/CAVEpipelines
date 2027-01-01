"""How many workers of an ingest the graph's Bigtable can feed, by its nodes."""

import json
import urllib.request

from . import gke, note

API = "https://bigtableadmin.googleapis.com/v2"
# Workers of one vCPU that a node feeds at the most: 2 to 14 of them, by layer and volume,
# at the rates nodes were seen or are guessed to write at.
A_NODE = 15
MOST = 2000  # workers a layer has at the most where nobody and nothing says otherwise


def feeds(cfg) -> int:
    """How many workers it can feed. What it says spares workers and is of no other use,
    so nothing fails for want of it."""
    try:
        nodes = _nodes(cfg)
    except Exception as exc:  # noqa: BLE001
        nodes, why = 0, f": {exc!r}"
    else:
        why = ""
    if nodes:
        return min(MOST, A_NODE * nodes)
    note(f"Bigtable does not tell how many nodes it can have{why}; up to {MOST} workers")
    return MOST


def _nodes(cfg) -> int:
    """The most a cluster of the instance can have, with those its autoscaling may add."""
    where = f"projects/{cfg.bigtable.project}/instances/{cfg.bigtable.instance}/clusters"
    token = gke.token_source(cfg.credentials())
    asked = urllib.request.Request(f"{API}/{where}")
    asked.add_header("Authorization", f"Bearer {token()}")
    with urllib.request.urlopen(asked, timeout=30) as answer:
        clusters = json.load(answer).get("clusters", [])
    most = 0
    for cluster in clusters:
        scaling = cluster.get("clusterConfig", {}).get("clusterAutoscalingConfig", {})
        limits = scaling.get("autoscalingLimits", {})
        most = max(most, limits.get("maxServeNodes") or cluster.get("serveNodes", 0))
    return most
