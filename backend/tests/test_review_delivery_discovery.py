from contextlib import closing

from reviewforge.review_delivery.contracts import Binding
from reviewforge.review_delivery.discovery import discovery_scope
from reviewforge.review_delivery.store import DeliveryStore


def test_discovery_navigation_uses_only_its_own_delivered_hunk_originals(tmp_path):
    database = tmp_path / "scope.sqlite"
    binding = Binding("scope", "org/repo", 4, "base", "head", {}, {})
    regions = [
        {"id": "modified", "path": "core", "patch": "@@ -9,2 +20,4 @@"},
        {"id": "deleted", "path": "old", "patch": "@@ -1 +0,0 @@"},
        {"id": "added", "path": "new", "patch": "@@ -0,0 +5 @@"},
        {"id": "binary", "path": "asset", "patch": "", "unsupported": True, "reason": "binary"},
    ]
    with closing(DeliveryStore(database, binding)) as store:
        store.create_session("lead", "discovery")
        store.create_session("verifier", "other")

        def deliver(path, side, start, end, *, session="discovery", kind="original"):
            source = store.put_source(
                kind,
                side,
                b"example",
                {
                    "revision": side,
                    "path": path,
                    "start_line": start,
                    "end_line": end,
                    "metadata": {"status": "available"},
                },
            )
            store.record_delivery(session, [source["id"]])

        deliver("core", "head", 19, 20)
        deliver("core", "head", 22, 25)
        deliver("core", "base", 9, 10)
        deliver("new", "head", 5, 5, session="other")
        deliver("old", "base", 1, 1, kind="navigation")
        results = discovery_scope(regions, store, "discovery", limit=2)
        assert results["counts"] == {"partial": 1, "unseen": 2, "delivered": 0, "unsupported": 1}
        assert results["next_offset"] == 2
        assert results["outstanding"][0]["required_ranges_not_fully_delivered"] == [
            {"side": "head", "start_line": 20, "end_line": 23}
        ]
        second_page = discovery_scope(regions, store, "discovery", offset=2, limit=2)
        assert [item["region_id"] for item in second_page["outstanding"]] == ["added", "binary"]
        assert second_page["next_offset"] is None
        deliver("core", "head", 21, 21)
        deliver("old", "base", 1, 1)
        deliver("new", "head", 5, 5)

    with closing(DeliveryStore.reopen(database)) as reopened:
        results = discovery_scope(regions, reopened, "discovery")
        assert results["counts"] == {"delivered": 3, "unseen": 0, "partial": 0, "unsupported": 1}
        assert results["outstanding"][0]["reason"] == "binary"
