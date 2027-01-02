"""Shared cooperative rooms; Tank v2 remains wire-compatible with older clients."""
import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field

from fastapi import WebSocket, WebSocketDisconnect
from tank3d_rooms import Peer, config

LIVE_HOST_CODE = os.environ.get('COOP_LIVE_ROOM_CODE', '888888').strip() or '888888'
LIVE_HOST_KEY = os.environ.get('COOP_LIVE_ROOM_KEY', 'feidao-ai-live-888888').strip()
LIVE_HOST_GRACE_SEC = 25.0

PROTOCOL = 'tank3d-v2'
MAX_PLAYERS = 4
GAMES = {
    'tank': {'title': '坦克大战', 'protocol': 'tank3d-v2', 'maxPlayers': 4, 'path': 'tank-3d'},
    'jackal': {'title': '赤色要塞', 'protocol': 'jackal3d-v1', 'maxPlayers': 4, 'path': 'jackal-stage1-3d'},
    'cadillacs': {'title': '恐龙快打', 'protocol': 'cadillacs3d-v1', 'maxPlayers': 4, 'path': 'cadillacs-stage1-3d'},
    'starship': {'title': '虫潮围城', 'protocol': 'starship-v1', 'maxPlayers': 8, 'path': 'starship-defense'},
    # 枪火战地联机合作：最多 12 名真人同在蓝方打红方电脑，空位由房主那台补电脑兵；房主算电脑兵与伤害，客人自己算走位
    'zhandi': {'title': '枪火战地', 'protocol': 'zhandi-v1', 'maxPlayers': 12, 'path': 'qianghuo-zhandi'},
    # 枪火爆破：5 对 5 回合制（歼灭玩法 6 对 6），真人可分警察（blue）/ 匪徒（red）两边对打，空位由房主那台补电脑；做法同战地（房主算、客人报）
    # 房间上限按玩法：爆破 10 人、歼灭 12 人（建房时按 rule 收窄）
    'baopo': {'title': '枪火爆破', 'protocol': 'baopo-v1', 'maxPlayers': 12, 'path': 'qianghuo-baopo'},
    # 枪火生化：开局全员人类、随机出母体僵尸的感染玩法，最多 12 人；房主算电脑兵、感染和回合，客人报走位（做法同爆破）
    # team 字段表示「想当」：red 想当僵尸（开局优先当母体）、blue 想当人类
    'shenghua': {'title': '枪火生化', 'protocol': 'shenghua-v1', 'maxPlayers': 12, 'path': 'qianghuo-shenghua'},
    # 植物大战僵尸 3D：最多 4 人守同一片院子，各附身一株植物；房主算全部，客人用 input 报走位、command 报种植 / 附身。
    # 关卡编号放在通用设置的 stage / area 里（li = (stage-1)*8 + area），不需要额外字段
    'zhiwu': {'title': '植物大战僵尸3D', 'protocol': 'zhiwu-v1', 'maxPlayers': 8, 'path': 'zhiwu-dazhan-jiangshi'},
    # 废狱捉迷藏：最多 4 人一起躲，大壮由房主那台的电脑来找；客人位置朝向用 input 的 look / aim / yaw 报（不走会被归一化的 x / z），
    # 躲进出来、扔石子、爬通风管用 command 报
    'feiyu': {'title': '废狱捉迷藏', 'protocol': 'feiyu-v1', 'maxPlayers': 8, 'path': 'feiyu-zhuomicang'},
    # 枪火搜打撤：最多 8 人进同一张图搜刮撤离；房主算电脑兵、伤害和战利品箱，客人报走位开火（字段同战地再加血量 / 枪 / 撤离），
    # 拿箱子、丢东西、送队友走 command；背包和仓库各存各的本机
    'soudache': {'title': '枪火搜打撤', 'protocol': 'soudache-v1', 'maxPlayers': 8, 'path': 'qianghuo-soudache'},
    # 方块大陆：最多 8 人（2026-12-01 从 4 人扩到 8 人，客户端档位 2～8），用房主的存档世界；房主算怪物、时间、流水和作物，客人自己走位、挖放方块先本机生效再用 command 报，
    # 客人每帧报位置朝向、收到的改动编号 ack 和事件编号 ea（见 clean_fangkuai）；config 只带世界模式
    'fangkuai': {'title': '方块大陆', 'protocol': 'fangkuai-v1', 'maxPlayers': 8, 'path': 'fangkuai-dalu'},
    # 塑料兵大战：最多 4 人合作打同一章；房主算黄军、战友、玩具和伤害，客人自己走位，开枪 / 手雷 / 火箭按 command 批量报给房主结算；
    # config 只带章节 id（ch），客人章节不同会切到这一章再进房
    'suliaobing': {'title': '塑料兵大战', 'protocol': 'suliaobing-v1', 'maxPlayers': 8, 'path': 'suliaobing-dazhan'},
    # 孢子房车「联机守车」：最多 4 人守同一辆房车打波次尸潮；房主算怪、房车、机炮、波次和全队废料，
    # 客人报位置朝向血量和开枪计数（见 clean_baozi），命中 / 手雷 / 购买 / 救人走 command 批量报给房主
    'baozi': {'title': '孢子房车', 'protocol': 'baozi-v1', 'maxPlayers': 8, 'path': 'baozi-fangche'},
    # 国道狂飙「联机竞速」：最多 6 人同跑一条国道；房主算车流和电脑车手，客人报自己的路程 s、横向 d、速度、车型、离地高度和是否冲线（见 clean_guodao）
    'guodao': {'title': '国道狂飙', 'protocol': 'guodao-v1', 'maxPlayers': 6, 'path': 'guodao-kuangbiao'},
    # 霓虹湾：最多 4 人同城开放世界；房主算全城的车、行人、警察、通缉和任务，客人每帧报自己的位置和自己开的车（见 clean_nihong），
    # 开枪 / 上车 / 捡东西攒成一批走 command（每批最多 40 条，每秒 5 批以内）
    'nihong': {'title': '霓虹湾', 'protocol': 'nihong-v1', 'maxPlayers': 8, 'path': 'nihong-wan'},
    # 现代战争：最多 4 人一起打同一个任务（空战 / 坦克战 / 海战 / 联合作战）；房主算电脑、伤害、导弹和任务进度，
    # 客人每帧报自己开的载具（位置、姿态、炮塔、车型 vk、出击次数 life、事件编号 ea，见 clean_xiandai），开火 / 导弹 / 干扰弹攒成一批走 command
    'xiandai': {'title': '现代战争', 'protocol': 'xiandai-v1', 'maxPlayers': 8, 'path': 'xiandai-zhanzheng'},
    # 中途岛海战：最多 4 人一起打同一个章节或联机海战；房主算全部舰船、飞机、炮弹和伤害，每 0.12 秒发完整快照，
    # 客人每帧报自己开的飞机（位置、四元数、机型 k、开火位 fl）或自己操的舰（舰号 si、航向、航速、深度），见 clean_zhongtudao；
    # 投弹 / 投雷 / 齐射 / 潜艇鱼雷攒成一批走 command
    'zhongtudao': {'title': '中途岛海战', 'protocol': 'zhongtudao-v1', 'maxPlayers': 8, 'path': 'zhongtudao-haizhan'},
    # 教室摸鱼王：最多 8 人非对称对抗（房主当老师、其余真人混在 20 名 AI 学生中，空位 AI 补齐）；房主算快照，客人用 command 上报小动作与道具
    'jiaoshi': {'title': '教室摸鱼王', 'protocol': 'jiaoshi-v1', 'maxPlayers': 8, 'path': 'jiaoshi-moyuwang'},
    # 军团会战·三国：最多 4 人合作打同一场会战（房主权威：房主跑完整战斗模拟并发部队快照，客人用 command 上报点地/点敌/冲锋/阵型/武将技，见 clean 之外的 command 直通）
    'juntuan': {'title': '军团会战·三国', 'protocol': 'juntuan-v1', 'maxPlayers': 4, 'path': 'quanmian-zhanzheng-sanguo'},
    'dixin': {'title': '地心拓荒', 'protocol': 'dixin-v1', 'maxPlayers': 8, 'path': 'dixin-tuohuang'},
    # 孤岛浮城：最多 4 人共建同一座浮城；房主权威发快照，客人报真实坐标（x/y/z/yaw）与动作编号 m/a/f、昵称 n、收到的结构版本 ack（见 clean_gudao），
    # 建房/拆房/升级/捞漂流物走 command；config 只带模式 mode（survival / creative）
    'gudao': {'title': '孤岛浮城', 'protocol': 'gudao-v1', 'maxPlayers': 8, 'path': 'gudao-fucheng'},
}
BAOPO_MAPS = ('dust2', 'dust', 'aztec', 'inferno', 'train', 'civic')   # 2026-11-22 市政大楼（三层大楼）
# 生化多一张专用防守图（围城哨站），不进爆破
SHENGHUA_MAPS = BAOPO_MAPS + ('fort', 'siege')
ZHANDI_MAPS = ('desert', 'snow', 'island', 'ruins', 'canyon', 'farm', 'railDepot', 'containerPort', 'forestCamp', 'radarStation', 'dryRiver', 'sihangWarehouse', 'beachAssault', 'archipelago', 'megaTower', 'airfield', 'canalHarbor', 'damSite', 'random')
def bounded(value, low, high, default):
    return max(low, min(high, value)) if type(value) is int else default

