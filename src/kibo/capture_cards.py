"""星结卡的只读选择规则。卡种和稀有度由识别端核对，不能从排列位置推断。"""
from dataclasses import dataclass
from unicodedata import normalize


CARD_NOTICE = ("捕捉奇波不会使用彩色星结卡（幻彩的星结卡）。优先用稀有度最低的卡，同档选剩余数量最多的。"
               "卡种或数量不清、只剩彩色卡时暂停捕捉。")
WHITE, GREEN, BLUE, PURPLE, GOLD = range(5)
TINTS = ("白卡", "绿卡", "蓝卡", "紫卡", "金卡")


@dataclass(frozen=True)
class Kind:
    """一种能自动用的星结卡。"""
    key: str                    # 背包里的道具编号，也就是 Card.key
    name: str
    tint: int                   # 哪个颜色，TINTS 的下标
    power: int                  # 捕捉系数，越大越抓得住


# 幻彩的星结卡必定成功，可是会把奇波改成星彩或异色。任何设置下都不自动用，所以不在表里：查不到的卡就不能投
RAINBOW = "1000091"
KINDS = {kind.key: kind for kind in (
    Kind("1000001", "普通的星结卡", WHITE, 20), Kind("1000002", "奇特的星结卡", GREEN, 28), Kind("1000007", "精美的星结卡", GREEN, 40),
    Kind("1000003", "珍贵的星结卡", BLUE, 48), Kind("1000008", "出众的星结卡", BLUE, 58), Kind("1000004", "闪耀的星结卡", PURPLE, 68),
    Kind("1000006", "卓然的星结卡", PURPLE, 78), Kind("1000005", "鎏光的星结卡", GOLD, 90), Kind("1000009", "无瑕的星结卡", GOLD, 115))}


def _key(value):
    """仅作否决与排重。不能从归一化文字推定卡片、库存或稀有度。"""
    return "".join(ch for ch in normalize("NFKC", value) if ch.isalnum()).casefold()


def forbidden_card(value):
    """禁用卡的名称或物品号与外部分类不符时也须停手。"""
    if type(value) is not str:
        return True
    key = _key(value)
    return not key or any(part in key for part in ("幻彩", "彩色", "1000091", "rainbow"))


@dataclass(frozen=True)
class Card:
    key: str
    kind: str
    rarity: int
    count: int


@dataclass(frozen=True, repr=False)
class InventoryPage:
    """独立核实的列表位置和卡种。快捷编号、展开行和滚动次数都不能提供这些结论。"""
    batch: int
    revision: str
    sample: int
    offset: int
    cards: tuple[Card, ...]
    equipped: str
    first: bool
    last: bool
    unfiltered: bool = False
    verified: bool = False


def _assemble(pages):
    if type(pages) is not tuple or not pages or type(pages[0]) is not InventoryPage:
        return None
    origin = pages[0]
    cards = []
    previous = 0
    for index, page in enumerate(pages):
        if (type(page) is not InventoryPage or page.verified is not True or page.unfiltered is not True
                or type(page.batch) is not int or page.batch <= 0 or page.batch != origin.batch
                or type(page.revision) is not str or not page.revision.strip() or page.revision != origin.revision
                or type(page.equipped) is not str or page.equipped != origin.equipped
                or type(page.sample) is not int or page.sample <= previous
                or type(page.offset) is not int or page.offset < 0
                or page.first is not (index == 0) or page.last is not (index == len(pages)-1)
                or type(page.cards) is not tuple or len(page.cards) != 5
                or not all(type(c) is Card and type(c.count) is int and type(c.rarity) is int
                           and type(c.key) is str and type(c.kind) is str for c in page.cards)):
            return None
        # 位置来自列表本身。相邻页至少有一项同名同量的重叠，禁止跳页、重复页和累加。
        overlap = len(cards) - page.offset
        if not (1 <= overlap < 5 if index else overlap == 0):
            return None
        if tuple(cards[page.offset:]) != page.cards[:overlap]:
            return None
        cards.extend(page.cards[overlap:])
        previous = page.sample
    return tuple(cards), origin.equipped


@dataclass(frozen=True)
class CardWheel:
    cards: tuple[Card, ...]
    selected: str
    confirmed: bool = False
    pages: tuple[InventoryPage, ...] = ()

    @classmethod
    def from_pages(cls, pages):
        result = _assemble(pages)
        if result is None:
            return None
        wheel = cls(*result, True, pages)
        return wheel if wheel.preferred() is not None else None

    def complete(self):
        return self.preferred() is not None and _assemble(self.pages) == (self.cards, self.selected)

    def preferred(self):
        if self.confirmed is not True or type(self.cards) is not tuple or type(self.selected) is not str:
            return None
        seen = set()
        unique = set()
        available = []
        for card in self.cards:
            if (type(card) is not Card or type(card.key) is not str or not card.key.isprintable()
                    or not card.key.strip() or card.key.strip() != card.key
                    or type(card.kind) is not str or card.kind not in ("standard", "gold", "rainbow")
                    or type(card.rarity) is not int or card.rarity < 0
                    or type(card.count) is not int or card.count < 0):
                return None
            key = _key(card.key)
            if not key or key in unique or (card.kind != "rainbow" and forbidden_card(card.key)):
                return None
            unique.add(key)
            seen.add(card.key)
            if card.kind in ("standard", "gold") and card.count:
                available.append(card)
        if self.selected not in seen or not available:
            return None
        order = {"standard": 0, "gold": 1, "rainbow": 2}
        if any(order[first.kind] < order[second.kind] and first.rarity >= second.rarity
               for first in self.cards for second in self.cards):
            return None
        return min(available, default=None, key=lambda card: (
            card.rarity, -card.count, card.key != self.selected, card.key))

    def ready(self):
        card = self.preferred()
        return card is not None and card.key == self.selected

    def ready_for_capture(self, stock):
        """仅见五行不能证明清单完整。还须独立核对装备身份和本次余量。"""
        card = self.preferred()
        return (card is not None and self.complete() and card.key == self.selected
                and type(stock) is int and card.count == stock)
