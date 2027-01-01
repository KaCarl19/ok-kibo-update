"""现在是哪个游戏号，每个号的记录分开存。约定见 docs/spec/accounts.md。

别的模块照旧读写 user_data 里原来的位置：那里放的永远是现在这个号的。换了号就整批改名，挪进 accounts/<编号>/，再把新号的挪回来。
手动收起来的那种文件夹（accounts/old_20261222）是唯一一份备份，只读：只从里面拷，绝不改名、覆盖、清理。
左下角写着的那串数字是隐私：原样的只在内存里，存下来的是加了盐的散列，不进日志、记录和提示。
只读画面，只挪本机的文件，不发键鼠输入。
"""
from __future__ import annotations

from contextlib import suppress
from datetime import datetime
import hashlib
from inspect import ismethod
from itertools import islice
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
from threading import Lock, RLock
import time
from weakref import WeakMethod

from apmap.bsm.fsutil import replace as replace_file
from src.kibo.records import BEIJING, RecordBook, game_day

USER = Path(__file__).resolve().parents[2] / "user_data"
# user_data 里跟着号走的，另外还有 *_read/。截图（kibo_screenshots、catches）不挪：名字各不相同，只有各自的记录会指到它
MINE = frozenset(("kibo_marks.json", "kibo_records.jsonl", "kibo_verified.jsonl", "eggs.json", "outfit.json", "chests.json", "world_chests.json", "world_chests.json.bak", "map_sweep.json",
                  "battle_roster.json", "hunt_state.json", "farm_tally.json", "capture_log.jsonl", "swept", "petbox", "growth", "home", "fights", "captures"))
TIME, SHOWN = "%Y-%m-%d %H:%M:%S", 8       # 每趟的记录里只写编号的前几位
COST = 2 ** 14                             # 算一次编号约 50 毫秒。号码只有十来位数字，算得快就能一个个试出来
KNOWN, NEW = 2, 4                          # 连着几眼都是同一个号才算：见过的、没见过的
AGAIN_LOOKS = 120                          # 半路重新登进去过的，最多再认这么多眼
AWAY_S, GIVE_UP_S = 10, 60                 # 这么久没看到人在大世界，可能换过号（退出去再登一个，最快也要二十来秒），重新认；在大世界里这么久都认不出，就当没换
MEET_S, FIRST_S = 8., 3.                   # 开跑之前最多等这么久；从没认出过号的，等短一点
TRIES = 10                                 # 有文件被占着，试这么多回还不行就说一声
UID = re.compile(r"[Uu][Ii1lL|][DdOo0][:：.]?(\d{6,15})$")
logger = logging.getLogger(__name__)


class Stuck(RuntimeError):
    """没换成，记录一样都没动，或者断在中间、下次接着换。那句话直接给用户看。"""


class Taken(Stuck):
    """要放的地方已经有同名的东西。"""


class Busy(Stuck):
    """有文件正被占着，过一会儿再试。"""


def _now():
    return datetime.now(BEIJING)


def belongs(name: str) -> bool:
    """user_data 里这一样是不是跟着号走的。"""
    return name in MINE or name.endswith("_read")


def read(frame, ocr) -> str:
    """左下角写着的号，没看清是空的。ocr 是框架认字的那个函数。大世界、菜单、仓库里都写着，加载、标题、登录画面没有。

    框正好圈住那一行，按画面高度量，所有分辨率都缩放成 1080 那么大再认：107 张截图里认出 99 张，没有一张认错；框得更大反而认不出。"""
    import cv2
    if frame is None or not frame.size:
        return ""
    high = frame.shape[0]
    part = frame[round(.966 * high):, round(.08 * high):round(.338 * high)]
    if high != 1080:
        part = cv2.resize(part, None, fx=1080 / high, fy=1080 / high, interpolation=cv2.INTER_AREA if high > 1080 else cv2.INTER_CUBIC)
    rows = ocr(part, cls=False)[0] or ()
    match = UID.search("".join(text for _, (text, _) in sorted(rows, key=lambda row: row[0][0][0])).replace(" ", ""))
    return match[1] if match else ""


