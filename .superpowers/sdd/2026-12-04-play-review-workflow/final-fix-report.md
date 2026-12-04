# Final Review Workflow Fix Report

Date: 2026-12-04

## Changes

1. **Review API authentication**
   - Added `review_api_key` to `AppConfig`, loaded from `CHECKGPROBOT_REVIEW_API_KEY` first and `review_api_key` in `secrets.yaml` second.
   - All `/api/review` endpoints now require a configured token and validate it using constant-time `secrets.compare_digest`. Requests can present the key through `X-Review-API-Key` or the `review_api_key` cookie.
   - `/review` now fails closed with HTTP 503 when no key is configured. When configured, it sets an HttpOnly, SameSite=Strict cookie (Secure on HTTPS), which allows the already authenticated browser page to call the same-origin API without exposing the key to JavaScript. Basic Auth remains deployment-layer behavior and is unchanged.
   - Added the field to `config/secrets.yaml.example` and noted its setup in `deploy/scripts/setup.sh`. No VPS credentials or values were read or added.

2. **Production cache wiring**
   - Before Telegram handlers register during app lifespan, `ReviewWorkflow.cache` is set to the exact `app.state.cache` object. `main()` also synchronizes the workflow after wiring the initially loaded production cache. This prevents the Telegram workflow from retaining the empty cache created during app construction.

3. **Multipart dependency**
   - Declared `python-multipart>=0.0.9,<1.0`. `pip install -r requirements.txt` completed successfully; the environment resolved python-multipart 0.0.32.

4. **Telegram safe exception replies**
   - Unexpected errors from review task creation and lookup are logged server-side and yield the fixed reply `审核任务暂时无法处理，请稍后重试并联系管理员。` Existing project mapping/admin authorization checks are unchanged.

## TDD evidence and tests

Focused tests were added before production changes. The first meaningful red run included expected failures for the uncaught Telegram errors and stale-cache wiring; API tests also surfaced test fixture construction issues, which were corrected before implementation validation.

Final focused command:

```text
python -m pytest tests/integration/test_review_workflow_api.py tests/integration/test_review_commands.py tests/unit/test_config.py -q
```

Output:

```text
................................................                         [100%]
48 passed, 1 warning in 1.25s
```

The sole warning is an upstream Starlette deprecation notice for `anyio.abc.BlockingPortal`.

Dependency installation command:

```text
python -m pip install -r requirements.txt
```

Completed successfully. Pip emitted the existing warning that `python-telegram-bot 20.8` does not provide the `asyncio` extra.

Full regression command:

```text
python -m pytest -q
```

Result:

```text
6 failed, 583 passed, 24 warnings in 56.95s
```

The failures are outside changed behavior: `tests/test_bot_service.py::test_start_polling_initializes_and_starts`, `tests/test_bot_service.py::test_start_is_backward_compat_shim`, and four refresher hydration tests (`test_hydrate_first_seen_uses_fetched_at_and_persists`, `test_hydrate_unchanged_status_uses_stored_time`, `test_hydrate_status_changed_uses_new_time_and_updates`, `test_refresh_now_uses_hydrated_status_changed_at_in_changes`). The two BotService tests encounter `MagicMock` where `_polling_loop` awaits `get_updates`; the four refresher tests failed in the full run. They were not modified as out of scope.

## Design and operational notes

- Set a unique random review key server-side using `CHECKGPROBOT_REVIEW_API_KEY` or `review_api_key` in `/etc/checkgprobot/secrets.yaml`. The `.example` file intentionally leaves it empty; empty means API calls return 401 and `/review` returns 503.
- Once configured, visit `/review` through the existing Basic-Auth-protected site. The response plants an HttpOnly cookie; browser JavaScript sends it automatically. Non-browser clients use the `X-Review-API-Key` header.
- Cookie authentication relies on same-site browser behavior; SameSite=Strict limits cross-site request sending. Existing Basic Auth is not enforced by the application itself and remains the responsibility of the existing reverse proxy.
- No Play Console or VPS operations were added.

## Review dashboard login security fix

- `/review` now returns 401 unless `X-Review-API-Key` or the `review_api_key` cookie matches the configured key using `secrets.compare_digest`; it does not retrieve or render dashboard data before that check and no longer sets a credential cookie on page GET.
- Added a generic `/review/login` form page without project/VPS/task data. Its POST compares the submitted key server-side in constant time; successful login sets an HttpOnly, SameSite=Strict cookie (Secure on HTTPS) and redirects to `/review`. Failed login returns 401 without setting a cookie. Existing API header/cookie auth and deployment-level Basic Auth remain compatible.
- TDD evidence: the new unauthenticated, login failure/success, and authenticated page tests were run before implementation; six failed for the expected missing behavior. Focused verification command: `python -m pytest tests/integration/test_review_workflow_api.py tests/integration/test_review_workflow_page.py -q`.
- Verification result: 25 passed, 1 upstream Starlette deprecation warning.
