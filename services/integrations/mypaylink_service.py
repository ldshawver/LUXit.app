"""
MyPayLink integration client (read-only).

Each LUXit company links its own MyPayLink account in the API Hub by saving
MYPAYLINK_API_URL (e.g. https://mypaylink.app/api) and MYPAYLINK_API_KEY (the
pk_ product key created in MyPayLink). Credentials are read ONLY from that
company's ProviderCredential rows — never from environment variables — so one
company can never fall through to another account's key.

MyPayLink endpoints used (all GET, scoped by the key on MyPayLink's side):
    /v1/integration/account
    /v1/integration/workers
    /v1/integration/customers
    /v1/integration/invoices
"""
import logging
from typing import Callable, Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

PROVIDER_SLUG = "mypaylink"
URL_KEY = "MYPAYLINK_API_URL"
API_KEY_KEY = "MYPAYLINK_API_KEY"
TIMEOUT_SECONDS = 10
PAGE_MAX = 200

HttpGet = Callable[..., "requests.Response"]


def normalize_base_url(raw: Optional[str]) -> Optional[str]:
    """Return an https base URL ending in /api, or None if unusable."""
    if not raw:
        return None
    url = raw.strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "0.0.0.0"} or host.endswith(".local") or host.endswith(".internal"):
        return None
    if not url.endswith("/api"):
        url = f"{url}/api"
    return url


def load_company_credentials(company_id: Optional[int]) -> tuple[Optional[str], Optional[str]]:
    """Read this company's saved URL and key. Returns (None, None) when not set."""
    if not company_id:
        return None, None
    try:
        from models import ProviderCredential
        from services.secret_vault import vault
    except Exception as exc:  # pragma: no cover - import guard
        logger.debug("mypaylink: credential models unavailable: %s", exc)
        return None, None

    values = {}
    for k in (URL_KEY, API_KEY_KEY):
        row = ProviderCredential.query.filter_by(
            provider_slug=PROVIDER_SLUG, scope="company", company_id=company_id, key=k, is_active=True,
        ).first()
        if row and row.encrypted_value:
            try:
                values[k] = vault.decrypt(row.encrypted_value)
            except Exception as exc:
                logger.warning("mypaylink: could not decrypt %s for company %s: %s", k, company_id, type(exc).__name__)
    return values.get(URL_KEY), values.get(API_KEY_KEY)


class MyPayLinkClient:
    def __init__(self, base_url: str, api_key: str, http_get: Optional[HttpGet] = None):
        self.base_url = base_url
        self._api_key = api_key
        self._get = http_get or requests.get

    def _request(self, path: str, params: Optional[dict] = None) -> dict:
        resp = self._get(
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"},
            params=params or {},
            timeout=TIMEOUT_SECONDS,
        )
        if resp.status_code != 200:
            code = None
            try:
                code = (resp.json() or {}).get("code")
            except Exception:
                pass
            raise MyPayLinkError(resp.status_code, code)
        return resp.json()

    def account(self) -> dict:
        return self._request("/v1/integration/account")

    def _list(self, kind: str, limit: int, offset: int, extra: Optional[dict] = None) -> dict:
        params = {"limit": max(1, min(int(limit), PAGE_MAX)), "offset": max(0, int(offset))}
        if extra:
            params.update({k: v for k, v in extra.items() if v})
        return self._request(f"/v1/integration/{kind}", params)

    def workers(self, limit: int = 50, offset: int = 0) -> dict:
        return self._list("workers", limit, offset)

    def customers(self, limit: int = 50, offset: int = 0) -> dict:
        return self._list("customers", limit, offset)

    def invoices(self, limit: int = 50, offset: int = 0, status: Optional[str] = None) -> dict:
        return self._list("invoices", limit, offset, {"status": status})


class MyPayLinkError(Exception):
    def __init__(self, status: int, code: Optional[str] = None):
        super().__init__(f"MyPayLink returned HTTP {status}{f' ({code})' if code else ''}")
        self.status = status
        self.code = code


_STATUS_DETAIL = {
    "INVALID_KEY": "MyPayLink did not recognise the API key",
    "KEY_REQUIRED": "MyPayLink did not receive an API key",
    "KEY_DISABLED": "This API key is turned off in MyPayLink",
    "ACCOUNT_INACTIVE": "The MyPayLink account is not active",
}


def client_for_company(company_id: Optional[int], http_get: Optional[HttpGet] = None) -> Optional[MyPayLinkClient]:
    raw_url, key = load_company_credentials(company_id)
    base = normalize_base_url(raw_url)
    if not base or not key:
        return None
    return MyPayLinkClient(base, key, http_get=http_get)


def health_check(company_id: Optional[int], http_get: Optional[HttpGet] = None, client: Optional[MyPayLinkClient] = None) -> dict:
    """Short, safe status for the API Hub test button. Never includes the key."""
    if client is None:
        raw_url, key = load_company_credentials(company_id)
        if not raw_url or not key:
            return {"status": "missing", "detail": "Save the MyPayLink API URL and API key first"}
        base = normalize_base_url(raw_url)
        if not base:
            return {"status": "error", "detail": "MyPayLink API URL must be a public https address"}
        client = MyPayLinkClient(base, key, http_get=http_get)
    try:
        acct = client.account()
        name = (acct.get("name") or "")[:40]
        return {"status": "connected", "detail": f"Linked to {name}" if name else "MyPayLink reachable", "account_id": acct.get("accountId")}
    except MyPayLinkError as exc:
        return {"status": "error", "detail": _STATUS_DETAIL.get(exc.code or "", f"MyPayLink returned HTTP {exc.status}")}
    except requests.RequestException as exc:
        return {"status": "error", "detail": f"Could not reach MyPayLink ({type(exc).__name__})"}
