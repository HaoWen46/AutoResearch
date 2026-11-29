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
              "先选一个方向，才知道给你推哪些论文。", "方向基础练习 · 可选", "打开方向练习", "搜论文（中英文都行）"):
        assert s in js, s
    for s in ("还没有能用来检索的兴趣话题", "arXiv 只认英文关键词", "arXiv 只认英文", '"库内"'):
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
    """VC-13：不在阅读卡工具包里的论文，读完后不再叫人预填阅读卡；工具包里的论文原话不变。
    2026-11-29 读者小组 6/6 不知道「阅读卡工具包」指什么：这种论文的那两句不提阅读卡，写读完了、过了几题、下一步。"""
    js = APP_JS.read_text(encoding="utf-8")
    assert "阅读卡工具包里，没有阅读卡" not in js
    assert '"这篇读完了，已交卷。"' in js and "带读不设及格线，交卷就算读完。" in js
    assert "带读不设及格线，点「交卷」这篇就记为读完。" in js and '"回研读换一篇"' in js
    assert '"从头再带读（清空这次的答案）"' in js and '"linkish tutor-launch", "再带读一遍"' not in js
    # 有阅读卡的论文：2026-11-29 第二次读者小组之后不再写「预填」「改完再交」，按钮是「去填阅读卡」
    assert "读完了。把你写过的答案预填进阅读卡，改完再交。" not in js and '"预填进阅读卡"' not in js
    assert '"去填阅读卡"' in js and "没过的不用重答。" in js
    call = re.search(r"const panel = tutorPanel\(\{.*?\n  \}\);", js, re.S)
    assert call, "找不到 tutorPanel({ 调用处"
    assert "hasCard: showCard" in call.group(0)
    sig = re.search(r"function tutorPanel\(\{([^}]*)\}\)", js)
    assert sig and "hasCard" in sig.group(1)



def test_tutor_finish_hands_off_to_the_reading_card():
    """2026-11-29 读者小组（有阅读卡的论文，手机截图）：按完「预填进阅读卡」面板原地不动，只多出几行阅读卡验收项名、
    同样的字再弹一遍；6/6 看不出做成没有，认真读者 3/3 说下一步是再按一次。现在按钮带人到填好的阅读卡表单，
    表单顶上写这张卡还没交、搬进来了哪几栏；验收项名不再印在带读面板上。"""
    js = APP_JS.read_text(encoding="utf-8")
    hand = re.search(r"onPrefill: \(prefill\) => \{.*?\n    \},", js, re.S)
    assert hand, "找不到 renderCard 里的 onPrefill"
    body = hand.group(0)
    assert "applyTutorPrefill(state.fields, prefill)" in body and 'applyMode("card")' in body
    assert "toast(" not in body, "不再把验收项名弹出来"
    fin = re.search(r"async function finishTutor\(\) \{.*?\n  \}", js, re.S)
    assert fin and "tutor-miss" not in fin.group(0) and "out.missing" not in fin.group(0)
    assert "if (hasCard !== false && onPrefill) onPrefill(out.prefill || {});" in fin.group(0)
    assert '"这是这篇的阅读卡，还没交。"' in js and "function tutorPrefillLine(prefill, alts, labels, submitLabel)" in js
    assert '"回带读看题"' in js
    css = (APP_JS.parent.parent / "css" / "styles.css").read_text(encoding="utf-8")
    assert ".prefill-note" in css and ".prefill-line" in css and ".prefill-sub" in css
