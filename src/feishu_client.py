"""
飞书多维表 API 客户端
支持读写核心表 holdings/cash_flow/nav_history/holdings_snapshot，以及可选 transactions/repair/schema 表。
"""
import hashlib
import json
import logging
import os
import re
import math
import time
import requests
import requests.adapters
import threading
from email.utils import parsedate_to_datetime
from contextlib import contextmanager
from typing import Any, Callable, Dict, List, Optional
from urllib3.exceptions import ReadTimeoutError
from urllib3.util import Timeout

from src import config
from src.feishu.contracts import (
    ACTIVE_REMOTE_TABLES,
    WriteOperation,
    parse_table_ref,
    validate_write_fields,
)
from src.feishu.errors import FeishuMessageNotSent, FeishuReadTimeout, FeishuRecordNotFoundError
from src.time_utils import remaining_timeout, sleep_with_deadline


LOGGER = logging.getLogger(__name__)


class FeishuBatchWriteError(RuntimeError):
    """A batch chunk was not fully confirmed by Feishu."""

    def __init__(
        self,
        *,
        operation: str,
        table_name: str,
        chunk_offset: int,
        reason: str,
        confirmed_results: Optional[List[Any]] = None,
    ):
        self.operation = operation
        self.table_name = table_name
        self.chunk_offset = chunk_offset
        self.confirmed_results = list(confirmed_results or [])
        super().__init__(
            f"Feishu batch {operation} failed: table={table_name}, "
            f"chunk_offset={chunk_offset}, confirmed={len(self.confirmed_results)}: {reason}"
        )


