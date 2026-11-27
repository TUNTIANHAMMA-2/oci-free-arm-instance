"""Durable, zero-model-token QQ notifications. No I/O on import."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.request import Request, urlopen


def atomic_json(path, value):
    path = Path(path)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     prefix='.notification-', delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(value, stream, ensure_ascii=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(temporary, path)
        if hasattr(os, 'O_DIRECTORY'):
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


class QQSender:
    def __init__(self, environ):
        self.app_id = environ['QQ_APP_ID']
        self.secret = environ['QQ_CLIENT_SECRET']
        self.target = environ['QQ_TARGET_ID']
        if not self.target or any(c not in '0123456789abcdefABCDEF' for c in self.target):
            raise ValueError('invalid_qq_target')

    def _post(self, url, body, token=None):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = 'QQBot ' + token
        request = Request(url, data=json.dumps(body).encode(), headers=headers, method='POST')
        with urlopen(request, timeout=20) as response:
            return json.load(response)

    def __call__(self, text):
        auth = self._post('https://api.bot.qq.com/app/getAppAccessToken',
                          {'appId': self.app_id, 'clientSecret': self.secret})
        token = auth.get('access_token')
        if not isinstance(token, str) or not token:
            raise ValueError('qq_token_rejected')
        sequence = int.from_bytes(hashlib.sha256(text.encode()).digest()[:4], 'big') % 1000000000
        response = self._post('https://api.bot.qq.com/v2/users/' + self.target + '/messages',
                              {'content': text[:3500], 'msg_type': 0, 'msg_seq': sequence}, token)
        receipt = response.get('id')
        if not isinstance(receipt, str) or not receipt:
            raise ValueError('qq_receipt_missing')
        return {'message_id': receipt}


class Tracker:
    def __init__(self, state_dir, environ, sender=None):
        keys = ('QQ_APP_ID', 'QQ_CLIENT_SECRET', 'QQ_TARGET_ID')
        supplied = [bool(environ.get(key)) for key in keys]
        if any(supplied) and not all(supplied):
            raise ValueError('incomplete_qq_configuration')
        self.enabled = all(supplied)
        self.path = Path(state_dir) / 'notifications.json'
        self.sender = sender or (QQSender(environ) if self.enabled else None)
        self.state = {'attempts': 0, 'pending': [], 'last_receipt': None}
        if self.enabled and self.path.exists():
            self.state = json.loads(self.path.read_text(encoding='utf-8'))
            if (type(self.state) is not dict or type(self.state.get('attempts')) is not int
                    or self.state['attempts'] < 0 or type(self.state.get('pending')) is not list):
                raise ValueError('invalid_notification_state')
            for item in self.state['pending']:
                if (type(item) is not dict or type(item.get('content')) is not str
                        or type(item.get('event_id')) is not str):
                    raise ValueError('invalid_notification_state')

    def record(self, outcome, *, increment=True):
        if not self.enabled:
            return
        if increment:
            self.state['attempts'] += 1
        count = self.state['attempts']
        status = outcome['status']
        terminal = outcome['stop'] is True
        if count % 50 == 0 or terminal:
            title = 'OCI ARM 创建成功' if status == 'created' else 'OCI ARM 抢机状态'
            meaning = {'created': '已创建并回读核验，抢机停止',
                       'existing': '发现已有实例，本轮未新建，抢机停止',
                       'capacity': '尚未创建，容量不足，继续尝试',
                       'throttled': '尚未创建，OCI限流，继续尝试',
                       'error': '遇到错误，已安全停止，需要检查',
                       'uncertain': '结果不确定，已安全停止，需要检查'}.get(status, '已停止，需要检查')
            text = (f'{title}\n累计尝试：{count}次\n当前：{meaning}\n'
                    f'最近状态：{status} / {outcome["reason"]}\n'
                    '配置：大阪 Debian 13 ARM，2核12GB，50GB磁盘\n尝试间隔：90秒')
            if outcome.get('instance_id'):
                text += '\n实例：' + outcome['instance_id']
            self.state['pending'].append({'event_id': str(count) + ':' + status, 'content': text})
        self.state['last_status'] = status
        atomic_json(self.path, self.state)

    def flush(self):
        if not self.enabled:
            return True
        while self.state['pending']:
            event = self.state['pending'][0]
            try:
                receipt = self.sender(event['content'])
                if (not isinstance(receipt, dict)
                        or not isinstance(receipt.get('message_id'), str)
                        or not receipt['message_id']):
                    raise ValueError('missing_receipt')
            except Exception:
                return False
            self.state['last_receipt'] = {'event_id': event['event_id'],
                                          'message_id': receipt['message_id']}
            self.state['pending'].pop(0)
            atomic_json(self.path, self.state)
        return True
