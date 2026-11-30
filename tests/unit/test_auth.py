from pathlib import Path
from unittest.mock import patch, MagicMock
from src.sheets.auth import make_gspread_client


def test_make_gspread_client_loads_credentials(tmp_path: Path):
    fake_creds = tmp_path / "creds.json"
    fake_creds.write_text("{}", encoding="utf-8")

    with patch("src.sheets.auth.Credentials") as mock_creds_cls:
        mock_creds_cls.from_service_account_file.return_value = "FAKE_CREDS"
        with patch("src.sheets.auth.gspread.authorize") as mock_auth:
            mock_auth.return_value = "FAKE_CLIENT"
            client = make_gspread_client(fake_creds)

    mock_creds_cls.from_service_account_file.assert_called_once()
    args, kwargs = mock_creds_cls.from_service_account_file.call_args
    assert args[0].endswith("creds.json")
    assert "scopes" in kwargs
    mock_auth.assert_called_once()
    assert mock_auth.call_args[0][0] == "FAKE_CREDS"
    # 必须用带 429 重试的 http_client —— 默认客户端一撞配额就整个请求失败
    from src.sheets.auth import QuotaRetryHTTPClient
    assert mock_auth.call_args.kwargs["http_client"] is QuotaRetryHTTPClient
    assert client == "FAKE_CLIENT"

def _api_error(code: int):
    """构造一个 gspread APIError。"""
    from gspread.exceptions import APIError

    resp = MagicMock()
    resp.json.return_value = {"error": {"code": code, "message": "quota exceeded"}}
    resp.text = "quota exceeded"
    return APIError(resp)


def _make_client(session):
    """绕过 HTTPClient.__init__(需要真凭据),只塞 session。"""
    from src.sheets.auth import QuotaRetryHTTPClient

    client = QuotaRetryHTTPClient.__new__(QuotaRetryHTTPClient)
    client.session = session
    client.timeout = None
    return client


def test_quota_retry_client_retries_on_429():
    """429(写配额用尽)要退避重试。

    429 表示请求被服务端拒了、**没有执行** → 重试安全,不会写出重复行。
    """
    calls = []

    class _Session:
        def request(self, *args, **kwargs):
            calls.append(args)
            if len(calls) < 3:
                raise _api_error(429)
            return MagicMock(ok=True)

    client = _make_client(_Session())

    with patch("src.sheets.auth.time.sleep") as mock_sleep:
        result = client.request("post", "https://example.invalid")

    assert result.ok
    assert len(calls) == 3, "应该重试到成功为止"
    assert mock_sleep.call_count == 2, "每次重试前要退避等待"


def test_quota_retry_client_gives_up_after_max_attempts():
    """一直 429 → 重试到上限后抛出,不能无限重试。"""
    calls = []

    class _Session:
        def request(self, *args, **kwargs):
            calls.append(args)
            raise _api_error(429)

    client = _make_client(_Session())

    with patch("src.sheets.auth.time.sleep"):
        with patch("src.sheets.auth.QuotaRetryHTTPClient.MAX_ATTEMPTS", 3):
            try:
                client.request("post", "https://example.invalid")
                raise AssertionError("应该抛 APIError")
            except Exception as e:
                from gspread.exceptions import APIError
                assert isinstance(e, APIError)
                assert e.code == 429

    assert len(calls) == 3


def test_quota_retry_client_does_not_retry_other_errors():
    """非 429 不重试 —— 5xx/超时时请求可能已经在服务端执行了,
    重试 append 会写出重复行。"""
    calls = []

    class _Session:
        def request(self, *args, **kwargs):
            calls.append(args)
            raise _api_error(403)

    client = _make_client(_Session())

    with patch("src.sheets.auth.time.sleep"):
        try:
            client.request("post", "https://example.invalid")
            raise AssertionError("应该抛 APIError")
        except Exception as e:
            from gspread.exceptions import APIError
            assert isinstance(e, APIError)

    assert len(calls) == 1, "403 不该重试"
