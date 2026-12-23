"""标准输入输出的 MCP 服务：Claude Desktop、Cherry Studio 这类客户端把它拉起来，就能用同一张工具表。

软件开着时每次都转给它的本机 HTTP 服务：只有它看得到游戏，护栏和账本也在它那里。软件没开就自己查资料。
用法：python src/kibo/channel/server_mcp.py [--dir 通道目录]。客户端里怎么填见 docs/spec/channel.md。
"""
from __future__ import annotations

import argparse
import http.client
import json
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

if __package__ in ("", None):
    sys.path[0] = str(Path(__file__).resolve().parents[3])      # 换掉而不是加上：这个文件夹里有 tools.py、state.py，别挡了别人的

import anyio
import mcp_types as types
import psutil
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from src.kibo.ai_control import DEFAULT_DIR
from src.kibo.channel import audit, guard, server_http, tools

# 这几种要模型换个做法，按出错报给客户端；「没查到」「软件没在看游戏」是正常的答案，不算出错
WRONG = ("bad_params", "no_tool", "not_ready", "refused", "need_user", "busy", "broken")
# 发出去了，没等到回话。动作可能正在做，再来一次就做两遍了
SILENT = "软件开着，但一直没回话。过一会儿再试；还不行就请用户看一眼软件。"
SILENT_MOVE = "已经交给软件了，没等到回话，可能正在做。先用 get_state 看看，别再调一次。"
SILENT_STOP = "没等到回话，不知道停了没有。马上再发一次 stop，同时请用户自己在软件里按停止。"


class Bridge:
    """软件开着就转给它，没开就用自己这份只能查资料的。"""
    connect_s, answer_s, stop_s = 2., 60., 5.

    def __init__(self, folder=DEFAULT_DIR, local=None):
        self.note = Path(folder) / server_http.NOTE
        self.local = local or tools.Channel(audit=audit.Audit(Path(folder)))

    def _app(self, method, path, body=None, who="", silent=SILENT, wait=None):
        """问正开着的软件，返回它的答复；软件没开返回 None。发出去以后没等到回话不算没开：事情可能已经做了，不能自己再做一遍。"""
        try:
            note = json.loads(self.note.read_text(encoding="utf-8"))
            port, token, pid = int(note["url"].rpartition(":")[2]), str(note["token"]), int(note["pid"])
            if not psutil.pid_exists(pid):
                return None
            line = http.client.HTTPConnection("127.0.0.1", port, timeout=self.connect_s)
            line.connect()
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return None
        with closing(line):
            try:
                line.sock.settimeout(wait or self.answer_s)
                line.request(method, path, None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8", "replace"),
                             {"Authorization": f"Bearer {token}", "X-Client": quote(who[:40])})
                got = line.getresponse()
                answer = dict(json.loads(got.read().decode("utf-8")))
            except (OSError, ValueError, TypeError, http.client.HTTPException):
                return {"ok": False, "status": "busy", "text": silent}
        return None if got.status in (401, 403) else {"ok": False, "status": "busy", "text": "软件没说清楚，过一会儿再试。", **answer}   # 令牌是上次的，等于没开

    def listing(self):
        got = self._app("GET", "/tools?format=mcp")
        return got["tools"] if got and got["ok"] else tools.mcp(self.local.tools())

    def call(self, name, args, who):
        tool = tools.find(name)
        moves = tool is not None and tool.risk != tools.LOOK
        silent, wait = (SILENT_STOP, self.stop_s) if moves and tool.name == guard.STOP else (SILENT_MOVE if moves else SILENT, None)
        got = self._app("POST", "/call", {"tool": name, "args": args}, who, silent, wait)
        if got:
            return tools.Reply(got["ok"], got["text"], got["status"], {}, ())
        if moves:
            return tools.Reply(False, "软件没开，做不了。请用户先打开软件。", "not_ready", {}, ())
        return self.local.call(name, args, who)


def build(bridge):
    async def listing(ctx, params):
        rows = await anyio.to_thread.run_sync(bridge.listing)
        return types.ListToolsResult(tools=[types.Tool.model_validate(row) for row in rows])

    async def call(ctx, params):
        client, tool = ctx.session.client_params, tools.find(params.name)
        who, moves = client.client_info.name if client else "", tool is not None and tool.risk != tools.LOOK
        try:
            reply = await anyio.to_thread.run_sync(bridge.call, params.name, params.arguments, who, abandon_on_cancel=moves)
        except anyio.get_cancelled_exc_class():
            if moves:                               # 用户在客户端里点了停止：那头不说话了，人物也得停
                with anyio.move_on_after(5, shield=True):
                    await anyio.to_thread.run_sync(bridge.call, guard.STOP, {}, who, abandon_on_cancel=True)
            raise
        return types.CallToolResult(content=[types.TextContent(type="text", text=reply.text)], is_error=reply.status in WRONG)
    return Server("ok-kibo", title="蓝色星原：旅谣 本机助手", instructions=tools.INTRO, on_list_tools=listing, on_call_tool=call)


async def main(folder):
    server = build(Bridge(folder))
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ok-kibo 的 MCP 服务，由 AI 客户端拉起。")
    parser.add_argument("--dir", default=DEFAULT_DIR, help="通道目录，默认 user_data/ai_control")
    anyio.run(main, parser.parse_args().dir)