def game_config(game, raw):
    if game == 'tank':
        return config(raw)
    raw = raw if isinstance(raw, dict) else {}
    settings = {'lives': 'classic' if raw.get('lives') == 'classic' else 'inf',
            'armor': 'classic' if raw.get('armor') == 'classic' else 'std',
            'dur': raw.get('dur') if raw.get('dur') in ('std', 'easy', 'classic') else 'std',
            'gun': 'follow' if raw.get('gun') == 'follow' else 'up',
            'stage': bounded(raw.get('stage'), 1, 9, 1),   # 各游戏关卡数不同（赤色要塞已有第三关），客户端按自己的关卡数再夹一次
            'area': bounded(raw.get('area'), 0, 7, 0),
            'hero': bounded(raw.get('hero'), 0, 3, 0),
            'seed': secrets.randbelow(1000000), 'demo': False, 'coop': True}
    if game == 'zhandi':
        return {'map': raw.get('map') if raw.get('map') in ZHANDI_MAPS else 'desert',
                'mapSeed': bounded(raw.get('mapSeed'), 0, 99999, 0),
                'diff': raw.get('diff') if raw.get('diff') in ('easy', 'normal', 'hard') else 'normal',
                'hero': bounded(raw.get('hero'), 0, 3, 0), 'demo': False, 'coop': True}
    if game == 'soudache':
        return {'map': raw.get('map') if raw.get('map') in ZHANDI_MAPS else 'desert',
                'mapSeed': bounded(raw.get('mapSeed'), 0, 99999, 0),
                'diff': raw.get('diff') if raw.get('diff') in ('easy', 'normal', 'hard', 'hell') else 'normal',
                'limit': raw.get('limit') if raw.get('limit') in (15, 20, 30, 45) else 20,
                'hero': 0, 'demo': False, 'coop': True}
    if game == 'baopo':
        return {'map': raw.get('map') if raw.get('map') in BAOPO_MAPS else 'dust2',
                'rule': 'elim' if raw.get('rule') == 'elim' else 'bomb',
                'diff': raw.get('diff') if raw.get('diff') in ('easy', 'normal', 'hard') else 'normal',
                'match': 'std' if raw.get('match') == 'std' else 'short',
                'respawn': 'instant' if raw.get('respawn') == 'instant' else 'round',
                'hero': 0, 'demo': False, 'coop': True}
    if game == 'shenghua':
        return {'map': raw.get('map') if raw.get('map') in SHENGHUA_MAPS else 'dust2',
                'diff': raw.get('diff') if raw.get('diff') in ('easy', 'normal', 'hard') else 'normal',
                'match': 'std' if raw.get('match') == 'std' else 'short',
                'hero': 0, 'demo': False, 'coop': True}
    if game == 'suliaobing':
        ch = raw.get('ch')
        return {'ch': ch if isinstance(ch, str) and re.fullmatch(r'[a-z]{2,16}', ch) else 'ditan', 'demo': False, 'coop': True}
    if game == 'xiandai':
        return {'mis': raw.get('mis') if raw.get('mis') in XIANDAI_MISSIONS else 'j1',
                'diff': raw.get('diff') if raw.get('diff') in ('easy', 'normal', 'hard') else 'normal', 'demo': False, 'coop': True}
    if game == 'zhongtudao':
        mopt = raw.get('mopt') if isinstance(raw.get('mopt'), dict) else {}
        clean = {}
        for k, v in list(mopt.items())[:16]:
            if isinstance(k, str) and isinstance(v, str) and re.fullmatch(r'[a-z0-9]{1,8}', k) and re.fullmatch(r'[a-z0-9]{1,10}', v):
                clean[k] = v
        return {'ch': raw.get('ch') if raw.get('ch') in ZHONGTUDAO_CHAPTERS else 'haizhan', 'mopt': clean, 'demo': False, 'coop': True}
    if game == 'guodao':
        # 2026-11-17 联机卡丁车（netkart）：赛场只能是卡丁车场 kart1 / kart2，其余模式还是三条国道
        mode = raw.get('mode') if raw.get('mode') in ('netrace', 'netitem', 'netkart') else 'netrace'
        routes = ('kart1', 'kart2') if mode == 'netkart' else ('g1', 'xueling', 'gebi')
        return {'route': raw.get('route') if raw.get('route') in routes else routes[0], 'mode': mode, 'demo': False, 'coop': True}
    if game == 'baozi':
        # 2026-11-22 剧情联机放到 4 人后和联机守车同为 4 人房，用 story 标记区分（客户端按它分开列表）
        return {'diff': 'normal', 'demo': False, 'coop': True, 'story': raw.get('story') is True}
    if game == 'nihong':
        return {'demo': False, 'coop': True}
    if game == 'fangkuai':
        return {'mode': raw.get('mode') if raw.get('mode') in ('creative', 'survival', 'farm') else 'survival', 'demo': False, 'coop': True}
    if game == 'juntuan':
        return {'scen': bounded(raw.get('scen'), 0, 2, 0), 'scale': raw.get('scale') if raw.get('scale') in (500, 1000, 3000, 5000) else 1000, 'demo': False, 'coop': True}
    if game == 'gudao':
        return {'mode': raw.get('mode') if raw.get('mode') in ('creative', 'survival') else 'survival', 'demo': False, 'coop': True}
    if game == 'feiyu':
        # 废狱捉迷藏 / 百变躲猫猫：ph=True 表示百变躲猫猫房间，开局要原样下发给客人（否则会被通用设置丢掉，客人落回经典躲猫猫）
        return {'ph': raw.get('ph') is True, 'demo': False, 'coop': True}
    if game == 'starship':
        # 虫潮对战：1 对 1 到 4 对 4，房间人数上限 = 两队座位数，空座位由房主那台电脑补电脑；客户端按 mode 开局。
        # mode 'zerg'：虫族联机对抗，房主当母虫、客人当人类指挥官（客人走位放 input 的 look / aim，刷兵建塔走 command）
        settings['mode'] = raw.get('mode') if raw.get('mode') in ('versus', 'zerg') else 'coop'
        if settings['mode'] == 'zerg':
            settings['diff'] = raw.get('diff') if raw.get('diff') in ('easy', 'normal', 'hard', 'nightmare') else 'normal'
        if settings['mode'] == 'versus':
            settings['rules'] = 'bank' if raw.get('rules') == 'bank' else 'conquest'
            settings['size'] = bounded(raw.get('size'), 1, 4, 1)
            settings['diff'] = raw.get('diff') if raw.get('diff') in ('easy', 'normal', 'hard') else 'normal'
    return settings

