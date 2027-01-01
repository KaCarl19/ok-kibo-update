"""整份改写的本机 JSON。追加日志、独占新建和需要同步到盘的账目各走原流程。"""
import json
from pathlib import Path
from uuid import uuid4

from apmap.bsm.fsutil import discard, replace


def replace_json(path, value, *, indent=None, newline=None, ensure_ascii=False):
    """先在同一目录写完、关好再替换。要合并旧账的，调用方还要锁住读和改。"""
    path = Path(path)
    text = json.dumps(value, ensure_ascii=ensure_ascii, indent=indent)
    draft = path.with_name(f".{uuid4().hex}.tmp")
    try:
        draft.write_text(text, encoding="utf-8", newline=newline)
        replace(draft, path)              # 有人正看着、杀毒扫着的换不掉。等它看完，最多等一秒
    except BaseException:
        discard(draft)
        raise
