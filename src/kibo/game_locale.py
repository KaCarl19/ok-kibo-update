"""游戏 OCR、进程名与本机服务器反馈。"""
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import logging
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
import re
import unicodedata

from src.kibo import server_words
from src.kibo.servers import CN, JA, KO, MADE, NAMES as SERVERS, TW

LANGS = (CN, *MADE)

GAME_PREFIX = "AzurPromilia"
GAME_EXES = [GAME_PREFIX + suffix + ".exe" for suffix in ("", "JP", "TW", "HK", "Global", "KR", "EN", "SEA")]
JAPANESE_PAID = tuple("ショップ 課金 课金 購入 购入 チャージ ガチャ スカウト 月パス マンスリー パック 有償 有偿".split())
PAID_WORDS = tuple("商城 充值 购买 支付 礼包 月卡 通行证 抽卡 抽取 祈愿 招募 唤星 星石 钻石 代币兑换 首充 累充 储值 续费 ¥ ￥".split()) + JAPANESE_PAID
# 「元」写在前面的，数字后面紧跟着汉字就不是价钱：大地图最上边露出半截的地名认成「元1白明站」，跑图当成要付钱、停住等人（2027-01-02 实机）
PRICE = re.compile(r"[¥￥$€£₩￦]\s*\d+(?:\.\d+)?|元\s*\d+(?:\.\d+)?(?![\d.]|[^\S\n]*[\u4e00-\u9fff])|(?:NT\$|KRW)\s*\d+|\d+(?:\.\d+)?\s*(?:[円圆](?![滚腹月流毛満满熟])|元(?![素气件纪单宵旦])|USD|CNY|RMB|TWD|JPY|HKD|KRW|원(?![가-힣]))", re.I)
UNKNOWN = {"hint_unknown": "飞行和骑乘提示", "map_title": "地图标题", "teleport_panel": "传送面板", "teleport_button": "传送按钮",
           "world_map": "世界地图", "toast": "限制提示条", "wheel": "骑乘轮盘", "esc_menu": "主菜单",
           "paid_screen": "商城、充值及抽卡", "hud": "大世界界面",
           "launcher": "启动器、标题、登录及公告"}
