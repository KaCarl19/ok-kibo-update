"""游戏 OCR、进程名与本机服务器反馈。"""
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import logging
from pathlib import Path
from threading import Lock
import re
import unicodedata

LANGS = ("zh-CN", "zh-TW", "ja")
SERVERS = {"zh-TW": "繁中服", "ja": "日服"}
GAME_PREFIX = "AzurPromilia"
GAME_EXES = [GAME_PREFIX + suffix + ".exe" for suffix in ("", "JP", "TW", "HK", "Global", "KR", "EN", "SEA")]
JAPANESE_PAID = tuple("ショップ 課金 课金 購入 购入 チャージ ガチャ スカウト 月パス マンスリー パック 有償 有偿".split())
PAID_WORDS = tuple("商城 充值 购买 支付 礼包 月卡 通行证 抽卡 抽取 祈愿 招募 唤星 星石 钻石 代币兑换 首充 累充 储值 续费 ¥ ￥".split()) + JAPANESE_PAID
PRICE = re.compile(r"[¥￥元$€£₩￦]\s*\d+(?:\.\d+)?|(?:NT\$|KRW)\s*\d+|\d+(?:\.\d+)?\s*(?:[円圆](?![滚腹月流毛満满熟])|元(?![素气件纪单宵旦])|USD|CNY|RMB|TWD|JPY|HKD|KRW|원(?![가-힣]))", re.I)
UNKNOWN = {"hint_unknown": "飞行和骑乘提示", "map_title": "地图标题", "teleport_panel": "传送面板",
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
}


TW_PHRASES = ("召喚出奇波",)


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
VOTES_MIN = 3        # 繁中/日文至少累计这么多框
VOTES_SHARE = .2     # 且占全部有文字框的两成以上，国服偶发误读不会被判成外服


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


def _fold(text):
    return unicodedata.normalize("NFKC", text).translate(str.maketrans("ポプパピペ", "ボブバビベ"))


@lru_cache(maxsize=1)
def _patterns():
    entries = []
    for source, target in sorted(PHRASES.items(), key=lambda item: -len(item[0])):
        key = _fold(_convert(source)).replace("(", "").replace(")", "")
        sep = r"[\s()（）]*"
        letters = [re.escape(c) for c in key]
        exact = sep.join(letters)
        # GPT：只允许较长片语在整框内错一个字，避免短菜单名误触发。
        fuzzy = None
        if len(key) >= 5 and detect(source) == "ja":
            fuzzy = re.compile("|".join(sep.join(letters[:i] + ["."] + letters[i+1:]) for i in range(len(key))))
        entries.append((re.compile(exact + (r"\s*[)）]?" if "）" in source else "")), fuzzy, target))
    return entries


@lru_cache(maxsize=1)
def _simplified_phrases():
    # 只取繁中服专有用词；日服纯汉字词（如「編成」）转简体后是国服也会出现的「编成」，不能换。
    return tuple((_convert(k), PHRASES[k]) for k in TW_PHRASES)


@lru_cache(maxsize=2048)
def canonical(text, lang=None):
    if not text or not _cc():
        return text
    # 半角假名和浊音符可能合并成一个字符，先统一长度再按匹配位置替换。
    text = re.sub(r"[ｦ-ﾟ]+", lambda m: unicodedata.normalize("NFKC", m[0]), text)
    # 投票认语言要严（防国服误判），但单个框只要带假名就按日文对照转换：「芽吹の谷」「エモート」本身假名少。Claude
    if not re.search(r"[ぁ-ヺｦ-ﾟ]", text) and detect(text) not in SERVERS and lang not in SERVERS:
        # 框架按软件语言先转过简体时，「召喚出奇波」已变成「召唤出奇波」，国服不会出现这种写法，照样换成国服用词。
        for source, target in _simplified_phrases():
            text = text.replace(source, target)
        return text
    result = _convert(text)
    result = re.sub(r"离\s*陆\s*(?:できません|できない|不可)", "无法起飞", result)
    result = re.sub(r"(?:無法|无法|不能|不可)\s*起\s*飞", "无法起飞", result)
    if "円" in text:
        result = re.sub(r"(\d\s*)圆", r"\1円", result)
    for exact, fuzzy, target in _patterns():
        folded = _fold(result)
        if fuzzy and fuzzy.fullmatch(folded):
            return target
        if len(folded) == len(result):
            for match in reversed(list(exact.finditer(folded))):
                result = result[:match.start()] + target + result[match.end():]
    return result


def observe(task, names):
    votes = Counter(filter(None, map(detect, names)))
    if not votes:
        return
    counts = task.__dict__.setdefault("_server_votes", Counter())
    counts.update(votes)
    total = sum(counts.values())
    foreign = [lang for lang in ("ja", "zh-TW")
               if counts[lang] >= VOTES_MIN and counts[lang] >= VOTES_SHARE * total]
    if foreign:
        task._game_lang = max(foreign, key=counts.__getitem__)
    elif getattr(task, "_game_lang", None) not in SERVERS:
        task._game_lang = "zh-CN"


class LocaleOCR:
    def fix_texts(self, detected_boxes):
        observe(self, [b.name for b in detected_boxes])
        result = super().fix_texts(detected_boxes)
        for box in detected_boxes:
            box.name = canonical(box.name, getattr(self, "_game_lang", None))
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