def clean_team(value):
    return value if value in ('blue', 'red') else 'auto'

# 自由文字聊天（2026-11-07 植僵试点过审后推广）：全部房间类型都开放，客户端发送前过 Toy checkInputSafety
CHAT_GAMES = tuple(GAMES)
CHAT_MAX = 30          # 单条最多 30 个字
CHAT_GAP = 2.5         # 两条之间至少隔 2.5 秒
# 兜底拦截：链接、联系方式、导流词。主判定在客户端的 Toy checkInputSafety，这里只防绕过客户端直接发的。
CHAT_BLOCK = re.compile(
    r'(https?|www\.|\.com|\.cn|\.net|\.top|\.xyz|qq|vx|v信|微信|威信|薇信|wx|加群|进群|加我|私聊|扣扣|企鹅|二维码|代练|充值|返利|兼职|刷单)'
    r'|\d[\d\s\-_.]{4,}\d',
    re.IGNORECASE)

def clean_chat(value):
    if not isinstance(value, str):
        return ''
    text = ''.join(ch for ch in value if ch.isprintable() and ch not in '<>')
    text = re.sub(r'\s+', ' ', text).strip()[:CHAT_MAX]
    if not text or CHAT_BLOCK.search(text):
        return ''
    return text

def clean_input(source):
    data = {}
    for key in ('x', 'y', 'z', 'look', 'aim', 'yaw', 'pitch'):
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-1, min(1, n)) if key in ('x', 'y', 'z') else max(-1000, min(1000, n))
    length = math.hypot(data.get('x', 0), data.get('z', 0))
    if length > 1:
        data['x'] /= length; data['z'] /= length
    for key in ('fire', 'firePressed', 'bomb', 'bombPressed', 'atk', 'jump', 'mega', 'run', 'motion', 'lane', 'autoFire', 'autoAim', 'fp', 'rise', 'lower', 'crouch', 'prone'):
        data[key] = source.get(key) is True
    seq = source.get('seq')
    if type(seq) is int and 0 < seq < 2 ** 31:
        data['seq'] = seq   # 赤色要塞加入者本机预测：房主回传处理到的输入序号
    direction = source.get('dir')
    data['dir'] = direction if type(direction) is int and -1 <= direction <= 7 else -1
    data['edges'] = [k for k in source.get('edges', []) if k in ('atk','jump','mega','dash','fireTap','bombTap','interact','grenade','heal')][:12] if isinstance(source.get('edges'), list) else []
    return data

def clean_feiyu(source):
    # 废狱 / 百变躲猫猫客人上报：经典躲猫猫用 look/aim 报坐标、crouch/run；百变躲猫猫另带 y（喷气高度）、yaw、rot（物件朝向）、locked（锁定）
    data = {}
    for key in ('look', 'aim', 'yaw', 'pitch', 'y', 'rot'):
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-1000, min(1000, n))
    for key in ('crouch', 'run', 'locked'):
        data[key] = source.get(key) is True
    return data

# 战地客人每帧上报：自己的位置朝向姿势（客人自己算走位）、载具操纵、以及开火 / 手雷 / 部署等计数器（丢包也不会漏）
ZHANDI_NUM = ('px', 'py', 'pz', 'yaw', 'pitch', 'mx', 'my', 'st', 'mv', 'aim', 'sl', 'kit', 'shot', 'nade', 'nx', 'nz', 'mine', 'gad',
              'use', 'uv', 'life', 'rd', 'rn', 'tg')
