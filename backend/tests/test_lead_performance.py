import httpx
import pytest
from fastapi.testclient import TestClient

from opentradeledger.api.app import create_app
from opentradeledger.core.copy_watcher import PublicCopyWatcherClient
from opentradeledger.core.lead_performance import PerformanceCache
from opentradeledger.core.store import LedgerStore

PID = "4000000000000000000"
URL = "/api/v1/extensions/copy-watcher/performance/" + PID


@pytest.mark.asyncio
async def test_lead_chart_validates_both_series_and_serves_only_matching_cache():
    requests = []
    invalid = False

    def handler(req):
        requests.append(req)
        assert req.method == "GET"
        assert req.url.params["portfolioId"] == PID
        assert "authorization" not in req.headers
        metric = req.url.params.get("dataType")
        if metric is None:
            data = {"roi": "2.5", "pnl": "25.00", "mdd": "1.5"}
        else:
            data = [
                {"dateTime": 1710000000000, "dataType": metric, "value": 2.5 if metric == "ROI" else 25},
                {"dateTime": 1709900000000, "dataType": metric, "value": -1.25},
            ]
            if invalid and metric == "PNL":
                data.pop()
        return httpx.Response(200, json={"code": "000000", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        cache = PerformanceCache(lambda: PublicCopyWatcherClient(client=http))
        chart = await cache.get(PID, 30, False)
        assert chart["points"] == [[1709900000000, -1.25, -1.25], [1710000000000, 2.5, 25]]
        assert chart["mdd"] == 1.5 and not chart["stale"]
        assert "points" not in await cache.get(PID, 30, True)
        assert len(requests) == 3
        assert all(r.url.params["timeRange"] == "30D" for r in requests)
        invalid = True
        cache.cache[PID, 30, False] = (0, chart)
        assert await cache.get(PID, 30, False) == {**chart, "stale": True}
        assert await cache.get(PID, 7, False) == {"stale": True}


@pytest.mark.parametrize("demo", [False, True])
def test_only_watched_portfolios_can_request_public_performance(tmp_path, monkeypatch, demo):
    store = LedgerStore(tmp_path)
    prefs = store.get_preferences()
    prefs.copy_watcher_targets = [PID]
    store.save_preferences(prefs)
    calls = []

    async def get(self, pid, days, summary):
        calls.append((pid, days, summary))
        return {"roi": 0.0} if summary else {"stale": True}

    monkeypatch.setattr(PerformanceCache, "get", get)
    app = create_app(data_dir=tmp_path, demo_mode=demo, enable_background_sync=False,
                     require_auth=False, auto_prompt_setup=False)
    with TestClient(app) as client:
        assert client.get(URL + "?days=9").status_code == 422
        assert client.get(URL + "1").status_code == 404
        assert client.get(URL + "?summary=true&days=180").status_code == (404 if demo else 200)
        assert client.get(URL).status_code == (404 if demo else 503)
        assert calls == ([] if demo else [(PID, 180, True), (PID, 30, False)])
