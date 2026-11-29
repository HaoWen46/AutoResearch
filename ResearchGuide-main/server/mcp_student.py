# -*- coding: utf-8 -*-
"""人工学生：让任何 AI agent（Codex / Claude / DSH / 我们自己的 DeepSeek 跑法）像学生一样用启研。

两种传输，工具表只有一份：
  · stdio            `python server/mcp_student.py --base http://127.0.0.1:8100 --token <AGENT_TOKENS 里的令牌>`
                     给 Codex / Claude Desktop / Cursor / DSH 当本地 MCP 服务，自己通过 HTTP 调用正在跑的 API
  · streamable-http  `POST <API>/mcp/student`（Authorization: Bearer <令牌>），服务端要设 QIYAN_SELF_URL
                     工具层仍然通过回环地址调公开接口：限频、预算、每人一把锁都和真人一样

设计纪律：
  · 工具是「学生能做的事」（看屏幕、回一句、按一个按钮、打开第几篇），不是接口清单；agent 看到的文字就是页面上的文案。
  · agent 不知道怎么办时必须调 stuck(原因)：这是产品最值钱的信号，按屏幕聚合在 /api/admin/agent-runs。
  · 每个账号都是 /api/agent/register 开的，带 operator / 人设 / 模型；metrics 的 qiyan_users{kind="synthetic"} 和
    qiyan_agent_* 把它们和真人分开，预算另有 LLM_DAILY_AGENT 按 operator 合计封顶。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PROTOCOL = "2025-06-18"
SERVER = {"name": "researchguide-student", "version": "0.1.0"}
NAV = ["今日", "研读", "项目", "我的", "对话"]
SESSION_TTL = 6 * 3600
PAPER_HEAD, PASSAGE_MAX = 1500, 3000  # 论文页显示开头多少字；带读每题带上那一节原文的前多少字


# ---------------- operator 令牌 ----------------

def _tokens() -> dict[str, str]:
    """AGENT_TOKENS="组名:令牌,组名2:令牌2" → {令牌: 组名}。"""
    out: dict[str, str] = {}
    for part in (os.environ.get("AGENT_TOKENS") or "").split(","):
        part = part.strip()
        if ":" not in part:
            continue
        name, tok = part.split(":", 1)
        name, tok = name.strip(), tok.strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{1,24}", name) and len(tok) >= 8:
            out[tok] = name
    return out


def operator_for(token: str) -> str:
    return _tokens().get(token or "", "")


def token_for(operator: str) -> str:
    return next((t for t, n in _tokens().items() if n == operator), "")


# ---------------- HTTP 传输 ----------------

class ApiError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


class Api:
    """对正在跑的 API 的最小客户端。所有请求带 X-Qiyan-Agent 头，metrics 把它们另计。"""

    def __init__(self, base: str, operator_token: str, operator: str = "", timeout: float = 60.0):
        self.base = base.rstrip("/")
        self.operator_token = operator_token
        self.operator = operator or operator_for(operator_token) or "agent"
        self.timeout = timeout
        self.prefer_stream = True

    def _headers(self, token: str | None, content_type: str | None) -> dict[str, str]:
        h = {"X-Qiyan-Agent": self.operator}
        if content_type:
            h["Content-Type"] = content_type
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def call(self, method: str, path: str, body: Any = None, token: str | None = None,
             raw: bytes | None = None, content_type: str | None = None, timeout: float | None = None) -> Any:
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        ctype = content_type or ("application/json" if body is not None else None)
        req = urllib.request.Request(self.base + path, method=method, data=data, headers=self._headers(token, ctype))
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                payload = resp.read()
                ct = resp.headers.get("content-type") or ""
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
            try:
                detail = json.loads(text).get("detail") or text
            except Exception:
                detail = text
            raise ApiError(e.code, str(detail)[:300])
        except urllib.error.URLError as e:
            raise ApiError(0, f"连不上服务器：{e.reason}")
        if "json" in ct:
            return json.loads(payload.decode("utf-8") or "null")
        return payload

    def sse(self, path: str, body: Any, token: str, timeout: float = 180.0) -> dict:
        """POST 一个 SSE 流，返回 event: result 的 data；event: error 抛 ApiError。"""
        req = urllib.request.Request(self.base + path, method="POST", data=json.dumps(body).encode("utf-8"),
                                     headers=self._headers(token, "application/json"))
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            raise ApiError(e.code, e.read().decode("utf-8", "replace")[:300])
        event, result = "", None
        with resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data = line[5:].strip()
                    if event == "result":
                        result = json.loads(data)
                    elif event == "error":
                        try:
                            msg = json.loads(data).get("error") or data
                        except Exception:
                            msg = data
                        raise ApiError(500, str(msg)[:300])
        if result is None:
            raise ApiError(0, "流结束了但没有结果")
        return result


# ---------------- 学生状态与屏幕 ----------------

class Student:
    def __init__(self) -> None:
        self.uid = ""
        self.token = ""
        self.username = ""
        self.auth_ms = {"register": 0, "signin": 0}
        self.run_id = ""
        self.persona: dict = {}
        self.plan: list[dict] = []
        self.done: list[str] = []
        self.skipped: set[str] = set()
        self.screen = "login"
        self.title = ""
        self.body = ""
        self.buttons: list[tuple[str, Callable[[], str]]] = []
        self.input_hint = ""
        self.conversation_id: str | None = None
        self.onboard_done = False
        self.guide: dict = {}
        self.entered = False
        self.turns = 0
        self.papers: list[dict] = []
        self.paper: dict = {}
        self.kit = ""
        self.tutor: dict = {}
        self.shown_station = ""
        self.tutor_aid = ""
        self.card: dict = {}
        self.kit_spec: dict = {}
        self.direction = ""
        self.projects: list[dict] = []
        self.project: dict = {}
        self.interview: dict = {}
        self.llm_enabled = False
        self.steps = 0
        self.stuck = 0
        self.ended = False
        self.touched = time.time()


class Tools:
    """一个 agent 的一位学生。每个工具：做事 → 更新屏幕 → 返回屏幕文字。"""

    def __init__(self, api: Api):
        self.api = api
        self.s = Student()

    # ---- 对外工具 ----

    def start_as_student(self, persona: str = "", agent_model: str = "") -> dict:
        if self.s.uid and not self.s.ended:
            return self._out("你已经在线了，先 end_day 再换人。")
        op_token = self.api.operator_token
        listing = self.api.call("GET", "/api/agent/personas", token=op_token) or {}
        cards = listing.get("personas") or []
        card = next((c for c in cards if c.get("id") == persona), None) if persona else (cards[0] if cards else None)
        if not card:
            raise ApiError(400, f"没有这个人设：{persona}；可选 {[c.get('id') for c in cards]}")
        # 和真人走同一条路：用户名密码注册（同意隐私说明）→ 退出 → 重新登录。注册、登录坏了，人工学生也进不来。
        op = re.sub(r"[^a-z0-9]", "", str(listing.get("operator") or self.api.operator).lower())[:8] or "agent"
        password = secrets.token_urlsafe(12)
        acc, username, t0 = None, "", time.time()
        for _ in range(5):
            username = f"bot_{op}_{secrets.token_hex(3)}"
            try:
                acc = self.api.call("POST", "/api/auth/register",
                                    {"username": username, "password": password, "nickname": card.get("name") or "", "consent": True})
                break
            except ApiError as exc:
                if exc.status != 409:
                    raise ApiError(exc.status, f"注册没成功：{exc.detail}")
        if not acc:
            raise ApiError(409, "注册没成功：用户名一直撞名")
        t1 = time.time()
        try:
            r = self.api.call("POST", "/api/agent/register",
                              {"persona": card["id"], "agent_model": agent_model or "", "uid": acc["uid"], "session": acc["token"]},
                              token=op_token)
        except ApiError as exc:
            # 号开出来了却没记成人工学生（比如这一小时开得太多）：自己删掉，不留一个会被算成真人的 bot_ 号
            try:
                self.api.call("DELETE", "/api/me", token=acc["token"])
            except ApiError:
                pass
            raise ApiError(exc.status, f"没能记成人工学生：{exc.detail}")
        self.api.call("POST", "/api/auth/logout", token=acc["token"])
        t2 = time.time()
        try:
            back = self.api.call("POST", "/api/auth/signin", {"username": username, "password": password})
        except ApiError as exc:
            raise ApiError(exc.status, f"登录没成功：{exc.detail}")
        s = Student()
        s.uid, s.token, s.run_id, s.username = back["uid"], back["token"], r["run_id"], username
        s.auth_ms = {"register": int((t1 - t0) * 1000), "signin": int((time.time() - t2) * 1000)}
        s.persona, s.plan = r.get("persona") or {}, r.get("plan") or []
        self.s = s
        try:
            h = self.api.call("GET", "/api/health")
            s.llm_enabled = bool((h.get("llm") or {}).get("enabled")) and int(r.get("llm_left") or 0) > 0
        except ApiError:
            s.llm_enabled = False
        self._dialogue_screen(initial=True)
        self._event("step", f"start_as_student:register {s.auth_ms['register']}ms signin {s.auth_ms['signin']}ms")
        card = s.persona
        intro = (f"你现在是「{card.get('name', '')}」。你刚用用户名 {username} 注册了账号、同意了隐私说明，并重新登录。\n{card.get('card', '')}\n"
                 f"你会的：{card.get('knowledge', '')}\n你的风格：{card.get('style', '')}\n"
                 f"今天想做到：{card.get('goal', '')}\n"
                 f"耐心：{card.get('patience', 5)}（每遇到一个看不懂的页面减一，到 0 就 end_day）\n"
                 "规则：只根据屏幕上的文字行动；不知道该做什么就调 stuck 说明原因；今天的目标做完就 end_day。")
        return self._out(intro)

    def look(self) -> dict:
        self._need_student()
        self._event("step", "look")
        if self.s.screen == "tutor":
            self._tutor_screen(full=True)  # 再看一眼：把这一节原文重新给出来
        return self._out()

    def reply(self, text: str) -> dict:
        self._need_student()
        text = (text or "").strip()
        if not text:
            return self._out("你什么也没说。")
        s = self.s
        self._event("step", f"reply@{s.screen}:{text[:80]}")
        if s.screen == "dialogue":
            return self._say_in_dialogue(text)
        if s.screen == "tutor":
            return self.answer_tutor(text)
        if s.screen == "projects" and s.interview.get("session_id") and not s.interview.get("done"):
            return self._interview(answer=text)
        return self._out("这个页面没有输入框，可以按下面的按钮。")

    def press(self, label: str) -> dict:
        self._need_student()
        want = _norm(label)
        self._event("step", f"press@{self.s.screen}:{label[:40]}")
        if not want:
            return self._out("press 要带 label（按钮上的文字）。")
        for lab, fn in self.s.buttons:
            if _norm(lab) == want or (want and _norm(lab).startswith(want) and len(want) >= 2):
                return self._guard(fn)
        if want in [_norm(n) for n in NAV]:
            return self._guard(lambda: self._nav(label))
        return self._out(f"屏幕上没有「{label}」这个按钮。")

    def open_paper(self, n: int = 1) -> dict:
        self._need_student()
        self._event("step", f"open_paper:{n}")
        return self._guard(lambda: self._open_paper(int(n)))

    def start_tutor(self) -> dict:
        self._need_student()
        self._event("step", "start_tutor")
        return self._guard(self._start_tutor)

    def answer_tutor(self, text: str = "", skip: bool = False) -> dict:
        self._need_student()
        self._event("step", f"answer_tutor:{(text or '')[:60]}{' skip' if skip else ''}")
        return self._guard(lambda: self._answer_tutor(text or "", bool(skip)))

    def finish_tutor(self) -> dict:
        self._need_student()
        self._event("step", "finish_tutor")
        return self._guard(self._finish_tutor)

    def fill_card(self, field: str = "", text: str = "") -> dict:
        self._need_student()
        self._event("step", f"fill_card:{(field or '')[:20]}:{(text or '')[:40]}")
        return self._guard(lambda: self._fill_card(field or "", text or ""))

    def choose_direction(self, code: str) -> dict:
        self._need_student()
        self._event("step", f"choose_direction:{code}")
        return self._guard(lambda: self._choose_direction(code))

    def search_projects(self, keywords: str = "") -> dict:
        self._need_student()
        self._event("step", f"search_projects:{keywords[:40]}")
        return self._guard(lambda: self._search_projects(keywords))

    def pick_project(self, n: int = 1) -> dict:
        self._need_student()
        self._event("step", f"pick_project:{n}")
        return self._guard(lambda: self._pick_project(int(n)))

    def submit_project(self) -> dict:
        self._need_student()
        self._event("step", "submit_project")
        return self._guard(self._submit_project)

    def stuck(self, reason: str) -> dict:
        self._need_student()
        self.s.stuck += 1
        self._event("stuck", (reason or "")[:500])
        return self._out("记下了。再看一遍屏幕上的按钮和文字；实在不行就 end_day。")

    def end_day(self, summary: str = "") -> dict:
        self._need_student()
        s = self.s
        r = self.api.call("POST", "/api/agent/run/end", {"uid": s.uid, "run_id": s.run_id, "summary": summary or ""}, token=s.token)
        s.ended = True
        run = r.get("run") or {}
        return {"ok": True, "text": f"今天结束。做完的目标：{run.get('done') or []}；步数 {run.get('steps')}；卡住 {run.get('stuck')} 次。",
                "run": run}

    # ---- 屏幕 ----

    def _out(self, note: str = "") -> dict:
        s = self.s
        s.touched = time.time()
        lines = []
        if note:
            lines.append(note)
        lines.append(f"【屏幕：{s.title or s.screen}】")
        if s.body:
            lines.append(s.body)
        if s.input_hint:
            lines.append(f"（输入框：{s.input_hint}）")
        if s.buttons:
            lines.append("可以按的：" + " ".join(f"[{lab}]" for lab, _ in s.buttons))
        if s.plan:
            todo = [p for p in s.plan if p["id"] not in s.done and p["id"] not in s.skipped]
            skipped = f"，跳过 {len(s.skipped)}" if s.skipped else ""
            if todo:
                lines.append(f"你的目标（{sum(1 for p in s.plan if p['id'] in s.done)}/{len(s.plan)} 已完成{skipped}）：下一项 → {todo[0]['text']}")
            else:
                lines.append(f"今天的目标都做完了{skipped}，可以 end_day。")
        return {"ok": True, "screen": s.screen, "text": "\n".join(lines), "done": list(s.done)}

    def _guard(self, fn: Callable[[], Any]) -> dict:
        try:
            note = fn() or ""
        except ApiError as exc:
            note = f"页面提示：{exc.detail}" if exc.status else f"出错了：{exc.detail}"
        return self._out(note)

    def _nav(self, label: str) -> str:
        want = _norm(label)
        if want == "今日":
            return self._today_screen()
        if want == "研读":
            return self._read_screen()
        if want == "项目":
            return self._projects_screen()
        if want == "我的":
            return self._me_screen()
        if want == "对话":
            self._dialogue_screen()
            return ""
        return f"没有「{label}」这个入口。"

    def _nav_buttons(self, extra: list[tuple[str, Callable[[], str]]] | None = None) -> list[tuple[str, Callable[[], str]]]:
        s = self.s
        out = list(extra or [])
        if s.entered:
            for n in NAV:
                if _norm(n) != _norm(s.title):
                    out.append((n, (lambda lab=n: self._nav(lab))))
        return out

    # 对话 / 首次引导
    def _dialogue_screen(self, initial: bool = False) -> None:
        s = self.s
        h = self.api.call("GET", f"/api/dialogue/history?uid={s.uid}", token=s.token)
        s.guide = h.get("guide") or {}
        s.onboard_done = bool(h.get("onboard_done"))
        msgs = h.get("messages") or []
        last = [m for m in msgs if m.get("role") == "assistant"][-1:] if msgs else []
        text = (last[0]["text"] if last else "") or h.get("welcome_message") or ""
        s.screen, s.title = "dialogue", "对话"
        s.body = text
        s.input_hint = "像和人聊天一样回一句话"
        self._dialogue_buttons([])

    def _dialogue_buttons(self, options: list[str]) -> None:
        s = self.s
        btns: list[tuple[str, Callable[[], str]]] = [(o, (lambda opt=o: self._say_in_dialogue(opt, as_note=True))) for o in options[:6]]
        if not s.entered:
            # 和页面一致：对话页顶上从一开始就有这两个按钮，不用先聊（web/js/chat.js dialogueHead）
            btns.append(("开始今天的一件事", self._enter))
            btns.append(("先挑一篇论文读", self._enter_read))
        s.buttons = self._nav_buttons(btns)

    def _say_in_dialogue(self, text: str, as_note: bool = False) -> Any:
        s = self.s
        reply, options = "", []
        if not s.onboard_done:
            try:
                r = self.api.call("POST", "/api/onboard/message", {"uid": s.uid, "msg": text}, token=s.token, timeout=180)
            except ApiError as exc:
                if exc.status == 400 and "already done" in exc.detail:
                    s.onboard_done = True
                    r = self._turn(text)
                else:
                    raise
        else:
            r = self._turn(text)
        reply = str(r.get("reply") or "")
        options = [str(o) for o in (r.get("options") or []) if o]
        d = r.get("dialogue") if isinstance(r.get("dialogue"), dict) else {}
        for a in (r.get("offered_actions") or d.get("offered_actions") or []):
            lab = a.get("title") if isinstance(a, dict) else str(a)
            if lab and lab not in options:
                options.append(str(lab)[:40])
        if r.get("guide"):
            s.guide = r["guide"]
        if "onboard_done" in r:
            s.onboard_done = bool(r["onboard_done"])
        elif r.get("done"):
            s.onboard_done = True
        s.turns += 1
        s.screen, s.title, s.body = "dialogue", "对话", reply
        areas = [a for a in (s.guide.get("areas") or []) if isinstance(a, dict) and not a.get("known")]
        if areas and not s.guide.get("ready") and not s.onboard_done:
            s.body += "\n（引导还想了解：" + "；".join(f"{a.get('label')}（{a.get('hint')}）" if a.get("hint") else str(a.get("label")) for a in areas[:4]) + "）"
        s.input_hint = "像和人聊天一样回一句话"
        self._dialogue_buttons(options)
        if (s.guide.get("ready") or s.onboard_done) and "guide" not in s.done:
            self._mark_done("guide")
        note = f"你说：{text}" if as_note else ""
        return note if as_note else self._out()

    def _turn(self, text: str) -> dict:
        s = self.s
        body = {"uid": s.uid, "message": text, "conversation_id": s.conversation_id}
        if self.api.prefer_stream and s.llm_enabled:
            try:
                r = self.api.sse("/api/dialogue/stream", body, s.token)
            except ApiError as exc:
                if exc.status in (503, 0, 500):
                    r = self.api.call("POST", "/api/dialogue/turn", body, token=s.token, timeout=180)
                else:
                    raise
        else:
            r = self.api.call("POST", "/api/dialogue/turn", body, token=s.token, timeout=180)
        if r.get("conversation_id"):
            s.conversation_id = r["conversation_id"]
        return r

    def _direction_choices(self, lines: list[str], btns: list) -> None:
        """「还没有方向」时把能选的方向列出来：先用推荐卡（卡片里方向在 card["direction"]），没有就列全部方向。"""
        s = self.s
        found: list[tuple[str, str, str]] = []
        try:
            cards = (self.api.call("GET", f"/api/directions/recommend?uid={s.uid}", token=s.token) or {}).get("cards") or []
        except ApiError:
            cards = []
        for c in cards[:6]:
            d = c.get("direction") if isinstance(c.get("direction"), dict) else c
            code = str(d.get("code") or d.get("id") or "")
            if code:
                found.append((code, str(d.get("name") or d.get("title") or code), str(c.get("why_you") or d.get("blurb") or "")[:60]))
        rest: list[tuple[str, str, str]] = []
        try:
            import planner
            have = {c for c, _, _ in found}
            rest = [(k, v["name"], "") for k, v in planner.DIRECTIONS.items() if k not in have]
        except Exception:
            rest = []
        if found or rest:
            lines.append("还没有方向，先选一个：")
            for code, name, why in found:
                lines.append(f"· {name}（{code}）{('：' + why) if why else ''}（按你说过的推荐）")
                btns.append((f"选方向：{code}", (lambda cd=code: self._choose_direction(cd))))
            if rest:
                lines.append("其它方向：" + "、".join(f"{name}（{code}）" for code, name, _ in rest))
                for code, name, _ in rest:
                    btns.append((f"选方向：{code}", (lambda cd=code: self._choose_direction(cd))))
        else:
            lines.append("还没有方向，去「对话」里说说你感兴趣什么。")

    def _do_enter(self) -> None:
        s = self.s
        self.api.call("POST", "/api/onboard/enter", {"uid": s.uid}, token=s.token)
        s.entered = True
        if "guide" not in s.done:
            s.skipped.add("guide")  # 提前进入：引导算跳过，不再当下一项目标；统计里 done 不含它
        self._mark_done("enter")

    def _enter(self) -> str:
        return self._ask_enter(self._today_screen)

    def _enter_read(self) -> str:
        return self._ask_enter(self._read_screen)

    def _ask_enter(self, then: Callable[[], str]) -> str:
        """和页面一样（web/js/app.js enterApp / confirmEarlyEntry）：引导了解得还不多时先弹一句确认，
        「继续对话」留在对话，「直接进入」才真的进；了解够了直接进。"""
        s = self.s
        try:
            prof = self.api.call("GET", f"/api/onboard/readiness?uid={s.uid}", token=s.token)
        except ApiError:
            prof = None
        if isinstance(prof, dict) and prof.get("ready"):
            self._do_enter()
            return then()

        def go() -> str:
            self._do_enter()
            return then()

        def more() -> str:
            self._dialogue_screen()
            return ""

        lines = ["现在就进入启研吗？"]
        if isinstance(prof, dict):
            lines.append("我们对你的了解还不多。再聊一聊，系统会更懂你的学习基础和阅读需求；你也可以直接进入，之后慢慢补充。")
            missing = [str(a.get("label")) for a in prof.get("areas") or [] if isinstance(a, dict) and not a.get("known") and a.get("label")]
            if missing:
                lines.append("还可以继续对话：" + "、".join(missing) + "。这些都不是必填项。")
        else:
            lines.append("暂时无法确认已了解的信息。你仍可以直接进入，或留在这里继续聊。")
        s.screen, s.title, s.body, s.input_hint = "enter_confirm", "对话（弹窗）", "\n".join(lines), ""
        s.buttons = [("继续对话", more), ("直接进入", go)]
        return ""

    # 今日 / 研读 / 论文
    def _today_screen(self) -> str:
        s = self.s
        if not s.entered:
            self.api.call("POST", "/api/onboard/enter", {"uid": s.uid}, token=s.token)
            s.entered = True
            self._mark_done("enter")
        d = self.api.call("GET", f"/api/daily?uid={s.uid}", token=s.token, timeout=120)
        items = [i for i in (d.get("items") or []) if isinstance(i, dict)][:6]
        if not items and (s.direction or d.get("kit")):
            # 兴趣抓取没东西（本机没联网、或还没采集）：退到这个方向的阅读工具包，论文随仓库自带
            try:
                kits = (self.api.call("GET", "/api/kits") or {}).get("kits") or []
                kit = next((k for k in kits if k.get("direction") == s.direction), None) or (kits[0] if kits else None)
                if kit:
                    s.kit = str(kit["id"])
                    d2 = self.api.call("GET", f"/api/daily?uid={s.uid}&kit={s.kit}", token=s.token, timeout=120)
                    items = [{**i, "card_kit": i.get("card_kit") or s.kit}
                             for i in (d2.get("items") or []) if isinstance(i, dict)][:6]
                    if items:
                        d = {**d2, "note": f"来自工具包「{kit.get('name') or s.kit}」"}
            except ApiError:
                pass
        s.papers = items
        lines = []
        goal = d.get("goal")
        if isinstance(goal, (int, float)) and goal:
            lines.append(f"今天看完 {int(goal)} 篇就算完成（每篇说要不要留下）。")
        elif isinstance(goal, str) and goal:
            lines.append(goal)
        if d.get("error"):
            lines.append(f"提示：{d['error']}")
        if d.get("note"):
            lines.append(str(d["note"]))
        btns: list[tuple[str, Callable[[], str]]] = []
        if not items:
            if s.direction or d.get("kit"):
                lines.append("今天还没有推荐，去「研读」看方向目录。")
            else:
                self._direction_choices(lines, btns)
        for i, it in enumerate(items, 1):
            lines.append(f"{i}. {it.get('title_zh') or it.get('title') or it.get('arxiv_id')}")
            btns.append((f"打开论文 {i}", (lambda k=i: self._open_paper(k))))
        s.screen, s.title, s.body, s.input_hint = "today", "今日", "\n".join(lines), ""
        s.buttons = self._nav_buttons(btns)
        return ""

    def _read_screen(self) -> str:
        """页面的研读页（web/js/app.js renderRead）：「推荐论文」来自 /api/papers/recommend?scene=read——按画像挑的，
        挑不了就是基础列表（方向目录 + 工具包里的经典论文）；列表是空的、又不是「没有匹配」时，退到默认工具包 llm-eval。
        2026-11-28 第一轮 24 位学生看的还是旧的 /api/papers/dir 目录，没走到推荐这一段。"""
        s = self.s
        try:
            rec = self.api.call("GET", f"/api/papers/recommend?uid={s.uid}&scene=read&portrait_id={self._portrait_id()}",
                                token=s.token, timeout=120)
        except ApiError as exc:
            if exc.status == 409:
                raise
            rec = {"status": "basic", "message": "基础列表，个性化暂未完成；可继续阅读或使用搜索", "warnings": []}
        rec = rec if isinstance(rec, dict) else {}
        items = [i for i in (rec.get("items") or []) if isinstance(i, dict)][:8]
        node = ""
        try:
            node = str((self.api.call("GET", f"/api/papers/dir?uid={s.uid}", token=s.token, timeout=60) or {}).get("node") or "")
        except ApiError:
            node = ""
        label = ""
        if node:
            try:
                import interests
                label = interests.direction_name(node)  # 页面上显示的是方向名，不是 110.67 这种编号
            except Exception:
                label = ""
        lines = [f"方向：{label or node or s.direction or '（未选）'}"]
        if rec.get("message"):
            lines.append(str(rec["message"]))
        lines += [str(w) for w in (rec.get("warnings") or []) if w]
        if not items and rec.get("status") != "no_match":
            s.kit = s.kit or "llm-eval"
            k = self._kit_spec()
            items = [{**x, "card_kit": s.kit} for x in (k.get("papers") or []) if isinstance(x, dict)][:8]
            if items:
                lines.append(f"下面是工具包「{k.get('name') or s.kit}」的经典论文。")
        btns: list[tuple[str, Callable[[], str]]] = []
        for i, it in enumerate(items, 1):
            kws = [(w.get("zh") or w.get("en") or "") if isinstance(w, dict) else str(w) for w in (it.get("keywords") or [])[:3]]
            kw = "、".join(w for w in kws if w)
            lines.append(f"{i}. {it.get('title_zh') or it.get('title') or it.get('id')}" + (f"（{kw}）" if kw else ""))
            if it.get("why"):
                lines.append(f"   {str(it['why'])[:160]}")
            btns.append((f"打开论文 {i}", (lambda k=i: self._open_paper(k))))
        s.papers = items
        if not items:
            lines.append("暂未找到符合当前目标的论文，可继续搜索或浏览方向。")
        if not (node or s.direction):
            self._direction_choices(lines, btns)
        s.screen, s.title, s.body, s.input_hint = "read", "研读", "\n".join(lines), ""
        s.buttons = self._nav_buttons(btns)
        return ""

    def _open_paper(self, n: int) -> str:
        s = self.s
        if n < 1 or n > len(s.papers):
            return f"没有第 {n} 篇；屏幕上只有 {len(s.papers)} 篇。"
        it = s.papers[n - 1]
        aid = str(it.get("arxiv_id") or it.get("id") or it.get("paper_id") or "")
        s.paper = {**it, "id": aid}
        # 页面打开论文时带的是这一条自己的工具包（web/js/app.js openCard(aid, kitForCard)，推荐列表里不在工具包的论文是空串），
        # 不沿用上一篇的。带读会话按 (用户, 工具包, 论文) 存：键不一样，同一个账号在页面上就看不到这里开的带读。
        s.kit = str(it.get("card_kit") or it.get("kit") or "")
        text = ""
        try:
            p = self.api.call("GET", f"/api/papers/{aid}", token=s.token, timeout=120)
            if isinstance(p, dict):
                text = str(p.get("text") or p.get("abstract") or p.get("summary") or "")
                s.paper["title"] = p.get("title") or s.paper.get("title")
                s.paper["text"] = str(p.get("text") or "")
        except ApiError as exc:
            text = f"（正文没取到：{exc.detail}）"
        text = text or str(it.get("summary") or it.get("abstract") or "")
        title = s.paper.get("title_zh") or s.paper.get("title") or aid
        s.screen, s.title, s.shown_station = "paper", "论文", ""
        more = (f"\n（全文 {len(text)} 字，这里只显示开头；开始带读后，每道题会带上它问的那一节原文）"
                if len(text) > PAPER_HEAD else "")
        s.body = f"{title}\n{text[:PAPER_HEAD]}{more}".strip()
        s.input_hint = ""
        card = [("写阅读卡", self._open_card)] if self._card_available() else []
        s.buttons = self._nav_buttons([("开始带读", self._start_tutor)] + card + [
                                       ("留下这篇", lambda: self._triage("keep")), ("不留这篇", lambda: self._triage("skip")),
                                       ("返回研读", self._read_screen)])
        return ""

    def _triage(self, verdict: str) -> str:
        """今日的分拣：每篇说要不要留下。"""
        s = self.s
        aid = str(s.paper.get("id") or "")
        if not aid:
            return "先打开一篇论文。"
        self.api.call("POST", "/api/daily/triage", {"uid": s.uid, "kit": s.kit or "", "arxiv_id": aid, "verdict": verdict,
                                                     "why": "留着以后读" if verdict == "keep" else "暂时不看",
                                                     "title": str(s.paper.get("title") or "")}, token=s.token, timeout=60)
        return "留下了这篇。" if verdict == "keep" else "跳过了这篇。"

    # 带读
    def _start_tutor(self) -> str:
        s = self.s
        if not s.paper.get("id"):
            return "先打开一篇论文。"
        # 不在工具包里的论文，页面发的是 kit=""（服务端 tutor._require 接受空串）；原来这里会拿第一个工具包顶上。
        r = self.api.call("POST", f"/api/tutor/{s.paper['id']}/start", {"uid": s.uid, "kit": s.kit or "", "restart": False},
                          token=s.token, timeout=240)
        s.tutor = r.get("session") if isinstance(r.get("session"), dict) else r
        s.tutor_aid = str(s.paper["id"])
        return self._tutor_screen()

    def _current_q(self) -> dict | None:
        """当前要答的题：session.cur 指向的那道；答完所有题（cur ≥ total）就没有了，只能交卷。"""
        t = self.s.tutor or {}
        qs = [q for q in (t.get("slots") or t.get("questions") or t.get("items") or []) if isinstance(q, dict) and q.get("qid")]
        if not qs:
            return None
        cur = t.get("cur")
        if isinstance(cur, int):
            return qs[cur] if 0 <= cur < len(qs) else None
        return next((q for q in qs if (q.get("status") or "pending") == "pending"), None)

    def _station_text(self, q: dict) -> tuple[str, str, int]:
        """这道题问的那一节原文。页面上论文全文就在题目旁边，点「看原文这一节」滚到那一节（web/js/app.js tutorPanel）；
        这里给那一节开头 PASSAGE_MAX 字，返回 (节名, 原文, 这一节没显示的字数)。"""
        s = self.s
        text = str(s.paper.get("text") or "")
        sts = [x for x in ((s.tutor or {}).get("stations") or []) if isinstance(x, dict)]
        st = next((x for x in sts if x.get("key") == q.get("station")), None)
        if not text or not st:
            return "", "", 0
        start = max(0, int(st.get("start") or 0))
        later = sorted(int(x.get("start") or 0) for x in sts if int(x.get("start") or 0) > start)
        end = later[0] if later else len(text)
        shown = text[start:min(end, start + PASSAGE_MAX)].strip()
        return str(st.get("label") or st.get("key") or ""), shown, max(0, end - start - PASSAGE_MAX)

    def _tutor_screen(self, full: bool = False) -> str:
        s = self.s
        q = self._current_q()
        t = s.tutor or {}
        lines = [f"带读：{s.paper.get('title_zh') or s.paper.get('title') or s.paper.get('id')}"]
        if isinstance(t.get("cur"), int) and t.get("total"):
            lines.append(f"第 {min(int(t['cur']) + 1, int(t['total']))} / {t['total']} 题")
        if t.get("note") or t.get("notice"):
            lines.append(str(t.get("note") or t.get("notice")))
        if q:
            label, passage, rest = self._station_text(q)
            if passage and (full or s.shown_station != str(q.get("station") or "")):
                lines.append(f"—— 原文「{label}」这一节" + (f"（开头 {PASSAGE_MAX} 字，后面还有 {rest} 字没显示）" if rest else "") + " ——")
                lines.append(passage)
                lines.append("—— 原文到这里 ——")
                s.shown_station = str(q.get("station") or "")
            elif passage:
                lines.append(f"（这题问的还是原文「{label}」这一节，上面给过；想再看一遍就 look）")
            lines.append(f"问题（{q.get('qid')}）：{q.get('question') or ''}")
            if q.get("hint"):
                lines.append(f"提示：{q['hint']}")
            if q.get("feedback") or q.get("note"):
                lines.append(f"上次反馈：{q.get('feedback') or q.get('note')}")
            # 页面在这句下面还逐条列出缺什么，再折叠一栏「判卷依据」（web/js/app.js tutorPanel）。
            # 2026-11-28 两轮学生只看得到上面那一句，12/24 位说「判卷不说缺什么」，其实是这里没照页面打出来。
            for m in [str(x) for x in (q.get("missing") or []) if x][:6]:
                lines.append(f"还缺：{m}")
            reasons = [str(x) for x in (q.get("reasons") or []) if x][:6]
            if reasons and full:
                lines.append("判卷依据：")
                lines.extend(f"· {x}" for x in reasons)
            elif reasons:
                lines.append(f"（「判卷依据」{len(reasons)} 条折叠着，想看就 look）")
        else:
            lines.append("没有待答的问题了，可以交卷。")
        s.screen, s.title, s.body = "tutor", "带读", "\n".join(lines)
        s.input_hint = "把你的回答写出来（可以说不知道）"
        # 和页面一样：答错过一次（或这题本来就可跳）才有「跳过」
        can_skip = bool(q) and (bool(q.get("skippable")) or int(q.get("attempts") or 0) >= 1)
        s.buttons = self._nav_buttons(([("跳过这题", lambda: self._answer_tutor("", True))] if can_skip else []) + [("交卷", self._finish_tutor),
                                       ("返回论文", lambda: self._open_paper(s.papers.index(next((p for p in s.papers if str(p.get('arxiv_id') or p.get('id') or p.get('paper_id')) == s.paper.get('id')), s.papers[0])) + 1) if s.papers else "")])
        return ""

    def _answer_tutor(self, text: str, skip: bool) -> str:
        s = self.s
        q = self._current_q()
        if not q:
            return "没有待答的问题，可以交卷。"
        body = {"uid": s.uid, "kit": s.kit, "qid": q["qid"], "answer": text[:2000], "skip": skip, "rev": int((s.tutor or {}).get("rev") or 0)}
        r = self.api.call("POST", f"/api/tutor/{s.paper['id']}/turn", body, token=s.token, timeout=240)
        v = r.get("verdict") or {}
        if isinstance(r.get("session"), dict):
            s.tutor = r["session"]
        note = ""
        if v:
            note = f"判卷：{'通过' if v.get('pass') else '没过'}；{v.get('feedback') or v.get('note') or ''}".strip("；")
        self._tutor_screen()
        return note

    def _finish_tutor(self) -> str:
        s = self.s
        r = self.api.call("POST", f"/api/tutor/{s.paper['id']}/finish", {"uid": s.uid, "kit": s.kit}, token=s.token, timeout=120)
        self._mark_done("tutor")
        sess = r.get("session") if isinstance(r.get("session"), dict) else {}
        slots = [q for q in (sess.get("slots") or []) if isinstance(q, dict)]
        passed = sum(1 for q in slots if (q.get("status") or "") in ("pass", "passed", "ok"))
        lines = ["带读交卷了。"]
        if slots:
            lines.append(f"通过 {passed} / {len(slots)} 题。")
        if sess.get("notice"):
            lines.append(str(sess["notice"]))
        # 页面上读完后的按钮是「去填阅读卡」（web/js/app.js tutorPanel → finishTutor → renderCard 的 onPrefill）：
        # 按了以后切到这篇的阅读卡表单，带读里通过的答案搬进还空着的栏，表单顶上两句话说这张卡还没交、搬了哪几栏。
        # 交卷返回里的 review / missing 是阅读卡的验收项名，页面不印（2026-11-29 读者小组 6/6 看不出那几行是什么；
        # 2026-11-28 的 24 位学生里 4 位把它当成「带读没通过」）：这里也不打，空着哪几栏表单上看得到。
        prefill = r.get("prefill") if isinstance(r.get("prefill"), dict) else {}
        if self._card_available():
            if slots:
                lines.append("没过的不用重答。")
            try:
                self._open_card(prefill)
                lines.append("页面带你到了这篇的阅读卡表单，顶上写着：这是这篇的阅读卡，还没交。")
                lines.append(self._prefill_line(prefill))
                return "\n".join(lines)
            except ApiError as exc:
                lines.append(f"（阅读卡没打开：{exc.detail}）")
        else:
            # 这篇不在阅读卡工具包里：页面（web/js/app.js tutorPanel，hasCard === false）不提阅读卡，
            # 交卷后写「这篇读完了，已交卷。」「N 题过了 M 题。带读不设及格线，交卷就算读完。」，
            # 没过的题折叠在「看没过的 K 题」里，下面一个按钮「回研读换一篇」。
            # 交卷返回里的 missing 是阅读卡的栏，页面在这种论文上不显示，这里也不打。
            lines.append("页面上写着：这篇读完了，已交卷。")
            if slots:
                lines.append(f"{len(slots)} 题过了 {passed} 题。带读不设及格线，交卷就算读完。")
                if len(slots) > passed:
                    lines.append(f"（「看没过的 {len(slots) - passed} 题」折叠着。）")
            lines.append("这篇没有阅读卡要填，带读这一项到这里算做完。可以按「回研读换一篇」。")
        s.screen, s.title = "tutor_done", "带读结束"
        s.body = "\n".join(lines)
        s.input_hint = ""
        s.buttons = self._nav_buttons([("回研读换一篇", self._read_screen)])
        return ""

    # 阅读卡
    def _prefill_line(self, prefill: dict) -> str:
        """阅读卡表单顶上第二句，和页面 web/js/app.js tutorPrefillLine 一字不差：搬进来了哪几栏（按表单的栏序）。
        卡里已经写了别的栏不动，也不算搬进来。要在 _open_card(prefill) 之后调。"""
        c = self.s.card
        order = [str(f.get("key")) for f in c.get("spec") or []]
        label = {str(f.get("key")): str(f.get("label") or f.get("key")) for f in c.get("spec") or []}
        keys = [str(k) for k, v in (prefill or {}).items() if v]
        filled = [k for k in keys if (c.get("fields") or {}).get(k) == str(prefill[k])]
        kept = [k for k in keys if k not in filled]
        filled.sort(key=lambda k: order.index(k) if k in order else len(order))
        submit = "交新一版" if c.get("version") else "交这张卡"
        tail = f"空着的栏你来补，补完点最下面的「{submit}」。"
        if not filled and not kept:
            return f"带读里没有通过的答案可以搬过来，这张卡每一栏都要你来填。补完点最下面的「{submit}」。"
        if not filled:
            return f"你在带读里通过的答案没有搬进来：那几栏你已经写了别的，没有动。{tail}"
        return f"你在带读里通过的 {len(filled)} 个答案已经搬进来了（{'、'.join(label.get(k, k) for k in filled)}），可以改。{tail}"

    def _open_card(self, prefill: dict | None = None) -> str:
        """这篇论文的阅读卡表单：七栏 + 矩阵维度（web/js/app.js paintForm）。上一版交过的内容会带出来；
        prefill 是带读里答对的栏，只填进还空着的栏（页面 applyTutorPrefill 也不盖掉已经写了的）。"""
        s = self.s
        aid = str(s.paper.get("id") or "")
        if not aid:
            return "先打开一篇论文。"
        if not self._card_available():
            return "这篇不能交阅读卡。"
        if s.card.get("aid") != aid:
            r = self.api.call("GET", f"/api/cards?uid={s.uid}&kit={s.kit}", token=s.token) or {}
            k = self._kit_spec()
            prev = next((c for c in (r.get("cards") or []) if isinstance(c, dict) and str(c.get("arxiv_id")) == aid), None) or {}
            s.card = {"aid": aid, "spec": [f for f in (r.get("fields") or []) if isinstance(f, dict) and f.get("key")],
                      "dimensions": [d for d in (k.get("dimensions") or []) if isinstance(d, dict) and d.get("key")],
                      "fields": {str(a): str(b) for a, b in (prev.get("fields") or {}).items() if b},
                      "dims": {str(a): str(b) for a, b in (prev.get("dims") or {}).items() if b},
                      "version": int(prev.get("version") or 0), "status": str(prev.get("status") or ""),
                      "review": prev.get("review") if isinstance(prev.get("review"), dict) else None, "prev_passed": None}
        for key, val in (prefill or {}).items():
            if val and not (s.card["fields"].get(key) or "").strip():
                s.card["fields"][str(key)] = str(val)
        return self._card_screen()

    def _kit_spec(self) -> dict:
        s = self.s
        if not s.kit:
            return {}
        if s.kit_spec.get("id") != s.kit:
            try:
                k = self.api.call("GET", f"/api/kits/{s.kit}", token=s.token)
            except ApiError:
                k = {}
            s.kit_spec = k if isinstance(k, dict) and k.get("id") == s.kit else {"id": s.kit}
        return s.kit_spec

    def _card_available(self) -> bool:
        """页面只给工具包里列出的论文开阅读卡：web/js/app.js 里 showCard = !isLocal && kit.papers 里有这篇；
        别的论文「或：写阅读卡」是灰的（title：这篇不能交阅读卡）。接口本身不拦，所以这里要自己照页面拦。"""
        s = self.s
        aid = str(s.paper.get("id") or "")
        if not aid or aid.startswith("local:"):
            return False
        return any(isinstance(p, dict) and str(p.get("arxiv_id")) == aid for p in (self._kit_spec().get("papers") or []))

    def _card_need_dims(self) -> int:
        return max(3, len(self.s.card.get("dimensions") or []) - 2)  # 和 reading.review_card 同一条规则

    def _card_screen(self, passage: tuple[str, str, int] | None = None) -> str:
        s = self.s
        c = s.card
        lines = [f"阅读卡：{s.paper.get('title_zh') or s.paper.get('title') or s.paper.get('id')}"]
        rv = c.get("review")
        if rv:
            head = "合格" if c.get("status") == "pass" else "还差一点"
            lines.append(f"上次交的结果：{head} · 第 {c.get('version')} 版，过了 {rv.get('passed')} / {rv.get('total')} 条。")
            if c.get("prev_passed") is not None and rv.get("passed") is not None:
                d = int(rv["passed"]) - int(c["prev_passed"])
                lines.append(f"比上一版多过 {d} 条。" if d > 0 else (f"比上一版少了 {-d} 条。" if d < 0 else "和上一版过的条数一样。"))
            for ch in rv.get("checks") or []:
                where = f"（{ch.get('where')}）" if ch.get("where") else ""
                lines.append(f"  {'✓' if ch.get('pass') else '!'} {ch.get('label')}{where}：{ch.get('note') or ''}")
            if c.get("status") == "pass":
                lines.append("这张卡记进了你的账本，会出现在对比表里。")
            elif rv.get("next_step"):
                lines.append(str(rv["next_step"]))
        if passage and passage[1]:
            label, shown, rest = passage
            lines.append(f"—— 原文「{label}」" + (f"（{PASSAGE_MAX} 字，后面还有 {rest} 字没显示）" if rest else "") + " ——")
            lines.append(shown)
            lines.append("—— 原文到这里 ——")
        lines.append("表单（带「原句」的栏要从原文一字不差地贴一整句；「只能你自己写」的栏写 10–160 字，不能照抄原文）：")
        for i, f in enumerate(c.get("spec") or [], 1):
            val = (c["fields"].get(f["key"]) or "").strip()
            own = "（只能你自己写）" if f.get("own") else ""
            lines.append(f"{i}. {f.get('label')}{own}：{val}" if val else f"{i}. {f.get('label')}{own}：（空）　提示：{f.get('hint') or ''}")
        dims = c.get("dimensions") or []
        if dims:
            lines.append(f"矩阵维度（和别的论文对比用，至少填 {self._card_need_dims()} 个）：")
        for j, d in enumerate(dims):
            val = (c["dims"].get(d["key"]) or "").strip()
            opt = ("　只能选：" + " / ".join(str(o) for o in d["options"])) if d.get("options") else ""
            lines.append(f"{chr(97 + j)}. {d.get('label')}：{val}" if val else f"{chr(97 + j)}. {d.get('label')}：（空）　提示：{d.get('hint') or ''}{opt}")
        lines.append("填一栏用 fill_card（栏的编号或名字 + 内容）；填完按下面的按钮交。没合格也会记一版，改了可以再交。")
        s.screen, s.title, s.body = "card", "阅读卡", "\n".join(lines)
        s.input_hint = ""
        btns: list[tuple[str, Callable[[], str]]] = [("交新一版" if c.get("version") else "交这张卡", self._submit_card)]
        for label, start, end in self._card_parts():
            btns.append((f"看原文：{label}", (lambda a=label, b=start, e=end: self._card_passage(a, b, e))))
        btns.append(("返回论文", self._back_to_paper))
        s.buttons = self._nav_buttons(btns)
        return ""

    def _card_parts(self) -> list[tuple[str, int, int]]:
        """表单旁边能翻到的原文段落：带读分好的各站；没带读过就给开头和结尾（参考文献之前）。"""
        s = self.s
        text = str(s.paper.get("text") or "")
        if not text:
            return []
        sts = sorted((x for x in ((s.tutor or {}).get("stations") or []) if isinstance(x, dict)), key=lambda x: int(x.get("start") or 0))
        if sts and s.tutor_aid == s.card.get("aid"):
            out, seen = [], set()
            for i, st in enumerate(sts):
                label = str(st.get("label") or st.get("key") or "")
                if not label or label in seen:
                    continue
                seen.add(label)
                start = max(0, int(st.get("start") or 0))
                end = int(sts[i + 1].get("start") or len(text)) if i + 1 < len(sts) else int(st.get("end") or len(text))
                out.append((label, start, max(start, end)))
            if out:
                return out
        refs = re.search(r"^references\b", text, re.I | re.M)
        cut = refs.start() if refs else len(text)
        return [("开头", 0, min(cut, PASSAGE_MAX)), ("结尾", max(0, cut - PASSAGE_MAX), cut)]

    def _card_passage(self, label: str, start: int, end: int) -> str:
        text = str(self.s.paper.get("text") or "")
        shown = text[start:min(end, start + PASSAGE_MAX)].strip()
        return self._card_screen((label, shown, max(0, end - start - PASSAGE_MAX)))

    def _back_to_paper(self) -> str:
        s = self.s
        aid = s.paper.get("id")
        for i, p in enumerate(s.papers, 1):
            if str(p.get("arxiv_id") or p.get("id") or p.get("paper_id")) == aid:
                return self._open_paper(i)
        return self._read_screen()

    def _fill_card(self, field: str, text: str) -> str:
        s = self.s
        c = s.card
        if s.screen != "card" or not c.get("aid"):
            return "现在不在阅读卡上：先打开一篇论文按「写阅读卡」，或者带读交卷。"
        want = _norm(field)
        if not want:
            return "fill_card 要说填哪一栏：栏的编号（1–7、a–g）或名字，再加内容。"
        spec, dims = c.get("spec") or [], c.get("dimensions") or []
        value = (text or "").strip()[:2000]
        for i, f in enumerate(spec, 1):
            names = {str(i), _norm(f["key"]), _norm(str(f.get("label") or "")), _norm(str(f.get("label") or "").replace("·", ""))}
            if want in names:
                c["fields"][f["key"]] = value
                self._card_screen()
                return f"「{f.get('label')}」填好了。" if value else f"「{f.get('label')}」清空了。"
        for j, d in enumerate(dims):
            if want in {chr(97 + j), _norm(d["key"]), _norm(str(d.get("label") or ""))}:
                opts = [str(o) for o in (d.get("options") or [])]
                if value and opts and value not in opts:
                    self._card_screen()
                    return f"「{d.get('label')}」只能选：{' / '.join(opts)}。"
                c["dims"][d["key"]] = value
                self._card_screen()
                return f"「{d.get('label')}」填好了。" if value else f"「{d.get('label')}」清空了。"
        self._card_screen()
        return f"阅读卡上没有「{field}」这一栏；看屏幕上的编号和名字。"

    def _submit_card(self) -> str:
        s = self.s
        c = s.card
        if not c.get("aid"):
            return "先打开阅读卡。"
        body = {"uid": s.uid, "kit": s.kit, "arxiv_id": c["aid"], "fields": dict(c["fields"]), "dims": dict(c["dims"]), "decision_log": []}
        card = self.api.call("POST", "/api/cards", body, token=s.token, timeout=240)
        rv = card.get("review") if isinstance(card.get("review"), dict) else {}
        c.update(version=int(card.get("version") or 0), status=str(card.get("status") or ""), review=rv, prev_passed=card.get("prev_passed"))
        self._mark_done("card")
        self._card_screen()
        return "交上去了。" + ("合格。" if c["status"] == "pass" else "还差一点，看每一条的说明，改了可以再交。")

    # 方向
    def _choose_direction(self, code: str) -> str:
        s = self.s
        code = (code or "").strip()
        m = re.search(r"[：:]\s*([a-z_]+)\s*$", code)  # 「选方向：ai」整段按钮文字也认
        if m:
            code = m.group(1)
        try:
            import planner
            if code not in planner.DIRECTIONS:
                code = next((k for k, v in planner.DIRECTIONS.items() if v["name"] == code or code in v["name"]), code)
        except Exception:
            pass
        self.api.call("POST", "/api/directions/choose", {"uid": s.uid, "code": code}, token=s.token)
        s.direction = code
        # 页面选方向（web/js/app.js chooseDirection）还会把「当前方向」写进这份画像的 trail；
        # 研读目录、今日推荐认的是 trail.dir，只调上面那个接口，研读会一直说「这个方向还没有目录」。
        node = ""
        try:
            import planner
            node = str(planner.LEGACY_DIR.get(code) or "")
        except Exception:
            node = ""
        if node:
            pid = self._portrait_id()
            prev = self.api.call("GET", f"/api/projects/{pid}/trail", token=s.token)
            prev = prev if isinstance(prev, dict) else {}
            dirs = [str(d) for d in prev.get("dirs") or [] if d]
            if node not in dirs:
                dirs.append(node)
            self.api.call("PUT", f"/api/projects/{pid}/trail",
                          {"data": {**prev, "code": code, "dir": node, "done": [], "tasks": {}, "dirs": dirs, "sel": [node]}}, token=s.token)
        return self._today_screen() or f"选了方向：{code}"

    def _portrait_id(self) -> str:
        s = self.s
        try:
            ps = (self.api.call("GET", f"/api/portraits?uid={s.uid}", token=s.token) or {}).get("portraits") or []
        except ApiError:
            return "default"
        return next((str(p["id"]) for p in ps if isinstance(p, dict) and p.get("active") and p.get("id")), "default")

    # 项目（边学边练）
    def _projects_screen(self) -> str:
        s = self.s
        if s.interview.get("session_id") and not s.interview.get("done"):
            return self._interview_screen()
        if s.projects:
            return self._project_list_screen()
        return self._search_projects("")

    def _search_projects(self, keywords: str) -> str:
        s = self.s
        body = {"uid": s.uid, "direction": s.direction or "", "keywords": keywords or ""}
        r = self.api.call("POST", "/api/projects/search", body, token=s.token, timeout=180)
        s.projects = [p for p in (r.get("items") or []) if isinstance(p, dict)][:6]
        if r.get("session_id") and r.get("question"):
            s.interview = {"session_id": r["session_id"], "question": r["question"], "options": r.get("options") or [], "done": bool(r.get("done"))}
            if not s.projects:
                return self._interview_screen()
        return self._project_list_screen(r.get("note") or "")

    def _project_list_screen(self, note: str = "") -> str:
        s = self.s
        lines = [note] if note else []
        btns: list[tuple[str, Callable[[], str]]] = []
        for i, p in enumerate(s.projects, 1):
            lines.append(f"{i}. {p.get('name') or p.get('title') or p.get('id')}：{str(p.get('summary') or p.get('why') or p.get('desc') or '')[:80]}")
            btns.append((f"挑第 {i} 个", (lambda k=i: self._pick_project(k))))
        if not s.projects:
            lines.append("没有搜到项目。可以换个关键词再搜。")
        if s.project.get("id"):
            lines.append(f"已选项目：{s.project.get('name') or s.project.get('id')}")
            btns.append(("交作品（示例 zip）", self._submit_project))
        btns.append(("换个关键词搜", lambda: self._search_projects("入门")))
        s.screen, s.title, s.body = "projects", "项目", "\n".join(lines)
        s.input_hint = "想搜什么项目（关键词）" if not s.interview.get("session_id") else ""
        s.buttons = self._nav_buttons(btns)
        return ""

    def _interview_screen(self) -> str:
        s = self.s
        iv = s.interview
        lines = [str(iv.get("question") or "")]
        btns: list[tuple[str, Callable[[], str]]] = []
        for o in iv.get("options") or []:
            if isinstance(o, dict) and o.get("label"):
                btns.append((str(o["label"]), (lambda oid=str(o.get("id") or ""): self._interview(option_id=oid))))
        s.screen, s.title, s.body = "projects", "项目", "\n".join(lines)
        s.input_hint = "回答这个问题"
        s.buttons = self._nav_buttons(btns)
        return ""

    def _interview(self, answer: str = "", option_id: str = "") -> Any:
        s = self.s
        r = self.api.call("POST", "/api/projects/interview",
                          {"uid": s.uid, "session_id": s.interview.get("session_id", ""), "answer": answer, "option_id": option_id},
                          token=s.token, timeout=120)
        if r.get("done"):
            s.interview = {**s.interview, "done": True}
            note = self._search_projects(answer or "")
            return self._out(note) if answer else note
        s.interview = {"session_id": r.get("session_id") or s.interview.get("session_id"), "question": r.get("question"),
                       "options": r.get("options") or [], "done": False}
        note = self._interview_screen()
        return self._out(note) if answer else note

    def _pick_project(self, n: int) -> str:
        s = self.s
        if n < 1 or n > len(s.projects):
            return f"没有第 {n} 个；屏幕上只有 {len(s.projects)} 个。"
        p = s.projects[n - 1]
        r = self.api.call("POST", "/api/projects/pick", {"uid": s.uid, "id": str(p.get("id"))}, token=s.token)
        s.project = {**p, **(r if isinstance(r, dict) else {}), "id": str((r or {}).get("id") or p.get("id"))}
        return self._project_list_screen(f"选定了：{s.project.get('name') or s.project.get('id')}。可以交作品。")

    def _submit_project(self) -> str:
        s = self.s
        pid = str(s.project.get("id") or "")
        if not pid:
            return "先挑一个项目。"
        blob = self.api.call("GET", f"/api/projects/{pid}/sample.zip?uid={s.uid}", token=s.token, timeout=120)
        if not isinstance(blob, (bytes, bytearray)):
            return "示例作品没取到。"
        portrait = ""
        try:
            ps = (self.api.call("GET", f"/api/portraits?uid={s.uid}", token=s.token) or {}).get("portraits") or []
            portrait = next((str(p.get("id")) for p in ps if p.get("active")), "")
        except ApiError:
            portrait = ""
        r = self.api.call("POST", f"/api/projects/{pid}/submit?uid={s.uid}&portrait={portrait}", raw=bytes(blob),
                          content_type="application/zip", token=s.token, timeout=300)
        self._mark_done("project")
        s.screen, s.title = "project_review", "评阅"
        s.body = f"交上去了。评阅：{json.dumps(r, ensure_ascii=False)[:800]}"
        s.input_hint = ""
        s.buttons = self._nav_buttons([("回项目", self._project_list_screen)])
        return ""

    # 我的
    def _me_screen(self) -> str:
        s = self.s
        me = self.api.call("GET", "/api/auth/me", token=s.token)
        facts = []
        try:
            facts = (self.api.call("GET", f"/api/me/facts?uid={s.uid}", token=s.token) or {}).get("facts") or []
        except ApiError:
            facts = []
        lines = [f"昵称：{me.get('nickname')}  用户名：{me.get('username')}  今天还能让模型回答 {me.get('llm_left')} 次",
                 f"网站记住的关于你的事：{len(facts)} 条"]
        for f in facts[:8]:
            if isinstance(f, dict):
                lines.append(f"· {f.get('key') or ''}：{str(f.get('value') or '')[:60]}")
        s.screen, s.title, s.body, s.input_hint = "me", "我的", "\n".join(lines), ""
        s.buttons = self._nav_buttons([])
        return ""

    # ---- 记录 ----

    def _mark_done(self, pid: str) -> None:
        s = self.s
        if pid in s.done:
            return
        s.done.append(pid)
        self._event(f"done:{pid}", pid)

    def _event(self, kind: str, detail: str) -> None:
        s = self.s
        if not s.uid or not s.run_id:
            return
        if kind == "step":
            s.steps += 1
        try:
            self.api.call("POST", "/api/agent/event", {"uid": s.uid, "run_id": s.run_id, "kind": kind, "screen": s.screen, "detail": detail},
                          token=s.token, timeout=20)
        except ApiError:
            pass

    def _need_student(self) -> None:
        if not self.s.uid or self.s.ended:
            raise ApiError(0, "还没上线：先 start_as_student")


def _norm(x: str) -> str:
    return re.sub(r"[\s（）()：:「」\[\]]", "", (x or "")).lower()


# ---------------- 工具表 ----------------

def _persona_ids() -> str:
    try:
        import personas
        return " / ".join(p["id"] for p in personas.PERSONAS)
    except Exception:                                                   # noqa: BLE001  stdio 单文件拷走时没有 personas.py
        return "见 GET /api/agent/personas"


TOOLS: list[dict] = [
    {"name": "start_as_student",
     "description": "以一个学生人设上线：用户名密码注册一个新账号、退出、再登录。返回人设卡、今天的目标和第一个屏幕。persona 是人设 id（" + _persona_ids() + "）；不填用第一张。",
     "inputSchema": {"type": "object", "properties": {"persona": {"type": "string"}, "agent_model": {"type": "string", "description": "你是什么模型，例如 deepseek-v4.1、gpt-5-codex"}}}},
    {"name": "look", "description": "再看一眼当前屏幕（文字、可按的按钮、输入框、你的目标）。", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "reply", "description": "在当前屏幕的输入框里说一句话（对话、带读作答、项目问答都用它）。",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "press", "description": "按屏幕上「可以按的」里的一个按钮，按它的文字。", "inputSchema": {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}},
    {"name": "open_paper", "description": "打开屏幕上列出的第 n 篇论文。", "inputSchema": {"type": "object", "properties": {"n": {"type": "integer", "default": 1}}}},
    {"name": "start_tutor", "description": "对当前打开的论文开始带读（网站会出题）。", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "answer_tutor", "description": "回答带读的当前问题；skip=true 跳过这题。",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "skip": {"type": "boolean", "default": False}}}},
    {"name": "finish_tutor", "description": "带读交卷。", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "fill_card", "description": "在阅读卡表单里填一栏：field 是栏的编号（1–7、a–g）或名字，text 是内容；text 留空就是清空这一栏。",
     "inputSchema": {"type": "object", "properties": {"field": {"type": "string"}, "text": {"type": "string"}}, "required": ["field"]}},
    {"name": "choose_direction", "description": "选一个研究方向（屏幕上「选方向：xx」里的代码）。", "inputSchema": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}},
    {"name": "search_projects", "description": "在「项目」里按关键词搜项目。", "inputSchema": {"type": "object", "properties": {"keywords": {"type": "string"}}}},
    {"name": "pick_project", "description": "选定屏幕上列出的第 n 个项目。", "inputSchema": {"type": "object", "properties": {"n": {"type": "integer", "default": 1}}}},
    {"name": "submit_project", "description": "把示例作品（zip）交给当前选定的项目，看评阅。", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "stuck", "description": "不知道该做什么、看不懂屏幕时一定要调：说明卡在哪。", "inputSchema": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
    {"name": "end_day", "description": "今天结束（目标做完了，或者耐心用完了）。可附一句总结。", "inputSchema": {"type": "object", "properties": {"summary": {"type": "string"}}}},
]

INSTRUCTIONS = ("你是一个来用「启研」的学生，不是助手。先 start_as_student 拿到人设和目标；之后只根据屏幕文字行动：reply 说话，"
                "press 按按钮，open_paper 打开论文。看不懂就 stuck 说明原因；目标做完或耐心用完就 end_day。不要猜接口，不要编造屏幕上没有的东西。")


def _pick(a: dict, *keys: str, default: Any = "") -> Any:
    """agent 常把参数名写歪（label 写成 text/button，code 写成 direction）：认下来，别把它算成产品的卡点。"""
    for k in keys:
        if k in a and a[k] not in (None, ""):
            return a[k]
    return default


def dispatch(tools: Tools, name: str, args: dict) -> dict:
    a = args or {}
    if name == "start_as_student":
        return tools.start_as_student(str(a.get("persona") or ""), str(a.get("agent_model") or ""))
    if name == "look":
        return tools.look()
    if name == "reply":
        return tools.reply(str(_pick(a, "text", "message", "msg", "content", "answer")))
    if name == "press":
        return tools.press(str(_pick(a, "label", "button", "text", "name")))
    if name == "open_paper":
        return tools.open_paper(int(_pick(a, "n", "index", "number", "i", default=1)))
    if name == "start_tutor":
        return tools.start_tutor()
    if name == "answer_tutor":
        return tools.answer_tutor(str(_pick(a, "text", "answer", "message")), bool(a.get("skip")))
    if name == "finish_tutor":
        return tools.finish_tutor()
    if name == "fill_card":
        return tools.fill_card(str(_pick(a, "field", "key", "name", "label", "n")), str(_pick(a, "text", "value", "content", "answer")))
    if name == "choose_direction":
        return tools.choose_direction(str(_pick(a, "code", "direction", "id", "label", "name")))
    if name == "search_projects":
        return tools.search_projects(str(_pick(a, "keywords", "query", "q", "text")))
    if name == "pick_project":
        return tools.pick_project(int(_pick(a, "n", "index", "number", "i", default=1)))
    if name == "submit_project":
        return tools.submit_project()
    if name == "stuck":
        return tools.stuck(str(_pick(a, "reason", "why", "text", "message")))
    if name == "end_day":
        return tools.end_day(str(_pick(a, "summary", "text", "note")))
    raise KeyError(name)


def call_tool(tools: Tools, name: str, args: dict | None) -> dict:
    try:
        data = dispatch(tools, name, args or {})
    except KeyError:
        return {"content": [{"type": "text", "text": f"未知工具：{name}"}], "isError": True}
    except ApiError as exc:
        return {"content": [{"type": "text", "text": f"出错了：{exc.detail}"}], "isError": True}
    except Exception as exc:                                            # noqa: BLE001
        return {"content": [{"type": "text", "text": f"{name} 执行失败：{exc!r}"}], "isError": True}
    text = data.get("text") if isinstance(data, dict) else json.dumps(data, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text or json.dumps(data, ensure_ascii=False)}], "structuredContent": data}


# ---------------- JSON-RPC ----------------

def handle(tools: Tools, msg: dict) -> dict | None:
    if not isinstance(msg, dict):
        return _err(None, -32600, "invalid request")
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None
    if method == "initialize":
        return _ok(mid, {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                         "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER, "instructions": INSTRUCTIONS})
    if method == "ping":
        return _ok(mid, {})
    if method == "tools/list":
        return _ok(mid, {"tools": TOOLS})
    if method == "tools/call":
        return _ok(mid, call_tool(tools, params.get("name", ""), params.get("arguments")))
    if method in ("resources/list", "resources/templates/list"):
        return _ok(mid, {"resources": [], "resourceTemplates": []})
    if method == "prompts/list":
        return _ok(mid, {"prompts": []})
    return _err(mid, -32601, f"method not found: {method}")


def http_handle(tools: Tools, payload) -> dict | list | None:
    if isinstance(payload, list):
        out = [r for r in (handle(tools, m) for m in payload) if r is not None]
        return out or None
    return handle(tools, payload)


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


# ---------------- 远程模式（挂在 /mcp/student）：每个 operator+会话 一位学生 ----------------

_SESSIONS: dict[str, Tools] = {}


def remote_handle(payload, operator: str, session_key: str) -> dict | list | None:
    now = time.time()
    for k in [k for k, t in _SESSIONS.items() if now - t.s.touched > SESSION_TTL]:
        _SESSIONS.pop(k, None)
    tools = _SESSIONS.get(session_key)
    if tools is None:
        tools = Tools(Api(os.environ.get("QIYAN_SELF_URL") or "http://127.0.0.1:8100", token_for(operator), operator))
        _SESSIONS[session_key] = tools
    return http_handle(tools, payload)


# ---------------- stdio ----------------

def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="启研人工学生 MCP（stdio）")
    ap.add_argument("--base", default=os.environ.get("QIYAN_URL") or "http://127.0.0.1:8100")
    ap.add_argument("--token", default=os.environ.get("QIYAN_AGENT_TOKEN") or "")
    ap.add_argument("--operator", default="")
    ap.add_argument("--no-stream", action="store_true", help="对话用 /api/dialogue/turn 而不是 SSE 流")
    a = ap.parse_args(argv)
    if not a.token:
        sys.stderr.write("缺 operator 令牌：--token 或 QIYAN_AGENT_TOKEN\n")
        sys.exit(2)
    api = Api(a.base, a.token, a.operator or operator_for(a.token) or "agent")
    api.prefer_stream = not a.no_stream
    tools = Tools(api)
    stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8")
    stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", write_through=True)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            stdout.write(json.dumps(_err(None, -32700, "parse error")) + "\n")
            continue
        resp = http_handle(tools, msg)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
