"""Bounded tenant-token retries; all transports and backoff clocks are fake."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
import threading
from unittest.mock import Mock, call

import pytest
import requests
from urllib3.exceptions import ReadTimeoutError

from src.feishu.errors import FeishuReadTimeout
from src.feishu_client import FeishuClient


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    clock.sleep = Mock(side_effect=lambda seconds: setattr(clock, 'now', clock.now + seconds))
    timer = SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now, sleep=clock.sleep)
    monkeypatch.setattr('src.feishu_client.time', timer)
    monkeypatch.setattr('src.time_utils.time', timer)
    return clock


@pytest.fixture(params=[None, 110.0], ids=['no-deadline', 'deadline'])
def transport(request, monkeypatch, clock):
    client = FeishuClient(app_id='test-id', app_secret='fixture-only')
    post = Mock()
    # Patch both paths so regressions cannot accidentally contact Feishu.
    monkeypatch.setattr('src.feishu_client.requests.post', post)
    monkeypatch.setattr(client._deadline_session, 'post', post)
    return client, post, request.param


def response(data=None, status=200):
    result = requests.Response()
    result.status_code = status
    result._content_consumed = True
    result.json = Mock(return_value=data if data is not None else {
        'code': 0, 'tenant_access_token': 'test-token', 'expire': 7200,
    })
    return result


@pytest.mark.parametrize('error', [
    requests.ReadTimeout('temporary'), requests.ConnectTimeout('temporary'),
    requests.ConnectionError('connection reset'),
    requests.ConnectionError(ReadTimeoutError(None, '/auth', 'body stalled')),
])
def test_transient_failure_recovers_and_caches(transport, clock, error):
    client, post, deadline = transport
    post.side_effect = [error, response()]
    assert client._get_tenant_token(deadline=deadline) == 'test-token'
    assert post.call_count == 2
    assert clock.sleep.call_args_list == [call(0.5)]
    assert client._get_tenant_token(deadline=deadline) == 'test-token'
    assert post.call_count == 2
    assert client._token_expire_time == 7300
    assert not client._token_lock.locked()
    if deadline is not None:
        assert [c.kwargs['timeout'].total for c in post.call_args_list] == [10, 9.5]
        assert all(c.kwargs['allow_redirects'] is False for c in post.call_args_list)
    else:
        assert all(c.kwargs['timeout'] == (5, 30) for c in post.call_args_list)


@pytest.mark.parametrize('wrapped', [False, True])
def test_exhaustion_preserves_exception_and_does_not_publish_cache(transport, clock, wrapped):
    client, post, deadline = transport
    error = (requests.ConnectionError(ReadTimeoutError(None, '/auth', 'body stalled'))
             if wrapped else requests.ReadTimeout('stalled'))
    post.side_effect = error
    client._tenant_token, client._token_expire_time = 'expired', 99
    expected = FeishuReadTimeout if deadline is not None else type(error)
    with pytest.raises(expected) as caught:
        client._get_tenant_token(deadline=deadline)
    if deadline is not None:
        assert caught.value.stage == 'token'
        assert caught.value.__cause__ is error
    else:
        assert caught.value is error
    assert post.call_count == 3
    assert clock.sleep.call_args_list == [call(0.5), call(1)]
    assert (client._tenant_token, client._token_expire_time) == ('expired', 99)
    assert not client._token_lock.locked()


def test_exhausted_connection_error_is_not_relabelled_timeout(transport, clock):
    client, post, deadline = transport
    error = requests.ConnectionError('connection reset')
    post.side_effect = error
    with pytest.raises(requests.ConnectionError) as caught:
        client._get_tenant_token(deadline=deadline)
    assert caught.value is error
    assert post.call_count == 3
    assert clock.sleep.call_args_list == [call(0.5), call(1)]


@pytest.mark.parametrize('failure', [
    requests.exceptions.SSLError('certificate rejected'),
    requests.exceptions.ProxyError('proxy configuration'),
    requests.exceptions.InvalidURL('invalid'),
    response(status=401), response(status=429), response(status=503),
    response({'code': 99991663, 'msg': 'invalid credentials'}),
    response({'code': 0}),
])
def test_permanent_or_unclassified_failure_does_not_retry(transport, clock, failure):
    client, post, deadline = transport
    if isinstance(failure, Exception):
        post.side_effect = failure
    else:
        post.return_value = failure
    with pytest.raises(Exception):
        client._get_tenant_token(deadline=deadline)
    assert post.call_count == 1
    clock.sleep.assert_not_called()
    assert client._tenant_token is None
    assert not client._token_lock.locked()


def test_invalid_json_does_not_retry(transport, clock):
    client, post, deadline = transport
    post.return_value = response()
    post.return_value.json.side_effect = ValueError('invalid json')
    with pytest.raises(ValueError):
        client._get_tenant_token(deadline=deadline)
    post.assert_called_once()
    clock.sleep.assert_not_called()


def test_missing_credentials_does_not_send(transport, clock):
    client, post, deadline = transport
    client.app_secret = None
    with pytest.raises(ValueError):
        client._get_tenant_token(deadline=deadline)
    post.assert_not_called()
    clock.sleep.assert_not_called()


@pytest.mark.parametrize('budget', [0, 0.25, 0.5])
def test_deadline_rejects_unaffordable_backoff(transport, clock, budget):
    client, post, _ = transport
    post.side_effect = requests.ReadTimeout('temporary')
    with pytest.raises(FeishuReadTimeout):
        client._get_tenant_token(deadline=100 + budget)
    assert post.call_count == (0 if budget == 0 else 1)
    clock.sleep.assert_not_called()
    assert not client._token_lock.locked()


def test_scheduler_oversleep_stops_before_next_post(transport, clock):
    client, post, _ = transport
    post.side_effect = [requests.ReadTimeout('temporary'), response()]
    clock.sleep.side_effect = lambda _: setattr(clock, 'now', 111)
    with pytest.raises(FeishuReadTimeout, match='token'):
        client._get_tenant_token(deadline=110)
    post.assert_called_once()
    assert client._tenant_token is None


def test_recovered_token_arriving_after_deadline_is_not_cached(transport, clock):
    client, post, _ = transport

    def fetch(*args, **kwargs):
        if post.call_count == 1:
            raise requests.ReadTimeout('temporary')
        clock.now = 111
        return response()

    post.side_effect = fetch
    with pytest.raises(FeishuReadTimeout, match='token'):
        client._get_tenant_token(deadline=110)
    assert post.call_count == 2
    assert client._tenant_token is None
    assert not client._token_lock.locked()


def test_business_throttling_reuses_recovered_token(transport, clock):
    client, post, deadline = transport
    post.side_effect = [requests.ReadTimeout('temporary'), response()]
    session = client.session if deadline is None else client._deadline_session
    session.request = Mock(side_effect=[
        response({'code': 1254290}), response({'code': 0, 'data': {'items': []}}),
    ])
    assert client._request('GET', '/test', deadline=deadline) == {'items': []}
    assert post.call_count == 2
    assert session.request.call_count == 2


def test_exhaustion_never_starts_or_replays_business_request(transport, clock):
    client, post, deadline = transport
    post.side_effect = requests.ReadTimeout('temporary')
    session = client.session if deadline is None else client._deadline_session
    session.request = Mock()
    with pytest.raises((requests.ReadTimeout, FeishuReadTimeout)):
        client._request('GET', '/test', deadline=deadline)
    assert post.call_count == 3
    session.request.assert_not_called()


def test_concurrent_waiter_reuses_token_after_retry(transport, clock):
    client, post, deadline = transport
    refreshing, waiter, release = threading.Event(), threading.Event(), threading.Event()
    original_locked = client._locked

    @contextmanager
    def observed_lock(lock, **kwargs):
        if refreshing.is_set():
            waiter.set()
        with original_locked(lock, **kwargs):
            yield

    client._locked = observed_lock

    def fetch(*args, **kwargs):
        if not refreshing.is_set():
            refreshing.set()
            assert release.wait(2), 'test did not release refresh'
            raise requests.ReadTimeout('temporary')
        return response()

    post.side_effect = fetch
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client._get_tenant_token, deadline=deadline)
        try:
            assert refreshing.wait(2)
            second = pool.submit(client._get_tenant_token, deadline=deadline)
            assert waiter.wait(2)
        finally:
            release.set()
        assert first.result(timeout=2) == second.result(timeout=2) == 'test-token'
    assert post.call_count == 2
    assert clock.sleep.call_args_list == [call(0.5)]
    assert not client._token_lock.locked()