PHRASES = {
    "冒険マップ": "冒险地图", "ワールドマップ": "世界地图", "潮汐の円環": "汐变圜影",
    "芽吹の谷": "新芽山谷", "都市国家フリス": "弗利斯城邦", "シャルル村": "夏露露村",
    "キボに乗る": "骑乘", "マウント管理（長押し）": "开启骑乘轮盘 长按", "キボとスターリンク": "星结奇波",
    "エモート": "动作表情", "キボを呼び戻す": "唤回奇波", "編成": "编队", "マウント": "坐骑",
    "乗りもの": "载具", "タップしてホイールを編集": "点击编辑轮盘", "召喚出奇波": "召出奇波",
    # 日服玩家反馈截图 2026-12-12：飞行/骑乘提示与传送按钮。Claude
    "高度アップ": "提升高度", "高度ダウン": "降低高度", "キボから降りる": "退出骑乘",
    "離陸": "起飞", "を2回押す": "双击", "ワープ": "传送",
    # 号被退出来时那个框上的字（客户端 errorCode 表，用在 kicked.py）。长句子会分成两行，只收认得准的那一截
    "ログアウト": "退出登录", "重複ログイン": "重复登录", "他のデバイスでログイン": "已在其它设备上登录",
    "クライアントの動作に異常が検出": "客户端行为检测异常", "クライアントに異常が検出": "客户端环境异常", "アカウントは利用停止": "账号已被封禁",
    "利用が停止されています": "已被封禁", "速度範囲の検出に異常": "速度范围检测异常", "クライアントの加速": "客户端加速", "クライアントの不正行為": "客户端作弊",
    "サーバーはメンテナンス中": "服务器维护中", "サーバーメンテナンス中": "服务器正在维护中", "現在ログインできません": "暂时无法登录",
    "ゲームの更新が検出されました": "检测到游戏更新", "リソースの更新が必要": "资源需要更新", "古いサーバーバージョン": "服务器版本号过时",
    "接続が切断されました": "已断开连接", "通信がタイムアウト": "心跳超时", "前回の接続を復元できません": "无法恢复上一次连接",
    "メンテナンスが完了しました": "维护更新完成",
    # 日服公开表里的写法，还没有实机对过。付费的：「契約」两个字不能单独收，任务里到处是「スターリンクの契約を結ぼう」
    "プロミリア漫遊記": "普罗米利亚游记", "今シーズンの漫遊記": "本期游记", "プレミアム漫遊記": "豪华版游记", "漫遊記レベル": "游记等级",
    "漫遊記追憶": "游记拾遗", "漫遊記復刻": "游记拾遗", "漫遊記": "游记", "新しいシーズンが開催": "本期游记开启",
    "伝書契約": "飞信订约", "契約の残り日数": "订阅剩余天数", "契約後に即時獲得": "签订后立即获得",
    "観測特典": "定向观测", "単発観測": "单次观测", "ピックアップ": "定向映照",
    "星灯り交換所": "星光商店", "星願家具": "星愿家私", "星砂の通路": "星沙通路", "キャラクタースキン": "角色装扮", "キボスキン": "奇波装扮",
    "キボの衣替え": "奇波装扮", "星臨者スキン": "星临者装扮", "星臨者の衣装変更": "主角时装", "今週残り": "本周限购", "今月残り": "本月限购",
    # 骑乘、传送。「できません」不能一概当成「无法」，只收跑图会碰到的整句
    "キボを召喚": "召出奇波", "ジャンプ": "跳跃", "2回押す": "双击", "騎乗できません": "无法骑乘", "マウントに騎乗できません": "无法使用坐骑",
    "マウントを使用できません": "无法使用坐骑", "この騎乗キボは水場では活動できません": "此坐骑无法在水域活动", "騎乗はクールタイム中": "骑乘冷却中",
    "マウントを装備していません": "尚未装备坐骑", "マウントホイール": "坐骑轮盘", "飛行キボから降りてください": "请先离开飞行坐骑", "飛行できません": "无法飞行",
    "満腹度": "饱腹值", "ワープできません": "无法传送", "ワープポイント": "传送点", "未解放": "未解锁", "マップを開けません": "无法打开地图",
    "農園に入れません": "无法进入家园", "編成を調整できません": "不可调整编队", "難易度を切り替えできません": "无法切换地图难度",
    "活躍度の切り替えはまだクールタイム中": "活跃度等级还在冷却", "活躍度レベルが不足": "活跃度等级不够",
    # 断线
    "接続が切れました": "当前连接失效", "再接続に失敗": "重连失败", "再接続失敗": "重连失败", "再接続": "重新连接", "ネットワーク接続に失敗": "网络连接失败",
    "サーバーに接続できません": "无法连接服务器", "ネットワーク状態が不安定": "网络状态不佳", "ネットワークタイムアウト": "网络超时",
    "ログイン画面に戻ります": "返回登录",
    "空白部分をタップして閉じる": "点击空白处关闭", "空白部分をタップ": "点击空白处关闭", "任意の場所をタップして閉じる": "点击任意位置关闭",
    # 世界等级七档
    "原点の星溯": "初之星溯", "智慧の星泉": "启之星泉", "躍動の星湧": "跃之星涌", "瑩明の星洄": "莹之星洄", "霊妙の星流": "灵之星流",
    "幽玄の星洋": "幽之星洋", "恒久の星淵": "恒之星渊",
}
# 整块字就是它才换，而且已经认定是日服：国服也有叫「混乱」的状态
WHOLE_JA = {"沈黙": "沉寂", "平穏": "平静", "活発": "活跃", "異変": "异动", "混乱": "紊乱", "狂騒": "狂躁"}


# 国服一个字都不会这么写的，还没认出是哪个服、又已经转成简体的时候也照样换
TW_PHRASES = ("召喚出奇波", "漫遊記追憶", "漫遊記復刻", "漫遊記", "伝書契約", "観測特典", "単発観測", "星願家具")


def game_exe(name):
    match = re.fullmatch(GAME_PREFIX + r"(?:[ _-]?([a-z]{2,6})[0-9]{0,2})?\.exe", name, re.I)
    excluded = {"setup", "update", "patch", "launch", "helper", "config", "repair", "crash", "report",
                "uninst", "demo", "editor", "test"}
    return bool(match and (match[1] or "").lower() not in excluded)


@lru_cache(maxsize=1)
def _cc():
    try:
        from opencc import OpenCC
        return OpenCC("jp2t"), OpenCC("t2s")
    except ImportError:
        logging.getLogger(__name__).warning("缺少 OpenCC，保留游戏文字原样")
        return None


# 国服画面上 OCR 偶尔把「力 口 工 夕 二 八 卜」读成形近的片假名；这些字不算日文证据。Claude
KANA_LOOKALIKE = set("カロエタニハトヘへミノーﾞﾟ")


