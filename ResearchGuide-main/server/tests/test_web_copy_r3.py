import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[2] / "web" / "js" / "app.js"
NODE = shutil.which("node")


def test_web_copy_r3_strings():
    js = APP_JS.read_text(encoding="utf-8")
    for s in ("推荐论文", "我的阅读卡", "对比表", "有全文", "译名待校", "splitZhTitle", "挑几篇论文",
              "先选一个方向，才知道给你推哪些论文。", "方向基础练习 · 可选", "打开方向练习", "搜论文（英文关键词）"):
        assert s in js, s
    for s in ("还没有能用来检索的兴趣话题", "arXiv 只认英文关键词", '"库内"'):
        assert s not in js, s


def test_split_zh_title_regex():
    if NODE is None:
        pytest.skip("没有 node")
    js = APP_JS.read_text(encoding="utf-8")
    src = re.search(r"function splitZhTitle\(t\) \{.*?\n\}", js, re.S).group(0)
    code = src + '\nconsole.log(JSON.stringify([splitZhTitle("大规模多任务语言理解评测（机器待核）"), splitZhTitle("大规模多任务语言理解评测")]));'
    proc = subprocess.run([NODE, "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    a, b = json.loads(proc.stdout)
    assert a == {"zh": "大规模多任务语言理解评测", "unverified": True}
    assert b["unverified"] is False


def test_tutor_finish_copy_for_papers_without_reading_card():
    """VC-13：不在阅读卡工具包里的论文，读完后不再叫人预填阅读卡；工具包里的论文原话不变。"""
    js = APP_JS.read_text(encoding="utf-8")
    assert "这篇不在阅读卡工具包里" in js
    assert "已交卷。这篇不在阅读卡工具包里，没有阅读卡；可以回研读换一篇。" in js
    assert "读完了。这篇不在阅读卡工具包里，没有阅读卡；点交卷记为读完。" in js
    assert "读完了。把你写过的答案预填进阅读卡，改完再交。" in js
    call = re.search(r"const panel = tutorPanel\(\{.*?\n  \}\);", js, re.S)
    assert call, "找不到 tutorPanel({ 调用处"
    assert "hasCard: showCard" in call.group(0)
    sig = re.search(r"function tutorPanel\(\{([^}]*)\}\)", js)
    assert sig and "hasCard" in sig.group(1)
