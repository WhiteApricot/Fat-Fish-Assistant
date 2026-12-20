"""Shared LLBot direct-mode settings for managed Windows and Linux instances."""
import argparse
import json
from pathlib import Path
import re

from fat_fish_management.errors import Fault
from fat_fish_management.onebot_config import connection_fields


ONEBOT_PLUGIN = '@luckylillia-dev/plugin-onebot11'
MEDIA_PLUGIN = '@luckylillia-dev/plugin-ffmpeg'
LLBOT_ARGS = ('--plugin', ONEBOT_PLUGIN + ',' + MEDIA_PLUGIN, '--ntqq-mode=direct')


def direct_environment(instance, auth_file, *, webui_port=3080):
    """Return only LLBot overrides. Never print or pass this mapping on argv."""
    endpoint, token = connection_fields(instance)
    if (type(webui_port) is not int or not 1024 <= webui_port <= 65535
            or endpoint == f'ws://127.0.0.1:{webui_port}/ws'):
        raise Fault('invalid', '管理页需要独立的本机端口。')
    private = instance / 'private'
    bot = json.loads((private / 'bot-identity.json').read_text(encoding='utf-8-sig')).get('bot_id')
    routes = json.loads((private / 'ffa-communication.json').read_text(encoding='utf-8-sig'))
    qq = [row for row in routes['providers'] if row.get('platform') == 'qq']
    if (not isinstance(bot, str) or not re.fullmatch('[1-9][0-9]*', bot)
            or routes.get('schema') != 2 or len(qq) != 1 or qq[0].get('bot') != bot
            or qq[0].get('provider') != 'astrbot' or qq[0].get('instance') != 'feiyu-onebot'):
        raise Fault('integrity', '请核对肥鱼助手的 QQ 账号与通信实例。')
    auth = auth_file.read_text(encoding='utf-8-sig').strip()
    if (not auth or auth == token or not auth.isascii() or not auth.isprintable()
            or any(c.isspace() for c in auth) or not token.isprintable()):
        raise Fault('invalid', '客户端令牌与反向连接令牌必须独立且有效。')
    route = private / 'llbot-sign-cdn.txt'
    overrides = {}
    if route.exists():
        cdn = route.read_text(encoding='utf-8-sig').strip()
        if cdn not in ('cf', 'china'):
            raise Fault('invalid', '请将 LLBot 签名线路配置为 cf 或 china。')
        overrides['NTQQ_SIGN_CDN'] = cdn
    return {
        **overrides,
        'AUTH_TOKEN': auth, 'NTQQ_MODE': 'direct', 'NTQQ_ACCOUNT': bot,
        'LLBOT_WEBUI_HOST': '127.0.0.1', 'LLBOT_WEBUI_PORT': str(webui_port),
        'ONEBOT_WS_REVERSE_URL': endpoint, 'ONEBOT_WS_REVERSE_TOKEN': token,
    }


def check_install(instance, data, auth_file, *, webui_port=3080):
    """Compare saved default-instance settings without exposing credentials."""
    env = direct_environment(instance, auth_file, webui_port=webui_port)
    cfg = json.loads((data / 'plugins.json').read_text(encoding='utf-8-sig'))
    enabled = [p for p in cfg['entries'] if not p.get('disabled')]
    nt = [p['config'] for p in enabled if p['name'] == '@luckylillia-dev/plugin-nt-protocol']
    ob = [p['config'] for p in enabled if p['name'] == ONEBOT_PLUGIN]
    if len(nt) != 1 or len(ob) != 1:
        raise Fault('integrity', '请检查 NTQQ 协议和 OneBot 11 插件。')
    if sum(p['name'] == MEDIA_PLUGIN for p in enabled) != 1:
        raise Fault('integrity', '语音转码需要启用 LLBot 的 FFmpeg 插件。')
    clients = [c for c in ob[0]['connect'] if c.get('enable') is True]
    if (str(nt[0].get('autoLoginUin')) != env['NTQQ_ACCOUNT']
            or len(clients) != 1 or clients[0].get('type') != 'ws-reverse'
            or clients[0].get('url') != env['ONEBOT_WS_REVERSE_URL']
            or clients[0].get('token') != env['ONEBOT_WS_REVERSE_TOKEN']):
        raise Fault('integrity', '请检查 LLBot 账号和唯一启用的反向连接。')


def main():
    parser = argparse.ArgumentParser(description='核对 LLBot 已保存的账号和 OneBot 连接。')
    for key in ('instance', 'data', 'auth-file'):
        parser.add_argument('--' + key, type=Path, required=True)
    parser.add_argument('--webui-port', type=int, default=3080)
    args = parser.parse_args()
    try:
        check_install(args.instance, args.data, args.auth_file, webui_port=args.webui_port)
    except (Fault, ValueError, KeyError, AttributeError, TypeError, OSError):
        parser.exit(1, '无法核实 LLBot 与肥鱼助手的配置，请检查插件、账号、端口和凭据。\n')
    print('LLBot 账号配置与反向连接配置一致。在线状态请查看运行总览。')


if __name__ == '__main__':
    main()