def _kana(text):
    """有没有一个不会和汉字认混的假名：「銀の宝箱」只有一个。"""
    return any(c not in KANA_LOOKALIKE for c in re.findall(r"[ぁ-ヺｦ-ﾟ]", text))


VOTES_MIN = 3        # 繁中/日文至少累计这么多框
VOTES_SHARE = .2     # 且占全部有文字框的两成以上，国服偶发误读不会被判成外服
HOME_AGAIN = 8       # 认成外服以后，又看到这么多块不一样的、只有国服才这么写的字，外服的又不到两成：刚才认错了，改回国服


@lru_cache(maxsize=2048)
def detect(text):
    if sum(c not in KANA_LOOKALIKE for c in re.findall(r"[ぁ-ヺｦ-ﾟ]", text)) >= 2:
        return "ja"
    if re.search(r"[㐀-鿿]", text):
        converters = _cc()
        if converters is None:
            return None  # GPT：缺少转换器时无法核实简繁，写操作应保持只读。
        return "zh-TW" if converters[1].convert(text) != text else "zh-CN"
    return None


def _convert(text):
    jp, tw = _cc()
    return tw.convert(jp.convert(text))


@lru_cache(maxsize=4096)
def _new_form(char):
    """日文自己的写法（観、続、売），繁中服不这么写。后面这几个繁中服也用。"""
    return char not in "予秘才台群床痺峰疏痴欠岳" and _cc()[1].convert(char) == char != _cc()[0].convert(char)


@lru_cache(maxsize=4096)
def _only_japanese(char):
    """日文这么写、简体不这么写的字（観、伝、済）。「国」「会」「体」两边都这么写，不算。"""
    return _new_form(char) and _convert(char) != char


def _simplify(text, lang):
    """转成简体。是繁体的不先走日文那一步：它把「連」改成「聯」、「予」改成「豫」，「重新連接」就成了「重新联接」。日服画面上本来就是简体的也不走；
    里面还有日文写法的（「観测」）、有假名的，是日文自己的词读岔了几个字，照旧走：不走的话抽卡、月卡、付款都认不出来。"""
    plain = detect(text) != JA if lang == TW else (lang == JA and detect(text) == CN and _written_here(text) and not _kana(text) and not any(map(_only_japanese, text))
                                                  or lang is None and detect(text) == TW and not any(map(_new_form, text)))
    return _cc()[1].convert(text).replace("痺", "痹") if plain else _convert(text)


def _fold(text):
    return unicodedata.normalize("NFKC", text).translate(str.maketrans("ポプパピペ", "ボブバビベ"))


# 日文小字、长音、浊点常被读成形近的字。前两种在真的日服画面裁图上见过：「ショッフ」「デイリ一」
_LOOSE = {"ー": "[ー一—―-]", "ッ": "[ッツ]", "ャ": "[ャヤ]", "ュ": "[ュユ]", "ョ": "[ョヨ]", "ブ": "[ブフ]", "ボ": "[ボホ]", "バ": "[バハ]"}
# 付费词读错一点也要认得。「パック」不收：和「フィードバック」里的「バック」分不开
_PAID_KANA = tuple((re.compile("".join(_LOOSE.get(c, re.escape(c)) for c in _fold(word))), word)
                   for word in ("ショップ", "ガチャ", "チャージ", "マンスリー", "月パス"))


def _mend(text):
    """把读错的日文付费词改回原样。"""
    folded = _fold(text)
    if len(folded) == len(text):
        for pattern, word in _PAID_KANA:
            for match in pattern.finditer(folded):
                text = text[:match.start()] + word + text[match.end():]
    return text


@lru_cache(maxsize=1)
def _patterns():
    entries = []
    for source, target in sorted(PHRASES.items(), key=lambda item: -len(item[0])):
        key = _fold(_convert(source)).replace("(", "").replace(")", "")
        sep = r"[\s()（）]*"
        letters = [_LOOSE.get(c, re.escape(c)) for c in key]
        exact = sep.join(letters)
        # GPT：只允许较长片语在整框内错一个字，避免短菜单名误触发。
        fuzzy = None
        if len(key) >= 5 and detect(source) == "ja" and source != "キボスキン":     # 错一个字就是「キボスキル」（奇波技能）
            fuzzy = re.compile("|".join(sep.join(letters[:i] + ["."] + letters[i+1:]) for i in range(len(key))))
        entries.append((re.compile(exact + (r"\s*[)）]?" if "）" in source else "")), fuzzy, target))
    return entries