def of_run(folder) -> str:
    """一趟的记录开头写的是哪个号。那时软件还不认得号，就是空的。"""
    try:
        with (Path(folder) / "log.jsonl").open("rb") as stream:
            for line in islice(stream, 40):
                if b'"account"' in line:
                    return str(json.loads(line).get("account") or "")
    except (OSError, ValueError):
        pass
    return ""


def _rename(source, target):
    """改名，不拷贝。Windows 上目标已经有了会报错，不会盖掉。"""
    try:
        os.rename(source, target)
    except OSError as error:
        raise Busy(f"「{Path(source).name}」正被别的程序占着") from error


def _copy(source, target):
    """只拷内容和时间。备份可能标成了只读，拷出来的要能写。"""
    shutil.copyfile(source, target)
    seen = os.stat(source)
    os.utime(target, ns=(seen.st_atime_ns, seen.st_mtime_ns))


def _write(path, text):
    """先在旁边写好、落到盘上再换过去，断电也只会是旧的或者新的。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(path.name + ".tmp")
    with fresh.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    replace_file(fresh, path)


_books, _books_lock = {}, Lock()


def at(root=USER) -> Accounts:
    """一个 user_data 只有一份，哪里问都是它。"""
    path = os.path.realpath(root)
    with _books_lock:
        key = os.path.normcase(path)
        if key not in _books:
            _books[key] = Accounts(path)
        return _books[key]


class Accounts:
    """见过的号，和谁的东西收在哪。known 按先后排，每个是 {id, name, first}；手动收起来的还有 until（最后一次存东西的时候）和 loose（还不知道是谁）。"""

    def __init__(self, root):
        self.root = Path(root)
        self.home = self.root / "accounts"
        self.lock = RLock()
        self._index, self._moving = self.home / "index.json", self.home / "moving.json"
        self._joined, self._ids, self._misread = [], {}, set()
        self.data, self.version, self._others = None, 0, (None, [])      # version：名单变一次加一，别处靠它知道换了号
        self._load()

    def _load(self):
        """名单。没有就是头一次；坏了的留在旁边，重新认；一时读不了的先算没读到，不能当成没有：盐一换，编号就全变了。"""
        try:
            data = json.loads(self._index.read_text(encoding="utf-8"))
            if not (isinstance(data["salt"], str) and isinstance(data["now"], str) and all(isinstance(one["id"], str) for one in data["known"])):
                raise ValueError("格式不对")
            self.data = data
        except FileNotFoundError:
            self.data = dict(salt="", now="", known=[])
        except OSError:
            logger.warning("见过的游戏号一时读不出来，稍后再读")
        except (ValueError, KeyError, TypeError):
            logger.warning("见过的游戏号那份名单坏了，留在旁边，重新认")
            self.data = dict(salt="", now="", known=[])
            with suppress(OSError):
                os.replace(self._index, self.home / f"index.bad_{_now():%Y%m%d_%H%M%S}.json")

    def _save(self):
        self.version += 1
        _write(self._index, json.dumps(self.data, ensure_ascii=False, indent=1))

    # ---- 谁是谁 ----
    @property
    def now(self) -> str:
        """现在这个号的编号，还没认出过是空的。"""
        return self.data["now"] if self.data else ""

    @property
    def tag(self) -> str:
        """每趟的记录里写的那几位。"""
        return self.now[:SHOWN]

    @property
    def known(self) -> list:
        return self.data["known"] if self.data else []

    @property
    def moving(self) -> bool:
        """上次换到一半断了，还没接着换完。"""
        return self._moving.exists()

    def knows(self, one: str) -> bool:
        return any(account["id"] == one for account in self.known)

    def _hash(self, uid):
        return hashlib.scrypt(uid.encode(), salt=bytes.fromhex(self.data["salt"]), n=COST, r=8, p=1, dklen=8).hex()

    def _must(self):
        if self.data is None:
            self._load()
        if self.data is None:
            raise Busy("见过的游戏号那份名单正被别的程序占着")

    def id_of(self, uid: str) -> str:
        """这个号的编号，也是它那个文件夹的名字。"""
        with self.lock:
            self._must()
            if not self.data["salt"]:
                self.data["salt"] = secrets.token_hex(16)
                self._save()
            if uid not in self._ids:
                self._ids[uid] = self._hash(uid)
            return self._ids[uid]

    def misread(self, uid: str) -> bool:
        """和见过的号只差一个数字，当成认错了。本机没有存原来的号，只能把差一位的都算一遍，约五秒，只有碰到没见过的号才算。"""
        ids = {account["id"] for account in self.known if not self.claimable(account)}
        if uid not in self._misread and ids and any(self._hash(uid[:i] + digit + uid[i + 1:]) in ids
                                                   for i in range(len(uid)) for digit in "0123456789" if digit != uid[i]):
            self._misread.add(uid)
        return uid in self._misread

    def nth(self, one: str) -> str:
        return next((f"第 {i} 个号" for i, account in enumerate(self.known, 1) if account["id"] == one), "")

    def title(self, one: str) -> str:
        """叫什么：起过名的用那个名字，没起名叫「第几个号」。"""
        return next((account["name"] for account in self.known if account["id"] == one and account.get("name")), "") or self.nth(one)

    def rename(self, one: str, name: str) -> None:
        with self.lock:
            self._must()
            for account in self.known:
                if account["id"] == one:
                    account["name"] = name.strip()[:12]
            self._save()

    @staticmethod
    def claimable(account: dict) -> bool:
        """手动收起来的，还没说过它是哪个号。"""
        return account.get("loose") is True

    def owns(self, who: str, start: str) -> bool:
        """这一趟是不是现在这个号跑的。who 是记录里写的那几位，start 是什么时候开始的。软件还没认出过号的时候，都算。"""
        return not self.now or (who or self._before(start)[:SHOWN]) == self.tag

    def _before(self, start):
        """没写是谁的，是软件还不认得号的时候跑的：早于手动收起来那一份的归它，别的归头一个认出来的号。"""
        olds = [account for account in self.known if account.get("until")]
        rest = [account for account in self.known if not account.get("until")]
        return next((account["id"] for account in (*(one for one in olds if start < one["until"]), *rest, *reversed(olds))), "")

    def others_today(self) -> list:
        """别的号今天确认过的特殊奇波：[(编号, [标记])]。只看，不写那边的文件。换号、换日才会变，别的时候不重读。"""
        from src.kibo.kibo_marks import peek
        now = _now()
        if self._others[0] != (key := (self.version, game_day(f"{now:{TIME}}"))):
            found = [(account["id"], peek(self.home / account["id"] / "kibo_marks.json", now.timestamp())) for account in self.known if account["id"] != self.now]
            self._others = key, [(one, marks) for one, marks in found if marks]
        return self._others[1]

    # ---- 换 ----
    def join(self, enter, leave=None, busy=None) -> None:
        """换号时要跟着换的：enter 换完以后重新读自己那一份，leave 换之前把没存的存好，busy 答是不是正在后台写。
        某个对象的方法只记弱引用：界面关了自己就不在了。在界面线程里叫。"""
        with self.lock:
            if any(ways[0]() == enter for ways in self._joined):
                return                                      # 主窗口重建过，又来登记一遍
            self._joined.append(tuple(way and (WeakMethod(way) if ismethod(way) else lambda way=way: way) for way in (enter, leave, busy)))

    def _alive(self):
        self._joined = [ways for ways in self._joined if ways[0]() is not None]
        return [tuple(way and way() for way in ways) for ways in self._joined]

    def _ready(self):
        for _enter, leave, busy in self._alive():
            try:
                if busy and busy():
                    raise Busy("软件正在后台存东西")
                leave and leave()
            except OSError as error:
                raise Busy("有东西还没存好") from error
            except Stuck:
                raise
            except Exception:                       # 那一处自己坏了，不能连累换号
                logger.exception("换游戏号之前，有一处没问成")

    def _reread(self):
        for enter, _leave, _busy in self._alive():
            try:
                enter()
            except Exception:                       # 有一处没跟上，别处照样要换
                logger.exception("换了游戏号，有一处没重新读")

    def turn(self, one: str) -> str:
        """现在是 one 这个号了。返回怎么换的：空的没变，first 软件头一回认出号（眼前这些就是它的），new 没见过的，back 换回来的。
        没换成抛 Stuck。在界面线程里叫。"""
        with self.lock:
            self._must()
            self.recover()
            if one == self.now:
                return ""
            if not self.now:
                self.data["known"] = [*self._put_away(), dict(id=one, name="", first=f"{_now():{TIME}}")]
                self.data["now"] = one
                self._save()
                return "first"
            back = self.knows(one)
            self._ready()
            self._swap({"from": self.now, "to": one})
            self._reread()
            return "back" if back else "new"

    def claim(self, old: str) -> None:
        """「这就是以前那个号」：手动收起来的那一份接到现在这个号上。这一会儿新记的并进去，原样的也留着。
        那是唯一一份备份：先拷到自己这边，再拿拷的来换。拷到一半断了，眼前的一样没动，再点一次就是。"""
        with self.lock:
            self._must()
            self.recover()
            if not self.now or not any(account["id"] == old and self.claimable(account) for account in self.known):
                raise ValueError("这一份不是手动收起来的")
            self._ready()
            mine = self.home / self.now
            fresh = self._spare(mine, "joining")
            fresh.mkdir(parents=True)
            for name in self._names(self.home / old):
                source = self.home / old / name
                shutil.copytree(source, fresh / name, copy_function=_copy) if source.is_dir() else _copy(source, fresh / name)
            self._swap({"from": f"{self.now}/{self._spare(mine, 'before').name}", "to": f"{self.now}/{fresh.name}", "claim": old})
            self._reread()

    @staticmethod
    def _spare(folder, kind):
        """folder 里一个还没用过的文件夹名。"""
        base = folder / f"{kind}_{_now():%Y%m%d_%H%M%S}"
        return next(path for path in (base, *(base.with_name(f"{base.name}_{i}") for i in range(2, 100))) if not path.exists())

    def recover(self) -> bool:
        """上次换到一半断了的，照单子接着换完。没有这回事是 False，现在还挪不动抛 Busy。"""
        with self.lock:
            try:
                plan = json.loads(self._moving.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return False
            except OSError as error:
                raise Busy("上次换号的单子正被占着") from error
            self._must()
            self._carry(plan, [])
            self._settle(plan)
            logger.info("上次换游戏号换到一半，已经接着换完")
            self._reread()
            return True

    def _put_away(self) -> list:
        """accounts 里手动收起来的那几份。"""
        found = []
        for folder in self.home.iterdir() if self.home.is_dir() else ():
            times = [path.stat().st_mtime for name in self._names(folder) for path in (folder / name, *(folder / name).rglob("*")) if path.is_file()]
            if times:
                found.append(dict(id=folder.name, name="", until=f"{datetime.fromtimestamp(max(times), BEIJING):{TIME}}", loose=True))
        return sorted(found, key=lambda account: account["until"])

    @staticmethod
    def _names(folder) -> list:
        try:
            return sorted(filter(belongs, os.listdir(folder)))
        except (FileNotFoundError, NotADirectoryError):
            return []

    def _swap(self, plan):
        """要么全换好，要么一样都没动。先写单子再动手，断电断在哪一步，recover 都能照着接下去。"""
        if any(self.claimable(account) and account["id"] in (plan["from"].split("/")[0], plan["to"].split("/")[0]) for account in self.known):
            raise ValueError("手动收起来的那一份只能拷，不能挪")
        here = self.home / plan["from"]
        plan |= {"out": self._names(self.root), "back": self._names(self.home / plan["to"])}
        if taken := [name for name in plan["out"] if (here / name).exists()]:
            raise Taken(f"要收起来的地方已经有同名的东西了（{'、'.join(taken)}），怕盖掉，没有动。它们在 {here}")
        moved = []
        try:
            _write(self._moving, json.dumps(plan, ensure_ascii=False))
            self._carry(plan, moved)
        except (Busy, OSError):
            self._undo(moved)
            raise
        self._settle(plan)

    def _carry(self, plan, moved):
        """照单子挪。断过的再来一遍，也认得出哪几样挪过了。断了以后软件自己又写出来的，不知道是谁的，挪到一旁留着。"""
        here, there, aside = self.home / plan["from"], self.home / plan["to"], None
        here.mkdir(parents=True, exist_ok=True)

        def move(name, source, target):
            _rename(source / name, target / name)
            moved.append((source / name, target / name))
        for name in self._names(self.root):
            if name in plan["back"] and not (there / name).exists():
                continue                                    # 新号的，已经挪回来了
            if name in plan["out"] and not (here / name).exists():
                move(name, self.root, here)
                continue
            if aside is None:
                aside = self._spare(here, "stray")
                aside.mkdir()
            logger.warning("换号换到一半的时候又写出来的「%s」，不知道是哪个号的，留在 %s", name, aside)
            move(name, self.root, aside)
        for name in plan["back"]:
            if (there / name).exists():
                move(name, there, self.root)

    def _undo(self, moved):
        """退回去。连退都退不动，单子就留着，过一会儿照它往前换完。"""
        for source, target in reversed(moved):
            _rename(target, source)
        self._moving.unlink(missing_ok=True)

    def _settle(self, plan):
        """都挪好了，记下现在是谁，单子作废。"""
        if old := plan.get("claim"):
            _join(self.home / plan["from"], self.root)
            with suppress(OSError):
                (self.home / plan["to"]).rmdir()            # 拷来的都挪走了，空文件夹收掉。还有东西的删不掉，留着
            mine = next((account for account in self.known if account["id"] == self.now), None)
            for account in self.known:
                if account["id"] == old and mine is not None:
                    account.pop("loose", None)
                    account.update(id=self.now, name=account.get("name") or mine.get("name", ""))
                    self.known.remove(mine)
                    break
        else:
            if not self.knows(plan["to"]):
                self.known.append(dict(id=plan["to"], name="", first=f"{_now():{TIME}}"))
            self.data["now"] = plan["to"]
        self._save()
        self._moving.unlink(missing_ok=True)


def _join(aside, root):
    """把 aside 里这一会儿新记的并进 root。以 root 里接回来的为准，它没有的才加。断在中间再来一遍，结果一样。"""
    from src.kibo import kibo_marks, world_chests
    load = lambda path: json.loads(path.read_text(encoding="utf-8"))
    same = set()                                                    # 和接回来的是同一只，它们的记录也不再加
    for name in Accounts._names(aside):                             # 按字母排，标点在长期记录前面
        new, old = aside / name, root / name
        try:
            if name.startswith(world_chests.FILE.name):            # 正本和 .bak 是一本，一起看
                world_chests.join(aside, root)
            elif not old.exists():
                _rename(new, old)
            elif new.is_dir():
                for path in sorted(new.iterdir()):
                    if not (old / path.name).exists():
                        _rename(path, old / path.name)
            elif name == "kibo_marks.json":
                have, more = load(old), load(new)
                both = kibo_marks.joined(have, more)
                if have["day"] == more["day"]:
                    same = {mark["id"] for mark in more["marks"]} - {mark["id"] for mark in both["marks"]}
                _write(old, json.dumps(both, ensure_ascii=False))
            elif name == "kibo_records.jsonl":
                book = RecordBook(old)
                for one in RecordBook(new).all():
                    if one.mark_id not in same:
                        book.add(one.region, one.x, one.y, one.route, one.source, one.note, one.screenshot,
                                 now=datetime.strptime(one.time_bj, TIME).replace(tzinfo=BEIJING).timestamp(),
                                 accuracy_m=one.accuracy_m, mark_id=one.mark_id, kind=one.kind, snap=one.snap)
            elif name.endswith(".jsonl"):
                have = old.read_text(encoding="utf-8").splitlines()
                _write(old, "\n".join([*have, *(line for line in new.read_text(encoding="utf-8").splitlines() if line not in have)]) + "\n")
            elif name == "eggs.json":
                both = load(old)
                for region, nests in load(new).items():
                    for nest, seen in nests.items():
                        both.setdefault(region, {})[nest] = max(both[region].get(nest, seen), seen, key=lambda row: row[1])
                _write(old, json.dumps(both, ensure_ascii=False, indent=1))
            elif name == "map_sweep.json" and load(new)["sweep"]["day"] > load(old)["sweep"]["day"]:
                _write(old, new.read_text(encoding="utf-8"))
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.warning("「%s」里这一会儿新记的没并进去，原样留在 %s", name, aside.name, exc_info=True)


# ---- 盯着 ----
class Keeper:
    """盯着现在是哪个号，换号都从这里走。没认准的时候看到的奇波由 holders 先攒着，认准了再补进对的号。

    read() 看一眼，返回画面上的号，没看清是空的。holders 是要先攒着的那几样，有 hold() 和 release()。
    run(act) 在界面线程里做完一件事再返回它的结果。tell(怎么了, 缘故) 说一声：new、back、stuck。
    clash() 作业做到一半，才看清是另一个号：让它停下。
    """

    def __init__(self, book, read, *holders, run=lambda act: act(), tell=lambda how, why="": None, clash=lambda: None, clock=time.monotonic):
        self.book, self.read, self.holders, self.run, self.tell, self.clash, self.clock = book, read, holders, run, tell, clash, clock
        self._turn = Lock()                 # 盯着的线程和开跑之前那一问，同时只有一边在认
        self._seen_at, self._busy = None, False         # 上一次看到人在大世界；刚才是不是在跑图
        self._fails, self._error, self._again = 0, None, None        # _again：半路重新登进去过，正在重新认的（上一眼的号，连着几眼，看过几眼）
        self._doubt()

    def tick(self, here: bool, busy: bool = False) -> float:
        """看一眼，返回隔几秒再来。here 人在大世界里；busy 正在跑图、做作业：认准过的不再认，也绝不换，做完了再认一遍。"""
        if not self._turn.acquire(blocking=False):
            return 1.
        try:
            now = self.clock()
            if busy and self.sure:
                self._busy = True
                if here and self._again is not None:
                    self._look_again(self.read())
                return 1.
            if self.sure:
                if here:
                    self._seen_at = now
                if now - self._seen_at <= AWAY_S and not self._busy and not self.book.moving:
                    return 1.
                self._doubt()
            self._busy = busy
            if self.book.moving and not busy:
                self._do(self.book.recover)
            self._here_at = (now if self._here_at is None else self._here_at) if here else None
            uid = self.read()
            self._look(uid, stay=busy)
            if not self.sure and self._error is None and here and now - self._here_at >= GIVE_UP_S:
                self._settle("")
            return 1. if self.sure or uid or here else 3.
        finally:
            self._turn.release()

    def meet(self, sleep=time.sleep, again=False) -> str:
        """跑图、作业动手之前叫一声：认准是哪个号再开始，返回记录里写的那几位。认不出来就当还是上次那个。
        记录分不开抛 Stuck。等的时候叫 sleep，任务停了由它抛出来。again：刚才认准的不算，重新认。"""
        with self._turn:
            if again:
                self._doubt()
            until = self.clock() + (MEET_S if self.book.now else FIRST_S)
            while not self.sure:
                self._look(self.read())
                if not self.sure and self.clock() >= until:
                    if self._error is None:
                        self._settle("")
                    if self._error is not None:
                        raise Stuck(f"换了一个游戏号，记录还没分开：{self._error}。过一会儿再试一次") from self._error
                elif not self.sure:
                    sleep(.5)
            return self.book.tag

    def claim(self, old: str, asked: str) -> None:
        """「这就是以前那个号」，见 Accounts.claim。没接上抛 Stuck，那句话直接给用户看。在界面线程里叫。
        asked 是问他的时候开着哪个号（proven()）。合了就分不开：现在真认出来的不是它的，不接。认不出来、当没换的也不算认准。"""
        if not self._turn.acquire(blocking=False):          # 这会儿正在认。不能等：认准了要排到界面线程来换，两边会互相等
            raise Busy("正在认是哪个号，过几秒再点一次")
        try:
            if not self.sure or not self.proven:
                raise Busy("还没认准现在开着的是哪个号，进到游戏里等几秒再点")
            if not self.proven[:SHOWN] == asked == self.book.tag:
                raise Busy("问的时候开着的是另一个号，不算了。看清楚现在是哪个号，再点一次")
            self.book.claim(old)
        except OSError as error:
            raise Busy("记录存不下来，看看硬盘是不是满了") from error
        finally:
            self._turn.release()

    def again(self) -> bool:
        """站在大世界里满一分钟都认不出来、当没换放过去了的，再认一遍：不叫它，人不离开大世界就一直不看了。认准了的不动。
        返回假是这会儿正忙着认，过一会儿再叫。在界面线程里叫，不等：认准了要排到界面线程来换。"""
        if not self._turn.acquire(blocking=False):
            return False
        try:
            if self.sure and not self.proven and self._again is None:
                self._doubt()
            return True
        finally:
            self._turn.release()

    def let_go(self) -> None:
        """认号这件事自己坏了：当没换，别连发现都不记了。"""
        with self._turn:
            self._settle("")

    def _doubt(self):
        """说不准还是不是那个号，重新认。从没认出过号的，没有别人可混，看到的照旧马上记。"""
        self.proven, self._again = "", None
        self.sure, self._last, self._times, self._here_at = False, "", 0, None        # 上一眼看到的，连着几眼了；从什么时候起一直在大世界里
        for one in self.holders if self.book.now else ():
            one.hold()

    def reentered(self) -> None:
        """跑到一半又登进去了一回：记录照旧算开始时那个号的，proven 先收回，还是同一个号才还给它。"""
        self.proven, self._again = "", ("", 0, 0)

    def _look_again(self, uid):
        """只认、不换：连着几眼都是开始时那个号，就又算认准了。是别的号、看了半天看不清的，这一趟都不算。"""
        last, times, looks = self._again
        times = 0 if not uid else times + 1 if uid == last else 1
        self._again = uid, times, looks + 1
        if times >= KNOWN:
            self._again = None
            with suppress(Busy, OSError):
                one = self.book.id_of(uid)
                self.proven = one if one == self.book.now else ""
        elif looks >= AGAIN_LOOKS:
            self._again = None

    def _look(self, uid, stay=False):
        """连着几眼都是同一个号才算。stay：正做着事，只认不换。"""
        if uid != self._last:
            self._last, self._times = uid, 0
        if not uid:
            return
        self._times += 1
        if self._times < KNOWN:
            return
        try:
            one = self.book.id_of(uid)
        except (Busy, OSError) as error:
            self._failed(error)
            return
        if self.book.knows(one) or self._times >= NEW and not self.book.misread(uid):
            if stay and self.book.now not in ("", one):
                self._error = Busy("软件正在做别的事，停下来才能换")          # 记着已经认出换了号，等再久也不当成没换
                self.clash()
            else:
                self._settle(one)

    def _settle(self, one):
        """认准了是 one，空的是当没换。"""
        done, how = self._do(lambda: self._change(one))
        if done:
            self.sure, self._seen_at, self.proven = True, self.clock(), one
            if how in ("new", "back"):
                self.tell(how)

    def _do(self, act) -> tuple:
        try:
            got = self.run(act)
        except (Stuck, OSError) as error:
            self._failed(error)
            return False, None
        self._fails, self._error = 0, None
        return True, got

    def _failed(self, error):
        """没换成就不算认准，下一眼再试。一直不成的说一声，只说一次。"""
        self._error = error if isinstance(error, Stuck) else Busy("记录存不下来，看看硬盘是不是满了")
        self._fails = TRIES if isinstance(error, Taken) and self._fails < TRIES else self._fails + 1
        if self._fails == TRIES:
            logger.warning("换了游戏号，记录没分开：%s", error)
            self.tell("stuck", str(self._error))

    def _change(self, one):
        """在界面线程里：换过来，把攒着的补上。确认了的也补进长期记录。"""
        self.book.recover()
        how = self.book.turn(one) if one else ""
        for mark in [mark for holder in self.holders for mark in holder.release()]:
            try:
                RecordBook(self.book.root / "kibo_records.jsonl").add(
                    mark["region"], mark["x"], mark["y"], None, "map_minimap", note=mark.get("source", ""), now=mark["first"],
                    accuracy_m=mark.get("radius"), mark_id=mark["id"], snap=mark.get("snap"))
            except (OSError, ValueError):
                logger.warning("刚才看到的特殊奇波没补进长期记录", exc_info=True)
        return how


_keeper = None
_meant = lambda: ""         # 正做着的挂机单子是给哪个号定的，几位编号；没有单子在做、还没有主的是空的
_waived = lambda: False     # 认不出来的，他看过那句话、说就照现在这个做
UNKNOWN = "认不出现在开着的是哪个号"          # 挂机单子照它知道是这一种，过一会儿再认


def expect(whose, waived=lambda: False) -> None:
    """whose() 见 _meant，waived() 见 _waived，每次开工以前现问。"""
    global _meant, _waived
    _meant, _waived = whose, waived


def called(who: str) -> str:
    """几位编号的那个号叫什么。只用过一个号的是空的，不用说。"""
    book = at()
    return next((book.title(one["id"]) for one in book.known if who and one["id"].startswith(who)), "") if len(book.known) > 1 else ""


def other(who: str) -> str:
    """给 who 定的事，现在还能不能做：认准了（认不准就看上次认准的）是另一个号，返回那个号的几位编号；还是它的、还没有主的、没人盯着号的是空的。"""
    now = proven() or at().tag if _keeper is not None and who else who
    return now if now != who else ""


def look_again() -> bool:
    """一直认不出、当没换放过去了的，重新认一遍。见 Keeper.again。"""
    return _keeper.again() if _keeper is not None else True


def _check(sleep) -> None:
    """挂机单子开的工：认准了不是定它的那个号、怎么都认不出来，抛 Stuck，一下都不做。"""
    if _keeper is None or not (who := _meant()):
        return
    if not proven():
        _keeper.meet(sleep, again=True)
    if now := other(who):
        raise Stuck(f"挂机单子是给「{called(who) or '另一个号'}」定的，现在开着的是「{called(now) or '另一个号'}」，没有开始")
    if not proven() and not _waived():
        raise Stuck(f"{UNKNOWN}，挂机单子没有开始")


def keep(keeper: Keeper) -> Keeper:
    """软件打开时登记，以后 meet 找的就是它。主窗口重建过就换成新的那个。"""
    global _keeper
    _keeper = keeper
    return keeper


def kept() -> Keeper | None:
    """现在登记着的那个。"""
    return _keeper


def entered(sleep=time.sleep) -> None:
    """刚进大世界叫一声：可能是用另一个号登进去的，认准了再往下走。飞到一半掉线重开的不问，那一趟从头到尾算开始时的那个号；
    只有动编队要它，再认准以前不许动（proven）。"""
    from src.kibo import swept
    if _keeper is None:
        return
    if swept.flying() is None:
        _keeper.meet(sleep, again=True)
        _check(sleep)
    else:
        _keeper.reentered()


def proven() -> str:
    """这一回在画面上真认出来的是哪个号，返回记录里写的那几位。认不出来、当还是上次那个的，是空串：记记录可以将就，动他的编队不行。"""
    return _keeper.proven[:SHOWN] if _keeper is not None and _keeper.sure else ""


def meet(sleep=time.sleep) -> str:
    """跑图、作业动手之前叫一声，见 Keeper.meet。没人盯着的时候（没有界面）照名单上写的。"""
    if _keeper is None:
        return at().tag
    tag = _keeper.meet(sleep)
    _check(sleep)
    return tag
