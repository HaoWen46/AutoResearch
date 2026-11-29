# -*- coding: utf-8 -*-
"""给会敲命令的 agent 外壳（Claude Code、Codex、DSH……）当学生用：一条命令 = 学生做一步，打印这一步之后的屏幕。
不用配 MCP 客户端；背后调的是 /mcp/student 的同一批工具，所以注册、登录、预算、限频都和 MCP 方式一样。

  export QIYAN_URL=http://127.0.0.1:8100 QIYAN_AGENT_TOKEN=<AGENT_TOKENS 里的令牌> QIYAN_STUDENT=s01   # 每位学生一个会话名
  python3 tools/synthetic/student_cli.py start_as_student premed_y2 claude-haiku-5.5
  python3 tools/synthetic/student_cli.py reply 我是大二的，学基础医学
  python3 tools/synthetic/student_cli.py press 开始今天的一件事
  python3 tools/synthetic/student_cli.py open_paper 2
  python3 tools/synthetic/student_cli.py answer_tutor 作者说……        # 跳过：answer_tutor --skip
  python3 tools/synthetic/student_cli.py fill_card 假设 作者默认……           # 阅读卡：栏的编号或名字 + 内容
  python3 tools/synthetic/student_cli.py stuck 不知道下一步该按哪个
  python3 tools/synthetic/student_cli.py end_day 一句总结
  python3 tools/synthetic/student_cli.py tools                          # 列出全部工具

只用标准库，python3 直接跑。服务器要开远程模式（AGENT_TOKENS + QIYAN_SELF_URL，见 docs/agents/STUDENT_AGENT.md）。"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

# 工具名 → 位置参数名；最后一个文字参数把剩下的词都收进去，所以不加引号也行
ARGS: dict[str, tuple[str, ...]] = {
    "start_as_student": ("persona", "agent_model"), "look": (), "reply": ("text",), "press": ("label",),
    "open_paper": ("n",), "start_tutor": (), "answer_tutor": ("text",), "finish_tutor": (),
    "fill_card": ("field", "text"), "choose_direction": ("code",), "search_projects": ("keywords",), "pick_project": ("n",),
    "submit_project": (), "stuck": ("reason",), "end_day": ("summary",),
}
INTS = {"n"}
GREEDY = {"text", "label", "keywords", "reason", "summary"}


class Usage(Exception):
    pass


def build_call(argv: list[str]) -> tuple[str, dict]:
    """命令行 → (工具名, 参数)。认不出的工具名、数字参数不是数字都抛 Usage。"""
    if not argv:
        raise Usage("要给一个工具名：" + " / ".join(ARGS))
    name, rest = argv[0], list(argv[1:])
    if name not in ARGS:
        raise Usage(f"没有这个工具：{name}；可用 " + " / ".join(ARGS))
    args: dict = {}
    if "--skip" in rest:
        rest.remove("--skip")
        args["skip"] = True
    keys = ARGS[name]
    for i, key in enumerate(keys):
        if not rest:
            break
        if key in GREEDY and i == len(keys) - 1:
            val, rest = " ".join(rest), []
        else:
            val = rest.pop(0)
        if key in INTS:
            try:
                args[key] = int(val)
            except ValueError:
                raise Usage(f"{name} 的 {key} 要是数字，收到「{val}」") from None
        else:
            args[key] = val
    if rest:
        raise Usage(f"{name} 多了参数：{' '.join(rest)}")
    return name, args


def call(base: str, token: str, session: str, method: str, params: dict | None = None,
         opener=urllib.request.urlopen, timeout: float = 320.0) -> dict:
    req = urllib.request.Request(
        base.rstrip("/") + "/mcp/student", method="POST",
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}", "Mcp-Session-Id": session})
    try:
        with opener(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"error": {"code": e.code, "message": text[:300]}}
    except urllib.error.URLError as e:
        return {"error": {"code": 0, "message": f"连不上服务器：{e.reason}"}}


def run(argv: list[str], env: dict | None = None, opener=urllib.request.urlopen) -> tuple[int, str]:
    """返回 (退出码, 要打印的文字)。0 成功，1 这一步出错（屏幕文字照样打印），2 用法不对。"""
    env = os.environ if env is None else env
    base = env.get("QIYAN_URL") or "http://127.0.0.1:8100"
    token = env.get("QIYAN_AGENT_TOKEN") or ""
    session = env.get("QIYAN_STUDENT") or "default"
    if not token:
        return 2, "先设 QIYAN_AGENT_TOKEN（服务器 AGENT_TOKENS 里的令牌）"
    if argv[:1] == ["tools"]:
        out = call(base, token, session, "tools/list", opener=opener)
        if out.get("error"):
            return 1, f"出错了：{out['error'].get('message')}"
        return 0, "\n".join(f"{t['name']}：{t['description']}" for t in (out.get("result") or {}).get("tools") or [])
    try:
        name, args = build_call(argv)
    except Usage as exc:
        return 2, str(exc)
    out = call(base, token, session, "tools/call", {"name": name, "arguments": args}, opener=opener)
    if out.get("error"):
        return 1, f"出错了：{out['error'].get('message')}"
    res = out.get("result") or {}
    text = "\n".join(c.get("text") or "" for c in res.get("content") or [] if isinstance(c, dict))
    return (1 if res.get("isError") else 0), text


if __name__ == "__main__":
    code, text = run(sys.argv[1:])
    print(text)
    sys.exit(code)
