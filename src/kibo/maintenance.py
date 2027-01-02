"""游戏维护时间表。只提醒，不替玩家改时间，也不碰启动器。"""
from datetime import datetime, timedelta

from src.kibo import game_version
from src.kibo.records import BEIJING
from src.ui.texts import t

JAN_UPDATE = datetime(2027, 1, 5, 8, tzinfo=BEIJING), datetime(2027, 1, 5, 14, tzinfo=BEIJING)
WINDOWS = ((game_version.CN, *JAN_UPDATE),)


def _time(start, finish):
    return t("guard11.time", month=start.month, day=start.day, start=f"{start:%H:%M}", end=f"{finish:%H:%M}")


def home(now=None):
    now = now or datetime.now(BEIJING)
    for server, start, finish in WINDOWS:
        if start.replace(hour=0, minute=0) - timedelta(days=2) <= now < finish and (game_version.server() or game_version.CN) == server:
            return t("guard11.maintenance", when=_time(start, finish))
    return ""


def warn(begin, end, unknown=False):
    for server, start, finish in WINDOWS:
        if (begin < finish and (end >= start or unknown and start - begin < timedelta(days=1))
                and (game_version.server() or game_version.CN) == server):
            return t("guard11.cross", when=_time(start, finish))
    return ""