@lru_cache(maxsize=1)
def _simplified_phrases():
    # 只取国服不会出现的写法；日服纯汉字词（如「編成」）转简体后是国服也会出现的「编成」，不能换。
    return tuple((_convert(k), PHRASES[k]) for k in TW_PHRASES)


@lru_cache(maxsize=1)
def _whole_ja():
    return {_convert(k): v for k, v in WHOLE_JA.items()}


def _draws(text):
    """日服抽卡按钮写「1回観測」，换成「观测1次」，付费护栏认的是这个次序。"""
    return re.sub(r"(\d{1,3})\s*回\s*观测", r"观测\1次", text) if "回" in text else text


@lru_cache(maxsize=2048)
def canonical(text, lang=None):
    """画面上的一块字换成国服的叫法。外服的给原来的字（raw_name），国服和还没认出来的照旧。"""
    if not text or not _cc():
        return text
    # 半角假名和浊音符可能合并成一个字符，先统一长度再按匹配位置替换。
    text = re.sub(r"[ｦ-ﾟ]+", lambda m: unicodedata.normalize("NFKC", m[0]), text)
    if lang not in SERVERS or not _tables(lang):
        return _by_phrase(text, lang)[0]
    found = server_words.look(text, lang)
    one = found.words[0] if len(found.words) == 1 else ""
    if one and found.how == "must":
        return one
    if one and detect(text) == CN and server_words.fold(one, TW) == server_words.fold(text, TW):          # 画面上本来就是国服的写法：再走一遍日文转换会改坏，「赐予」成「赐豫」
        return text
    old, hits = _by_phrase(text, lang)
    if one and server_words.fold(one, TW) == server_words.fold(old, TW):       # 只差标点的，用画面上的
        return old
    # PHRASES 里的说法是软件专门认的（「无法使用坐骑」），国服这一句可能写成「不可以骑坐骑」：照它换出来的词，国服那句里都有，才用国服那句
    if one and found.how != "part" and all(hit in one for hit in hits) and all(asks(one) or not asks(old) for asks in (_paid, _no_ride)):
        return one
    if len(found.words) > 1:                                # 分不清的不替人选，只有一样：里面有花钱的，当它是花钱的
        return next(filter(_paid, found.words), old)
    return server_words.swap(old, lang, _convert if lang == JA else str)


def _no_ride(text):
    """上不了坐骑的提示，跑图是找「无法」两个字的。"""
    return "无法" in text and ("坐骑" in text or "骑乘" in text)


def _paid(text):
    """换字不能把花钱的字换没了。这里只看字，不管在画面上哪里。"""
    from src.kibo.ai_control import paid_screen
    return bool(paid_screen([SimpleNamespace(name=text)]))


@lru_cache(maxsize=3)
def _tables(lang):
    return server_words.ready(lang)


def _by_phrase(text, lang):
    """照上面那张小表换，再转简体：(换好的, 换进去的那几个词)。"""
    # 投票认语言要严（防国服误判），但单个框只要带假名就按日文对照转换：「芽吹の谷」「エモート」本身假名少。Claude
    if not re.search(r"[ぁ-ヺｦ-ﾟ]", text) and detect(text) not in (JA, TW) and lang not in (JA, TW):
        # 框架按软件语言先转过简体时，「召喚出奇波」已变成「召唤出奇波」，国服不会出现这种写法，照样换成国服用词。
        for source, target in _simplified_phrases():
            text = text.replace(source, target)
        return _draws(text), ()
    result = _draws(_simplify(_mend(text), lang))
    if lang == "ja" and (whole := _whole_ja().get("".join(result.split()))):
        return whole, (whole,)
    hits = []
    result = re.sub(r"离\s*陆\s*(?:できません|できない|不可)", "无法起飞", result)
    result = re.sub(r"(?:無法|无法|不能|不可)\s*起\s*飞", "无法起飞", result)
    if "円" in text:
        result = re.sub(r"(\d\s*)圆", r"\1円", result)
    for exact, fuzzy, target in _patterns():
        folded = _fold(result)
        if fuzzy and fuzzy.fullmatch(folded):
            return target, (target,)
        if len(folded) == len(result):
            for match in reversed(list(exact.finditer(folded))):
                result = result[:match.start()] + target + result[match.end():]
                hits.append(target)
    return result, hits


