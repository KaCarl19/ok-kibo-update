"""指定用哪种卡：哪种奇波的哪种特殊，用户点名只用哪种星结卡。跑图去抓、反复打奇波都照这一张。约定见 docs/spec/route-catch.md。

存在 configs/kibo_cards.json，读、存、坏了怎么办都和不抓的名单（catch_skips.py）一样：只有界面线程能写；有一处看不懂，整张就当坏了，一张都不投。
幻彩卡不在 capture_cards.KINDS 里，所以怎么写都进不来。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from src.kibo.capture_cards import KINDS as CARDS
from src.kibo.catch_skips import could_be, kind_of, load_sheet, names_of, new_sheet, opened, save_sheet
from src.kibo.species_index import SPECIES

PATH, SCHEMA = Path("configs") / "kibo_cards.json", 1
MARKS = ("异色", "闪光", "星彩")           # 头上只看得出这三样：闪光异色写的也是「异色」，闪光星彩写的也是「星彩」
UNREAD = "指定用哪种卡的单子读不出来，先一张都不投。"
_MARK = {kind: mark for mark in MARKS for kind in could_be(mark)}


@dataclass(frozen=True)
class Pick:
    """一条。code、name 空着是所有奇波，mark 空着是哪种特殊都算。"""
    code: str
    name: str
    mark: str
    card: str                           # capture_cards.KINDS 里的编号

    def about(self, code: str) -> bool:
        """写的就是这种奇波。「所有奇波」那几条不算。"""
        return bool(self.code) and (self.code == code or not names_of(self.code, self.name).isdisjoint(names_of(code)))

    def clash(self, other: "Pick") -> bool:
        """同一种奇波、同一种特殊，不能写两条。"""
        return self.mark == other.mark and (self.code == other.code or other.about(self.code))

    def skipped(self, skips) -> tuple:
        """这一条管的几样里，哪几样在不抓的名单上：名单比它大，指定了也不抓。"""
        named = skips.every.union(*(row.kinds for row in skips.rows if self.about(row.code)))
        return tuple(mark for mark in ((self.mark,) if self.mark else MARKS) if not named.isdisjoint(could_be(mark)))


@dataclass(frozen=True)
class Picks:
    rows: tuple = ()
    broken: bool = False                # 读不出来：一张都不投

    def _row(self, code: str, mark: str):
        """写得越细越算数：先看写没写这种奇波，再看写没写这种特殊。都没写是 None。"""
        return next((row for named in (True, False) for kind in (mark, "") for row in self.rows
                     if row.mark == kind and (row.about(code) if named else not row.code)), None)

    def rows_for(self, code: str, kinds: tuple = ()) -> set:
        """它可能归哪几条管，None 是没有指定。kinds 是它可能是哪几种（catch_skips.could_be），看不清的不给。
        看清了的只有一个；不知道是谁、是哪一种的，每一种可能都算上。"""
        marks = {_MARK.get(kind_of(kind)) for kind in kinds}
        marks = MARKS if not marks or None in marks else marks
        known = code in SPECIES or any(row.about(code) for row in self.rows)
        return {self._row(one, mark) for one in ((code,) if known else ("", *(row.code for row in self.rows if row.code))) for mark in marks}

    def words(self) -> str:
        """清单上那一行。一条都没写是空串。"""
        if self.broken:
            return UNREAD
        said = "；".join(f"{row.name or '所有奇波'}{f'的{row.mark}' if row.mark else ''}用「{CARDS[row.card].name}」" for row in self.rows)
        return f"指定了卡的：{said}。这几样只用指定的那种，不看「最高用到」，用完了也不换别的。" if said else ""


# ---- 文件 ----
def load(path=None) -> Picks:
    """不抛错，哪个线程都行。没有文件是一条都没写；读不出来、有一处不对，整张是坏的。"""
    return load_sheet(Path(path or PATH), _read, Picks, UNREAD)


def save(picks: Picks, path=None) -> bool:
    """存上了没有。只许界面线程，别的线程抛 PermissionError。"""
    return save_sheet(picks, Path(path or PATH), load, _data)


def start_over(path=None) -> bool:
    """坏的改名留着，换一张空的。没坏的不动。"""
    return new_sheet(Picks(), Path(path or PATH), load, _data)


def _data(picks: Picks) -> dict:
    return {"schema": SCHEMA, "rows": [{"code": row.code, "name": row.name, "kind": row.mark, "card": row.card} for row in picks.rows]}


def _read(raw: bytes) -> Picks:
    rows = [Pick(row["code"], row["name"], row["kind"], row["card"]) for row in opened(raw, SCHEMA)["rows"]]
    for i, row in enumerate(rows):
        if not all(isinstance(word, str) and word == word.strip() for word in (row.code, row.name)) or bool(row.code) != bool(row.name):
            raise ValueError("编号和名字要么都有，要么都空着")
        if row.mark not in ("", *MARKS) or row.card not in CARDS:
            raise ValueError(f"有不认识的叫法，或者不许用的卡：{row.mark!r} {row.card!r}")
        if any(row.clash(other) for other in rows[:i]):
            raise ValueError("同一种奇波、同一种特殊写了两条")
    return Picks(tuple(rows))
