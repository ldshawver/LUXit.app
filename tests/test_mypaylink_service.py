"""MyPayLink client: URL checks, auth header, paging and the API Hub health text.

Pure unit tests: no app, no database, no network (http_get is faked).
"""
import requests

from services.integrations import mypaylink_service as mpl


class FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class Recorder:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def __call__(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "params": params, "timeout": timeout})
        if isinstance(self.resp, Exception):
            raise self.resp
        return self.resp


def test_base_url_must_be_public_https_and_ends_in_api():
    assert mpl.normalize_base_url("https://mypaylink.app") == "https://mypaylink.app/api"
    assert mpl.normalize_base_url("https://mypaylink.app/api/") == "https://mypaylink.app/api"
    assert mpl.normalize_base_url("http://mypaylink.app/api") is None
    assert mpl.normalize_base_url("https://localhost/api") is None
    assert mpl.normalize_base_url("https://box.internal") is None
    assert mpl.normalize_base_url("") is None
    assert mpl.normalize_base_url(None) is None


def test_requests_send_bearer_key_and_cap_page_size():
    rec = Recorder(FakeResp(200, {"data": [], "limit": 200, "offset": 0, "hasMore": False}))
    c = mpl.MyPayLinkClient("https://mypaylink.app/api", "pk_abc", http_get=rec)
    c.workers(limit=5000, offset=-3)
    call = rec.calls[0]
    assert call["url"] == "https://mypaylink.app/api/v1/integration/workers"
    assert call["headers"]["Authorization"] == "Bearer pk_abc"
    assert call["params"] == {"limit": 200, "offset": 0}
    assert call["timeout"] == mpl.TIMEOUT_SECONDS


def test_invoice_status_filter_only_sent_when_given():
    rec = Recorder(FakeResp(200, {"data": []}))
    c = mpl.MyPayLinkClient("https://mypaylink.app/api", "pk_abc", http_get=rec)
    c.invoices()
    c.invoices(status="overdue")
    assert "status" not in rec.calls[0]["params"]
    assert rec.calls[1]["params"]["status"] == "overdue"


def test_health_connected_shows_account_name_not_key():
    rec = Recorder(FakeResp(200, {"accountId": "co_1", "name": "Adiken Properties"}))
    c = mpl.MyPayLinkClient("https://mypaylink.app/api", "pk_secret", http_get=rec)
    out = mpl.health_check(1, client=c)
    assert out["status"] == "connected"
    assert out["detail"] == "Linked to Adiken Properties"
    assert "pk_secret" not in str(out)


def test_health_maps_mypaylink_error_codes_to_plain_text():
    for code, text in [("INVALID_KEY", "did not recognise"), ("KEY_DISABLED", "turned off"), ("ACCOUNT_INACTIVE", "not active")]:
        c = mpl.MyPayLinkClient("https://x.example/api", "pk", http_get=Recorder(FakeResp(403, {"code": code})))
        out = mpl.health_check(1, client=c)
        assert out["status"] == "error" and text in out["detail"]


def test_health_network_failure_is_short_and_safe():
    c = mpl.MyPayLinkClient("https://x.example/api", "pk", http_get=Recorder(requests.ConnectionError("boom pk")))
    out = mpl.health_check(1, client=c)
    assert out == {"status": "error", "detail": "Could not reach MyPayLink (ConnectionError)"}


def test_missing_company_means_missing_not_env_fallback(monkeypatch):
    monkeypatch.setenv("MYPAYLINK_API_URL", "https://mypaylink.app/api")
    monkeypatch.setenv("MYPAYLINK_API_KEY", "pk_platform_env")
    assert mpl.load_company_credentials(None) == (None, None)
    assert mpl.health_check(None)["status"] == "missing"
    assert mpl.client_for_company(None) is None


def test_service_never_reads_env_for_credentials():
    import inspect
    src = inspect.getsource(mpl)
    assert "os.environ" not in src and "getenv" not in src and "get_provider_config" not in src