@lru_cache(maxsize=4096)
def _only_simplified(char):
    """国服这么写、繁体不这么写的字，去掉日文新字体（「国」「体」「会」）。剩下的日文也不是全不用：「机」「里」「后」，见 _japanese_too。"""
    return _simple2trad().convert(char) != char and _cc()[0].convert(char) == char


def _japanese_too(char):
    """日文也常用的字（日文字符集第一水准）。连着的汉字里只有它们像简体的，不能说明是国服：「猪突猛進絶対禁止」。"""
    try:
        return char.encode("shift_jis")[0] < 0x98
    except UnicodeEncodeError:
        return False


@lru_cache(maxsize=1)
def _simple2trad():
    from opencc import OpenCC
    return OpenCC("s2t")


@lru_cache(maxsize=1)
def _mainland_words():
    """国服界面上的词，取自场景表，只留带简体字的：「取消」「使用」日文也这么写。付费的词、「公告」「背包」日文不这么写，也算。
    「公告」「背包」「商城」繁中服写得一模一样：繁中服头一眼只读到这几个字，会先当成国服，够三块繁体字才改过来（docs/spec/scenes.md）。"""
    from src.kibo.channel import scenes

    def flat(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, (tuple, list, frozenset)):
            for one in value:
                yield from flat(one)
        elif isinstance(value, dict):
            yield from flat(tuple(value.values()))
    tables = [value for name, value in vars(scenes).items() if name.isupper() and name != "SCENES"]
    marks = [(mark.title, mark.every, mark.words) for scene in scenes.SCENES.values() for mark in scene.marks]
    words = {"".join(word.split()) for word in flat([tables, marks])} | {"启动", "网络", "服务器", "冒险", "关闭", "跳过"}
    own = {"公告", "背包", *PAID_WORDS} - set(JAPANESE_PAID)
    return tuple(sorted(word for word in words | own if len(word) >= 2 and re.fullmatch("[㐀-鿿]+", word)
                        and (word in own or any(map(_only_simplified, word)))))


@lru_cache(maxsize=2048)
def mainland(text):
    """这块字能不能说明是国服：有国服界面上的词，或者连着五个以上的汉字，里面有简体字。
    零散一两个字不算：识字引擎不认识谚文，会把韩服的词读成「卫合」「只丘」，英文画面上的图案也会读出「口」。"""
    text = "".join(text.split())
    return any(word in text for word in _mainland_words()) or any(
        _only_simplified(char) and not _japanese_too(char) for run in re.findall("[㐀-鿿]{5,}", text) for char in run)


@lru_cache(maxsize=4096)
def _written_here(text):
    """只有国服才这么写的一块字：里面有简体字，不是日文也常用的那种。「公告」「背包」哪个服都一样，不算。"""
    return any(_only_simplified(char) and not _japanese_too(char) for char in text)


def observe(task, names):
    """记一眼画面上的字，认是哪个服。光数票数出来的写进 task._screen_lang；按哪个服读字写进 task._game_lang：
    游戏文件像韩服的 → 他自己选的 → 文件确凿说是外服的（task._server_proof）→ 数票数出来的。都没有就不写：是「还没认出来」，不是国服也不是外服。
    文件说是国服的不提前当国服，照旧等画面认出来。约定见 docs/spec/servers.md。"""
    from src.kibo import game_version
    if "_server_votes" not in task.__dict__:                        # 新的一趟，从头数
        task._server_votes, task._screen_lang = {}, None
    _vote(task, task._server_votes, names)
    proof = task.__dict__.get("_server_proof")
    lang = KO if proof and proof.lang == KO else game_version.chosen() or (proof.lang if proof and proof.sure and proof.lang in MADE else None) or task._screen_lang
    if lang:
        task._game_lang = lang


def _vote(task, seen, names):
    """seen：字 → 哪个服。一样的字只算一票：名字里带繁体字的人，一直挂在画面上，看三眼就凑够三票，国服被认成繁中服（玩家 2026-12-25）"""
    new = {"".join(name.split()): lang for name in names if (lang := detect(name)) and len(seen) < 4000}
    if not new:
        return
    seen.update(new)
    proof = task.__dict__.get("_server_proof")
    if proof and proof.lang in MADE and proof.sure and proof.lang == task._screen_lang:      # 画面认出来的和确凿的游戏文件一样了，就不再改：打久了，人名、认错的字越攒越多，会数成国服
        return
    counts = Counter(seen.values())
    # 有假名就是日服：日文汉字里「報酬」「強化」也算繁体票，常比假名还多
    if foreign := [lang for lang in (JA, TW) if counts[lang] >= VOTES_MIN and counts[lang] >= VOTES_SHARE * len(seen)]:
        task._screen_lang = foreign[0]
    elif (counts[CN] >= counts[JA] + counts[TW] and any(detect(name) == CN and mainland(name) for name in names)
          and (task._screen_lang not in MADE or sum(lang == CN and _written_here(name) for name, lang in seen.items()) >= HOME_AGAIN)):
        task._screen_lang = CN


