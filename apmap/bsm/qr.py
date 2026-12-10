"""纯 Python 二维码生成（字节模式，纠错等级 M，版本 1–10），不依赖第三方库。

只用于把手机同步链接画成二维码，方便手机扫码打开。
用法：matrix = encode("http://...")  ->  list[list[bool]]，True 为黑块（不含四周留白）。
"""
from functools import lru_cache


# ---- GF(256) 运算（本原多项式 0x11D）----
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _generator(degree):
    poly = [1]
    for i in range(degree):
        poly = [a ^ _gf_mul(b, _EXP[i]) for a, b in zip(poly + [0], [0] + poly)]
    return poly


def _ec_codewords(data, degree):
    gen = _generator(degree)
    remainder = list(data) + [0] * degree
    for i in range(len(data)):
        factor = remainder[i]
        if factor:
            for j, g in enumerate(gen):
                remainder[i + j] ^= _gf_mul(g, factor)
    return remainder[len(data):]


# 纠错等级 M：版本 -> (每块纠错码字数, [(块数, 每块数据码字数), ...])
_EC_M = {
    1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]),
    5: (24, [(2, 43)]), 6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)]),
}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
          8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}
_EC_LEVEL_BITS = 0b00  # M


def _capacity(version):
    _, blocks = _EC_M[version]
    return sum(count * size for count, size in blocks)


def _bits(value, length):
    return [(value >> (length - 1 - i)) & 1 for i in range(length)]


