# -*- coding: utf-8 -*-
"""带读判语在页面上的样子（2026-11-29 Haiku 读者小组 12 人看两屏截图的共识项）：
说清过没过、同一句不印两遍、作答框跟着内容长高、手机上聊天入口的字条不压正文。"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[2] / "web"
APP_JS = WEB / "js" / "app.js"
CSS = WEB / "css" / "styles.css"
NODE = shutil.which("node")


def test_verdict_word_says_pass_or_fail():
    if NODE is None:
        pytest.skip("没有 node")
    js = APP_JS.read_text(encoding="utf-8")
    src = re.search(r"function tutorVerdictWord\(sl\) \{.*?\n\}", js, re.S).group(0)
    cases = [{"status": "retry", "attempts": 1}, {"status": "skipped", "attempts": 2}, {"status": "pass", "attempts": 1},
             {"status": "pending", "attempts": 1}, {"status": "open", "attempts": 0}, None]
    code = src + f"\nconsole.log(JSON.stringify({json.dumps(cases)}.map(tutorVerdictWord)));"
    proc = subprocess.run([NODE, "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == ["这次没过。", "这次没过。", "通过。", "", "", ""]


def test_feedback_block_prints_each_sentence_once_and_in_reading_order():
    js = APP_JS.read_text(encoding="utf-8")
    block = js[js.index("const verdictText = sl.feedback || sl.note"):js.index('why.appendChild(el("summary", "", "判卷依据"))')]
    # 灰色 note 只在它和判语不是同一句时才印
    assert "if (sl.note && sl.note !== verdictText)" in block
    assert "fb.textContent = tutorVerdictWord(sl) + verdictText;" in block
    # 顺序：判语 → 缺什么 → 看原文这一节 → 判卷依据
    assert block.index("tutor-verdict") < block.index("tutor-miss") < block.index("看原文这一节")
    assert js.count("note.textContent = sl.note;") == 1


def test_answer_box_grows_and_phone_chat_caption_is_hidden():
    js = APP_JS.read_text(encoding="utf-8")
    assert "const fitAnswer = () =>" in js and js.count("fitAnswer()") >= 3
    assert "requestAnimationFrame(fitAnswer" not in js  # 后台标签页不跑 rAF
    css = CSS.read_text(encoding="utf-8")
    phone = css[css.index("@media (max-width: 600px) {\n  .chat-dialog, .chat-dialog.is-wide"):]
    phone = phone[:phone.index("\n}\n") + 3]
    assert ".chat-launcher-caption { display: none; }" in phone
    # 手机上是贴右边的窄条，不是 64px 的圆：圆压住表单输入框右边一截
    assert ".chat-launcher { right: 0; bottom: max(24px, env(safe-area-inset-bottom)); width: 34px; height: 56px;" in phone
    assert ".chat-launcher::before { content: ''; position: absolute; inset: -6px 0 -6px -10px; }" in phone


def test_asset_version_is_one_value_everywhere():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    seen = set(re.findall(r"\?v=(w\d+)", html)) | set(re.findall(r"界面版本 <b>(w\d+)</b>", html))
    assert len(seen) == 1, seen


def test_tally_counts_passed_slots():
    """读完后那句话里的数（读者小组 5/6 说做完没有成绩）：几题、过了几题；没有题不写数。"""
    if NODE is None:
        pytest.skip("没有 node")
    js = APP_JS.read_text(encoding="utf-8")
    src = re.search(r"function tutorTally\(sess\) \{.*?\n\}", js, re.S).group(0)
    cases = [{"slots": [{"status": "pass"}, {"status": "fail"}, {"status": "pass"}, None]}, {"slots": []}, None]
    code = src + f"\nconsole.log(JSON.stringify({json.dumps(cases)}.map(tutorTally)));"
    proc = subprocess.run([NODE, "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == ["3 题过了 2 题", "", ""]

