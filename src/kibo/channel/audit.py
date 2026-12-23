"""账本：AI 每用一次工具记一行，写清什么时候、谁、用了什么、结果怎样、花了多久。只写本机文件，不产生键鼠输入。

一行一段 JSON，写在 user_data/ai_control/calls.jsonl，满了自动换新文件，只留最近几个。像密钥的、像图片的一律不写进去。
记不上账只写一条警告，不影响查资料。tell() 把最近几条说成人话，给界面用。约定见 docs/spec/channel.md。
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from datetime import datetime
from threading import Lock

from src.kibo.ai_control import DEFAULT_DIR
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
HIDDEN = "（不记）"
WORD, TEXT, ITEMS = 60, 200, 10         # 一个参数、一段结果最多记多少字；一层最多记几样
FIELDS = {"at", "who", "tool", "title", "args", "ok", "status", "text", "ms"}
SECRET_NAME = re.compile(r"token|secret|passw|api.?key|authorization|cookie|credential|密钥|密码|口令|令牌", re.I)
# 工具的参数都是中文名字和短编号，24 位以上连着的英文数字只会是密钥、令牌或者图片。答复里复述时会先截短再加「…」，短一点的半截也算
SECRET = re.compile(r"(?:data:[\w/+.-]+;base64,)?[A-Za-z0-9+/_=.-]{24,}|[A-Za-z0-9+/_=.-]{12,}…"
                    r"|(?:sk|pk|gh[a-z]|xox[a-z]|AKIA|Bearer)[-_ ]?[A-Za-z0-9._-]{8,}")
# 没成的几种结局，跟用户这么说。护栏的话本来就是说给人听的，跟在后面；别的是写给模型看的，带着参数名，不跟
ENDS = {"not_found": "没查到", "ambiguous": "要再说清楚一点", "no_data": "本机没有资料", "no_live": "软件没在看游戏", "bad_params": "参数填错了",
        "no_tool": "没有这个工具", "not_ready": "这个动作还没接上", "refused": "没让它做", "need_user": "在等你点确认", "busy": "当时太忙",
        "broken": "软件出错了"}


def clean(value, limit=WORD, depth=3):
    """能放心写进账本的样子：像密钥、像图片的换掉，太长的截短，看不懂的只记是什么。"""
    if isinstance(value, str):
        text = SECRET.sub(HIDDEN, value[:20 * limit]).encode("utf-8", "replace").decode("utf-8")
        return text if len(text) <= limit else text[:limit - 1] + "…"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if depth and isinstance(value, dict):
        return {clean(str(k), 30): HIDDEN if SECRET_NAME.search(str(k)) else clean(v, limit, depth - 1) for k, v in list(value.items())[:ITEMS]}
    if depth and isinstance(value, (list, tuple)):
        return [clean(v, limit, depth - 1) for v in value[:ITEMS]]
    return HIDDEN


class Audit:
    def __init__(self, folder=DEFAULT_DIR, size=1_000_000, keep=4, clock=time.time):
        self.folder, self.size, self.keep = folder, size, keep
        self._clock, self._lock = clock, Lock()

    @property
    def _file(self):
        return self.folder / "calls.jsonl"

    def _old(self):
        """换下来的文件：[(号码, 路径)]，号码越大越新，新的在前。"""
        found = [(int(m[1]), path) for path in self.folder.glob("calls.*.jsonl") if (m := re.fullmatch(r"calls\.(\d+)\.jsonl", path.name))]
        return sorted(found, reverse=True)

    def write(self, who, tool, title, args, ok, status, text, seconds):
        """记一行。返回记上了没有。"""
        row = {"at": datetime.fromtimestamp(self._clock(), BEIJING).strftime("%Y-%m-%d %H:%M:%S"), "who": clean(who, 40), "tool": clean(tool, 40),
               "title": clean(title, 40), "args": clean(args if isinstance(args, dict) else {"": args} if args else {}), "ok": bool(ok),
               "status": clean(status), "text": clean(text, TEXT), "ms": round(seconds * 1000)}
        try:
            line = json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n"
            with self._lock:
                self.folder.mkdir(parents=True, exist_ok=True)
                self._turn()
                with self._file.open("a", encoding="utf-8", newline="\n") as file:
                    file.write(line)
            return True
        except (OSError, ValueError):
            logger.warning("AI 用工具的记录写不进去", exc_info=True)
            return False

    def _turn(self):
        """写满了就换新文件。正好被别人打开着就先接着写，下次再换。"""
        try:
            if self._file.stat().st_size < self.size:
                return
            old = self._old()
            self._file.rename(self.folder / f"calls.{old[0][0] + 1 if old else 1}.jsonl")         # 挪不动就到此为止，旧的一个都别碰
            for _, path in old[self.keep - 2:]:
                path.unlink()
        except OSError:
            pass

    def rows(self, n):
        """最近 n 条，先发生的在前。写坏的行跳过。"""
        found = []
        for path in (self._file, *(path for _, path in self._old())):
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                if len(found) >= n:
                    return found[::-1]
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and FIELDS <= row.keys():
                    found.append(row)
        return found[::-1]

    def tell(self, n=10):
        """最近 n 条，一条一句。"""
        return "\n".join(map(_say, self.rows(n))) or "还没有记录。"


def _say(row):
    given = "、".join(str(v) for v in row["args"].values() if not isinstance(v, bool) and v not in ("", None, 0))
    did = "用了" if row["ok"] or row["status"] not in ("refused", "need_user", "not_ready", "no_tool") else "想用"
    end = "有结果" if row["ok"] else ENDS.get(row["status"], "没成")
    if row["status"] == "refused":
        end += "：" + re.split("[。\n]", row["text"])[0]
    spent = f"，花了 {row['ms'] / 1000:.0f} 秒" if row["ms"] >= 1000 else ""
    line = f"{row['at'][5:16]} {row['who'] or '有程序'} {did}「{row['title'] or row['tool']}」{'：' if given else ''}{given}。{end}{spent}。"
    return " ".join(line.split())           # 名字里带的换行去掉，一条就是一行