def _data_codewords(payload, version):
    count_bits = 8 if version < 10 else 16
    bits = [0, 1, 0, 0] + _bits(len(payload), count_bits)  # 字节模式
    for byte in payload:
        bits += _bits(byte, 8)
    capacity = _capacity(version) * 8
    bits += [0] * min(4, capacity - len(bits))
    bits += [0] * (-len(bits) % 8)
    codewords = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = (0xEC, 0x11)
    while len(codewords) < _capacity(version):
        codewords.append(pad[(len(codewords) - len(bits) // 8) % 2])
    return codewords


def _interleave(codewords, version):
    degree, groups = _EC_M[version]
    blocks, position = [], 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(codewords[position:position + size])
            position += size
    ec_blocks = [_ec_codewords(block, degree) for block in blocks]
    result = []
    for i in range(max(map(len, blocks))):
        result += [block[i] for block in blocks if i < len(block)]
    for i in range(degree):
        result += [block[i] for block in ec_blocks]
    return result


def _bch_format(mask):
    data = (_EC_LEVEL_BITS << 3) | mask
    value = data << 10
    for i in range(14, 9, -1):
        if value & (1 << i):
            value ^= 0b10100110111 << (i - 10)
    return ((data << 10) | value) ^ 0b101010000010010


def _bch_version(version):
    value = version << 12
    for i in range(17, 11, -1):
        if value & (1 << i):
            value ^= 0b1111100100101 << (i - 12)
    return (version << 12) | value


_MASKS = [
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
]


def _base(version):
    size = 17 + 4 * version
    grid = [[None] * size for _ in range(size)]

    def finder(row, col):
        for r in range(-1, 8):
            for c in range(-1, 8):
                rr, cc = row + r, col + c
                if 0 <= rr < size and 0 <= cc < size:
                    inside = 0 <= r <= 6 and 0 <= c <= 6
                    ring = inside and (r in (0, 6) or c in (0, 6))
                    core = 2 <= r <= 4 and 2 <= c <= 4
                    grid[rr][cc] = bool(ring or core)

    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)
    for i in range(8, size - 8):  # 定时图案
        grid[6][i] = grid[i][6] = i % 2 == 0
    centers = _ALIGN[version]
    corners = {(centers[0], centers[0]), (centers[0], centers[-1]), (centers[-1], centers[0])} if centers else set()
    for r in centers:
        for c in centers:
            if (r, c) in corners:  # 与三个定位图案重叠的位置不放校正图案
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    grid[r + dr][c + dc] = max(abs(dr), abs(dc)) != 1
    grid[size - 8][8] = True  # 暗模块
    # 预留格式信息与版本信息位置
    for i in range(9):
        if grid[8][i] is None:
            grid[8][i] = False
        if grid[i][8] is None:
            grid[i][8] = False
    for i in range(8):
        if grid[8][size - 1 - i] is None:
            grid[8][size - 1 - i] = False
        if grid[size - 1 - i][8] is None:
            grid[size - 1 - i][8] = False
    if version >= 7:
        for i in range(6):
            for j in range(3):
                grid[i][size - 11 + j] = False
                grid[size - 11 + j][i] = False
    return grid


def _place(grid, reserved, codewords):
    size = len(grid)
    bits = [(byte >> (7 - i)) & 1 for byte in codewords for i in range(8)]
    index = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for c in (col, col - 1):
                if not reserved[row][c]:
                    grid[row][c] = bool(bits[index]) if index < len(bits) else False
                    index += 1
        upward = not upward
        col -= 2


def _format_top_left(grid, bits):
    """左上角 15 位格式信息：竖直列 col=8 与水平行 row=8，跳过定时图案。"""
    vertical = [0, 1, 2, 3, 4, 5, 7, 8]          # bits 0..7 -> (row, 8)
    for i, row in enumerate(vertical):
        grid[row][8] = bool((bits >> i) & 1)
    horizontal = [7, 5, 4, 3, 2, 1, 0]           # bits 8..14 -> (8, col)
    for k, col in enumerate(horizontal):
        grid[8][col] = bool((bits >> (8 + k)) & 1)


def _penalty(grid):
    size = len(grid)
    score = 0
    for lines in (grid, [list(col) for col in zip(*grid)]):
        for line in lines:
            run, prev = 0, None
            for value in line:
                if value == prev:
                    run += 1
                else:
                    if run >= 5:
                        score += run - 2
                    run, prev = 1, value
            if run >= 5:
                score += run - 2
            text = "".join("1" if v else "0" for v in line)
            score += 40 * (text.count("10111010000") + text.count("00001011101"))
    for r in range(size - 1):
        for c in range(size - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    dark = sum(map(sum, grid))
    score += abs(dark * 20 // (size * size) - 10) * 10
    return score


def encode(text):
    payload = text.encode("utf-8")
    version = next((v for v in range(1, 11)
                    if len(payload) + (3 if v >= 10 else 2) <= _capacity(v)), None)
    if version is None:
        raise ValueError("内容太长，无法生成二维码")
    codewords = _interleave(_data_codewords(payload, version), version)
    base = _base(version)
    reserved = [[cell is not None for cell in row] for row in base]
    best = None
    for mask in range(8):
        grid = [[bool(cell) for cell in row] for row in base]
        _place(grid, reserved, codewords)
        size = len(grid)
        for r in range(size):
            for c in range(size):
                if not reserved[r][c] and _MASKS[mask](r, c):
                    grid[r][c] = not grid[r][c]
        _write_format_clean(grid, mask, version)
        score = _penalty(grid)
        if best is None or score < best[0]:
            best = (score, grid)
    return best[1]


def _write_format_clean(grid, mask, version):
    """按 ISO/IEC 18004 写入格式信息（两份）与版本信息。"""
    size = len(grid)
    bits = _bch_format(mask)
    _format_top_left(grid, bits)
    for i in range(8):                            # bits 0..7 -> (8, size-1-i)
        grid[8][size - 1 - i] = bool((bits >> i) & 1)
    for i in range(8, 15):                        # bits 8..14 -> (size-15+i, 8)
        grid[size - 15 + i][8] = bool((bits >> i) & 1)
    grid[size - 8][8] = True                      # 暗模块
    if version >= 7:
        vbits = _bch_version(version)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r, c = i // 3, size - 11 + i % 3
            grid[r][c] = bit
            grid[c][r] = bit


@lru_cache(maxsize=32)
def cached_matrix(text):
    """Cache immutable matrices for the selectable LAN links."""
    return tuple(tuple(row) for row in encode(text))
