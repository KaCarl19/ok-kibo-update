"""养成资料的读取层。计算代码只认 GrowthData，不管资料放在哪；以后换成知识库只改本文件。

资料只留本机，由 tools/build_growth_data.py 生成。每一节的内容见 docs/spec/growth.md。
材料用「类型:编号」当钥匙；几种经验道具可以互相顶替，合成一个经验池来算，池的钥匙是「exp:hero」「exp:kibo」。
"""
from __future__ import annotations

import difflib
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "user_data" / "game_data"
SCHEMA = 1
GOLD = "10:2"           # 通用货币
KINDS = {"hero": ("heroes", "角色"), "soul": ("souls", "灵子"), "gear": ("gears", "装备"), "kibo": ("kibos", "奇波")}
POOLS = {"exp:hero": "角色和灵子的经验", "exp:kibo": "奇波的经验"}
TERMS = {"player": "账号等级", "gift": "星赐", "rank": "星赐阶数", "source": "源脉", "potential": "潜能"}   # 资料里没给就用这些
LISTS = {"stages", "recipes", "shops", "boxes", "skills"}


class NoData(RuntimeError):
    def __init__(self, why=""):
        super().__init__("本机没有养成资料" + (f"（{why}）" if why else ""))


class Unknown(ValueError):
    """名字或编号对不上资料。"""


class DictStore:
    """整份资料已经在内存里：json 文件或测试样本。"""

    def __init__(self, sections):
        self.sections = sections

    def read(self, section):
        return self.sections.get(section)

    def close(self):
        pass


class SqliteStore:
    """知识库里的 growth(section, body) 表，一节一行，body 是 json。用到哪一节才读哪一节。"""

    def __init__(self, path):
        self.base = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
        if not self.base.execute("select 1 from sqlite_master where type='table' and name='growth'").fetchone():
            self.base.close()
            raise ValueError("库里没有养成资料")

    def read(self, section):
        row = self.base.execute("select body from growth where section=?", (section,)).fetchone()
        return row and json.loads(row[0])

    def close(self):
        self.base.close()


class GrowthData:
    def __init__(self, store):
        self.store, self._parts, self._names = store, {}, {}
        self.memo = {}          # 别的模块从资料算出来、可以反复用的东西
        meta = self.part("meta")
        if meta.get("schema") != SCHEMA:
            raise ValueError("养成资料的格式版本对不上")
        self.version = str(meta.get("version", ""))

    def close(self):
        self.store.close()

    def part(self, section):
        if section not in self._parts:
            found = self.store.read(section)
            self._parts[section] = found if found is not None else [] if section in LISTS else {}
        return self._parts[section]

    def term(self, key):
        return self.part("terms").get(key) or TERMS[key]

    def _pick(self, rows, who, what, same=False):
        """按编号或名字找；找不到时说清楚，给出相近的名字。same：同名又内容完全一样的，用哪个都行。"""
        who = str(who).strip()
        if who in rows:
            return who
        if what not in self._names:
            names = self._names[what] = {}
            for key, row in rows.items():
                names.setdefault(row["name"], []).append(key)
        names = self._names[what]
        found = names.get(who, [])
        if len(found) == 1 or found and same and all(rows[key] == rows[found[0]] for key in found):
            return found[0]
        if found:
            raise Unknown(f"叫「{who}」的{what}有 {len(found)} 个，请填编号：{'、'.join(found)}")
        close = difflib.get_close_matches(who, names, 3, .4)
        raise Unknown(f"没有叫「{who}」的{what}" + (f"，名字相近的有：{'、'.join(close)}" if close else ""))

    def find(self, kind, who):
        section, word = KINDS[kind]
        return self._pick(self.part(section), who, word, same=True)

    def row(self, kind, key):
        return self.part(KINDS[kind][0])[key]

    def item(self, who):
        return self._pick(self.part("items"), who, "材料")

    def name(self, key):
        row = self.part("items").get(key)
        return POOLS.get(key) or (row["name"] if row else f"没有名字的材料（{key}）")

    def pool(self, key):
        """经验道具属于哪个经验池、一个顶多少经验；别的材料返回 None。"""
        exp = self.part("items").get(key, {}).get("exp")
        return (f"exp:{exp[0]}", exp[1]) if exp else None

    def books(self, pool):
        """这个池里的经验道具，大的在前：[(钥匙, 一个多少经验)]。"""
        rows = [(key, row["exp"][1]) for key, row in self.part("items").items() if row.get("exp") and f"exp:{row['exp'][0]}" == pool]
        return sorted(rows, key=lambda row: -row[1])

    def smallest_book(self, pool):
        books = self.books(pool)
        return books[-1][1] if books else 1


def _open(path):
    store = DictStore(json.loads(path.read_text(encoding="utf-8"))) if path.suffix == ".json" else SqliteStore(path)
    try:
        return GrowthData(store)
    except Exception:
        store.close()
        raise


def open_data(root=None, path=None):
    """打开养成资料。默认在 user_data/game_data/<版本>/ 里找，新版本优先，知识库优先；都没有就抛 NoData。"""
    if path is not None:
        found = [Path(path)]
    else:
        root = Path(root) if root is not None else ROOT
        folders = [p for p in root.iterdir() if p.is_dir() and p.name.isdigit()] if root.is_dir() else []
        found = [file for folder in sorted(folders, key=lambda p: -int(p.name))
                 for file in (*sorted(folder.glob("knowledge*.*")), folder / "growth.json")
                 if file.suffix in (".json", ".db", ".sqlite", ".sqlite3") and file.is_file()]
    for file in found:
        try:
            return _open(file)
        except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
            continue        # 坏了、不是这种格式：当没有，接着找下一份
    raise NoData("文件打不开或格式不对" if found else "还没有生成")