ZHANDI_BOOL = ('ads', 'run', 'og', 'fire', 'up', 'down', 'demo')

def clean_zhandi(source):
    data = {}
    for key in ZHANDI_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-100000, min(100000, n))
    for key in ZHANDI_BOOL:
        data[key] = source.get(key) is True
    return data

# 方块大陆客人上报：自己的位置朝向、动作位 an、手里的东西、外观编号、血量、收到的改动编号 ack / 事件编号 ea
FANGKUAI_NUM = ('px', 'py', 'pz', 'yaw', 'pitch', 'an', 'held', 'lk', 'sh', 'hr', 'hp', 'ack', 'ea', 'seq')

# 塑料兵大战客人上报：位置朝向、动作位 an、手里的枪 wp、命数 life
SULIAOBING_NUM = ('px', 'py', 'pz', 'yaw', 'pitch', 'an', 'wp', 'life', 'seq')

def clean_suliaobing(source):
    data = {}
    for key in SULIAOBING_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-100000, min(100000, n))
    return data

# 霓虹湾客人上报：位置朝向、开的车（编号 vid、朝向、速度、车况、炮塔）、血量、动作位 an、枪 wp、角色 ch / 衣服 of、事件编号 ea
NIHONG_NUM = ('px', 'py', 'pz', 'yaw', 'pitch', 'vid', 'vyaw', 'vx', 'vz', 'vhp', 'tu', 'hp', 'an', 'wp', 'ch', 'of', 'ea', 'seq')

def clean_nihong(source):
    data = {}
    for key in NIHONG_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-1e9, min(1e9, n))
    return data

# 现代战争客人上报：位置、姿态（yaw / pitch / roll）、炮塔转角 ty / 炮管俯仰 tp、车型 vk、速度 sp、出击次数 life、事件编号 ea、标志位 fl、阵亡 dd
# 2026-11-29 加玩家对战 pa/pt/ps/pj（真人分蓝红两队对打，座位单双数分队，房主算全部）
XIANDAI_MISSIONS = ('a1', 'a2', 'a3', 't1', 't2', 't3', 's1', 's2', 's3', 'j1', 'pa', 'pt', 'ps', 'pj')
XIANDAI_NUM = ('px', 'py', 'pz', 'yaw', 'pitch', 'roll', 'ty', 'tp', 'vk', 'sp', 'life', 'ea', 'fl', 'dd', 'seq')

# 中途岛海战：章节白名单（随游戏 chapters/index.js 的章节和模式），客人上报的数字字段
ZHONGTUDAO_CHAPTERS = ('yingwuluo', 'liufenzhong', 'yulei', 'feilong', 'yuekecheng', 'lieqian', 'huanjiao', 'dongjing', 'tiedi', 'fangkong', 'haizhan', 'kongzhan')
ZHONGTUDAO_NUM = ('t', 'k', 'si', 'px', 'py', 'pz', 'qx', 'qy', 'qz', 'qw', 'yaw', 'sp', 'dp', 'fl', 'life', 'dd', 'seq', 'ax', 'ay', 'az')  # ax ay az：客人当炮手时的瞄准方向（2026-11-20）

def clean_zhongtudao(source):
    data = {}
    for key in ZHONGTUDAO_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-1e7, min(1e7, n))
    return data

def clean_xiandai(source):
    data = {}
    for key in XIANDAI_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-1e9, min(1e9, n))
    return data

# 孢子房车联机守车客人上报：位置朝向、血量、倒地位 an、手里的枪 wp、开枪计数 f、收到的事件编号 ea
BAOZI_NUM = ('px', 'pz', 'yaw', 'hp', 'an', 'wp', 'f', 'ea', 'seq')

GUODAO_NUM = ('s', 'd', 'v', 'vid', 'y', 'fin', 'seq')

def clean_guodao(source):
    data = {}
    for key in GUODAO_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-1000000, min(1000000, n))
    return data

# 孤岛浮城客人上报：真实世界坐标 x/y/z 与朝向 yaw（通用 clean_input 会把 x/z 夹到 ±1 并归一化，不能用）、
# 状态编号 m（0 木筏 / 1 陆地 / 2 游泳）、动作编号 a（0 空 / 1 推桨 / 2 射击 / 3 投掷 / 4 锤击）、
# 标志位 f（位0 移动中、位1 划桨）、昵称 n（房主显示队友名用）、收到的结构版本 ack
GUDAO_NUM = ('x', 'y', 'z', 'yaw', 'ack')

def clean_gudao(source):
    data = {}
    for key in GUDAO_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-100000, min(100000, n))
    mode = source.get('m')
    data['m'] = mode if type(mode) is int and 0 <= mode <= 2 else 0
    anim = source.get('a')
    data['a'] = anim if type(anim) is int and 0 <= anim <= 4 else 0
    flags = source.get('f')
    data['f'] = flags if type(flags) is int and 0 <= flags <= 3 else 0
    nick = source.get('n')
    if isinstance(nick, str):
        nick = ''.join(ch for ch in nick if ch.isprintable() and ch not in '<>')[:12].strip()
        if nick:
            data['n'] = nick
    return data

def clean_baozi(source):
    data = {}
    for key in BAOZI_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-100000, min(100000, n))
    return data

def clean_fangkuai(source):
    data = {}
    for key in FANGKUAI_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-1e9, min(1e9, n))
    return data

# 搜打撤客人上报：战地字段 + 血量上限 mh、累计回血 ha、手里的枪 gw、撤离 ex / 自己判定阵亡 dd 计数
SOUDACHE_NUM = ZHANDI_NUM + ('mh', 'ha', 'gw', 'ex', 'dd')

def clean_soudache(source):
    data = {}
    for key in SOUDACHE_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-100000, min(100000, n))
    for key in ZHANDI_BOOL:
        data[key] = source.get(key) is True
    return data

# 爆破客人上报：在战地字段上加投掷物种类 nk（1 高爆 / 2 闪光 / 3 烟雾）；安包拆包走 use 计数器，买东西走 command
BAOPO_NUM = ZHANDI_NUM + ('nk',)

def clean_baopo(source):
    data = {}
    for key in BAOPO_NUM:
        n = source.get(key)
        if type(n) in (int, float) and math.isfinite(n):
            data[key] = max(-100000, min(100000, n))
    for key in ZHANDI_BOOL:
        data[key] = source.get(key) is True
    return data

