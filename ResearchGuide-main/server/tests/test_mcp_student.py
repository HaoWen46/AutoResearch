# -*- coding: utf-8 -*-
"""人工学生：AI agent 通过 MCP 工具当学生。这里不调模型（规则版引导、规则版带读），
用 TestClient 当传输，走的是真实接口（会话、预算、限频、锁都在）。"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "synthetic"))

import auth  # noqa: E402
import budget  # noqa: E402
import llm  # noqa: E402
import main  # noqa: E402
import cohort_report  # noqa: E402
import run_cohort  # noqa: E402
import mcp_student  # noqa: E402
import personas  # noqa: E402
import store  # noqa: E402
import student_cli  # noqa: E402

pytestmark = pytest.mark.real_auth
TOK = "test-operator-token-123"


class ClientApi(mcp_student.Api):
    """用 TestClient 代替 urllib；SSE 退到 /api/dialogue/turn。"""

    def __init__(self, client: TestClient):
        super().__init__("http://testserver", TOK, "qa")
        self.c = client
        self.prefer_stream = False

    def call(self, method, path, body=None, token=None, raw=None, content_type=None, timeout=None):
        headers = {"X-Qiyan-Agent": self.operator}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        kw = {"headers": headers}
        if raw is not None:
            kw["content"] = raw
            headers["Content-Type"] = content_type or "application/octet-stream"
        elif body is not None:
            kw["json"] = body
        r = self.c.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail") or r.text
            except Exception:
                detail = r.text
            raise mcp_student.ApiError(r.status_code, str(detail)[:300])
        if "json" in (r.headers.get("content-type") or ""):
            return r.json()
        return r.content


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "agent.db")
    monkeypatch.delenv("QIYAN_ACCOUNT_STORE", raising=False)
    monkeypatch.setenv("AGENT_TOKENS", f"qa:{TOK},other:another-token-xyz")
    monkeypatch.delenv("QIYAN_SELF_URL", raising=False)
    monkeypatch.setattr(llm, "enabled", lambda uid=None: False)
    monkeypatch.setattr(llm, "ready", lambda uid=None: False)
    store.init_db()
    auth._HITS.clear()
    mcp_student._SESSIONS.clear()


@pytest.fixture
def client():
    return TestClient(main.app)


def _tools(client) -> mcp_student.Tools:
    return mcp_student.Tools(ClientApi(client))


def test_operator_token_required_and_personas_listed(client):
    assert client.get("/api/agent/personas").status_code == 401
    r = client.get("/api/agent/personas", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    r = client.get("/api/agent/personas", headers={"Authorization": f"Bearer {TOK}"})
    assert r.status_code == 200
    ids = [p["id"] for p in r.json()["personas"]]
    assert "diligent_y1" in ids and "bored_y3" in ids
    assert [p["id"] for p in r.json()["plan"]] == ["guide", "enter", "tutor", "project"]
    assert r.json()["operator"] == "qa"
    assert client.post("/api/agent/register", json={}).status_code == 401
    bad = client.post("/api/agent/register", json={"persona": "nobody"}, headers={"Authorization": f"Bearer {TOK}"})
    assert bad.status_code == 400


def test_register_marks_account_synthetic_and_budget_has_operator_cap(client, monkeypatch):
    r = client.post("/api/agent/register", json={"persona": "non_cs", "agent_model": "deepseek-v4.1"},
                    headers={"Authorization": f"Bearer {TOK}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["username"].startswith("bot_qa_") and body["token"] and body["run_id"]
    assert body["consent_ok"] is True and body["guest"] is False
    acc = store.agent_account(body["uid"])
    assert acc["operator"] == "qa" and acc["persona"] == "non_cs" and acc["agent_model"] == "deepseek-v4.1"
    caps = budget._caps(body["uid"])
    assert "*agent:qa" in caps and caps["*agent:qa"] == budget.agent_cap()
    monkeypatch.setenv("LLM_DAILY_AGENT", "1")
    assert budget.left(body["uid"]) == 1
    store.bump_llm_usage("*agent:qa", 1)
    assert budget.left(body["uid"]) == 0
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['token']}"})
    assert me.status_code == 200 and me.json()["uid"] == body["uid"]
    text = client.get("/metrics").text
    assert re.search(r'^qiyan_users\{kind="synthetic"\} 1$', text, re.M)
    assert re.search(r"^qiyan_agent_runs_total 1$", text, re.M)


def test_first_day_journey_through_the_tools(client):
    """像 agent 一样：上线 → 回答引导 → 进入 → 今日/研读 → 打开论文 → 带读 → 交卷 → 我的 → end_day。"""
    t = _tools(client)
    first = t.start_as_student("diligent_y1", "test-model")
    assert first["ok"] and "你现在是" in first["text"] and t.s.screen == "dialogue"
    assert "你的目标" in first["text"]
    # 上线走的是真人那条路：用户名密码注册 → 退出 → 重新登录；屏幕上说了用户名，库里是同一个号
    user = store.get_user(t.s.uid)
    assert user["username"] == t.s.username and t.s.username.startswith("bot_qa_")
    assert f"用户名 {t.s.username} 注册" in first["text"]
    assert auth.account(t.s.uid)["guest"] is False and auth.account(t.s.uid)["consent_ok"] is True
    assert store.session_user(t.s.token, auth.SESSION_TTL) == t.s.uid
    with store._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM sessions WHERE user_id=?", (t.s.uid,)).fetchone()[0] == 1  # 注册时那个会话已退出
    # 没聊之前就有和页面一样的两个入口
    assert {"开始今天的一件事", "先挑一篇论文读"} <= {lab for lab, _ in t.s.buttons}
    # 回答几轮规则版引导：每轮都有回复和屏幕
    for msg in ("我是信管大一，刚学完程序设计", "对 AI 感兴趣", "想做研究", "本科", "暂时没有"):
        out = t.reply(msg)
        assert out["ok"] and "【屏幕：对话】" in out["text"]
    assert t.s.turns == 5
    labels = [lab for lab, _ in t.s.buttons]
    assert "开始今天的一件事" in labels and "先挑一篇论文读" in labels, labels
    out = t.press("开始今天的一件事")
    if out["screen"] == "enter_confirm":  # 规则版引导五轮后可能还没了解够：和页面一样先问一句
        out = t.press("直接进入")
    assert t.s.entered and "enter" in t.s.done
    assert out["screen"] == "today"
    # 导航到研读，打开目录里有的话就第一篇；没有目录时屏幕说清楚
    out = t.press("研读")
    assert out["screen"] == "read"
    if t.s.papers:
        out = t.open_paper(1)
        assert out["screen"] == "paper" and t.s.paper.get("id")
    # 我的
    out = t.press("我的")
    assert out["screen"] == "me" and "昵称" in out["text"]
    # 按一个不存在的按钮：告诉它没有，不崩
    out = t.press("随便按")
    assert "没有「随便按」" in out["text"]
    # 卡住 + 结束
    t.stuck("不知道研读在哪里")
    end = t.end_day("看完了今日")
    assert end["ok"] and end["run"]["stuck"] == 1 and "enter" in end["run"]["done"]
    assert end["run"]["steps"] >= 8
    summary = store.agent_runs_summary()
    assert summary["accounts"] == 1 and summary["runs"][0]["done"] == end["run"]["done"]
    assert summary["stuck_screens"] and summary["stuck_screens"][0]["screen"] == "me"
    why = summary["stuck_reasons"][0]
    assert why["screen"] == "me" and why["detail"] == "不知道研读在哪里" and why["persona"] == "diligent_y1" and why["operator"] == "qa"
    assert summary["runs"][0]["tutor"] == {}  # 这位没开带读
    # 结束后再用：要求先上线（MCP 层把它变成 isError 的回复）
    with pytest.raises(mcp_student.ApiError):
        t.look()
    err = mcp_student.call_tool(t, "look", {})
    assert err["isError"] is True and "start_as_student" in err["content"][0]["text"]


def test_event_route_rejects_other_users_run(client):
    t = _tools(client)
    t.start_as_student("careless")
    other = client.post("/api/auth/register", json={"username": "real_one", "password": "secret-ok", "nickname": "真人", "consent": True}).json()
    r = client.post("/api/agent/event", json={"uid": other["uid"], "run_id": t.s.run_id, "kind": "stuck"},
                    headers={"Authorization": f"Bearer {other['token']}"})
    assert r.status_code == 404
    r = client.post("/api/agent/run/end", json={"uid": other["uid"], "run_id": t.s.run_id},
                    headers={"Authorization": f"Bearer {other['token']}"})
    assert r.status_code == 404
    # 真人账号不是人工学生
    assert store.agent_account(other["uid"]) is None
    assert "*agent:qa" not in budget._caps(other["uid"])


def test_jsonrpc_surface_and_remote_mode_gate(client, monkeypatch):
    t = _tools(client)
    init = mcp_student.handle(t, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["serverInfo"]["name"] == "researchguide-student"
    lst = mcp_student.handle(t, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = [x["name"] for x in lst["result"]["tools"]]
    assert {"start_as_student", "look", "reply", "press", "stuck", "end_day"} <= set(names)
    call = mcp_student.handle(t, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                  "params": {"name": "look", "arguments": {}}})
    assert call["result"]["isError"] is True and "start_as_student" in call["result"]["content"][0]["text"]
    # 远程挂载：没设 QIYAN_SELF_URL → 503 说明用 stdio；设了但令牌不对 → 401
    r = client.post("/mcp/student", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 503 and "QIYAN_SELF_URL" in r.json()["error"]["message"]
    monkeypatch.setenv("QIYAN_SELF_URL", "http://127.0.0.1:1")
    r = client.post("/mcp/student", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    r = client.post("/mcp/student", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Authorization": f"Bearer {TOK}"})
    assert r.status_code == 200 and r.json()["result"] == {}
    info = client.get("/mcp/student").json()
    assert info["remote"] is True and "reply" in info["tools"]
    # 管理员统计
    monkeypatch.setenv("ADMIN_TOKEN", "admin-token-xyz-admin-token-xyz-0123456789")
    r = client.get("/api/admin/agent-runs", headers={"X-Admin-Token": "admin-token-xyz-admin-token-xyz-0123456789"})
    assert r.status_code == 200 and set(r.json()) >= {"runs", "by", "stuck_screens", "accounts"}


def test_operator_tokens_parse():
    import os
    os.environ["AGENT_TOKENS"] = "qa:abcdefgh12, bad:short ,team-x:zzzzzzzzzz"
    assert mcp_student.operator_for("abcdefgh12") == "qa"
    assert mcp_student.operator_for("short") == ""
    assert mcp_student.token_for("team-x") == "zzzzzzzzzz"
    assert mcp_student.operator_for("") == ""


def test_direction_choices_goal_text_and_lenient_arguments(client):
    """三个 Haiku 学生踩到的：今日/研读没方向时要列出可选方向；goal 不能裸出一个 3；参数名写歪要认；选方向可用整段按钮文字。"""
    t = _tools(client)
    t.start_as_student("knows_direction", "test-model")
    # press 的参数名写成 button / text 也认；空 label 说清楚要什么
    out = mcp_student.call_tool(t, "press", {"button": "研读"})
    assert out.get("isError") is not True and "【屏幕：研读】" in out["content"][0]["text"]
    assert "press 要带 label" in mcp_student.call_tool(t, "press", {})["content"][0]["text"]
    text = out["content"][0]["text"]
    assert "还没有方向，先选一个" in text and "选方向：" in text, text
    assert "\n3\n" not in text
    # 今日：同样给出方向，且目标数字有解释
    out = t.press("今日")
    assert "选方向：" in out["text"] and ("今天看完" in out["text"] or "今天还没有推荐" in out["text"])
    # 用整段按钮文字、用 direction 这个参数名都能选
    out = mcp_student.call_tool(t, "choose_direction", {"direction": "选方向：ai"})
    assert out.get("isError") is not True, out
    assert t.s.direction == "ai"
    # 和页面一样把当前方向写进 trail：研读目录认的是它
    import interests
    import planner
    assert interests.direction_node(t.s.uid) == planner.LEGACY_DIR["ai"]
    assert client.get(f"/api/papers/dir?uid={t.s.uid}", headers={"Authorization": f"Bearer {t.s.token}"}).json()["node"] == planner.LEGACY_DIR["ai"]
    out = t.press("研读")
    assert out["screen"] == "read" and "还没有方向" not in out["text"]
    # 引导没完成时，对话屏幕说清还想了解什么
    out = t.press("对话")
    out = t.reply("我已经决定做机器学习理论了")
    assert "【屏幕：对话】" in out["text"]
    if not t.s.guide.get("ready"):
        assert "引导还想了解" in out["text"]


def test_read_button_enters_and_lands_on_read(client):
    """页面上「先挑一篇论文读」= 进入 + 直接到研读；人工学生按它也一样，引导记成跳过。"""
    t = _tools(client)
    t.start_as_student("bored_y3")
    out = t.press("先挑一篇论文读")
    # 什么都没聊：页面会弹「现在就进入启研吗？」，默认停在「继续对话」；人工学生看到同样的两个按钮，还没算进入
    assert out["screen"] == "enter_confirm" and not t.s.entered and "enter" not in t.s.done
    assert "现在就进入启研吗？" in out["text"] and "还可以继续对话：" in out["text"]
    assert [lab for lab, _ in t.s.buttons] == ["继续对话", "直接进入"]
    out = t.press("继续对话")
    assert out["screen"] == "dialogue" and not t.s.entered
    assert {"开始今天的一件事", "先挑一篇论文读"} <= {lab for lab, _ in t.s.buttons}
    t.press("先挑一篇论文读")
    out = t.press("直接进入")
    assert out["screen"] == "read" and t.s.entered and "enter" in t.s.done and "guide" in t.s.skipped
    assert "开始今天的一件事" not in [lab for lab, _ in t.s.buttons]


def test_unknown_persona_creates_no_account(client):
    t = _tools(client)
    with pytest.raises(mcp_student.ApiError) as exc:
        t.start_as_student("nobody")
    assert exc.value.status == 400 and "diligent_y1" in exc.value.detail
    with store._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    assert store.agent_account_count() == 0


def test_register_adopts_only_the_callers_own_fresh_account(client):
    """/api/agent/register 带 uid：要同时带这个号自己的会话；别人的号、已经是人工学生的号都不收。"""
    op = {"Authorization": f"Bearer {TOK}"}
    a = client.post("/api/auth/register", json={"username": "bot_qa_a1", "password": "secret-ok-1", "nickname": "甲", "consent": True}).json()
    b = client.post("/api/auth/register", json={"username": "real_b", "password": "secret-ok-2", "nickname": "乙", "consent": True}).json()
    # 没带会话、带了别人的会话：403，谁都没被标成人工学生
    for session in ("", b["token"], "not-a-session"):
        r = client.post("/api/agent/register", json={"persona": "careless", "uid": a["uid"], "session": session}, headers=op)
        assert r.status_code == 403, r.text
    # 拿自己的会话去标别人的号：403
    r = client.post("/api/agent/register", json={"persona": "careless", "uid": b["uid"], "session": a["token"]}, headers=op)
    assert r.status_code == 403
    assert store.agent_account(a["uid"]) is None and store.agent_account(b["uid"]) is None
    ok = client.post("/api/agent/register", json={"persona": "careless", "agent_model": "m", "uid": a["uid"], "session": a["token"]}, headers=op)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["uid"] == a["uid"] and body["username"] == "bot_qa_a1" and body["run_id"] and body["operator"] == "qa"
    assert "token" not in body  # 不另发会话：学生要自己登录
    assert store.agent_account(a["uid"])["persona"] == "careless"
    assert "*agent:qa" in budget._caps(a["uid"])
    again = client.post("/api/agent/register", json={"persona": "careless", "uid": a["uid"], "session": a["token"]}, headers=op)
    assert again.status_code == 409
    assert store.agent_account(b["uid"]) is None and "*agent:qa" not in budget._caps(b["uid"])


def test_start_reports_register_or_signin_failure(client, monkeypatch):
    """注册或登录坏了，人工学生也进不来，报的是哪一步坏了。"""
    t = _tools(client)
    real = t.api.call

    def no_signin(method, path, *a, **kw):
        if path == "/api/auth/signin":
            raise mcp_student.ApiError(401, "用户名或密码不对")
        return real(method, path, *a, **kw)

    monkeypatch.setattr(t.api, "call", no_signin)
    with pytest.raises(mcp_student.ApiError) as exc:
        t.start_as_student("careless")
    assert exc.value.status == 401 and exc.value.detail.startswith("登录没成功：")
    assert not t.s.uid  # 没登录上就不算在线

    def no_register(method, path, *a, **kw):
        if path == "/api/auth/register":
            raise mcp_student.ApiError(429, "太频繁了")
        return real(method, path, *a, **kw)

    monkeypatch.setattr(t.api, "call", no_register)
    with pytest.raises(mcp_student.ApiError) as exc:
        t.start_as_student("careless")
    assert exc.value.status == 429 and exc.value.detail.startswith("注册没成功：")

    # 号开出来了、但没能记成人工学生：把这个号删掉，不留一个会被算成真人的 bot_ 号
    def no_mark(method, path, *a, **kw):
        if path == "/api/agent/register":
            raise mcp_student.ApiError(429, "开的人工学生太多了，过一会儿再试")
        return real(method, path, *a, **kw)

    with store._conn() as c:
        before = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    monkeypatch.setattr(t.api, "call", no_mark)
    with pytest.raises(mcp_student.ApiError) as exc:
        t.start_as_student("careless")
    assert exc.value.status == 429 and exc.value.detail.startswith("没能记成人工学生：")
    with store._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == before
    assert not t.s.uid


def test_twenty_personas_are_distinct_and_complete():
    ids = [p["id"] for p in personas.PERSONAS]
    assert len(ids) == len(set(ids)) >= 20
    assert ids[:5] == ["diligent_y1", "bored_y3", "non_cs", "knows_direction", "careless"]  # 老统计里的 id 不变
    assert len({p["name"] for p in personas.PERSONAS}) == len(ids)
    for p in personas.PERSONAS:
        assert set(p) == {"id", "name", "card", "patience", "style", "knowledge", "goal"}, p["id"]
        assert re.fullmatch(r"[a-z0-9_]{3,24}", p["id"]) and 1 <= p["patience"] <= 10
        assert 1 <= len(p["name"]) <= 16  # 当昵称注册用
        assert all(isinstance(p[k], str) and p[k].strip() for k in ("card", "style", "knowledge", "goal"))
        # 人设卡不写接口和工具名：那是屏幕上才看得到的
        assert not re.search(r"/api/|start_as_student|press|answer_tutor|end_day", p["card"] + p["goal"])
    assert all(i in mcp_student._persona_ids() for i in ids)


def test_summary_carries_tutor_outcome_per_student(client):
    t = _tools(client)
    t.start_as_student("careless", "m1")
    state = {"paper_source": "html", "slots": [{"status": "pass"}, {"status": "pass"}, {"status": "pending"},
                                               {"status": "skipped"}, {"status": "open"}]}
    with store._conn() as c:
        c.execute("INSERT INTO tutor_sessions (user_id, kit_id, arxiv_id, status, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                  (t.s.uid, "k1", "2307.03172", "done", json.dumps(state), "2026-11-28T00:00:00", "2026-11-28T00:00:00"))
    run = store.agent_runs_summary()["runs"][0]
    assert run["tutor"] == {"papers": 1, "finished": 1, "asked": 5, "pass": 2, "pending": 1, "skipped": 1, "sources": ["html"]}


def test_student_cli_builds_calls_and_reports_usage():
    assert student_cli.build_call(["reply", "我是", "大二的"]) == ("reply", {"text": "我是 大二的"})
    assert student_cli.build_call(["start_as_student", "premed_y2", "claude-haiku"]) == (
        "start_as_student", {"persona": "premed_y2", "agent_model": "claude-haiku"})
    assert student_cli.build_call(["open_paper", "2"]) == ("open_paper", {"n": 2})
    assert student_cli.build_call(["answer_tutor", "--skip"]) == ("answer_tutor", {"skip": True})
    assert student_cli.build_call(["look"]) == ("look", {})
    assert student_cli.build_call(["fill_card", "假设", "作者", "默认……"]) == ("fill_card", {"field": "假设", "text": "作者 默认……"})
    assert set(student_cli.ARGS) == {t["name"] for t in mcp_student.TOOLS}  # 工具表多了少了，命令行跟着改
    for bad in ([], ["nope"], ["open_paper", "二"], ["look", "extra"]):
        with pytest.raises(student_cli.Usage):
            student_cli.build_call(bad)
    assert student_cli.run(["look"], env={})[0] == 2  # 没令牌


def test_student_cli_drives_the_remote_endpoint(client, monkeypatch):
    """命令行 → /mcp/student → 工具层 → 真实接口：同一个会话名接着走，换个会话名是另一位学生。"""
    import io as _io
    monkeypatch.setenv("QIYAN_SELF_URL", "http://testserver")
    monkeypatch.setattr(mcp_student, "Api", lambda base, tok, op: ClientApi(client))

    def opener(req, timeout=0):
        r = client.post("/mcp/student", content=req.data, headers=dict(req.header_items()))
        return _io.BytesIO(r.content)

    env = {"QIYAN_URL": "http://testserver", "QIYAN_AGENT_TOKEN": TOK, "QIYAN_STUDENT": "s01"}
    code, text = student_cli.run(["start_as_student", "careless", "cli-model"], env=env, opener=opener)
    assert code == 0 and "你现在是" in text and "【屏幕：对话】" in text, text
    code, text = student_cli.run(["press", "先挑一篇论文读"], env=env, opener=opener)
    assert code == 0 and "现在就进入启研吗？" in text
    code, text = student_cli.run(["press", "直接进入"], env=env, opener=opener)
    assert code == 0 and "【屏幕：研读】" in text
    code, text = student_cli.run(["look"], env={**env, "QIYAN_STUDENT": "s02"}, opener=opener)
    assert code == 1 and "start_as_student" in text
    code, text = student_cli.run(["end_day", "看", "完了"], env=env, opener=opener)
    assert code == 0
    run = store.agent_runs_summary()["runs"][0]
    assert run["agent_model"] == "cli-model" and run["ended_at"] and run["summary"] == "看 完了"
    code, text = student_cli.run(["tools"], env=env, opener=opener)
    assert code == 0 and "start_as_student" in text and "end_day" in text
    assert student_cli.run(["look"], env={**env, "QIYAN_AGENT_TOKEN": "wrong-token-xx"}, opener=opener)[0] == 1


def test_cohort_report_renders_table_rates_and_reasons():
    runs = [
        {"operator": "haiku", "persona": "premed_y2", "agent_model": "haiku", "started_at": "2026-11-28T06:00:00", "ended_at": "2026-11-28T06:12:00",
         "done": ["guide", "enter", "tutor", "card", "project"], "steps": 31, "stuck": 0, "summary": "读完了|一篇",
         "tutor": {"papers": 1, "finished": 1, "asked": 6, "pass": 4, "pending": 1, "skipped": 1, "sources": ["html"]},
         "card": {"papers": 1, "versions": 2, "pass": 1, "checks_passed": 7, "checks_total": 7}},
        {"operator": "haiku", "persona": "bored_y3", "agent_model": "haiku", "started_at": "2026-11-28T06:01:00", "ended_at": None,
         "done": ["enter"], "steps": 7, "stuck": 2, "summary": "", "tutor": {}},
        {"operator": "other", "persona": "careless", "agent_model": "x", "started_at": "2026-11-28T06:02:00", "ended_at": "2026-11-28T06:03:00",
         "done": [], "steps": 1, "stuck": 0, "summary": "", "tutor": {}},
        {"operator": "haiku", "persona": "careless", "agent_model": "haiku", "started_at": "2026-11-27T06:02:00", "ended_at": "2026-11-27T06:03:00",
         "done": [], "steps": 1, "stuck": 0, "summary": "", "tutor": {}},
    ]
    summary = {"runs": runs, "stuck_reasons": [
        {"at": "2026-11-28T06:05:00", "screen": "paper", "detail": "找不到开始带读", "persona": "bored_y3", "agent_model": "haiku", "operator": "haiku"},
        {"at": "2026-11-28T06:06:00", "screen": "paper", "detail": "别的 operator 的", "persona": "careless", "agent_model": "x", "operator": "other"},
    ]}
    assert [r["persona"] for r in cohort_report.pick(summary, "haiku", "2026-11-28")] == ["premed_y2", "bored_y3"]
    text = cohort_report.render(summary, "haiku", "2026-11-28")
    assert "人工学生 2 位；已结束 1 位；共 38 步，卡住 2 次。" in text
    assert "| # | 人设 | 模型 | 引导 | 进入 | 带读 | 项目 | 阅读卡 | 步数 |" in text
    assert "| 1 | premed_y2 | haiku | ✓ | ✓ | ✓ | ✓ | ✓ | 31 | 0 | 4/6（1·1·html） | 7/7（2） | 12 | 读完了／一篇 |" in text
    assert "| 2 | bored_y3 | haiku | · | ✓ | · | · | · | 7 | 2 | — | — | 未结束 |  |" in text
    assert "走通率：guide 1/2；enter 2/2；tutor 1/2；project 1/2；四项全做完 1/2。另：交过阅读卡 1/2（只有工具包里的论文有阅读卡）。" in text
    assert "带读：开了 1 篇、交卷 1 篇；出题 6 道，通过 4、待判 1、跳过 1。" in text
    assert "阅读卡：交了 1 篇（共 2 版），合格 1 篇；检查项通过 7/7。" in text
    # until：只看这个时刻之前上线的
    assert [r["persona"] for r in cohort_report.pick(summary, "haiku", "2026-11-28", "2026-11-28T06:00:30")] == ["premed_y2"]
    assert "卡住的屏幕（次数）：paper 1" in text and "- [paper] bored_y3：找不到开始带读" in text
    assert "别的 operator" not in text
    assert cohort_report.render({"runs": []}) == "没有符合条件的上线记录。"


def test_tutor_screen_shows_the_section_the_question_is_about(client):
    """页面上论文全文就在题目旁边；人工学生看到的带读屏幕要带上这道题问的那一节原文，否则「引用原句」的题没法答。
    跳过和页面一样：答错过一次（或这题可跳）才有。"""
    t = _tools(client)
    t.start_as_student("careless")
    text = "ABSTRACT " + "a" * 91 + "METHOD-START " + "m" * 4000 + "EXP-START tail"
    t.s.paper = {"id": "2307.03172", "title": "T", "text": text}
    q1 = {"qid": "q1", "station": "method", "question": "方法里哪句话说了做法？", "attempts": 0}
    q2 = {"qid": "q2", "station": "method", "question": "再问一句", "attempts": 1}
    t.s.tutor = {"cur": 0, "total": 2, "slots": [q1, q2],
                 "stations": [{"key": "abstract", "label": "摘要", "start": 0}, {"key": "method", "label": "方法", "start": 100},
                              {"key": "exp", "label": "实验", "start": 4113}]}
    t._tutor_screen()
    body = t.s.body
    assert "—— 原文「方法」这一节（开头 3000 字，后面还有 1013 字没显示） ——" in body
    assert "METHOD-START" in body and "ABSTRACT" not in body and "EXP-START" not in body
    assert body.index("METHOD-START") < body.index("问题（q1）")
    assert "跳过这题" not in [lab for lab, _ in t.s.buttons] and "交卷" in [lab for lab, _ in t.s.buttons]
    # 同一节的下一题：不再重复整段原文，说一声怎么再看；这题答错过一次，可以跳
    t.s.tutor["cur"] = 1
    t._tutor_screen()
    assert "METHOD-START" not in t.s.body and "上面给过" in t.s.body
    assert "跳过这题" in [lab for lab, _ in t.s.buttons]
    out = t.look()
    assert "METHOD-START" in out["text"] and "问题（q2）" in out["text"]
    # 没有正文或对不上节：照常出题，不编原文
    t.s.paper["text"] = ""
    t._tutor_screen(full=True)
    assert "原文「" not in t.s.body and "问题（q2）" in t.s.body


def test_tutor_screen_lists_what_is_missing_like_the_page(client):
    """页面在反馈那句下面逐条列出 missing，再折叠一栏「判卷依据」（web/js/app.js tutorPanel）。
    2026-11-28 两轮各 24 位学生只看得到反馈那一句，12 位说「判卷不说缺什么」；第二轮 57 道没过的题里 42 道其实带着 missing。"""
    t = _tools(client)
    t.start_as_student("diligent_y1", "test-model")
    t.s.paper = {"id": "2206.07026", "title": "T", "text": ""}
    t.s.tutor = {"cur": 0, "total": 1, "rev": 3, "stations": [], "slots": [{
        "qid": "q8", "question": "会改哪一处做法？", "station": "method", "status": "retry", "attempts": 1,
        "note": "回看原文及本节的分类", "feedback": "回看原文及本节的分类",
        "missing": ["缺一处可操作的具体改动", "缺改动后能检验什么"],
        "reasons": ["C1 不满足：只说数篇数", "C2 不满足：没说能检验什么"]}]}
    t._tutor_screen()
    body = t.s.body
    assert body.count("回看原文及本节的分类") == 1, body  # 页面把同一句打两遍是页面的毛病，这里只打一遍
    assert "还缺：缺一处可操作的具体改动" in body and "还缺：缺改动后能检验什么" in body
    assert "「判卷依据」2 条折叠着" in body and "C1 不满足" not in body
    t._tutor_screen(full=True)  # look：展开判卷依据
    assert "判卷依据：" in t.s.body and "· C1 不满足：只说数篇数" in t.s.body
    # 代码硬判的题（引文、数字）没有 missing，也没有判卷依据：只有那一句
    t.s.tutor["slots"][0].update({"missing": [], "reasons": [], "feedback": "", "note": "原文里找不到这句"})
    t._tutor_screen()
    assert "上次反馈：原文里找不到这句" in t.s.body and "还缺：" not in t.s.body and "判卷依据" not in t.s.body


def test_finish_tutor_reads_as_handoff_to_the_reading_card_not_a_failed_verdict(client, monkeypatch):
    """交卷返回里的 review / missing 是阅读卡还缺的栏，不是带读的判分；屏幕不能把它打成一串 JSON 让学生以为没通过。
    和页面一样：工具包里的论文交卷之后落在阅读卡表单上，答对的栏已经填好；别的论文页面不给阅读卡，照页面的样子说。"""
    finish = {"prefill": {"claim": "x", "claim_quote": "y"}, "missing": ["证据原文引文", "矩阵维度至少 5 个"],
              "review": {"pass": False, "checks": [{"key": "dims", "pass": False}]},
              "session": {"notice": "只拿到摘要，仅做摘要练习", "slots": [{"status": "pass"}, {"status": "pass"}, {"status": "skipped"}]}}

    def student(aid):
        t = _tools(client)
        t.start_as_student("careless")
        t.s.paper = {"id": aid, "title": "T"}
        t.s.kit = "llm-eval"
        real = t.api.call
        monkeypatch.setattr(t.api, "call", lambda m, path, *a, **kw: finish if path.endswith("/finish") else real(m, path, *a, **kw))
        return t

    # 工具包里的论文（llm-eval 的第一篇）：落在阅读卡上
    t = student("2009.03300")
    out = t.finish_tutor()
    text = out["text"]
    assert out["screen"] == "card" and "tutor" in t.s.done and "card" not in t.s.done
    assert "通过 2 / 3 题。" in text and "只拿到摘要" in text
    assert "没过的不用重答。" in text and "顶上写着：这是这篇的阅读卡，还没交。" in text
    assert "你在带读里通过的 2 个答案已经搬进来了（主张、主张 · 原句），可以改。空着的栏你来补，补完点最下面的「交这张卡」。" in text
    # 交卷返回里的 missing 是阅读卡的验收项名，页面不印，这里也不打
    assert "证据原文引文" not in text and "还要你自己补的" not in text and "checks" not in text and "{" not in text
    assert "1. 主张（只能你自己写）：x" in text and "2. 主张 · 原句：y" in text and "3. 证据：（空）" in text
    assert "矩阵维度（和别的论文对比用，至少填 5 个）：" in text and "只能选：up / down / mixed / none" in text
    assert "交这张卡" in [lab for lab, _ in t.s.buttons]
    # 不在工具包里的论文：页面不提阅读卡，只写读完了、过了几题、回研读换一篇；不编一个表单出来，也不说成带读没过
    t = student("2307.03172")
    out = t.finish_tutor()
    text = out["text"]
    assert out["screen"] == "tutor_done" and "tutor" in t.s.done
    assert "通过 2 / 3 题。" in text and "页面上写着：这篇读完了，已交卷。" in text
    assert "3 题过了 2 题。带读不设及格线，交卷就算读完。" in text and "看没过的 1 题" in text
    assert "预填进阅读卡" not in text and "证据原文引文" not in text and "这篇没有阅读卡要填" in text
    assert "回研读换一篇" in [lab for lab, _ in t.s.buttons]
    assert "checks" not in text and "{" not in text
    assert "交这张卡" not in [lab for lab, _ in t.s.buttons]
    assert "这篇不能交阅读卡" in t._open_card()


CARD_PAPER = """Abstract
We study whether large language models can use facts placed in long inputs.
1 Introduction
Models are given longer and longer contexts, yet little is known about where in the context they look.
2 Method
We move the passage that holds the answer to different positions among twenty retrieved documents.
3 Experiments
Accuracy drops from 75.8 to 53.8 when the answer sits in the middle of the context.
4 Limitations
Our study covers only English question answering and three families of models.
5 Conclusion
Position matters more than length for the models we tested.
References
[1] Someone. Some paper. 2023.
"""


def test_reading_card_fill_submit_revise_and_pass(client, monkeypatch):
    """读完一篇之后的「练习」：阅读卡七栏 + 矩阵维度。人工学生一栏一栏填、交、看每条检查、改了再交，走的是 POST /api/cards。"""
    import arxiv
    pid = "2009.03300"  # llm-eval 工具包里的第一篇：页面只给工具包里的论文开阅读卡
    paper = {"arxiv_id": pid, "title": "Lost in the Middle", "text": CARD_PAPER, "source": "html", "summary": "s", "tables": []}
    monkeypatch.setattr(arxiv, "fulltext", lambda aid, *a, **k: dict(paper))
    monkeypatch.setattr(arxiv, "cached", lambda aid: dict(paper))
    t = _tools(client)
    t.start_as_student("careless")
    # 不在工具包里的论文、自己上传的论文：论文页没有「写阅读卡」
    store.put_user_paper(t.s.uid, "local:cccccccccccc", "sha", "Mine", "a.pdf", CARD_PAPER, 3)
    t.s.papers = [{"arxiv_id": pid, "title": "Lost in the Middle", "card_kit": "llm-eval"},
                  {"arxiv_id": "local:cccccccccccc", "title": "Mine", "card_kit": "llm-eval"},
                  {"arxiv_id": "2307.03172", "title": "Other", "card_kit": "llm-eval"}]
    for n in (2, 3):
        t.open_paper(n)
        assert "写阅读卡" not in [lab for lab, _ in t.s.buttons], n
    out = t.open_paper(1)
    assert out["screen"] == "paper" and "写阅读卡" in [lab for lab, _ in t.s.buttons]
    # 不在阅读卡上时填不了，说清楚去哪
    assert "现在不在阅读卡上" in t.fill_card("1", "x")["text"]
    out = t.press("写阅读卡")
    assert out["screen"] == "card" and "1. 主张（只能你自己写）：（空）" in out["text"]
    labels = [lab for lab, _ in t.s.buttons]
    assert "交这张卡" in labels and "看原文：开头" in labels and "看原文：结尾" in labels
    out = t.press("看原文：结尾")
    assert "Our study covers only English question answering" in out["text"] and "[1] Someone" not in out["text"]
    # 按名字、编号、键名、参数名写歪都认
    assert "「主张」填好了" in t.fill_card("主张", "作者发现答案放在长输入的中间时模型更容易答错")["text"]
    out = mcp_student.call_tool(t, "fill_card", {"key": "2", "value": "We study whether large language models can use facts placed in long inputs."})
    assert out.get("isError") is not True and "「主张 · 原句」填好了" in out["content"][0]["text"]
    assert "填好了" in t.fill_card("evidence_quote", "Accuracy drops from 75.8 to 53.8 when the answer sits in the middle of the context.")["text"]
    assert "填好了" in t.fill_card("局限 · 原句", "Our study covers only English question answering and three families of models.")["text"]
    assert "没有「不存在的栏」这一栏" in t.fill_card("不存在的栏", "x")["text"]
    assert "fill_card 要说填哪一栏" in t.fill_card("", "x")["text"]
    # 下拉框的维度只能选给定的值
    assert "只能选：up / down / mixed / none" in t.fill_card("f", "变差了")["text"]
    assert "「主要发现」填好了" in t.fill_card("主要发现", "down")["text"]
    # 第一次交：还缺假设、我会改什么、维度不够 → 记一版，说还差哪几条；目标算交过
    out = t.press("交这张卡")
    assert "还差一点" in out["text"] and "第 1 版" in out["text"] and "card" in t.s.done
    assert "✓ 主张用自己的话" in out["text"] and "✓ 局限出自作者自己的局限段" in out["text"]
    assert "! 「假设」是自己写的" in out["text"] and "! 矩阵维度填够" in out["text"]
    assert "交新一版" in [lab for lab, _ in t.s.buttons]
    for field, text in (("5", "默认检索回来的二十篇文档质量差不多"), ("我会改什么", "换成中文问答数据再测一遍位置的影响"), ("4", "把答案所在的段落挪到不同位置再测"),
                        ("a", "GPT-3.5 等三类模型"), ("b", "自建的多文档问答"), ("c", "英文"), ("d", "准确率")):
        assert "填好了" in t.fill_card(field, text)["text"]
    out = t.press("交新一版")
    assert "合格" in out["text"] and "第 2 版" in out["text"] and "比上一版多过 3 条" in out["text"]
    assert "这张卡记进了你的账本" in out["text"]
    # 汇总里带上阅读卡结果
    run = store.agent_runs_summary()["runs"][0]
    assert run["card"] == {"papers": 1, "versions": 2, "pass": 1, "checks_passed": 7, "checks_total": 7}
    assert "card" in run["done"]
    # 阅读卡不在四项目标里：进度条不因为它变成 5/4
    assert "/4 已完成" in out["text"]
    # 离开再回来：上一版交过的内容带出来
    t.open_paper(1)
    out = t.press("写阅读卡")
    assert "上次交的结果：合格 · 第 2 版" in out["text"] and "5. 假设（只能你自己写）：默认检索回来的二十篇文档质量差不多" in out["text"]


def test_cohort_report_compares_two_runs():
    def run(done, pass_, asked, skipped, card=None, steps=20, stuck=0):
        return {"operator": "haiku", "persona": "p", "agent_model": "haiku", "started_at": "2026-11-28T06:00:00", "ended_at": "2026-11-28T06:10:00",
                "done": done, "steps": steps, "stuck": stuck, "summary": "",
                "tutor": {"papers": 1, "finished": 1, "asked": asked, "pass": pass_, "pending": 0, "skipped": skipped, "sources": ["html"]},
                "card": card or {}}
    old = [run(["guide", "enter", "tutor"], 3, 6, 3, steps=20, stuck=1), run(["enter"], 0, 0, 0, steps=10, stuck=1)]
    new = [run(["guide", "enter", "tutor", "card", "project"], 5, 6, 1, {"papers": 1, "versions": 2, "pass": 1, "checks_passed": 7, "checks_total": 7}, steps=30),
           run(["enter", "tutor", "card"], 4, 6, 1, {"papers": 1, "versions": 1, "pass": 0, "checks_passed": 4, "checks_total": 7}, steps=26)]
    text = cohort_report.compare(old, new)
    assert "| 指标 | 上一轮 | 这一轮 | 变化 |" in text
    assert "| 学生数 | 2 | 2 | 持平 |" in text
    assert "| 走通：带读 | 1/2（50%） | 2/2（100%） | +50 个百分点 |" in text
    assert "| 走通：阅读卡 | 0/2（0%） | 2/2（100%） | +100 个百分点 |" in text
    assert "| 步数中位 | 15 | 28 | +13 |" in text
    assert "| 卡住（每位平均） | 1.00 | 0.00 | -1.00 |" in text
    assert "| 带读：通过 | 3/6（50%） | 9/12（75%） | +25 个百分点 |" in text
    assert "| 带读：跳过 | 3/6（50%） | 2/12（17%） | -33 个百分点 |" in text
    assert "| 阅读卡：合格篇数 | — | 1/2（50%） | — |" in text
    assert "| 阅读卡：检查项通过 | — | 11/14（79%） | — |" in text
    assert cohort_report.compare([], new) == "两轮里有一轮没有上线记录，比不了。"


def test_twenty_four_students_register_sign_in_and_enter(client):
    """组长要的「20+ 虚拟用户注册」做成回归：20 张人设 + 4 位重复，每位走真实注册 → 登出 → 登录 → 进入，不调模型。
    之后谁改了注册、登录、限频或进入这一段，这里先红。"""
    import personas
    ids = [p["id"] for p in personas.PERSONAS]
    assert len(ids) >= 20
    cohort = ids + ids[:4]
    seen_uid, seen_name = set(), set()
    for pid in cohort:
        t = _tools(client)
        first = t.start_as_student(pid, "regression")
        assert first["ok"] and t.s.token and t.s.username.startswith("bot_qa_"), pid
        assert t.s.auth_ms["register"] >= 0 and t.s.auth_ms["signin"] >= 0
        seen_uid.add(t.s.uid)
        seen_name.add(t.s.username)
        out = t.press("开始今天的一件事")
        if out["screen"] == "enter_confirm":
            out = t.press("直接进入")
        assert t.s.entered and "enter" in t.s.done and out["screen"] == "today", (pid, out["text"][:200])
        assert t.end_day("回归")["ok"]
    assert len(seen_uid) == len(cohort) == len(seen_name) == 24
    summary = store.agent_runs_summary(limit=100)
    assert summary["accounts"] == 24 and len(summary["runs"]) == 24
    assert all(r["ended_at"] and "enter" in r["done"] for r in summary["runs"])


def test_read_screen_lists_what_the_page_lists(client):
    """研读页的「推荐论文」来自 /api/papers/recommend（页面 renderRead），不是旧的方向目录；
    没东西可推荐时页面退到默认工具包的经典论文，人工学生看到的也要是这一份。"""
    t = _tools(client)
    t.start_as_student("careless")
    seen = []
    real = t.api.call

    def spy(method, path, *a, **kw):
        seen.append(path.split("?")[0])
        return real(method, path, *a, **kw)

    t.api.call = spy
    out = t.press("研读")
    assert out["screen"] == "read" and "/api/papers/recommend" in seen
    # 没选方向、没画像：基础列表（带一句说明），里面有工具包的经典论文；还能选方向
    assert "依据较少" in out["text"] or "基础列表" in out["text"]
    assert t.s.papers and all(p.get("card_kit") == "llm-eval" for p in t.s.papers)
    assert "选方向：" in out["text"]
    # 选了没有目录、也没有工具包的方向：推荐是空的 → 页面退到默认工具包，说清楚这是哪来的
    mcp_student.call_tool(t, "choose_direction", {"code": "psy"})
    out = t.press("研读")
    assert "下面是工具包「" in out["text"] and "还没有方向" not in out["text"]
    assert len(t.s.papers) >= 5 and t.s.papers[0]["arxiv_id"] == "2009.03300"
    assert any("打开论文 1" == lab for lab, _ in t.s.buttons)


def test_run_cohort_plans_writes_wrappers_and_runs_waves(tmp_path):
    """一条命令跑一批：分人设、给每位写包装命令和提示词、一波一波起外壳。这里用假外壳，不起模型。"""
    assert run_cohort.plan(["a", "b", "c"], 5) == ["a", "b", "c", "a", "b"] and run_cohort.plan([], 3) == []
    students = run_cohort.prepare(tmp_path / "c", "http://127.0.0.1:1", "tok-12345678", ["premed_y2", "psy_y2"], "m", 30, "t1")
    assert [s["name"] for s in students] == ["s01", "s02"]
    wrapper = Path(students[0]["cmd"]).read_text(encoding="utf-8")
    assert "QIYAN_STUDENT=t1-s01" in wrapper and "student_cli.py" in wrapper and os.access(students[0]["cmd"], os.X_OK)
    prompt = Path(students[1]["prompt"]).read_text(encoding="utf-8")
    assert f"{students[1]['cmd']} start_as_student psy_y2 m" in prompt and "已经走了 30 条命令" in prompt
    assert "{cmd}" not in prompt and "{persona}" not in prompt and "fill_card" in prompt
    # 提示词里列的工具都是真有的工具
    listed = set(re.findall(r"^  ([a-z_]+)\b", prompt, re.M))
    assert listed and listed <= {t["name"] for t in mcp_student.TOOLS}, listed
    logs: list[str] = []
    run_cohort.run_waves(students, "head -n 1; echo ran {cmd}", 1, 30, log=logs.append)
    assert all(s["exit"] == 0 for s in students)
    out = Path(students[0]["out"]).read_text(encoding="utf-8")
    assert "你要扮演" in out and f"ran {students[0]['cmd']}" in out
    assert len([line for line in logs if line.startswith("第 ")]) == 2
    # 外壳没正常结束：记下来，不当成跑完
    run_cohort.run_waves(students[:1], "cat >/dev/null; exit 3", 8, 30, log=logs.append)
    assert students[0]["exit"] == 3
    # --dry-run：只写文件
    assert run_cohort.main(["--base", "http://x", "--token", "tok-12345678", "--personas", "a,b", "--out", str(tmp_path / "d"), "--dry-run"]) == 0
    assert sorted(f.name for f in (tmp_path / "d").iterdir()) == ["s01", "s01.prompt.txt", "s02", "s02.prompt.txt"]


def test_tutor_session_key_matches_the_page_for_papers_outside_a_kit(client, monkeypatch):
    """带读会话按 (用户, 工具包, 论文) 存。页面打开论文时带这一条自己的 card_kit（不在工具包里的论文是空串），
    工具层原来没有就沿用上一篇的、再没有就拿第一个工具包（llm-eval）：同一个账号在页面上看不到工具层开的带读
    （2026-11-29 用第二轮的库截图时查实）。"""
    t = _tools(client)
    t.start_as_student("careless")
    starts = []
    real = t.api.call

    def fake(method, path, *a, **kw):
        if path.startswith("/api/tutor/") and path.endswith("/start"):
            starts.append((path, a[0] if a else kw.get("body")))
            return {"status": "active", "slots": [], "cur": 0, "total": 0, "stations": []}
        if path.startswith("/api/papers/"):
            return {"title": "T", "text": "正文", "sections": []}
        return real(method, path, *a, **kw)

    monkeypatch.setattr(t.api, "call", fake)
    t.s.kit = "llm-eval"  # 之前看过工具包列表
    t.s.papers = [{"arxiv_id": "2307.03172", "title": "不在工具包里"},
                  {"arxiv_id": "2009.03300", "title": "工具包里的", "card_kit": "llm-eval"}]
    t.open_paper(1)
    assert t.s.kit == ""
    t.start_tutor()
    t.open_paper(2)
    t.start_tutor()
    assert [(p, b["kit"]) for p, b in starts] == [("/api/tutor/2307.03172/start", ""), ("/api/tutor/2009.03300/start", "llm-eval")]