class FeishuClient:
    """飞书多维表 API 客户端"""

    BASE_URL = "https://open.feishu.cn/open-apis"

    def __init__(self, app_id: str = None, app_secret: str = None, user_token: str = None):
        """
        初始化飞书客户端

        Args:
            app_id: 飞书自建应用 App ID
            app_secret: 飞书自建应用 App Secret
            user_token: 显式个人访问令牌（仅供隔离调用方/测试注入，不读取配置）
        """
        self.user_token = (
            str(user_token).strip() if user_token is not None else None
        )
        if self.user_token:
            self.app_id = app_id
            self.app_secret = app_secret
        else:
            self.app_id = app_id or config.get("feishu.agent.app_id")
            self.app_secret = app_secret or config.get("feishu.agent.app_secret")
        self.timeout = (
            config.get_float("feishu.connect_timeout", 5.0) or 5.0,
            config.get_float("feishu.read_timeout", 30.0) or 30.0,
        )

        # 应用级 token 缓存（带线程安全锁）
        self._tenant_token = None
        self._token_expire_time = 0
        self._token_lock = threading.Lock()  # 用于双重检查锁

        # Per-client pacing only; quotas can be shared and endpoint-specific.
        self._last_request_time = 0
        self._min_interval = 0.06
        self._rate_lock = threading.Lock()

        # 表配置映射（支持两种配置方式）
        # 方式1（统一base）：FEISHU_APP_TOKEN=bascnxxx + FEISHU_TABLE_HOLDINGS=tblxxx
        # 方式2（分表base）：FEISHU_TABLE_HOLDINGS=bascnxxx/tblxxx
        self.table_configs = {}
        for table_name in ACTIVE_REMOTE_TABLES:
            value = config.get(f"feishu.tables.{table_name}")
            if value:
                app_token, table_id = parse_table_ref(
                    value,
                    table_name=table_name,
                    require_app_token=False,
                )
                self.table_configs[table_name] = {
                    'app_token': app_token,
                    'table_id': table_id,
                }

        # 统一 base token（方式1使用，方式2中各表有自己的）
        self.default_app_token = config.get("feishu.app_token")

        # 连接池配置（提升HTTP请求效率）
        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=10,
            pool_maxsize=20,
            max_retries=3,
            pool_block=False
        )
        self.session.mount('https://', adapter)
        self.session.mount('http://', adapter)
        # Deadline reads must not retry inside an adapter without checking budget.
        self._deadline_session = requests.Session()
        deadline_adapter = requests.adapters.HTTPAdapter(
            pool_connections=10, pool_maxsize=20, max_retries=0, pool_block=False,
        )
        self._deadline_session.mount('https://', deadline_adapter)
        self._deadline_session.mount('http://', deadline_adapter)

    @staticmethod
    def _remaining_budget(deadline: float, stage: str) -> float:
        try:
            return remaining_timeout(deadline, float('inf'))
        except TimeoutError as exc:
            raise FeishuReadTimeout(stage, str(exc)) from exc

    @contextmanager
    def _locked(self, lock, *, deadline: float | None, stage: str):
        if deadline is None:
            lock.acquire()
        elif not lock.acquire(timeout=self._remaining_budget(deadline, stage)):
            raise FeishuReadTimeout(stage, 'deadline exceeded waiting for lock')
        try:
            yield
        finally:
            lock.release()

    def _get_headers(self, *, deadline: float | None = None) -> Dict[str, str]:
        """获取请求头"""
        if self.user_token:
            # 使用个人访问令牌
            return {
                'Authorization': f'Bearer {self.user_token}',
                'Content-Type': 'application/json'
            }
        else:
            # 使用应用级 token
            token = self._get_tenant_token(**({'deadline': deadline} if deadline is not None else {}))
            return {
                'Authorization': f'Bearer {token}',
                'Content-Type': 'application/json'
            }

    def _get_tenant_token(self, *, deadline: float | None = None) -> str:
        """获取应用级 tenant access token（带缓存，线程安全 DCL）"""
        now = time.time()

        # 第一重检查（无锁）
        if self._tenant_token and now < self._token_expire_time - 300:
            return self._tenant_token

        # 获取锁进行第二重检查
        with self._locked(self._token_lock, deadline=deadline, stage='token_lock'):
            now = time.time()
            # 第二重检查（有锁）- 防止多个线程同时通过第一重检查后重复请求
            if self._tenant_token and now < self._token_expire_time - 300:
                return self._tenant_token

            if not self.app_id or not self.app_secret:
                raise ValueError("需要提供 app_id 和 app_secret，请在 config.yaml 或环境变量中配置")

            url = f"{self.BASE_URL}/auth/v3/tenant_access_token/internal"
            # Only retry token transport failures, never business requests/rejections.
            for attempt in range(3):
                try:
                    if deadline is None:
                        response = requests.post(url, json={
                            'app_id': self.app_id, 'app_secret': self.app_secret,
                        }, timeout=self.timeout)
                    else:
                        response = self._deadline_session.post(url, json={
                            'app_id': self.app_id, 'app_secret': self.app_secret,
                        }, timeout=self._bounded_timeout(None, deadline, 'token'), allow_redirects=False)
                        self._remaining_budget(deadline, 'token')
                    break
                except (requests.exceptions.SSLError, requests.exceptions.ProxyError):
                    raise
                except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                    if attempt < 2:
                        try:
                            sleep_with_deadline(0.5 * (2 ** attempt), deadline)
                        except TimeoutError as budget_exc:
                            raise FeishuReadTimeout('token', str(budget_exc)) from exc
                        continue
                    # Requests wraps response-body read timeouts in ConnectionError.
                    if deadline is None or not (
                        isinstance(exc, requests.exceptions.Timeout)
                        or any(isinstance(arg, ReadTimeoutError) for arg in exc.args)
                    ):
                        raise
                    raise FeishuReadTimeout('token', str(exc)) from exc
            response.raise_for_status()
            data = response.json()

            if data.get('code') != 0:
                raise Exception(f"获取 token 失败: {data.get('msg')}")

            if deadline is not None:
                self._remaining_budget(deadline, 'token')
            self._tenant_token = data['tenant_access_token']
            self._token_expire_time = now + data['expire']
            return self._tenant_token

    def _rate_limit(self, *, deadline: float | None = None):
        """限流控制（线程安全）"""
        with self._locked(self._rate_lock, deadline=deadline, stage='rate_limit_lock'):
            now = time.time()
            elapsed = now - self._last_request_time
            if elapsed < self._min_interval:
                try:
                    sleep_with_deadline(self._min_interval - elapsed, deadline)
                except TimeoutError as exc:
                    raise FeishuReadTimeout('rate_limit_wait', str(exc)) from exc
            if deadline is not None:
                self._remaining_budget(deadline, 'rate_limit_wait')
            self._last_request_time = time.time()

    def _effective_timeout(self, requested: Any = None) -> tuple[float, float]:
        if requested is None:
            return self.timeout
        if isinstance(requested, (tuple, list)) and len(requested) == 2:
            connect, read = float(requested[0]), float(requested[1])
        else:
            connect = read = float(requested)
        if not math.isfinite(connect) or not math.isfinite(read) or connect <= 0 or read <= 0:
            raise ValueError("timeout values must be positive")
        return min(connect, self.timeout[0]), min(read, self.timeout[1])

    def _bounded_timeout(self, requested: Any, deadline: float | None, stage: str):
        connect, read = self._effective_timeout(requested)
        if deadline is None:
            return connect, read
        # shortcut: socket budgets cannot cancel DNS/trickling bodies; hard cutoffs need execution isolation.
        return Timeout(total=self._remaining_budget(deadline, stage), connect=connect, read=read)

    def _request_scope(self, endpoint: str) -> dict:
        # Never log raw URLs, identifiers, query values or response bodies.
        parts = endpoint.split('?', 1)[0].strip('/').split('/')
        scope = {}
        if len(parts) >= 6 and parts[:3] == ['bitable', 'v1', 'apps'] and parts[4] == 'tables':
            category = 'bitable.tables'
            if len(parts) >= 7 and parts[6] in {'records', 'fields'}:
                category += '.' + parts[6]
                if len(parts) >= 8:
                    category += '.' + (parts[7] if parts[7] in {
                        'batch_create', 'batch_update', 'batch_delete', 'search',
                    } else 'item')
            scope.update(base=parts[3], table=parts[5])
        else:
            category = 'im.messages' if parts[:3] == ['im', 'v1', 'messages'] else 'other'
        if self.app_id:
            scope['app'] = self.app_id
        return {'endpoint': category, **{
            key + '_hash': hashlib.sha256(value.encode()).hexdigest()[:16]
            for key, value in scope.items()
        }}

    @staticmethod
    def _retry_delay(response, attempt: int) -> tuple[float, float | None]:
        hints = []
        for name in ('Retry-After', 'x-ogw-ratelimit-reset'):
            raw = response.headers.get(name)
            if not isinstance(raw, str):
                continue
            try:
                delay = float(raw)
            except ValueError:
                if name != 'Retry-After':
                    continue
                try:
                    delay = parsedate_to_datetime(raw).timestamp() - time.time()
                except (TypeError, ValueError, OverflowError):
                    continue
            if math.isfinite(delay) and delay >= 0:
                hints.append(delay)
        hint = max(hints) if hints else None
        return max(2 ** attempt, hint or 0), hint

    def _request(self, method: str, endpoint: str, _retry_count: int = 0,
                 *, deadline: float | None = None, _stage: str = 'request',
                 parse_float: Optional[Callable[[str], Any]] = None, **kwargs) -> Dict:
        """Send bounded attempts; only GET retries transient business errors."""
        url = f"{self.BASE_URL}{endpoint}"
        is_message_send = method == 'POST' and endpoint == '/im/v1/messages'
        requested_timeout = kwargs.pop('timeout', None)
        session = self.session if deadline is None else self._deadline_session
        for attempt in range(_retry_count, 4):
            self._rate_limit(deadline=deadline)
            try:
                headers = self._get_headers(**({'deadline': deadline} if deadline is not None else {}))
            except Exception as exc:
                if is_message_send:
                    raise FeishuMessageNotSent("Feishu message authorization failed before sending") from exc
                raise
            request_kwargs = dict(kwargs, timeout=self._bounded_timeout(requested_timeout, deadline, _stage))
            if deadline is not None:
                request_kwargs['allow_redirects'] = False
            started = time.monotonic()
            event = {
                **self._request_scope(endpoint), 'method': method,
                'pid': os.getpid(), 'client': id(self), 'attempt': attempt + 1,
                'started_at_epoch': time.time(), 'http_status': None, 'code': None,
                'log_id': None, 'outcome': 'failed', 'retry_delay_seconds': None,
                'server_wait_seconds': None,
            }
            try:
                try:
                    response = session.request(method, url, headers=headers, **request_kwargs)
                except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                    if deadline is not None and (
                        isinstance(exc, requests.exceptions.Timeout)
                        or any(isinstance(arg, ReadTimeoutError) for arg in exc.args)
                    ):
                        raise FeishuReadTimeout(_stage, str(exc)) from exc
                    raise
                event['http_status'] = response.status_code
                try:
                    if parse_float is not None:
                        try:
                            data = response.json(parse_float=parse_float)
                        except TypeError:
                            raw_text = getattr(response, 'text', None)
                            if isinstance(raw_text, str):
                                data = json.loads(raw_text, parse_float=parse_float)
                            else:
                                raise
                    else:
                        data = response.json()
                except (TypeError, ValueError) as exc:
                    if response.status_code != 429:
                        response.raise_for_status()
                        raise RuntimeError("Feishu API returned a non-JSON response") from exc
                    data = None
                code = data.get('code') if isinstance(data, dict) else None
                event['code'] = code if type(code) is int else None
                error = data.get('error') if isinstance(data, dict) else None
                log_id = response.headers.get('X-Tt-Logid') or (
                    error.get('log_id') if isinstance(error, dict) else None
                )
                if isinstance(log_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', log_id):
                    event['log_id'] = log_id
                delay, hint = self._retry_delay(response, attempt)
                event['server_wait_seconds'] = hint
                event['elapsed_ms'] = round((time.monotonic() - started) * 1000, 3)
                if deadline is not None:
                    self._remaining_budget(deadline, _stage)
                retryable = response.status_code == 429 or (
                    method == 'GET' and type(code) is int
                    and (response.status_code, code) in {(200, 1254290), (400, 1254607)}
                )
                # Never retry earlier than a long server hint; leave it to the caller.
                if retryable and attempt < 3 and delay <= 60:
                    response.close()
                    event['retry_delay_seconds'] = delay
                    if deadline is not None and delay >= self._remaining_budget(deadline, 'retry_backoff'):
                        raise FeishuReadTimeout('retry_backoff', 'insufficient deadline budget for retry backoff')
                    event['outcome'] = 'retry'
                else:
                    if response.status_code == 429:
                        if is_message_send:
                            raise FeishuMessageNotSent("Feishu message rejected by rate limit")
                        response.raise_for_status()
                    result = self._decode_response(response, data)
                    if deadline is not None:
                        self._remaining_budget(deadline, _stage)
                    event['outcome'] = 'succeeded'
                    return result
            except Exception as exc:
                event['error_type'] = type(exc).__name__
                raise
            finally:
                event.setdefault('elapsed_ms', round((time.monotonic() - started) * 1000, 3))
                LOGGER.info('feishu_request %s', json.dumps(event, sort_keys=True))
            try:
                sleep_with_deadline(delay, deadline)
            except TimeoutError as exc:
                raise FeishuReadTimeout('retry_backoff', str(exc)) from exc
        raise RuntimeError('Feishu request exhausted attempts')

    @staticmethod
    def _decode_response(response, data) -> Dict:
        if not isinstance(data, dict):
            response.raise_for_status()
            raise RuntimeError(f"Feishu API returned an invalid response object: {data!r}")

        if 'code' not in data:
            response.raise_for_status()
            raise RuntimeError("Feishu API response is missing code")
        raw_code = data['code']
        if type(raw_code) is not int:
            response.raise_for_status()
            raise RuntimeError(f"Feishu API response has invalid code: {raw_code!r}")
        code = raw_code
        if code != 0:
            error = data.get('error')
            log_id = response.headers.get('X-Tt-Logid') or (
                error.get('log_id') if isinstance(error, dict) else None
            )
            if code == 1254043:
                raise FeishuRecordNotFoundError(
                    code=code,
                    message=str(data.get('msg') or 'RecordIdNotFound'),
                    http_status=response.status_code,
                    log_id=log_id,
                )
            trace = f", log_id={log_id}" if log_id else ""
            message = (
                f"飞书 API 错误: {data.get('msg')} "
                f"(HTTP {response.status_code}, code={code}{trace})"
            )
            try:
                response.raise_for_status()
            except requests.HTTPError as exc:
                raise requests.HTTPError(
                    message, response=response, request=exc.request,
                ) from exc
            raise Exception(message)

        response.raise_for_status()

        if 'data' not in data or not isinstance(data['data'], dict):
            raise RuntimeError(f"Feishu API success response has invalid data: {data.get('data')!r}")
        return data['data']

    def _get_table_config(self, table_name: str) -> tuple:
        """获取表的配置 (app_token, table_id)"""
        config = self.table_configs.get(table_name)
        if not config:
            raise ValueError(f"未配置表 {table_name}，请设置 FEISHU_TABLE_{table_name.upper()}")

        app_token = config['app_token'] or self.default_app_token
        table_id = config['table_id']

        if not app_token:
            raise ValueError(f"未配置 FEISHU_APP_TOKEN 或表 {table_name} 的分表 token")
        if not table_id:
            raise ValueError(f"未配置表 {table_name} 的 table ID")

        return app_token, table_id

    def send_text_message(self, *, open_id: str, text: str) -> Dict[str, Any]:
        """Send a plain-text message from the configured Feishu app."""
        open_id_value = str(open_id or '').strip()
        text_value = str(text or '').strip()
        if not open_id_value:
            raise ValueError("open_id is required")
        if not text_value:
            raise ValueError("text is required")

        data = self._request(
            'POST',
            '/im/v1/messages',
            params={'receive_id_type': 'open_id'},
            json={
                'receive_id': open_id_value,
                'msg_type': 'text',
                'content': json.dumps({'text': text_value}, ensure_ascii=False),
            },
        )
        return {
            'success': True,
            'message_id': data.get('message_id'),
            'receive_id_type': 'open_id',
        }

    def send_post_message(self, *, open_id: str, markdown: str) -> Dict[str, Any]:
        """Send a receipt shell as a Feishu post with a native title."""
        open_id_value = str(open_id or '').strip()
        markdown_value = str(markdown or '').strip()
        if not open_id_value:
            raise FeishuMessageNotSent("open_id is required")
        if not markdown_value:
            raise FeishuMessageNotSent("markdown is required")

        lines = markdown_value.splitlines()
        title_line = lines[0]
        if not title_line.startswith("# "):
            raise FeishuMessageNotSent("markdown must start with '# <title>'")
        title = title_line[2:].strip()
        if not title:
            raise FeishuMessageNotSent("markdown title is required")

        paragraphs: List[List[Dict[str, Any]]] = []
        spacer_pending = False
        for line in lines[1:]:
            if not line.strip():
                spacer_pending = bool(paragraphs)
                continue
            if spacer_pending:
                paragraphs.append([{'tag': 'text', 'text': '\u00a0'}])
                spacer_pending = False
            if line.startswith("## "):
                section_title = line[3:].strip()
                if not section_title:
                    raise FeishuMessageNotSent("post section title is required")
                paragraphs.append([{
                    'tag': 'text',
                    'text': section_title,
                    'style': ['bold'],
                }])
            else:
                paragraphs.append([{'tag': 'text', 'text': line}])
        if not paragraphs:
            raise FeishuMessageNotSent("markdown body is required")

        data = self._request(
            'POST',
            '/im/v1/messages',
            params={'receive_id_type': 'open_id'},
            json={
                'receive_id': open_id_value,
                'msg_type': 'post',
                'content': json.dumps(
                    {
                        'zh_cn': {
                            'title': title,
                            'content': paragraphs,
                        },
                    },
                    ensure_ascii=False,
                ),
            },
        )
        return {
            'success': True,
            'message_id': data.get('message_id'),
            'receive_id_type': 'open_id',
        }

    def list_records(self, table_name: str, filter_str: str = None,
                     field_names: List[str] = None, page_size: int = 500,
                     *, deadline: float | None = None,
                     require_complete: bool = False,
                     parse_float: Optional[Callable[[str], Any]] = None) -> List[Dict]:
        """
        查询记录列表

        Args:
            table_name: 表名（核心 holdings/cash_flow/nav_history/holdings_snapshot；可选 transactions 等）
            filter_str: 筛选条件（飞书 filter 语法）
            field_names: 指定返回的字段列表（减少数据传输）
            page_size: 每页数量
        """
        app_token, table_id = self._get_table_config(table_name)

        records = []
        page_token = None
        seen_page_tokens = set()
        seen_record_ids = set()

        while True:
            endpoint = f"/bitable/v1/apps/{app_token}/tables/{table_id}/records"
            params = {'page_size': page_size}
            if page_token:
                params['page_token'] = page_token
            if filter_str:
                params['filter'] = filter_str
            if field_names:
                # 飞书API使用field_names参数指定返回字段
                params['field_names'] = json.dumps(field_names)

            req_kwargs: Dict[str, Any] = {}
            if deadline is not None:
                req_kwargs['deadline'] = deadline
                req_kwargs['_stage'] = f'{table_name}_read'
            if parse_float is not None:
                req_kwargs['parse_float'] = parse_float
            data = self._request('GET', endpoint, params=params, **req_kwargs)
            if require_complete and (
                not isinstance(data, dict) or 'items' not in data
                or not isinstance(data.get('has_more'), bool)
            ):
                raise RuntimeError(f"Feishu {table_name} records completeness is unproven")
            items = data.get('items', [])
            if not isinstance(items, list):
                raise RuntimeError(f"Feishu {table_name} records response items is invalid")

            for item in items:
                if require_complete and (
                    not isinstance(item, dict)
                    or not isinstance(item.get('record_id'), str) or not item['record_id'].strip()
                    or not isinstance(item.get('fields'), dict)
                ):
                    raise RuntimeError(f"Feishu {table_name} record shape is invalid")
                record = {
                    'record_id': item['record_id'],
                    'fields': item['fields']
                }
                if require_complete and record['record_id'] in seen_record_ids:
                    raise RuntimeError(f"Feishu {table_name} pagination repeated record_id")
                seen_record_ids.add(record['record_id'])
                records.append(record)

            next_page_token = data.get('page_token')
            has_more = data.get('has_more')
            if has_more is True and not next_page_token:
                raise RuntimeError(
                    f"Feishu {table_name} pagination is incomplete: has_more without page_token"
                )
            if next_page_token:
                if next_page_token in seen_page_tokens:
                    raise RuntimeError(
                        f"Feishu {table_name} pagination repeated page_token"
                    )
                seen_page_tokens.add(next_page_token)
            if has_more is True and not items:
                raise RuntimeError(
                    f"Feishu {table_name} pagination is incomplete: empty non-final page"
                )
            page_token = next_page_token
            if has_more is False or not page_token:
                break

        if deadline is not None:
            self._remaining_budget(deadline, f'{table_name}_read')
        return records

    def get_record_strict(self, table_name: str, record_id: str,
                          *, deadline: float | None = None, parse_float=None) -> Dict:
        """获取单条记录（严格模式）：任何错误直接抛出。"""
        app_token, table_id = self._get_table_config(table_name)
        endpoint = f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}"

        data = self._request('GET', endpoint, **(
            {'deadline': deadline, '_stage': f'{table_name}_read'} if deadline is not None else {}
        ), **({'parse_float': parse_float} if parse_float is not None else {}))
        # API returns {'record': {...}} for get_record
        rec = data.get('record') if isinstance(data, dict) else None
        if rec and isinstance(rec, dict):
            return {
                'record_id': rec.get('record_id'),
                'fields': rec.get('fields')
            }
        # fallback (defensive)
        if isinstance(data, dict) and ('record_id' in data or 'fields' in data):
            return {
                'record_id': data.get('record_id'),
                'fields': data.get('fields')
            }
        raise ValueError(f"Unexpected get_record response shape for table={table_name}: {data}")

    def create_record(self, table_name: str, fields: Dict[str, Any]) -> Dict:
        """
        创建记录

        Args:
            table_name: 表名
            fields: 字段值字典
        """
        validate_write_fields(table_name, WriteOperation.CREATE, fields)
        app_token, table_id = self._get_table_config(table_name)

        # 过滤空值字段（避免创建空记录）
        filtered_fields = {k: v for k, v in fields.items() if v is not None and v != ''}

        endpoint = f"/bitable/v1/apps/{app_token}/tables/{table_id}/records"

        data = self._request('POST', endpoint, json={'fields': filtered_fields})
        return {
            'record_id': data['record']['record_id'],
            'fields': data['record']['fields']
        }

    def update_record(self, table_name: str, record_id: str, fields: Dict[str, Any]) -> Dict:
        """更新记录"""
        validate_write_fields(table_name, WriteOperation.UPDATE, fields)
        app_token, table_id = self._get_table_config(table_name)

        endpoint = f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}"

        data = self._request('PUT', endpoint, json={'fields': fields})
        return {
            'record_id': data['record']['record_id'],
            'fields': data['record']['fields']
        }

    def delete_record(self, table_name: str, record_id: str) -> bool:
        """删除记录"""
        validate_write_fields(table_name, WriteOperation.DELETE, {})
        app_token, table_id = self._get_table_config(table_name)

        endpoint = f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}"
        self._request('DELETE', endpoint)
        return True

    @staticmethod
    def _normalize_batch_record(record: Any) -> Dict[str, Any]:
        if not isinstance(record, dict):
            raise ValueError(f"record is not an object: {record!r}")
        nested = record.get('record')
        if isinstance(nested, dict):
            record = nested
        record_id = str(record.get('record_id') or '').strip()
        if not record_id:
            raise ValueError(f"record_id missing: {record!r}")
        normalized = dict(record)
        normalized['record_id'] = record_id
        normalized['fields'] = dict(record.get('fields') or {})
        return normalized

    def _validate_batch_records(
        self,
        *,
        operation: str,
        table_name: str,
        requested: List[Dict[str, Any]],
        data: Dict[str, Any],
        chunk_offset: int,
        confirmed_results: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        raw_records = data.get('records') if isinstance(data, dict) else None
        if not isinstance(raw_records, list):
            raise FeishuBatchWriteError(
                operation=operation,
                table_name=table_name,
                chunk_offset=chunk_offset,
                reason="response records is missing or not a list",
                confirmed_results=confirmed_results,
            )
        if len(raw_records) != len(requested):
            raise FeishuBatchWriteError(
                operation=operation,
                table_name=table_name,
                chunk_offset=chunk_offset,
                reason=f"response cardinality {len(raw_records)} != request cardinality {len(requested)}",
                confirmed_results=confirmed_results,
            )
        try:
            normalized = [self._normalize_batch_record(record) for record in raw_records]
        except ValueError as exc:
            raise FeishuBatchWriteError(
                operation=operation,
                table_name=table_name,
                chunk_offset=chunk_offset,
                reason=str(exc),
                confirmed_results=confirmed_results,
            ) from exc

        if operation == 'update':
            expected_ids = [str(record.get('record_id') or '').strip() for record in requested]
            if any(not record_id for record_id in expected_ids) or len(set(expected_ids)) != len(expected_ids):
                raise ValueError("batch update requires unique non-empty record_id values")
            by_id = {record['record_id']: record for record in normalized}
            if len(by_id) != len(normalized) or set(by_id) != set(expected_ids):
                raise FeishuBatchWriteError(
                    operation=operation,
                    table_name=table_name,
                    chunk_offset=chunk_offset,
                    reason=f"response record IDs do not match request IDs: expected={expected_ids}, actual={list(by_id)}",
                    confirmed_results=confirmed_results,
                )
            normalized = [by_id[record_id] for record_id in expected_ids]
        return normalized

    def _request_batch_chunk(
        self,
        *,
        operation: str,
        table_name: str,
        endpoint: str,
        batch: List[Dict[str, Any]],
        chunk_offset: int,
        confirmed_results: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        try:
            data = self._request('POST', endpoint, json={'records': batch})
        except FeishuBatchWriteError:
            raise
        except Exception as exc:
            raise FeishuBatchWriteError(
                operation=operation,
                table_name=table_name,
                chunk_offset=chunk_offset,
                reason=str(exc),
                confirmed_results=confirmed_results,
            ) from exc
        return self._validate_batch_records(
            operation=operation,
            table_name=table_name,
            requested=batch,
            data=data,
            chunk_offset=chunk_offset,
            confirmed_results=confirmed_results,
        )

    def batch_create_records(self, table_name: str, records: List[Dict[str, Any]]) -> List[Dict]:
        """
        批量创建记录（减少 API 调用次数）

        Args:
            table_name: 表名
            records: 字段值字典列表
        """
        if not records:
            return []

        for row_index, record in enumerate(records):
            if not isinstance(record, dict) or not isinstance(record.get('fields'), dict):
                raise ValueError(
                    f"table={table_name} operation=create row_index={row_index}: "
                    "record.fields must be an object"
                )
            validate_write_fields(
                table_name,
                WriteOperation.CREATE,
                record['fields'],
                row_index=row_index,
            )

        app_token, table_id = self._get_table_config(table_name)

        endpoint = f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create"

        # 飞书限制单次最多 500 条
        batch_size = 500
        results = []

        for i in range(0, len(records), batch_size):
            batch = records[i:i + batch_size]
            results.extend(self._request_batch_chunk(
                operation='create',
                table_name=table_name,
                endpoint=endpoint,
                batch=batch,
                chunk_offset=i,
                confirmed_results=results,
            ))

        return results

    def batch_update_records(self, table_name: str, records: List[Dict]) -> List[Dict]:
        """
        批量更新记录

        Args:
            table_name: 表名
            records: [{'record_id': str, 'fields': dict}, ...]
        """
        if not records:
            return []
        record_ids = [str(record.get('record_id') or '').strip() for record in records]
        if any(not record_id for record_id in record_ids) or len(set(record_ids)) != len(record_ids):
            raise ValueError("batch update requires unique non-empty record_id values")
        for row_index, record in enumerate(records):
            if not isinstance(record, dict) or not isinstance(record.get('fields'), dict):
                raise ValueError(
                    f"table={table_name} operation=update row_index={row_index}: "
                    "record.fields must be an object"
                )
            validate_write_fields(
                table_name,
                WriteOperation.UPDATE,
                record['fields'],
                row_index=row_index,
            )

        app_token, table_id = self._get_table_config(table_name)

        endpoint = f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_update"

        batch_size = 500
        results = []

        for i in range(0, len(records), batch_size):
            batch = records[i:i + batch_size]
            results.extend(self._request_batch_chunk(
                operation='update',
                table_name=table_name,
                endpoint=endpoint,
                batch=batch,
                chunk_offset=i,
                confirmed_results=results,
            ))

        return results

    def batch_delete_records(self, table_name: str, record_ids: List[str]) -> int:
        """
        批量删除记录

        Args:
            table_name: 表名
            record_ids: 记录ID列表

        Returns:
            删除的记录数
        """
        if not record_ids:
            return 0

        validate_write_fields(table_name, WriteOperation.DELETE, {})

        app_token, table_id = self._get_table_config(table_name)

        endpoint = f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_delete"

        batch_size = 500
        deleted_count = 0

        for i in range(0, len(record_ids), batch_size):
            batch = record_ids[i:i + batch_size]
            try:
                data = self._request('POST', endpoint, json={'records': batch})
            except Exception as exc:
                raise FeishuBatchWriteError(
                    operation='delete',
                    table_name=table_name,
                    chunk_offset=i,
                    reason=str(exc),
                    confirmed_results=record_ids[:deleted_count],
                ) from exc
            raw_records = data.get('records') if isinstance(data, dict) else None
            if not isinstance(raw_records, list) or len(raw_records) != len(batch):
                actual = len(raw_records) if isinstance(raw_records, list) else 'missing'
                raise FeishuBatchWriteError(
                    operation='delete',
                    table_name=table_name,
                    chunk_offset=i,
                    reason=f"response cardinality {actual} != request cardinality {len(batch)}",
                    confirmed_results=record_ids[:deleted_count],
                )
            actual_ids = [
                str(record.get('record_id') if isinstance(record, dict) else record).strip()
                for record in raw_records
            ]
            if set(actual_ids) != set(batch) or len(set(actual_ids)) != len(batch):
                raise FeishuBatchWriteError(
                    operation='delete',
                    table_name=table_name,
                    chunk_offset=i,
                    reason=f"response record IDs do not match request IDs: expected={batch}, actual={actual_ids}",
                    confirmed_results=record_ids[:deleted_count],
                )
            deleted_count += len(raw_records)

        return deleted_count