rooms = {}
watchers = {}
failed_passwords = {}
# 联机好友（2026-11-11 枪火试点，客户端 coop-friends.js）：好友码 -> (peer, game, 取当前房间的函数)
# 好友码由客户端本机密钥算出（sha256 取 8 位数字），只收数字不收文字；只在连着大厅 / 房间时算在线
presence = {}
FRIEND_KEY = re.compile(r'[0-9a-f]{32}')
FRIEND_CODE = re.compile(r'\d{8}')


def friend_code(key):
    return f'{int(hashlib.sha256(key.encode()).hexdigest(), 16) % 100000000:08d}'


def friend_view(code):
    entry = presence.get(code)
    if not entry:
        return {'code': code, 'online': False}
    _, game, current = entry
    r = current()
    view = {'code': code, 'online': True, 'game': game, 'gameTitle': GAMES.get(game, {}).get('title', '')}
    if r and rooms.get(r.code) is r:
        view.update({'room': r.code, 'players': len(r.peers), 'max': r.capacity, 'started': r.started, 'canJoin': r.features, 'locked': bool(r.key)})
    return view


def password_key(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 30000)


@dataclass
class Room:
    code: str
    name: str
    capacity: int
    settings: dict
    salt: bytes
    key: bytes
    game: str = 'tank'
    peers: dict = field(default_factory=dict)
    started: bool = False
    seq: int = 0
    features: bool = False
    kicked: set = field(default_factory=set)
    spectators: dict = field(default_factory=dict)
    last_state: dict | None = None
    host_key: str = ''
    host_disconnected: bool = False
    host_grace_task: asyncio.Task | None = None

    def public(self):
        return {'game': self.game, 'gameTitle': GAMES[self.game]['title'], 'protocol': GAMES[self.game]['protocol'], 'code': self.code, 'name': self.name, 'maxPlayers': self.capacity,
                'hasPassword': bool(self.key), 'started': self.started,
                'settings': self.settings, 'canJoin': self.features,
                'spectators': len(self.spectators),
                'players': [{'slot': p.slot, 'name': p.name, 'ready': p.ready, 'hero': getattr(p, 'hero', 0), 'ai': getattr(p, 'ai', False), 'team': getattr(p, 'team', 'auto')}
                            for p in self.peers.values()]}

    async def broadcast(self, message, guests_only=False):
        targets = [p for p in list(self.peers.values()) if not guests_only or p.slot != 0]
        targets.extend(list(self.spectators.values()))
        await asyncio.gather(*(p.send(message) for p in targets), return_exceptions=True)

    def push_state(self, message):
        # 房主快照每秒十几包，每包都是完整状态：某个客人/观战者网慢时不排队等，只留最新一包，
        # 发完再补发留下的那包。原先逐包 await，慢的客人会让积压越来越长、画面落后好几秒。
        self.last_state = message
        targets = [p for p in list(self.peers.values()) if p.slot != 0]
        targets.extend(list(self.spectators.values()))
        for p in targets:
            p.latest_state = message
            task = getattr(p, 'state_task', None)
            if task is None or task.done():
                p.state_task = asyncio.create_task(drain_state(p))


async def drain_state(peer):
    while getattr(peer, 'latest_state', None) is not None:
        message, peer.latest_state = peer.latest_state, None
        try:
            await peer.send(message)
        except Exception:
            peer.latest_state = None
            return


def listing(page=1, password='all', game='tank'):
    selected = [r for r in rooms.values() if (game == 'all' or r.game == game) and (password == 'all' or bool(r.key) == (password == 'locked'))]
    total = len(selected)
    page = max(1, min(page, max(1, math.ceil(total / 20))))
    return {'type': 'rooms', 'rooms': [r.public() for r in selected[(page - 1) * 20:page * 20]],
            'page': page, 'pageSize': 20, 'total': total, 'password': password, 'maxPlayers': GAMES.get(game, {}).get('maxPlayers', MAX_PLAYERS), 'game': game,
            'counts': {k: sum(r.game == k for r in rooms.values()) for k in GAMES}}


async def publish_directory():
    await asyncio.gather(*(p.send(listing(page, password, game)) for p, page, password, game in list(watchers.values())),
                         return_exceptions=True)


MAX_SPECTATORS = 16


async def expire_host_room(r: Room):
    try:
        await asyncio.sleep(LIVE_HOST_GRACE_SEC)
        if rooms.get(r.code) is not r or not r.host_disconnected:
            return
        rooms.pop(r.code, None)
        await r.broadcast({'type': 'ended', 'message': '房主已离线，房间结束；请重新建房'})
        all_others = list(r.peers.values()) + list(r.spectators.values())
        await asyncio.gather(*(p.socket.close(code=1000) for p in all_others), return_exceptions=True)
        await publish_directory()
    except asyncio.CancelledError:
        pass


