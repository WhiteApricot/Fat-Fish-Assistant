"""Configuration policy for the managed AstrBot QQ listener."""

import json

from fat_fish_management.errors import Fault


QQ_ADAPTERS = {'aiocqhttp', 'qq_official', 'qq_official_webhook'}


def listener(config):
    active = [row for row in config.get('platform', [])
              if row.get('enable') and row.get('type') in QQ_ADAPTERS]
    if not active:
        return None
    if len(active) != 1 or active[0].get('type') != 'aiocqhttp' or active[0].get('id') != 'feiyu-onebot':
        raise ValueError('Use only the managed OneBot listener for QQ')
    platform = active[0]
    port = platform.get('ws_reverse_port')
    token = platform.get('ws_reverse_token')
    if (platform.get('ws_reverse_host') != '127.0.0.1' or type(port) is not int
            or not 1024 <= port <= 65535 or not isinstance(token, str) or not token.strip()):
        raise ValueError('The managed OneBot listener needs a loopback port and token')
    return platform


def connection_fields(instance):
    if instance is None:
        raise Fault('needs_input', '请先初始化肥鱼助手的 AstrBot 实例。')
    config = json.loads((instance / 'data/cmd_config.json').read_text(encoding='utf-8-sig'))
    platform = listener(config)
    if not platform or not (instance / 'private/bot-identity.json').is_file():
        raise Fault('needs_input', '请先配置肥鱼助手的 OneBot 监听及机器人 QQ 号码。')
    token = (instance / 'private/onebot-token.txt').read_text(encoding='utf-8').strip()
    if platform['ws_reverse_token'] != token:
        raise Fault('integrity', '肥鱼助手保存的 OneBot 令牌与 AstrBot 监听配置不一致。')
    return f"ws://127.0.0.1:{platform['ws_reverse_port']}/ws", token