def written(task):
    """这一趟画面上是什么文字，数票数出来的：没数出来是 ()，外服的翻译补丁只翻了一半的是两种 (JA, CN)。
    怎么读字不用问它：外文先查、查不到再当简体（server_words.look）。给他看的话、日志才问。
    外服的要有几块国服才这么写的字才说是简体：「公告」「背包」繁中服也这么写，头一眼只读到这几个字的，还说不准。
    确凿的日服，汉字的词（「報酬」「強化」）都算繁体票，头一眼常比假名多：像繁体的就是日文。"""
    seen, screen, proof = (task.__dict__.get(name) for name in ("_server_votes", "_screen_lang", "_server_proof"))
    plain = sum(lang == CN and _written_here(name) and mainland(name) for name, lang in (seen or {}).items())
    if screen == TW and proof is not None and proof.sure and proof.lang == JA:
        screen = JA
    if screen in MADE:
        return (screen, CN) if plain >= VOTES_MIN and plain >= VOTES_SHARE * len(seen) else (screen,)
    abroad = task.__dict__.get("_game_lang") in MADE or proof is not None and proof.sure and proof.lang in MADE
    return (screen,) if screen and (plain >= VOTES_MIN or not abroad) else ()


def observe_boxes(task, boxes):
    """认过的字已经换成国服用词了：拿原来的字认，不然日服的画面换得越全，越像国服。"""
    observe(task, [raw if isinstance(raw := getattr(b, "raw_name", None), str) else b.name for b in boxes])


class LocaleOCR:
    def fix_texts(self, detected_boxes):
        for box in detected_boxes:
            box.raw_name = box.name
        observe(self, [b.name for b in detected_boxes])
        result = super().fix_texts(detected_boxes)
        lang, proof = getattr(self, "_game_lang", None), self.__dict__.get("_server_proof")
        file = proof.lang if proof and proof.sure and proof.lang in MADE and proof.lang != lang else ""
        for box in detected_boxes:                                  # 外服的拿原来的字转：电脑是繁体的，框架先走过一遍日文转换，字已经改坏了
            seen = detect(box.raw_name)
            own = file and (seen in SERVERS and lang == CN or seen == file == self.__dict__.get("_screen_lang") or file in (seen, JA) and _kana(box.raw_name))          # 他强制按别的服读，画面上真是文件那个服的文字的，那几块照文件读
            one = file if own else lang
            abroad = one in SERVERS or one is None and seen in SERVERS
            box.name = canonical(box.raw_name.strip() if abroad else box.name, one)
        return result


class FeedbackShots:
    _lock = Lock()

    def __init__(self, root, lang):
        self.folder = Path(root) / lang
        self.saved = 0
        self.lang = lang

    def save(self, kind, frame):
        import cv2
        if self.lang not in SERVERS or not re.fullmatch(r"[a-z_]+", kind) or frame is None:
            return False
        with self._lock:
            return self._write(kind, frame, cv2)

    def _write(self, kind, frame, cv2):
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            files = list(self.folder.glob("*.jpg"))
            same = [p for p in files if p.name.startswith(kind + "_")]
            now = datetime.now(timezone(timedelta(hours=8)))
            total = sum(1 for lang in SERVERS for _ in (self.folder.parent / lang).glob("*.jpg"))
            if total >= 40 or len(same) >= 3 or any(now.timestamp()-p.stat().st_mtime < 20 for p in same):
                return False
            image = frame.copy()
            h, w = image.shape[:2]
            # GPT：遮挡边缘外扩到 JPEG 色度块，避免压缩后 UID 区域渗色。
            top = max(0, (int(h * .955) - 2) // 16 * 16)
            right = (int(w * .30) + 18) // 16 * 16
            image[top:, :right] = 0
            ok, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
            if ok:
                path = self.folder / f"{kind}_{now:%Y%m%d_%H%M%S}.jpg"
                with path.open("xb") as output:
                    output.write(data)
                self.saved += 1
                return True
        except (OSError, cv2.error):
            logging.getLogger(__name__).warning("服务器反馈截图保存失败")
        return False