async def coop_lobby_ws(socket: WebSocket, game='tank'):
    await socket.accept()
    if game not in GAMES:
        await socket.close(code=1008)
        return
    spec = GAMES[game]
    room = None
    spectating = False
    peer = Peer(socket, -1, '')
    counts = {}
    window = time.monotonic()
    try:
        await peer.send({'type': 'hello', 'protocol': spec['protocol'], 'game': game, 'maxPlayers': spec['maxPlayers']})
        while True:
            raw = await asyncio.wait_for(socket.receive_text(), 40)
            if len(raw.encode()) > 131072:
                await socket.close(code=1009)
                break
            try:
                msg = json.loads(raw)
            except (ValueError, TypeError):
                await peer.send({'type': 'error', 'message': '消息格式不正确'})
                continue
            if not isinstance(msg, dict) or not isinstance(msg.get('type'), str):
                continue
            kind = msg['type']
            now = time.monotonic()
            if now - window >= 1:
                counts = {}; window = now
            counts[kind] = counts.get(kind, 0) + 1
            if counts[kind] > (90 if kind in ('input', 'state') else 16 if kind == 'control' else 6):
                continue
            if kind == 'ping':
                await peer.send({'type': 'pong', 'at': msg.get('at')})
            elif kind == 'friend_hello':
                key = msg.get('key')
                if isinstance(key, str) and FRIEND_KEY.fullmatch(key):
                    old = getattr(peer, 'friend_code', None)
                    if old and presence.get(old, (None,))[0] is peer:
                        presence.pop(old, None)
                    peer.friend_code = friend_code(key)
                    presence[peer.friend_code] = (peer, game, lambda: room)
                    if len(presence) > 20000:
                        presence.pop(next(iter(presence)))
                    await peer.send({'type': 'friend_me', 'code': peer.friend_code})
            elif kind == 'friend_room':
                # 局内加好友（2026-11-12 枪火玩家「局内联机模式加个加好友的」）：只回同房间里已经亮过好友码的人，房间列表里不带
                if room and not spectating:
                    await peer.send({'type': 'friend_room', 'list': [{'slot': p.slot, 'code': p.friend_code} for p in list(room.peers.values())
                                                                     if getattr(p, 'friend_code', None)]})
            elif kind == 'friend_status':
                codes = msg.get('codes')
                if isinstance(codes, list):
                    codes = [c for c in codes[:30] if isinstance(c, str) and FRIEND_CODE.fullmatch(c)]
                    await peer.send({'type': 'friend_status', 'list': [friend_view(c) for c in codes]})
            elif kind == 'friend_invite' and room and not spectating and getattr(peer, 'friend_code', None):
                to = msg.get('to')
                last = getattr(peer, 'invite_at', 0)
                if not (isinstance(to, str) and FRIEND_CODE.fullmatch(to)) or now - last < 3:
                    continue
                peer.invite_at = now
                target = presence.get(to)
                ok = bool(target) and target[0] is not peer
                if ok:
                    await target[0].send({'type': 'friend_invite', 'from': peer.friend_code, 'game': game, 'gameTitle': spec['title'], 'roomCode': room.code, 'locked': bool(room.key)})
                await peer.send({'type': 'friend_invited', 'to': to, 'ok': ok})
            elif kind == 'list':
                page = msg.get('page', 1)
                page = page if type(page) is int and page > 0 else 1
                password_filter = msg.get('passwordFilter', 'all')
                if password_filter not in ('all', 'locked', 'open'):
                    password_filter = 'all'
                watchers[id(socket)] = (peer, page, password_filter, game)
                await peer.send(listing(page, password_filter, game))
            elif kind in ('create', 'join'):
                if room:
                    await peer.send({'type': 'error', 'message': '请先退出当前房间'})
                    continue
                password = str(msg.get('password') or '')
                if len(password) > 32:
                    await peer.send({'type': 'error', 'message': '房间密码最多32个字符'})
                    continue
                # Anonymous clients (including old clients) cannot choose public text.
                anonymous = msg.get('anonymous') is not False
                requested_name = str(msg.get('name') or '').strip()[:12]
                peer.name = '' if anonymous or requested_name in ('', '玩家', '坦克手') else requested_name
                peer.identity = str(msg.get('identity') or secrets.token_hex(16))[:64]
                if kind == 'create':
                    if len(rooms) >= 128:
                        await peer.send({'type': 'error', 'message': '房间繁忙，请稍后重试'})
                        continue
                    req_code = str(msg.get('preferredCode') or '').strip()
                    req_key = str(msg.get('hostKey') or '').strip()
                    is_live_host = bool(LIVE_HOST_KEY and req_code and re.fullmatch(r'\d{6}', req_code)
                                        and hmac.compare_digest(req_key, LIVE_HOST_KEY))
                    capacity = msg.get('maxPlayers', spec['maxPlayers'])
                    capacity = capacity if type(capacity) is int and 2 <= capacity <= spec['maxPlayers'] else spec['maxPlayers']
                    salt = secrets.token_bytes(16)
                    settings = game_config(game, msg.get('config'))
                    if settings.get('mode') == 'versus':
                        capacity = 2 * settings.get('size', 1)
                    if game == 'baopo' and settings.get('rule') != 'elim':
                        capacity = min(capacity, 10)
                    reclaimed = None
                    if is_live_host:
                        existing = rooms.get(req_code)
                        if existing and existing.host_key and hmac.compare_digest(existing.host_key, req_key):
                            if existing.host_grace_task and not existing.host_grace_task.done():
                                existing.host_grace_task.cancel()
                            existing.host_grace_task = None
                            existing.host_disconnected = False
                            if existing.game == game:
                                old_host = existing.peers.pop(0, None)
                                if old_host and old_host is not peer:
                                    try:
                                        await old_host.socket.close(code=1000)
                                    except (WebSocketDisconnect, RuntimeError, asyncio.TimeoutError):
                                        pass
                                existing.settings = settings
                                existing.capacity = max(capacity, len(existing.peers) + 1)
                                existing.features = msg.get('liveJoin') is True
                                existing.started = False
                                for gp in existing.peers.values():
                                    gp.ready = True
                                reclaimed = existing
                            else:
                                rooms.pop(req_code, None)
                                await existing.broadcast({'type': 'ended', 'message': '主播已切换游戏，请按新游戏重新加入'})
                                all_old = list(existing.peers.values()) + list(existing.spectators.values())
                                await asyncio.gather(*(p.socket.close(code=1000) for p in all_old), return_exceptions=True)
                    if reclaimed is not None:
                        candidate = reclaimed
                    else:
                        if is_live_host and req_code not in rooms:
                            code = req_code
                        else:
                            code = f'{secrets.randbelow(1000000):06d}'
                            while code in rooms or code == LIVE_HOST_CODE:
                                code = f'{secrets.randbelow(1000000):06d}'
                        room_name = '' if anonymous else str(msg.get('roomName') or '').strip()[:32]
                        candidate = Room(code, room_name or '合作房间 · ' + code,
                                         capacity, settings, salt,
                                         password_key(password, salt) if password else b'', game=game,
                                         host_key=req_key if is_live_host else '')
                        rooms[code] = candidate
                        candidate.features = msg.get('liveJoin') is True
                    peer.hero = candidate.settings.get('hero', 0)
                    peer.team = clean_team((msg.get('config') or {}).get('team') if isinstance(msg.get('config'), dict) else None)
                    peer.slot = 0; peer.ready = True
                else:
                    code = str(msg.get('code') or '').strip()
                    candidate = rooms.get(code)
                    error = ('房间不存在或已结束' if not candidate or candidate.game != game else
                             '房主版本较旧，请在开局前加入或让房主更新' if candidate.started and not candidate.features else
                             '你已被房主移出本房间' if peer.identity in candidate.kicked else
                             '房间已满' if len(candidate.peers) >= candidate.capacity else None)
                    if error:
                        await peer.send({'type': 'error', 'message': error})
                        continue
                    if candidate.key:
                        attempt_id = (getattr(socket.client, 'host', ''), code)
                        failures = failed_passwords.setdefault(attempt_id, deque())
                        while failures and now - failures[0] > 60:
                            failures.popleft()
                        if len(failures) >= 5:
                            await peer.send({'type': 'error', 'message': '密码尝试过多，请一分钟后重试'})
                            continue
                        if not hmac.compare_digest(candidate.key, password_key(password, candidate.salt)):
                            failures.append(now)
                            if len(failed_passwords) > 2048:
                                failed_passwords.pop(next(iter(failed_passwords)))
                            await peer.send({'type': 'error', 'message': '房间密码不正确'})
                            continue
                        failed_passwords.pop(attempt_id, None)
                    peer.slot = next(s for s in range(candidate.capacity) if s not in candidate.peers)
                    peer.ready = candidate.started
                    peer.hero = bounded((msg.get('config') or {}).get('hero') if isinstance(msg.get('config'), dict) else 0, 0, 3, 0)
                    peer.team = clean_team((msg.get('config') or {}).get('team') if isinstance(msg.get('config'), dict) else None)
                if not peer.name:
                    peer.name = '玩家' + str(peer.slot + 1)
                room = candidate
                room.peers[peer.slot] = peer
                watchers[id(socket)] = (peer, 1, 'all', game)
                await peer.send({'type': 'joined', 'slot': peer.slot, 'room': room.public()})
                await room.broadcast({'type': 'roster', 'room': room.public()})
                if room.started:
                    start = dict(room.settings)
                    start['playerChoices'] = {str(s): getattr(p, 'hero', 0) for s, p in room.peers.items()}
                    start['playerTeams'] = {str(s): getattr(p, 'team', 'auto') for s, p in room.peers.items()}
                    start['playerSlots'] = sorted(room.peers)
                    start['playerCount'] = max(room.peers) + 1
                    await peer.send({'type': 'start', 'config': start, 'lateJoin': True})
                    await room.broadcast({'type': 'player_joined', 'slot': peer.slot, 'hero': peer.hero, 'team': peer.team, 'name': peer.name, 'message': f'{peer.name}中途加入'})
                await publish_directory()
            elif kind == 'spectate':
                if room:
                    await peer.send({'type': 'error', 'message': '请先退出当前房间'})
                    continue
                password = str(msg.get('password') or '')
                if len(password) > 32:
                    await peer.send({'type': 'error', 'message': '房间密码最多32个字符'})
                    continue
                code = str(msg.get('code') or '').strip()
                candidate = rooms.get(code)
                if not candidate or candidate.game != game:
                    await peer.send({'type': 'error', 'message': '房间不存在或已结束'})
                    continue
                if len(candidate.spectators) >= MAX_SPECTATORS:
                    await peer.send({'type': 'error', 'message': '观战席位已满，请稍后重试'})
                    continue
                if candidate.key:
                    attempt_id = (getattr(socket.client, 'host', ''), code)
                    failures = failed_passwords.setdefault(attempt_id, deque())
                    while failures and now - failures[0] > 60:
                        failures.popleft()
                    if len(failures) >= 5:
                        await peer.send({'type': 'error', 'message': '密码尝试过多，请一分钟后重试'})
                        continue
                    if not hmac.compare_digest(candidate.key, password_key(password, candidate.salt)):
                        failures.append(now)
                        if len(failed_passwords) > 2048:
                            failed_passwords.pop(next(iter(failed_passwords)))
                        await peer.send({'type': 'error', 'message': '房间密码不正确'})
                        continue
                    failed_passwords.pop(attempt_id, None)
                spectating = True
                peer.slot = -1
                peer.name = '观战'
                room = candidate
                room.spectators[id(socket)] = peer
                await peer.send({'type': 'spectating', 'slot': -1, 'room': room.public()})
                if room.started:
                    start = dict(room.settings)
                    start['playerChoices'] = {str(s): getattr(p, 'hero', 0) for s, p in room.peers.items()}
                    start['playerTeams'] = {str(s): getattr(p, 'team', 'auto') for s, p in room.peers.items()}
                    start['playerSlots'] = sorted(room.peers)
                    start['playerCount'] = max(room.peers) + 1 if room.peers else 0
                    await peer.send({'type': 'start', 'config': start, 'spectate': True})
                    if room.last_state is not None:
                        await peer.send(room.last_state)
                await publish_directory()
            elif kind == 'ready' and room and not spectating and not room.started:
                peer.ready = msg.get('ready') is True
                peer.hero = bounded(msg.get('hero'), 0, 3, 0)
                if 'team' in msg:
                    peer.team = clean_team(msg.get('team'))
                await room.broadcast({'type': 'roster', 'room': room.public()})
                await publish_directory()
            elif kind == 'pick' and room and not spectating and not room.started and (peer.slot == 0 or not peer.ready):
                # 开局前改选队伍/兵种（房主始终就绪，所以单独一条消息；客人准备后锁定）
                peer.team = clean_team(msg.get('team'))
                peer.hero = bounded(msg.get('hero'), 0, 3, getattr(peer, 'hero', 0))
                await room.broadcast({'type': 'roster', 'room': room.public()})
                await publish_directory()
            elif kind == 'start' and room and not spectating:
                # 房主一个人也能开局：空位由房主的电脑兵补，其他人开局后仍可中途加入。
                if peer.slot != 0:
                    await peer.send({'type': 'error', 'message': '由房主开始游戏'})
                elif not room.started:
                    room.started = True
                    start = dict(room.settings)
                    start['playerChoices'] = {str(s): getattr(p, 'hero', start.get('hero', 0)) for s, p in room.peers.items()}
                    start['playerTeams'] = {str(s): getattr(p, 'team', 'auto') for s, p in room.peers.items()}
                    start['playerSlots'] = sorted(room.peers)
                    start['playerCount'] = max(room.peers) + 1
                    await room.broadcast({'type': 'start', 'config': start})
                    await publish_directory()
            elif kind == 'input' and room and not spectating and room.started and peer.slot != 0:
                source = msg.get('input')
                if not isinstance(source, dict):
                    continue
                if game == 'tank':
                    direction = source.get('dir', -1); angle = source.get('look')
                    data = {'dir': direction if type(direction) is int and -1 <= direction <= 3 else -1,
                            'fire': source.get('fire') is True, 'firePressed': source.get('firePressed') is True,
                            'look': max(-1000, min(1000, angle)) if type(angle) in (int, float) and math.isfinite(angle) else None}
                elif game == 'zhandi':
                    data = clean_zhandi(source)
                elif game in ('baopo', 'shenghua'):
                    data = clean_baopo(source)
                elif game == 'soudache':
                    data = clean_soudache(source)
                elif game == 'guodao':
                    data = clean_guodao(source)
                elif game == 'baozi':
                    data = clean_baozi(source)
                elif game == 'fangkuai':
                    data = clean_fangkuai(source)
                elif game == 'suliaobing':
                    data = clean_suliaobing(source)
                elif game == 'xiandai':
                    data = clean_xiandai(source)
                elif game == 'zhongtudao':
                    data = clean_zhongtudao(source)
                elif game == 'nihong':
                    data = clean_nihong(source)
                elif game == 'gudao':
                    data = clean_gudao(source)
                elif game == 'feiyu':
                    data = clean_feiyu(source)
                else:
                    data = clean_input(source)
                data['activity'] = source.get('activity') is True
                host_peer = room.peers.get(0)
                if host_peer:
                    await host_peer.send({'type': 'input', 'slot': peer.slot, 'input': data})
            elif kind == 'control' and room and not spectating and room.started and peer.slot == 0:
                target = room.peers.get(msg.get('slot')) if type(msg.get('slot')) is int else None
                if target and getattr(target, 'ai', False) != (msg.get('ai') is True):
                    target.ai = msg.get('ai') is True
                    await room.broadcast({'type': 'control', 'slot': target.slot, 'ai': target.ai,
                                          'message': f'{target.name}：30秒未操作，电脑队友接管' if target.ai else f'{target.name}已回来，恢复真人操作'})
            elif kind == 'kick' and room and not spectating and peer.slot == 0:
                target = room.peers.get(msg.get('slot')) if type(msg.get('slot')) is int else None
                if target and target.slot != 0:
                    room.kicked.add(target.identity)
                    if len(room.kicked) > 64:
                        room.kicked.pop()
                    room.peers.pop(target.slot)
                    try:
                        await target.send({'type': 'ended', 'message': '你已被房主移出房间'})
                    except (WebSocketDisconnect, RuntimeError, asyncio.TimeoutError):
                        pass
                    await room.broadcast({'type': 'player_left', 'slot': target.slot, 'message': f'{target.name}已被房主移出房间'})
                    await room.broadcast({'type': 'roster', 'room': room.public()})
                    try:
                        await target.socket.close(code=1000)
                    except (WebSocketDisconnect, RuntimeError, asyncio.TimeoutError):
                        pass
                    await publish_directory()
            elif kind == 'state' and room and not spectating and room.started and peer.slot == 0:
                if isinstance(msg.get('state'), dict):
                    room.seq += 1
                    room.push_state({'type': 'state', 'seq': room.seq, 'state': msg['state']})
            elif kind == 'action' and room and not spectating and room.started:
                if msg.get('action') in ('pause', 'resume', 'restart', 'retry', 'tally', 'next'):
                    if msg['action'] in ('restart', 'retry', 'next') and peer.slot != 0:
                        continue
                    host_peer = room.peers.get(0)
                    if host_peer:
                        await host_peer.send({'type': 'action', 'action': msg['action'], 'slot': peer.slot})
            elif kind == 'command' and room and not spectating and room.started:
                command = msg.get('command')
                if isinstance(command, dict) and len(json.dumps(command)) <= 4096:
                    host_peer = room.peers.get(0)
                    if host_peer:
                        await host_peer.send({'type': 'command', 'slot': peer.slot, 'command': command})
            elif kind == 'quick' and room and not spectating and room.started:
                # 快捷语只允许预设编号（客户端各自持有同一份固定短语），服务端不接收自由文本。
                q = msg.get('msg')
                if type(q) is int and 0 <= q <= 15:
                    await asyncio.gather(*(p.send({'type': 'quick', 'slot': peer.slot, 'msg': q})
                                           for p in list(room.peers.values()) if p is not peer), return_exceptions=True)
            elif kind == 'chat' and room and not spectating and room.started and game in CHAT_GAMES:
                # 自由文字聊天：客户端发送前已过 Toy 的 checkInputSafety，但那一步在玩家本机，
                # 绕过客户端直接发 WS 的管不住，所以这里再兜一道：限长、限频、去控制符、拦链接和联系方式。
                text = clean_chat(msg.get('text'))
                now = time.monotonic()
                times = getattr(peer, 'chat_times', None)
                if times is None:
                    times = deque(maxlen=8)
                    peer.chat_times = times
                if not text:
                    await peer.send({'type': 'chat_rejected', 'reason': '这条消息不能发送'})
                elif times and now - times[-1] < CHAT_GAP:
                    await peer.send({'type': 'chat_rejected', 'reason': '发得太快了，稍等一下'})
                elif len(times) == times.maxlen and now - times[0] < 60:
                    await peer.send({'type': 'chat_rejected', 'reason': '一分钟内消息太多，歇一会儿'})
                else:
                    times.append(now)
                    await asyncio.gather(*(p.send({'type': 'chat', 'slot': peer.slot, 'text': text})
                                           for p in list(room.peers.values()) if p is not peer), return_exceptions=True)
            elif kind == 'leave':
                break
    except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError):
        pass
    finally:
        watchers.pop(id(socket), None)
        code = getattr(peer, 'friend_code', None)
        if code and presence.get(code, (None,))[0] is peer:
            presence.pop(code, None)
        if spectating and room:
            if rooms.get(room.code) is room:
                room.spectators.pop(id(socket), None)
                await publish_directory()
        elif room and rooms.get(room.code) is room and room.peers.get(peer.slot) is peer:
            room.peers.pop(peer.slot, None)
            if peer.slot == 0:
                if room.host_key:
                    room.host_disconnected = True
                    if room.host_grace_task and not room.host_grace_task.done():
                        room.host_grace_task.cancel()
                    room.host_grace_task = asyncio.create_task(expire_host_room(room))
                    await room.broadcast({'type': 'roster', 'room': room.public()})
                else:
                    rooms.pop(room.code, None)
                    await room.broadcast({'type': 'ended', 'message': '房主已离线，房间结束；请重新建房'})
                    all_others = list(room.peers.values()) + list(room.spectators.values())
                    await asyncio.gather(*(p.socket.close(code=1000) for p in all_others), return_exceptions=True)
            elif room.started:
                await room.broadcast({'type': 'player_left', 'slot': peer.slot, 'message': f'{peer.name}已离线，其余队友可继续'})
                await room.broadcast({'type': 'roster', 'room': room.public()})
            else:
                await room.broadcast({'type': 'roster', 'room': room.public()})
            await publish_directory()
        try:
            await socket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
