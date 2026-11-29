# -*- coding: utf-8 -*-
"""服务端带读：模型出题、模型按标准判卷；代码只钉硬事实。"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import arxiv  # noqa: E402
import llm  # noqa: E402
import main  # noqa: E402
import quotes  # noqa: E402
import reading  # noqa: E402
import store  # noqa: E402
import tutor  # noqa: E402

_REAL_CHAT_JSON = llm.chat_json

AID = "2009.03300"
KIT = "llm-eval"
PAD = (" This paragraph adds enough English words so the station is longer than two hundred "
       "characters and will not be merged into the next station by the length rule. ") * 3

DIMS = {"models": "LLaMA2", "task": "自建 canary 数据", "language": "英文", "metric": "p 值",
        "judge": "统计检验", "direction": "up", "contamination": "论文就是讲污染的"}

OWN = {
    "q_claim": "作者声称做成了一套能证明测试集污染的统计办法。",
    "q_problem": "这一节在讲模型可能把评测题背进参数里。",
    "q_method": "他们比较原始顺序和打乱顺序的似然。",
    "q_assumption": "测试集样本的原始顺序被当成可交换的。",
    "q_change": "我会在只出现一次的污染样本上再测一遍功效。",
}
QUOTES = {
    "q_claim_quote": "We show that a new benchmark measures contamination reliably.",
    "q_evidence": "On LLaMA2 the test reaches a p-value below 0.01 for canaries.",
    "q_limit": "The p-values presented do not have multiple test corrections applied.",
}


def _paper(**extra) -> dict:
    text = "\n".join([
        "We present a short abstract here. " + QUOTES["q_claim_quote"],
        "1 Introduction",
        "Large language models may memorize evaluation items from the internet. " + PAD,
        "2 Related Work",
        "Prior papers discussed contamination but did not give a numbered heading test. " + PAD,
        "3 A Multitask Test",
        "We compare original and shuffled order likelihoods in this section. " + PAD,
        "4 Experiments",
        QUOTES["q_evidence"] + " " + PAD,
        "5 Limitations",
        QUOTES["q_limit"] + " " + PAD,
        "6 Conclusion",
        "We believe single-duplication tests remain an open problem. " + PAD,
        "References",
        "Some citations live here.",
        "1 Introduction",
        "This appendix reprint of Introduction must not become a station. " + PAD,
    ])
    return {"id": AID, "title": "Measuring Massive Multitask Language Understanding",
            "source": "html", "url": f"https://arxiv.org/abs/{AID}", "text": text, **extra}


def _tutor_items() -> dict:
    return {"items": [
        {"qid": "q_claim_quote", "anchor": None, "question": "抄一句主张原话", "hint": "We show",
         "criteria": ["引的句子说的是本文做成或提出的东西"]},
        {"qid": "q_claim", "anchor": None, "question": "用自己的话写主张", "hint": "别抄",
         "criteria": ["说出了本文做成或提出的具体东西"]},
        {"qid": "q_problem", "anchor": None, "question": "这一节在解决什么", "hint": "读引言",
         "criteria": ["说出本节要解决的问题"]},
        {"qid": "q_method", "anchor": None, "question": "他们怎么做的", "hint": "写步骤",
         "criteria": ["写出至少一个具体步骤或做法"]},
        {"qid": "q_assumption", "anchor": None, "question": "默认没检验的前提", "hint": "找前提",
         "criteria": ["指出一个前提或默认条件"]},
        {"qid": "q_evidence", "anchor": None, "question": "抄一句带数字的结果", "hint": "找数字",
         "criteria": ["句子里的数字是本文自己的实验结果"]},
        {"qid": "q_limit", "anchor": None, "question": "抄一句局限", "hint": "看局限段",
         "criteria": ["句子是作者承认没做到的事"]},
        {"qid": "q_change", "anchor": None, "question": "你会改哪一处", "hint": "只写一处",
         "criteria": ["是一处具体改动并说明改了什么"]},
    ]}


def _grade_ok(user: str, **extra) -> dict:
    n = len(re.findall(r"^C\d+ \|", user or "", re.M)) or 1
    return {"pass": True, "reasons": [f"C{i + 1} 满足" for i in range(n)],
            "missing": [], "feedback": extra.get("feedback") or "对，说到了要点"}


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "tutor.db")
    store.init_db()
    paper = _paper()
    monkeypatch.setattr(arxiv, "fulltext", lambda aid: {**paper, "id": arxiv.clean_id(aid)})
    monkeypatch.setattr(arxiv, "cached", lambda aid: {**paper, "id": arxiv.clean_id(aid)})
    monkeypatch.setattr(llm, "enabled", lambda uid=None: False)
    monkeypatch.setattr(llm, "ready", lambda uid=None: False)


@pytest.fixture
def fake_model(monkeypatch):
    counts = {"paper-tutor": 0, "paper-quiz-grade": 0, "other": 0}
    seen = []

    def chat_json(system, user, **kw):
        tag = kw.get("tag") or ""
        seen.append({"tag": tag, "user": user, "kw": kw, "system": system})
        if tag == "paper-tutor":
            counts["paper-tutor"] += 1
            return _tutor_items()
        if tag == "paper-quiz-grade":
            counts["paper-quiz-grade"] += 1
            return _grade_ok(user)
        counts["other"] += 1
        return None

    monkeypatch.setattr(llm, "ready", lambda uid=None: True)
    monkeypatch.setattr(llm, "enabled", lambda uid=None: True)
    monkeypatch.setattr(llm, "chat_json", chat_json)
    return {"counts": counts, "seen": seen}


def uid(name="t"):
    return store.create_user(name)["uid"]


def _answer(sl):
    if sl["qid"] in QUOTES:
        return QUOTES[sl["qid"]]
    return OWN[sl["qid"]]


def test_stations_use_numbered_headings_and_merge_unknown_into_method():
    keys = [s["key"] for s in tutor.stations(_paper())]
    assert keys == ["abstract", "intro", "method", "exp", "limit", "concl"]
    text = _paper()["text"]
    assert "appendix reprint" in text
    last = tutor.stations(_paper())[-1]
    assert "appendix reprint" not in text[last["start"]:last["end"]]


def test_stations_fallback_to_arxiv_sections_when_few_numbered_headings():
    text = "\n".join([
        "Abstract\nA short abstract about the method.\n",
        "Introduction\n" + PAD,
        "Methods\n" + PAD,
        "Experiments\n" + PAD,
        "Limitations\n" + PAD,
        "Conclusion\n" + PAD,
    ])
    paper = _paper(text=text)
    keys = [s["key"] for s in tutor.stations(paper)]
    assert "intro" in keys and "method" in keys


def test_stations_never_built_on_acknowledgement_or_references():
    """VC-01：没有编号小节的论文，致谢 / 参考文献 / 参考文献之后的小节都不成站（原来被当成「方法」出题）。"""
    text = "\n".join([
        "Abstract", "We study how feedback control shapes a response. " + PAD,
        "Acknowledgement", "Numerical analysis ran on the Hyak cluster and was funded by a grant. " + PAD,
        "References", "[1] Someone et al. A cited paper about something else entirely. " + PAD,
        "Experiments", "This experiments section is an appendix printed after the reference list. " + PAD,
    ])
    sts = tutor.stations(_paper(text=text))
    refs_at = text.index("References")
    heads = [s["heading"].lower() for s in sts]
    assert not any(h.startswith("acknowledg") or h == "references" for h in heads), heads
    assert all(s["start"] < refs_at and s["end"] <= refs_at for s in sts), sts
    assert "method" not in [s["key"] for s in sts]

    survey = "\n".join([
        "Abstract", "A survey of recent systems. " + PAD,
        "Results", "The measured accuracy improves by 12 percent on the benchmark. " + PAD,
        "References", "[1] Another cited paper that must never anchor a question. " + PAD,
    ])
    sts = tutor.stations(_paper(text=survey))
    assert [s["key"] for s in sts] == ["abstract", "exp"]
    assert sts[-1]["end"] == survey.index("References")
    placed = {p["qid"]: p["station"] for p in tutor._place_slots(sts)}
    assert placed["q_method"] == "exp" and placed["q_assumption"] == "exp"


ROMAN_HEADS = ["I Introduction", "II Model", "III Results", "IV Discussion", "V Materials and Methods"]


def _roman_text(heads=ROMAN_HEADS, dot=False) -> str:
    """罗马数字编号的论文（照试跑库里 2509.22997 的样子）：参考文献里有作者缩写，文献表后面的补充材料又从 I 编起。"""
    lines = ["Design principles of a response", "We recast the response as a feedback-controlled program. " + PAD]
    for head in heads:
        num, _, title = head.partition(" ")
        lines += [f"{num}. {title}" if dot else head, f"Body of the section called {title}. " + PAD]
    lines += ["References", "V. R. Buchholz, M. Flossdorf,", "Science 340 , 630 (2013). " + PAD,
              "I. Eizenberg-Magar, J. Rimer, I. Zaretsky,", "Proc. Natl. Acad. Sci. 114 , E6447 (2017). " + PAD,
              ("I. " if dot else "I ") + "Model of T-cell response to infections", "Supplementary text after the reference list. " + PAD]
    return "\n".join(lines)


def test_roman_numeral_headings_become_stations():
    """VC-09：I Introduction / II Model… 原来不算编号标题，整篇只剩一站「摘要」，八道题都出在开头 3500 字上。"""
    text = _roman_text()
    sts = tutor.stations(_paper(text=text))
    refs_at = text.index("References")
    assert [s["label"] for s in sts] == ["摘要", "引言", "方法", "实验", "局限", "方法"]
    assert [s["heading"] for s in sts] == ["Abstract"] + ROMAN_HEADS  # 原文的编号，不是 2 Model
    for st in sts[1:]:
        assert text[st["start"]:].split("\n", 1)[0] == st["heading"]  # 页面「看原文这一节」拿 heading 和原文的行逐字比
    assert all(s["start"] < refs_at and s["end"] <= refs_at for s in sts), sts
    assert [(a["end"], b["start"]) for a, b in zip(sts, sts[1:])] == [(b["start"], b["start"]) for b in sts[1:]]


def test_roman_numeral_headings_in_pdf_text_and_author_initials_in_references():
    """上传的 PDF 里标题带点（I. Introduction），参考文献里的「V. R. Buchholz, M. Flossdorf,」同样对得上编号的写法。
    五节的论文里它不是「下一个编号」；四节的论文里它正好是，但落在参考文献之后。两种都不能成站。"""
    for heads in (ROMAN_HEADS[:4], ROMAN_HEADS):
        text = _roman_text(heads, dot=True)
        assert tutor.PDF_HEAD_RE.search(text[text.index("References"):]).group(0) == "V. R. Buchholz, M. Flossdorf,"
        sts = tutor.stations(_paper(text=text, source="pdf"))
        assert [s["heading"] for s in sts] == ["Abstract"] + heads
        assert all(s["end"] <= text.index("References") for s in sts), sts


ARABIC_ONLY_HEAD_RE = re.compile(r"^(\d{1,2})[ \t]+([A-Z][^\n]{1,80})$", re.M)  # 认罗马数字之前的写法


def _with_first_line(line: str, text: str) -> str:
    return line + "\n" + text


STRAY_ROMAN_CASES = {
    "标题以 I 开头": _with_first_line("I Know What You Did Last Summer", _paper()["text"]),
    "作者叫 I Wayan": _with_first_line("I Wayan Sudiarta", _paper()["text"]),
    "正文里夹一行 II": _paper()["text"].replace("2 Related Work", "II A Roman Line In An Arabic Paper\n" + PAD + "\n2 Related Work"),
    "两串都够三个": _paper()["text"].replace("1 Introduction", "I Overview\n" + PAD + "\nII Setup\n" + PAD + "\nIII Notes\n" + PAD + "\n1 Introduction", 1),
    "罗马数字只有两个": "\n".join(["A short abstract about a response. " + PAD, "I Introduction", "Intro body. " + PAD,
                                 "II Conclusion", "Closing body. " + PAD, "References", "[1] A cited paper. " + PAD]),
    "没有编号、开头一行 I": "\n".join(["I Wayan Sudiarta", "Abstract", "A short abstract about the method. " + PAD,
                                     "Introduction", PAD, "Methods", PAD, "Experiments", PAD, "Conclusion", PAD]),
}


def test_title_starting_with_capital_i_does_not_switch_an_arabic_paper_to_roman():
    """VC-09：标题是「I Know What You Did Last Summer」的论文，正文编号是 1 2 3…，分站和去掉这行标题时一样。
    （按「第一个标题定样式」做的那一版会把这行当成 I，后面的 1 Introduction… 全部不算，掉进没有编号那条路。）"""
    plain = _paper()["text"]
    want = [(s["key"], s["heading"]) for s in tutor.stations(_paper())]
    assert [h for _, h in want] == ["Abstract", "1 Introduction", "3 A Multitask Test", "4 Experiments", "5 Limitations", "6 Conclusion"]
    for first in ("I Know What You Did Last Summer", "I Wayan Sudiarta"):
        sts = tutor.stations(_paper(text=_with_first_line(first, plain), title=first))
        assert [(s["key"], s["heading"]) for s in sts] == want, first


@pytest.mark.parametrize("name", sorted(STRAY_ROMAN_CASES))
def test_paper_without_a_roman_run_is_split_as_before(monkeypatch, name):
    """VC-09：罗马数字那一串凑不满三个标题，或者阿拉伯数字那一串已经够三个，分站和只认阿拉伯数字时逐项相同。"""
    paper = _paper(text=STRAY_ROMAN_CASES[name])
    assert any(not m.group(1).isdigit() for m in tutor.HEAD_RE.finditer(paper["text"]))  # 确实有对得上罗马数字写法的行
    got = tutor.stations(paper)
    monkeypatch.setattr(tutor, "HEAD_RE", ARABIC_ONLY_HEAD_RE)
    assert got == tutor.stations(paper)


def test_roman_run_wins_over_a_short_arabic_run():
    """VC-09：罗马数字编号的论文里夹着一两行阿拉伯数字开头的行（「1 Department of Physics」这种单位行），仍按罗马数字分站。"""
    roman = _roman_text()
    for stray in ("1 Department of Physics, University of Somewhere", "1 Department of Physics\n2 Institute of Biology"):
        text = roman.replace("I Introduction", stray + "\nI Introduction", 1)
        assert text != roman
        assert [s["heading"] for s in tutor.stations(_paper(text=text))] == ["Abstract"] + ROMAN_HEADS


@pytest.mark.parametrize("token, want", [
    ("1", 1), ("12", 12), ("I", 1), ("II", 2), ("IV", 4), ("V", 5), ("IX", 9), ("XIV", 14), ("XVIII", 18), ("XXXIX", 39),
    ("IIII", 0), ("VX", 0), ("IIV", 0), ("VV", 0), ("XXXX", 0),
])
def test_head_num_reads_arabic_and_roman_numbers(token, want):
    assert tutor._head_num(token) == want


def test_numbered_acknowledgements_is_not_a_station():
    """VC-10：有编号的「5 Acknowledgements」原来落到 _classify 最后一行，成了第二个「方法」站。"""
    text = "\n".join([
        "We present a short abstract here. " + PAD,
        "1 Introduction", "Models may memorize evaluation items. " + PAD,
        "2 Method", "We compare original and shuffled order likelihoods. " + PAD,
        "3 Experiments", "The test reaches a p-value below 0.01 for canaries. " + PAD,
        "4 Conclusion", "Single-duplication tests remain an open problem. " + PAD,
        "5 Acknowledgements", "Numerical analysis ran on the Hyak cluster and was funded by a grant. " + PAD,
        "References", "[1] A cited paper. " + PAD,
    ])
    sts = tutor.stations(_paper(text=text))
    ack_at = text.index("5 Acknowledgements")
    assert [s["heading"] for s in sts] == ["Abstract", "1 Introduction", "2 Method", "3 Experiments", "4 Conclusion"]
    assert [s["key"] for s in sts].count("method") == 1
    assert all(s["end"] <= ack_at for s in sts), sts  # 致谢那一段不属于任何一站


@pytest.mark.parametrize("title", [
    "Acknowledgements", "Acknowledgments", "Acknowledgement", "References", "Bibliography", "Appendix",
    "Author Contributions", "Funding", "Competing Interests", "Data Availability",
])
def test_classify_skips_back_matter(title):
    assert tutor._classify(title) is None
    assert tutor._classify("Materials and Methods") == "method" and tutor._classify("Our Framework") == "method"


def test_abstract_only_paper_has_one_station_and_flags_it(fake_model, monkeypatch):
    paper = _paper(source="abstract", text="We show only the abstract in this fallback paper.")
    sts = tutor.stations(paper)
    assert len(sts) == 1 and sts[0]["key"] == "abstract" and "只拿到摘要" in sts[0]["label"]
    monkeypatch.setattr(arxiv, "fulltext", lambda aid: {**paper, "id": arxiv.clean_id(aid)})
    monkeypatch.setattr(arxiv, "cached", lambda aid: {**paper, "id": arxiv.clean_id(aid)})
    pub = tutor.start(uid(), KIT, AID)
    assert "只拿到摘要" in pub["notice"]
    assert all(s["station"] == "abstract" for s in pub["slots"])
    assert pub["summary_only"] and pub["total"] == 3
    assert not any(s["type"] in ("number", "limitation") for s in pub["slots"])


def test_full_flow_with_model_grading(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    hard_ok = 0
    while sess["status"] == "active":
        sl = sess["slots"][sess["cur"]]
        out = tutor.turn(u, KIT, AID, sl["qid"], _answer(sl), False, sess["rev"])
        if out["verdict"]["pass"] or out["verdict"]["state"] == "pending":
            hard_ok += 1
        sess = out["session"]
        assert out["verdict"]["pass"] or sl.get("skippable") or out["verdict"]["state"] == "pending"
    fin = tutor.finish(u, KIT, AID)
    for key in ("claim", "claim_quote", "evidence_quote", "method", "assumption", "limitation_quote", "change"):
        assert fin["prefill"].get(key), key
    review = reading.review_card(reading.kit(KIT), arxiv.cached(AID), fin["prefill"], DIMS, [])
    assert review["pass"], review
    assert fake_model["counts"]["paper-quiz-grade"] == hard_ok
    assert fake_model["counts"]["paper-tutor"] <= 6


def test_find_quote_must_be_verbatim_and_in_station(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    assert sl["type"] == "find_quote"
    before = fake_model["counts"]["paper-quiz-grade"]
    bad = tutor.turn(u, KIT, AID, sl["qid"], "this sentence is not in the paper at all", False, sess["rev"])
    assert not bad["verdict"]["pass"]
    assert fake_model["counts"]["paper-quiz-grade"] == before
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, bad["session"]["rev"])
    assert out["verdict"]["pass"]
    assert fake_model["counts"]["paper-quiz-grade"] == before + 1


def test_find_quote_rejects_paper_title():
    paper = _paper()
    paper = {**paper, "text": paper["title"] + "\n" + paper["text"]}
    slot = {"type": "find_quote", "field": "claim_quote", "question": "q", "hint": ""}
    st = {"key": "abstract", "label": "摘要", "start": 0, "end": len(paper["text"])}
    assert not tutor.judge(slot, paper["title"], paper, st)["pass"]
    assert tutor.judge(slot, QUOTES["q_claim_quote"], paper, st)["pass"]
    body = "We show that benchmark contamination is detectable even when models are small."
    titled = {
        **_paper(),
        "title": "Benchmark contamination is detectable",
        "text": ("Lead-in words that push the quote past the title zone. " + body + " " + PAD),
    }
    st2 = {"key": "abstract", "label": "摘要", "start": 0, "end": len(titled["text"])}
    assert not tutor.judge(slot, titled["title"], titled, st2)["pass"]
    assert tutor.judge(slot, body, titled, st2)["pass"]


def test_number_answer_needs_a_digit():
    paper = _paper()
    slot = {"type": "number", "field": "evidence_quote", "question": "q", "hint": ""}
    st = {"key": "exp", "label": "实验", "start": 0, "end": len(paper["text"])}
    assert not tutor.judge(slot, "no digits in this answer text", paper, st)["pass"]
    assert tutor.judge(slot, QUOTES["q_evidence"], paper, st)["pass"]


def test_number_answer_without_digit_is_told_so_not_about_tables():
    """VC-02：没引表格的学生不该看到「表格里的字核对不了」。"""
    paper = _paper()
    slot = {"type": "number", "field": "evidence_quote", "question": "q", "hint": ""}
    st = {"key": "exp", "label": "实验", "start": 0, "end": len(paper["text"])}
    got = tutor.judge(slot, "不知道", paper, st)
    assert not got["pass"]
    assert got["note"] == "这题要引一句带数字的正文原句（你的回答里没有数字）"
    assert "表格" not in got["note"]


def test_quote_with_lead_in_passes_and_bare_guess_gets_paste_only_hint():
    """VC-04：「我猜是 <原句>」通过；对不上时提示只贴原句。"""
    paper = _paper()
    whole = {"key": "abstract", "label": "摘要", "start": 0, "end": len(paper["text"])}
    find = {"type": "find_quote", "field": "claim_quote", "question": "q", "hint": ""}
    num = {"type": "number", "field": "evidence_quote", "question": "q", "hint": ""}
    claim, evidence = QUOTES["q_claim_quote"], QUOTES["q_evidence"]
    plain = tutor.judge(find, claim, paper, whole)
    assert plain["pass"] and "quote" not in plain
    got = tutor.judge(find, "我猜是 " + claim, paper, whole)
    assert got["pass"] and got["quote"] == claim and got["at"] == plain["at"]
    assert tutor.judge(find, "原文写的是：“" + claim + "”，不太确定。", paper, whole)["quote"] == claim
    got = tutor.judge(num, "原句是 " + evidence, paper, whole)
    assert got["pass"] and got["quote"] == evidence

    bad = tutor.judge(find, "我猜是 online repair 吧", paper, whole)
    assert not bad["pass"] and bad["note"] == tutor.ONLY_QUOTE_NOTE == "只贴原文里的一整句，前后不要加别的字"
    changed = tutor.judge(find, "我猜是 " + claim.replace("reliably", "robustly"), paper, whole)
    assert not changed["pass"] and changed["note"] == tutor.ONLY_QUOTE_NOTE
    # 数字只在多写的那几个字里，引的那句没有数字：不算证据句
    assert not tutor.judge(num, "第 3 句 " + claim, paper, whole)["pass"]


def test_quote_lead_in_keeps_the_other_verdicts():
    """VC-04：句子在别的节、引文太短、引的是标题，仍报各自的原因，不换成「只贴原句」。"""
    paper = _paper()
    find = {"type": "find_quote", "field": "claim_quote", "question": "q", "hint": ""}
    intro = next(s for s in tutor.stations(paper) if s["key"] == "intro")
    assert tutor.judge(find, QUOTES["q_evidence"], paper, intro)["note"] == "这句不在这一节"
    elsewhere = tutor.judge(find, "我猜是 " + QUOTES["q_evidence"], paper, intro)
    assert not elsewhere["pass"] and elsewhere["note"] == "这句不在这一节"
    assert "引文太短" in tutor.judge(find, "不知道", paper, intro)["note"]
    titled = {**paper, "text": paper["title"] + "\n" + paper["text"]}
    top = {"key": "abstract", "label": "摘要", "start": 0, "end": len(titled["text"])}
    got = tutor.judge(find, "好像是 " + paper["title"] + " 吧", titled, top)
    assert not got["pass"] and got["note"] == "这是标题，不是主张原句"
    summary = _paper(source="abstract", text="We show only the abstract in this fallback paper.")
    only = {"key": "abstract", "label": "摘要", "start": 0, "end": len(summary["text"])}
    got = tutor.judge(find, "我猜是 this sentence is from the body", summary, only)
    assert got["note"] == tutor.ONLY_QUOTE_NOTE + "（只拿到了摘要，正文核对不了）"


def test_limitation_quote_with_lead_in_is_retried_like_the_other_quote_questions():
    """VC-12（第二轮 24 位里 systems_y3 的答案）：局限题多写了「原文：」和句号，也用最长的一段英文再对一次。"""
    paper = _paper()
    lim = next(s for s in tutor.stations(paper) if s["key"] == "limit")
    slot = {"type": "limitation", "field": "limitation_quote", "question": "q", "hint": ""}
    plain = tutor.judge(slot, QUOTES["q_limit"], paper, lim)
    assert plain["pass"] and "quote" not in plain
    got = tutor.judge(slot, "原文：" + QUOTES["q_limit"] + "。", paper, lim)
    assert got["pass"] and got["quote"] == QUOTES["q_limit"] and got["at"] == plain["at"]
    # 句子在别的节：照旧说它在哪一节，不换成「只贴原句」
    elsewhere = tutor.judge(slot, "我猜是 " + QUOTES["q_evidence"], paper, lim)
    assert not elsewhere["pass"] and "局限要从那里引" in elsewhere["note"]
    # 全文都没有：提示只贴原句
    bad = tutor.judge(slot, "我猜是 nothing like this sentence appears anywhere in the paper", paper, lim)
    assert not bad["pass"] and bad["note"] == tutor.ONLY_QUOTE_NOTE


def test_lead_in_quote_is_stored_clean_for_the_reading_card(fake_model):
    """VC-04：带着「我猜是」通过的引文，存进阅读卡预填的是原句本身，交卡时还能逐字核对。"""
    u = uid()
    sess = tutor.start(u, KIT, AID)
    while sess["status"] == "active":
        sl = sess["slots"][sess["cur"]]
        ans = _answer(sl)
        if sl["type"] in ("find_quote", "number"):
            ans = "我猜是 " + ans
        out = tutor.turn(u, KIT, AID, sl["qid"], ans, False, sess["rev"])
        assert out["verdict"]["pass"], (sl["qid"], out["verdict"])
        sess = out["session"]
    fin = tutor.finish(u, KIT, AID)
    assert fin["prefill"]["claim_quote"] == QUOTES["q_claim_quote"]
    assert fin["prefill"]["evidence_quote"] == QUOTES["q_evidence"]
    review = reading.review_card(reading.kit(KIT), arxiv.cached(AID), fin["prefill"], DIMS, [])
    assert review["pass"], review


def test_limitation_judge_matches_review_card():
    paper = _paper()
    ok = reading.check_limitation(QUOTES["q_limit"], paper)
    st = next(s for s in tutor.stations(paper) if s["key"] == "limit")
    slot = {"type": "limitation", "field": "limitation_quote", "question": "q", "hint": ""}
    assert tutor.judge(slot, QUOTES["q_limit"], paper, st)["pass"] == ok["pass"]
    intro = "Large language models may memorize evaluation items from the internet."
    no_limit = _paper(text="Abstract\nWe show a result without naming a limitations heading.\n" + intro)
    via_card = reading.check_limitation(intro, no_limit)
    via_tutor = tutor.judge(slot, intro, no_limit, {"key": "abstract", "label": "摘要", "start": 0, "end": len(no_limit["text"])})
    assert via_card["pass"] == via_tutor["pass"]


def test_own_words_rules_same_as_card_and_no_copy_from_question():
    paper = _paper()
    slot = {"type": "own", "field": "claim", "question": "用你自己的话（10–160 字）说：作者声称做成了什么", "hint": "不要抄原句"}
    st = {"key": "abstract", "label": "摘要", "start": 0, "end": 80}
    copied = tutor.judge(slot, "用你自己的话（10–160 字）说：作者声称做成了什么", paper, st)
    assert not copied["pass"]
    prefixed_src = "我认为：" + QUOTES["q_claim_quote"]
    assert not tutor.judge(slot, prefixed_src, paper, st)["pass"]
    prefixed_q = "答：" + slot["question"]
    assert not tutor.judge(slot, prefixed_q, paper, st)["pass"]
    ok = tutor.judge(slot, OWN["q_claim"], paper, st)
    card_ok, _ = reading._check_own(OWN["q_claim"], paper, "主张")
    assert ok["pass"] and card_ok


@pytest.mark.parametrize("data", [
    {"items": [{"qid": "q_claim_quote", "anchor": "S99", "question": "好题目啊", "hint": "x"}]},
    {"items": [{"qid": "unknown", "anchor": None, "question": "好题目啊", "hint": "x"}]},
    {"items": [
        {"qid": "q_claim_quote", "anchor": None, "question": "第一题面文字", "hint": "x"},
        {"qid": "q_claim_quote", "anchor": None, "question": "重复题面文字", "hint": "x"},
    ]},
    {"items": [{"qid": "q_evidence", "anchor": "S1", "question": "数字题", "hint": "x"}]},
    {"items": [{"qid": "q_limit", "anchor": "S1", "question": "局限题", "hint": "x"}]},
    {"items": [{"qid": "q_claim_quote", "anchor": "S1",
                "question": "We show that a new benchmark measures contamination reliably. 泄露", "hint": "x"}]},
    {"items": [{"qid": "q_claim_quote", "anchor": None, "question": 12, "hint": "x"}]},
    {"items": [{"qid": "q_claim_quote", "anchor": None, "question": "x" * 80, "hint": "x"}]},
    {"items": [{"qid": "q_claim_quote", "anchor": None, "question": "缺标准的题", "hint": "x"}]},
    {"items": [{"qid": "q_claim_quote", "anchor": None, "question": "标准太长", "hint": "x",
                "criteria": ["x" * 80]}]},
    {"items": [{"qid": "q_claim_quote", "anchor": None, "question": "标准太多", "hint": "x",
                "criteria": ["a", "b", "c", "d", "e"]}]},
    {"items": [{"qid": "q_claim_quote", "anchor": "S1", "question": "标准含锚点", "hint": "x",
                "criteria": ["We show that a new benchmark measures contamination reliably."]}]},
    {"items": "nope"},
    "nope",
    {"items": [[[[["deep"]]]]] },
])
def test_invalid_model_items_fall_back_per_slot(data):
    paper = _paper()
    sents = tutor.sentences(paper["text"], 0, 200)
    if sents:
        sents[0]["text"] = "We show that a new benchmark measures contamination reliably."
        sents[0]["s"] = "S1"
    slots = [{"qid": "q_claim_quote", "station": "abstract", "type": "find_quote", "field": "claim_quote"},
             {"qid": "q_evidence", "station": "exp", "type": "number", "field": "evidence_quote"},
             {"qid": "q_limit", "station": "limit", "type": "limitation", "field": "limitation_quote"}]
    got = tutor._valid_items(data, slots, sents, paper)
    if got is None:
        return
    assert all(i.get("voice") == "rules" for i in got)


def test_station_questions_are_shared_across_users(fake_model, monkeypatch):
    a, b = uid("a"), uid("b")
    tutor.start(a, KIT, AID)
    tutor.start(b, KIT, AID)
    assert fake_model["counts"]["paper-tutor"] == 1
    monkeypatch.setattr(tutor, "skill_sha", lambda: "changed-skill-sha")
    tutor.start(uid("c"), KIT, AID, restart=True)
    assert fake_model["counts"]["paper-tutor"] == 2
    monkeypatch.setattr(tutor, "skill_sha", lambda: "fail-skill-sha")
    monkeypatch.setattr(llm, "chat_json", lambda *a, **k: None)
    sha = tutor.paper_sha(_paper())
    before = store.get_tutor_questions(AID, "abstract", sha, tutor.PLAN_VERSION, "fail-skill-sha")
    tutor.start(uid("d"), KIT, AID, restart=True)
    after = store.get_tutor_questions(AID, "abstract", sha, tutor.PLAN_VERSION, "fail-skill-sha")
    assert before is None and after is None


def test_answers_only_go_to_grader(fake_model):
    a, b = uid("a"), uid("b")
    sess_a = tutor.start(a, KIT, AID)
    secret = "UNIQUE_STUDENT_ANSWER_TOKEN_918273"
    while sess_a["status"] == "active" and sess_a["cur"] < 3:
        sl = sess_a["slots"][sess_a["cur"]]
        ans = secret if sl["type"] == "own" else _answer(sl)
        out = tutor.turn(a, KIT, AID, sl["qid"], ans, False, sess_a["rev"])
        sess_a = out["session"]
    tutor.start(b, KIT, AID)
    for hit in fake_model["seen"]:
        if hit["tag"] == "paper-quiz-grade" and secret in (hit["user"] or ""):
            continue
        assert secret not in (hit["user"] or "")
    b_grade = [h["user"] for h in fake_model["seen"] if h["tag"] == "paper-quiz-grade"
               and "题型" in (h["user"] or "")]
    # B 还没作答时不应出现 A 的秘密串
    later = [h for h in fake_model["seen"] if h["tag"] == "paper-tutor"]
    assert all(secret not in (h["user"] or "") for h in later)


def test_budget_exhausted_marks_pending(fake_model, monkeypatch):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    assert out["verdict"]["pass"]
    monkeypatch.setattr(llm, "ready", lambda uid=None: False)
    sl = out["session"]["slots"][out["session"]["cur"]]
    pending = tutor.turn(u, KIT, AID, sl["qid"], _answer(sl), False, out["session"]["rev"])
    assert pending["verdict"]["state"] == "pending"
    assert pending["session"]["cur"] > out["session"]["cur"]
    monkeypatch.setattr(llm, "ready", lambda uid=None: True)
    again = tutor.turn(u, KIT, AID, sl["qid"], "", False, pending["session"]["rev"], True)
    assert again["verdict"]["pass"] or again["verdict"]["state"] in ("pass", "pending")


def test_model_calls_per_session_at_most_stations(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    while sess["status"] == "active":
        sl = sess["slots"][sess["cur"]]
        out = tutor.turn(u, KIT, AID, sl["qid"], _answer(sl), False, sess["rev"])
        if not out["verdict"]["pass"] and out["verdict"]["state"] != "pending":
            out = tutor.turn(u, KIT, AID, sl["qid"], "", True, out["session"]["rev"])
        sess = out["session"]
    assert fake_model["counts"]["paper-tutor"] <= len(tutor.stations(_paper()))
    assert fake_model["counts"]["paper-quiz-grade"] <= tutor.GRADE_MAX


def test_attempts_cap_then_skip(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    for _ in range(3):
        out = tutor.turn(u, KIT, AID, sl["qid"], "zzzz not in paper", False, sess["rev"])
        sess = out["session"]
    assert sess["slots"][0]["status"] == "skipped"
    assert sess["cur"] == 1
    assert fake_model["counts"]["paper-quiz-grade"] == 0


def test_stale_qid_or_rev_is_409(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    with pytest.raises(tutor.TutorConflict):
        tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"] + 9)
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    with pytest.raises(tutor.TutorConflict):
        tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    with pytest.raises(tutor.TutorConflict):
        tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, out["session"]["rev"])


def test_one_active_session_per_paper_and_restart_resets(fake_model):
    u = uid()
    first = tutor.start(u, KIT, AID)
    again = tutor.start(u, KIT, AID)
    assert again["rev"] == first["rev"]
    tutor.turn(u, KIT, AID, first["slots"][0]["qid"], QUOTES["q_claim_quote"], False, first["rev"])
    fresh = tutor.start(u, KIT, AID, restart=True)
    assert fresh["cur"] == 0 and fresh["status"] == "active"


def test_paper_text_change_marks_session_stale(fake_model, monkeypatch):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    changed = _paper(text=_paper()["text"] + "\nA new sentence appears after fetch.")
    monkeypatch.setattr(arxiv, "cached", lambda aid: changed)
    monkeypatch.setattr(arxiv, "fulltext", lambda aid: changed)
    sl = sess["slots"][0]
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    assert out["session"]["status"] == "stale"


def test_finish_does_not_submit_or_write_facts(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    while sess["status"] == "active":
        sl = sess["slots"][sess["cur"]]
        out = tutor.turn(u, KIT, AID, sl["qid"], _answer(sl), False, sess["rev"])
        if not out["verdict"]["pass"] and out["verdict"]["state"] != "pending":
            out = tutor.turn(u, KIT, AID, sl["qid"], "", True, out["session"]["rev"])
        sess = out["session"]
    tutor.finish(u, KIT, AID)
    assert store.list_facts(u) == []


def test_non_kit_paper_is_refused():
    with pytest.raises((tutor.TutorError, arxiv.ArxivError)):
        tutor.start(uid(), KIT, "not-an-id")


def test_start_refused_without_model():
    with pytest.raises(tutor.TutorError, match="用不了模型"):
        tutor.start(uid(), KIT, AID)


def test_locate_within_range():
    paper = _paper()
    q = QUOTES["q_claim_quote"]
    whole = quotes.locate(q, paper)
    assert whole["found"]
    far = quotes.locate(q, paper, within=(len(paper["text"]) - 10, len(paper["text"])))
    assert not far["found"]
    near = quotes.locate(q, paper, within=(0, 200))
    assert near["found"] and near.get("at") is not None


def test_hard_fail_never_calls_grader(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    q = sl["question"]
    # 「我认为：<原句>」现在算对上（VC-04）；多写了字、原句又差一个词的仍然不过
    cases = ["short", QUOTES["q_claim_quote"][:-1] + "X",
             "我认为：" + QUOTES["q_claim_quote"].replace("reliably", "robustly"), "答：" + q]
    rev = sess["rev"]
    for ans in cases:
        out = tutor.turn(u, KIT, AID, sl["qid"], ans, False, rev)
        assert not out["verdict"]["pass"]
        rev = out["session"]["rev"]
        if out["session"]["slots"][0]["status"] == "skipped":
            break
    assert fake_model["counts"]["paper-quiz-grade"] == 0


def test_anchor_hit_passes_without_grader(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    paper = _paper()
    loc = quotes.locate(QUOTES["q_claim_quote"], paper)
    row = store.get_tutor(u, KIT, AID)
    sl = row["state"]["slots"][0]
    sl["anchor"] = {"s": "S1", "start": loc["at"], "end": loc["at"] + len(QUOTES["q_claim_quote"])}
    store.save_tutor(u, KIT, AID, row["status"], row["state"], None)
    before = fake_model["counts"]["paper-quiz-grade"]
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, row["state"]["rev"])
    assert out["verdict"]["pass"] and out["verdict"]["hard"]
    assert fake_model["counts"]["paper-quiz-grade"] == before


@pytest.mark.parametrize("data", [
    {"pass": "false", "reasons": ["a"], "missing": [], "feedback": "x"},
    {"pass": False, "reasons": "nope", "missing": [], "feedback": "x"},
    {"pass": False, "reasons": ["a", "b"], "missing": [], "feedback": "x"},
    {"pass": True, "reasons": ["a"], "missing": ["缺内容"], "feedback": "x"},
    {"pass": False, "reasons": [[[[["deep"]]]]], "missing": [], "feedback": "x"},
])
def test_grade_shape_is_validated(fake_model, monkeypatch, data):
    def chat_json(system, user, **kw):
        if kw.get("tag") == "paper-tutor":
            return _tutor_items()
        return data

    monkeypatch.setattr(llm, "chat_json", chat_json)
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    assert out["verdict"]["state"] == "pending"
    assert out["session"]["slots"][0]["status"] == "pending"


def test_grade_feedback_leaking_anchor_is_scrubbed():
    paper = _paper()
    st = {"key": "abstract", "label": "摘要"}
    leaked = QUOTES["q_claim_quote"]
    got = tutor._valid_grade(
        {"pass": False, "reasons": [leaked], "missing": [leaked[:30]], "feedback": leaked},
        1, leaked, st)
    assert got is not None
    assert leaked not in got["feedback"]
    assert all(leaked not in x for x in got["reasons"])


@pytest.mark.parametrize("raw, want", [
    ("回看 S7–S9：先找防御在哪两处干预", "回看这一节原文：先找防御在哪两处干预"),
    ("回看 S5，补上自动校验这层意思", "回看这一节原文：补上自动校验这层意思"),
    ("看 S11–S13：补上统计误差与遗漏变量的区分", "回看这一节原文：补上统计误差与遗漏变量的区分"),
    ("请查看 S1-S3，判断本节有无方法假设", "请回看这一节原文：判断本节有无方法假设"),
    ("先看 S7 与 S1、S2，弄清未转化细胞的设定", "先回看这一节原文：弄清未转化细胞的设定"),
    ("回看 S17 列出的方向，明确要改的环节", "回看原文列出的方向，明确要改的环节"),
    ("C1 作答说可以模拟观测数据，对应 S6 的假定。", "C1 作答说可以模拟观测数据，对应原文的假定。"),
    ("C2 结合 S9/S10 可对应", "C2 结合原文可对应"),
    ("C3 未涉及S15、S16等基准细节", "C3 未涉及原文等基准细节"),
    ("缺这一背景（见 S16–S17）", "缺这一背景（见原文）"),
    ("先看 S3 了解原文做法，再补与 S3 的对照", "先看原文了解原文做法，再补与原文的对照"),
    ("用了 AES256、MS2 和 GPT-S3 三种设定", "用了 AES256、MS2 和 GPT-S3 三种设定"),
    ("先看 S3 至 S7 的证明部分，找出被略过的具体环节", "先看原文的证明部分，找出被略过的具体环节"),
    ("对照 S2到S4 的定义", "对照原文的定义"),
    ("先看 S3 到 5 行之间的推导", "先看原文到 5 行之间的推导"),
])
def test_internal_sentence_labels_are_rewritten(raw, want):
    """VC-03：S5、S7–S9 这类句号只在给模型的节选里有，页面不显示；例句取自 2026-11-28 那次 24 人试跑的判卷反馈。"""
    assert tutor._strip_s_labels(raw) == want


def test_grade_text_has_no_internal_sentence_labels(monkeypatch):
    """VC-03：feedback、reasons、missing 以及由 feedback 得来的 note 都不带 S 编号；标准编号 C1 不动。"""
    st = {"key": "method", "label": "方法"}
    got = tutor._valid_grade(
        {"pass": False, "reasons": ["C1 不满足：作答未与 S3 所述做法形成对照", "C2 满足：对应 S11–S12 的做法"],
         "missing": ["缺少与 S3 所述做法的对照"], "feedback": "回看 S7–S9：先找防御在哪两处干预"}, 2, "", st)
    assert got["feedback"] == "回看这一节原文：先找防御在哪两处干预"
    assert not re.search(r"S\d", " ".join([got["feedback"], *got["reasons"], *got["missing"]]))
    assert got["reasons"][0].startswith("C1 ") and got["reasons"][1].startswith("C2 ")

    def chat_json(system, user, **kw):
        if kw.get("tag") == "paper-tutor":
            return _tutor_items()
        return {"pass": False, "reasons": ["C1 不满足：S2 说的是背景"], "missing": ["缺主张（可看 S3–S5）"],
                "feedback": "回看 S7–S9：先找作者说做成了什么"}

    monkeypatch.setattr(llm, "ready", lambda uid=None: True)
    monkeypatch.setattr(llm, "enabled", lambda uid=None: True)
    monkeypatch.setattr(llm, "chat_json", chat_json)
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    shown = out["session"]["slots"][0]
    assert out["verdict"]["note"] == out["verdict"]["feedback"] == "回看这一节原文：先找作者说做成了什么"
    texts = [out["verdict"]["note"], shown["note"], shown["feedback"], *shown["reasons"], *shown["missing"], *out["verdict"]["missing"]]
    assert not re.search(r"S\d", " ".join(texts)), texts


def test_grader_skill_points_by_section_and_sentence_opening_not_by_labels():
    """VC-11：判卷提示词不再让模型在 feedback 里写 S 编号（学生看不到）。feedback 只说去哪看（节名加那句话开头几个词），
    缺什么写在 missing 里、用日常的话，两处不重复（页面把 feedback 和 missing 一行行挨着显示）。"""
    import skills
    text = skills.load("paper-quiz-grade")
    rules = {m.group(1): m.group(2) for m in re.finditer(r"^判断顺序 (\d)：(.*)$", text, re.M)}
    assert sorted(rules) == ["1", "2", "3", "4", "5"]
    assert "S 编号、C 编号只写在 reasons 里" in rules["1"] and "missing、feedback 里一个都不写" in rules["1"]
    # 回放里有一条作答只说做了什么、没说为了什么，判卷模型靠推想把「点明目的」那条算成满足，判过了。
    # 先加过一句「依据必须是作答里明说的」，判卷模型开始抠字眼（「运行时是安全的」不算「不破坏内核完整性」），15 条对照掉了 2 条；
    # 换成下面这句：看有没有说到这件事，不看用词。后面原来还跟一句「抄原文的题…不看这一句：只看引的那句…是不是标准要的那类句子」，
    # 回放里局限题一条引了讲别人模型不足的句子、连判 4 次都过，这句删掉了（前一句开头就写了「own 题」，引文题本来就不在里面）。
    assert rules["1"].startswith(
        "逐条对标准 C1…Cn，每条写一句依据，引作答里的原话（≤20 字）或节选的 S 编号；找不到依据就算这条不满足。"
        "own 题的依据看作答有没有说到这件事，不看用词：作答用日常的词、或用题目里的词说了标准里的术语，算说到了"
        "（标准写「样本量不足以支撑结论」，作答写「数据太少，结论站不住」，这条满足）；"
        "标准要的那件事作答一个字没提、要替它想出来才对得上的，不算（标准要「点明目的」，作答只说做了什么、没说为了什么，这条不满足）。"
        "S 编号、C 编号只写在 reasons 里")
    assert "依据必须是作答里明说的" not in text and "要靠推想才对得上的不算" not in text
    assert "抄原文的题" not in text and "不看这一句" not in text
    r5 = rules["5"]
    assert r5.startswith("feedback ≤100 字")
    assert "S 编号" not in r5
    assert "只说下一步去哪看，缺什么已经写在 missing 里，feedback 不再重复，也不说答案" in r5
    assert "节名照抄输入的本节节名" in r5 and "开头的 3–6 个词" in r5 and "逐字照抄原文" in r5
    assert "只引开头、不往后抄" in r5
    assert "引到第一个带数字的词之前就停" in r5 and "这样剩下不到 2 个词就不引这句，写「回「节名」再看一遍。」" in r5
    assert "再读一遍" not in r5  # 不引句子的写法只有「再看一遍」一种
    assert "写成「回「节名」看「开头几个词」那句。」" in r5 and "补……" not in r5
    # 引文题要找的就是那句话：不让模型引它的词，feedback 只说去哪一节另找
    assert "find_quote、number、limitation：写成「去「节名」另找一句。」" in r5 and "不引节选里任何一句的词" in r5
    assert "本节节名；本节节选 `S1 | 原句`" in text.split("\n")[0]
    r4 = rules["4"]
    assert r4.startswith("全部标准满足才 pass=true；任一条不满足 pass=false，并把不满足的条写进 missing（说缺哪类内容，不说答案）。")
    assert "用日常的话写" in r4 and "不把答案写出来" in r4 and "「」里只照抄作答里的字" in r4
    # 读者试读：红字「这次没过。」下面写「你写的…可以，但还没说…」，6 位里 3 位读成自相矛盾；改成「留着，再补上」
    assert "写成「「作答里的原话」留着，再补上：还缺的那件事。」" in r4 and "可以，但" not in r4
    # 回放里同一份作答的三条 missing 开头引的是同一句，还带「比如……」的例子（有的就是参考答案）
    assert ("例如「「做了对照」留着，再补上：对照组是怎么选的。」，不写「对照组是随机抽的」；"
            "同一句原话只引一次：第二条起不再引它，直接写「还没说……」。自己也不另举「比如……」「例如……」的例子。"
            "「」里只照抄作答里的字") in r4
    # 试过一版没写这句：模型把「哪里沾边」多写成一条 reasons，条数对不上，整条判卷被当成没判出来
    assert "reasons 仍然一条标准一条，不多写" in r4
    assert "标准里「如……」「例如……」后面的例子是参考答案，不写进 missing" in r4
    # 没动的规则
    assert rules["2"] == "作答与节选矛盾，或下了节选里没有的结论，相关那条不满足。"
    assert rules["3"] == "锚点句只是参考之一；作答用了另一句或另一种说法、同样满足标准，照样算满足。"
    assert "在 reasons、missing、feedback 里写出锚点句原文、节选整句、其中的具体数字或任何可直接抄进阅读卡的句子" in text
    assert "reasons 与标准条数相同、按顺序；pass=true 时 missing 为 []；每条 ≤80 字。" in text


ANCHOR_EN = "We compare original and shuffled order likelihoods in this section."
ANCHOR_ZH = "我们比较原始顺序和打乱顺序下模型给出的似然，并据此判断这个测试集有没有被模型见过。"


@pytest.mark.parametrize("feedback, anchor, head_ok, kept", [
    # own 题：引锚点句开头 3–6 个词是在给学生指路，留着
    ("回「方法」看「We compare original and shuffled order」那句，补一个具体步骤", ANCHOR_EN, True, True),
    ("回「方法」看「We compare original and」那句，补一个具体步骤", ANCHOR_EN, True, True),
    # 抄过了第 6 个词、从句子中间抄、整句抄：照旧算把锚点句写出来了
    ("回「方法」看「We compare original and shuffled order likelihoods」那句", ANCHOR_EN, True, False),
    ("回「方法」看「original and shuffled order likelihoods」那句", ANCHOR_EN, True, False),
    (f"回「方法」看「{ANCHOR_EN}」那句", ANCHOR_EN, True, False),
    # 引文题（head_ok=False）：锚点句就是答案，开头几个词也不放过
    ("回「方法」看「We compare original and shuffled order」那句，补一个具体步骤", ANCHOR_EN, False, False),
    # 中文锚点句不靠空格分词，「前 6 个词」可能是整句：不放过
    (f"回「方法」看「{ANCHOR_ZH[:24]}」那句", ANCHOR_ZH, True, False),
    # 锚点句一共不到 7 个词：「开头 6 个词」就是整句，不放过
    ("回「方法」看「We compare the two likelihoods.」那句", "We compare the two likelihoods.", True, False),
    # 没引原文的反馈不受影响
    ("回「方法」补一个具体步骤，不要只写口号", ANCHOR_EN, True, True),
    ("回「方法」补一个具体步骤，不要只写口号", "", True, True),
])
def test_feedback_may_quote_only_the_opening_words_of_the_anchor(feedback, anchor, head_ok, kept):
    """VC-11：英文四个词多半就满 20 个字符；own 题不放过锚点句开头几个词，指路的反馈会整条被换成「回到「方法」再找一遍」。"""
    st = {"key": "method", "label": "方法"}
    got = tutor._valid_grade({"pass": False, "reasons": ["C1 不满足"], "missing": [feedback], "feedback": feedback},
                             1, anchor, st, head_ok=head_ok)
    want = feedback if kept else "回到「方法」再找一遍"
    assert got["feedback"] == want and got["missing"] == [want]
    assert tutor._anchor_leak(feedback, anchor, head_ok) is (not kept)


def test_grader_gets_section_name_and_quote_questions_keep_the_strict_anchor_guard(monkeypatch):
    """VC-11 走一遍 turn()：判卷模型拿得到节名；同一句「看「We show that a new benchmark」那句」，
    own 题留着，找原句题（要学生自己找的就是这句）整条换成兜底话。"""
    pointer = "回「摘要」看「We show that a new benchmark」那句，补本文做成了什么"
    seen = []

    def chat_json(system, user, **kw):
        if kw.get("tag") == "paper-tutor":
            items = _tutor_items()
            for it in items["items"]:
                if it["qid"] in ("q_claim_quote", "q_claim"):
                    it["anchor"] = "S2"  # 摘要站的第二句：QUOTES["q_claim_quote"]
            return items
        seen.append(user)
        return {"pass": False, "reasons": ["C1 不满足：没说到本文做成的东西"], "missing": ["缺本文做成了什么"], "feedback": pointer}

    monkeypatch.setattr(llm, "ready", lambda uid=None: True)
    monkeypatch.setattr(llm, "enabled", lambda uid=None: True)
    monkeypatch.setattr(llm, "chat_json", chat_json)
    u = uid()
    sess = tutor.start(u, KIT, AID)
    quote_q, own_q = sess["slots"][0], sess["slots"][1]
    assert (quote_q["type"], own_q["type"]) == ("find_quote", "own")
    out = tutor.turn(u, KIT, AID, quote_q["qid"], "We present a short abstract here.", False, sess["rev"])
    assert "\n本节节名：摘要\n本节节选：\n" in seen[-1]
    assert out["verdict"]["feedback"] == "回到「摘要」再找一遍"
    out = tutor.turn(u, KIT, AID, quote_q["qid"], QUOTES["q_claim_quote"], False, out["session"]["rev"])
    assert out["verdict"]["pass"] and len(seen) == 1  # 引中锚点句：硬判直接过，不调判卷模型
    out = tutor.turn(u, KIT, AID, own_q["qid"], OWN["q_claim"], False, out["session"]["rev"])
    assert len(seen) == 2 and "题型：own" in seen[-1]
    assert out["verdict"]["feedback"] == out["verdict"]["note"] == pointer
    assert out["session"]["slots"][1]["feedback"] == pointer


ANCHOR_COUNT = "We collected 15908 questions in total, which we split into a few-shot development set, a validation set, and a test set."


@pytest.mark.parametrize("feedback, want", [
    # 第二轮回放里真出现过的一条：missing 在问「一共凑了多少道题」，引的开头把数字带出来了
    ("回「方法」看「The questions in the dataset」和「We collected 15908」这两句。",
     "回「方法」看「The questions in the dataset」和「We collected」这两句。"),
    # 两处引用都没有数字：原样
    ("回「方法」看「The questions in the dataset」和「We collected the questions」这两句。", None),
    # 截完不到 2 个词：这处引用去掉；一处都不剩，用兜底话
    ("回「方法」看「In 2019 we collected」那句。", "回到「方法」再找一遍"),
    ("回「方法」看「15908 questions were collected」那句。", "回到「方法」再找一遍"),
    # 两处里去掉一处：按剩下的那处重写
    ("回「方法」看「The questions in the dataset」和「Table 2 shows the split」这两句。",
     "回「方法」看「The questions in the dataset」那句。"),
    # 带连字符、逗号、括号的数字也算带数字的词
    ("回「方法」看「We evaluate the GPT-3 model」那句。", "回「方法」看「We evaluate the」那句。"),
    # 没有数字的引用不管几个词都不动（中文句子不靠空格分词）
    ("回「方法」看「However,」那句。", None),
    ("回「方法」看「我们先把题目分成三组」那句。", None),
    ("回「方法」再看一遍。", None),
])
def test_own_feedback_quoted_opening_stops_before_a_number(feedback, want):
    """VC-11：own 题没过时 feedback 引那句话开头几个词；开头里带数字（题目总数之类）就等于把答案递给学生，
    从第一个带数字的词起截掉，截完不到 2 个词的引用去掉，一处不剩用兜底话。节名那一对「」不算引用。"""
    st = {"key": "method", "label": "方法"}
    data = {"pass": False, "reasons": ["C1 不满足"], "missing": ["还没说一共凑了多少道题"], "feedback": feedback}
    got = tutor._valid_grade(dict(data), 1, ANCHOR_COUNT, st, head_ok=True)
    assert got["feedback"] == (feedback if want is None else want)
    assert got["missing"] == ["还没说一共凑了多少道题"]
    # 引文题（head_ok=False）不引句子开头，这道闸不管；通过的作答也不管
    assert tutor._valid_grade(dict(data), 1, "", st, head_ok=False)["feedback"] == feedback
    ok = {"pass": True, "reasons": ["C1 满足"], "missing": [], "feedback": feedback}
    assert tutor._valid_grade(ok, 1, "", st, head_ok=True)["feedback"] == feedback


def test_own_feedback_number_guard_skips_the_section_name():
    st = {"key": "method", "label": "第 2 节 方法"}
    fb = "回「第 2 节 方法」看「We first split the data」那句。"
    got = tutor._valid_grade({"pass": False, "reasons": ["C1 不满足"], "missing": ["还没说怎么分的"], "feedback": fb},
                             1, "", st, head_ok=True)
    assert got["feedback"] == fb


def test_summary_only_station_name_is_shortened_for_grader_and_fallback_only(fake_model, monkeypatch):
    """VC-11：只拿到摘要的论文站名存的是「摘要（只拿到摘要）」。给判卷模型的节名和兜底话里只写「摘要」
    （模型照抄节名，判语会读成「回「摘要（只拿到摘要）」看…」）；存的站名不动，public() 还靠它出提示。"""
    assert tutor._station_name({"label": "摘要（只拿到摘要）"}) == "摘要"
    assert tutor._station_name({"label": "方法"}) == "方法" and tutor._station_name({}) == "本节"
    st = {"key": "abstract", "label": "摘要（只拿到摘要）"}
    leak = {"pass": False, "reasons": ["C1 不满足"], "missing": [], "feedback": f"原文是 {ANCHOR_EN}"}
    assert tutor._valid_grade(leak, 1, ANCHOR_EN, st)["feedback"] == "回到「摘要」再找一遍"
    paper = _paper(source="abstract", text="We show only the abstract in this fallback paper. " + QUOTES["q_claim_quote"])
    monkeypatch.setattr(arxiv, "fulltext", lambda aid: {**paper, "id": arxiv.clean_id(aid)})
    monkeypatch.setattr(arxiv, "cached", lambda aid: {**paper, "id": arxiv.clean_id(aid)})
    u = uid()
    pub = tutor.start(u, KIT, AID)
    own = next(s for s in pub["slots"] if s["type"] == "own")
    tutor.turn(u, KIT, AID, own["qid"], OWN[own["qid"]], False, pub["rev"])
    graded = [x["user"] for x in fake_model["seen"] if x["tag"] == "paper-quiz-grade"]
    assert len(graded) == 1 and "\n本节节名：摘要\n本节节选：\n" in graded[0] and "只拿到摘要" not in graded[0]
    after = store.get_tutor(u, KIT, AID)["state"]
    assert [s["label"] for s in after["stations"]] == ["摘要（只拿到摘要）"]
    assert "只拿到摘要" in tutor.public(after)["notice"]


def test_pending_then_regrade_passes(fake_model, monkeypatch):
    n = {"g": 0}

    def chat_json(system, user, **kw):
        if kw.get("tag") == "paper-tutor":
            return _tutor_items()
        n["g"] += 1
        if n["g"] == 1:
            return None
        return _grade_ok(user)

    monkeypatch.setattr(llm, "chat_json", chat_json)
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    first = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    assert first["verdict"]["state"] == "pending"
    again = tutor.turn(u, KIT, AID, sl["qid"], "", False, first["session"]["rev"], True)
    assert again["verdict"]["pass"]


def test_regrade_cap(fake_model, monkeypatch):
    def chat_json(system, user, **kw):
        if kw.get("tag") == "paper-tutor":
            return _tutor_items()
        return None

    monkeypatch.setattr(llm, "chat_json", chat_json)
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    first = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    rev = first["session"]["rev"]
    for _ in range(tutor.REGRADE_MAX):
        out = tutor.turn(u, KIT, AID, sl["qid"], "", False, rev, True)
        rev = out["session"]["rev"]
    with pytest.raises(tutor.TutorError, match="重判"):
        tutor.turn(u, KIT, AID, sl["qid"], "", False, rev, True)


def test_free_text_answer_passes(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    sess = out["session"]
    sl = sess["slots"][sess["cur"]]
    assert sl["type"] == "own"
    out = tutor.turn(u, KIT, AID, sl["qid"], OWN["q_claim"], False, sess["rev"])
    assert out["verdict"]["pass"]


def test_empty_or_too_long_answer_costs_no_attempt(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    with pytest.raises(tutor.TutorError, match="先写答案"):
        tutor.turn(u, KIT, AID, sl["qid"], "", False, sess["rev"])
    with pytest.raises(tutor.TutorError, match="太长"):
        tutor.turn(u, KIT, AID, sl["qid"], "字" * 601, False, sess["rev"])
    again = tutor.get(u, KIT, AID)
    assert again["slots"][0]["attempts"] == 0


def test_skip_allowed_after_first_fail_only(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    with pytest.raises(tutor.TutorError, match="跳过"):
        tutor.turn(u, KIT, AID, sl["qid"], "", True, sess["rev"])
    bad = tutor.turn(u, KIT, AID, sl["qid"], "zzzz not in paper", False, sess["rev"])
    skipped = tutor.turn(u, KIT, AID, sl["qid"], "", True, bad["session"]["rev"])
    assert skipped["session"]["slots"][0]["status"] == "skipped"


def test_old_pending_hard_fail_stays_retry(fake_model, monkeypatch):
    monkeypatch.setattr(llm, "ready", lambda uid=None: True)
    monkeypatch.setattr(llm, "enabled", lambda uid=None: True)

    def chat_json(system, user, **kw):
        if kw.get("tag") == "paper-quiz-grade":
            return None
        return _tutor_items()

    monkeypatch.setattr(llm, "chat_json", chat_json)
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    assert out["session"]["slots"][0]["status"] == "pending"
    cur = out["session"]["cur"]
    assert cur >= 1
    bad = tutor.turn(u, KIT, AID, sl["qid"], "this sentence is not in the paper at all",
                     False, out["session"]["rev"])
    slot = next(s for s in bad["session"]["slots"] if s["qid"] == sl["qid"])
    assert slot["status"] == "retry"
    assert bad["session"]["cur"] == cur
    assert QUOTES["q_claim_quote"] in (slot.get("last") or "")


def test_restart_bumps_rev_and_rejects_old(fake_model):
    u = uid()
    first = tutor.start(u, KIT, AID)
    sl = first["slots"][0]
    fresh = tutor.start(u, KIT, AID, restart=True)
    assert fresh["rev"] == first["rev"] + 1
    with pytest.raises(tutor.TutorConflict):
        tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, first["rev"])


def test_regrade_without_answer_is_error(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    with pytest.raises(tutor.TutorError):
        tutor.turn(u, KIT, AID, sl["qid"], "", False, sess["rev"], True)


def test_excerpt_keeps_late_sentence():
    quote = QUOTES["q_claim_quote"]
    long = ("word " * 1800) + quote + (" tail " * 80)
    paper = {**_paper(), "text": long}
    st = {"key": "abstract", "label": "摘要", "start": 0, "end": len(long)}
    at = long.find(quote)
    slot = {"type": "find_quote", "field": "claim_quote", "question": "q", "hint": "", "anchor": {}}
    ex = tutor._excerpt(paper, st, slot, at)
    assert quote in ex


def test_grade_calls_survive_restart(fake_model):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    sl = sess["slots"][0]
    tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    row = store.get_tutor(u, KIT, AID)
    before = row["state"]["grade_calls"]
    assert before >= 1
    tutor.start(u, KIT, AID, restart=True)
    row2 = store.get_tutor(u, KIT, AID)
    assert row2["state"]["grade_calls"] == before


def test_old_session_without_criteria_uses_template_criteria(fake_model, monkeypatch):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    row = store.get_tutor(u, KIT, AID)
    sl = row["state"]["slots"][0]
    sl.pop("criteria", None)
    store.save_tutor(u, KIT, AID, row["status"], row["state"], None)
    seen = []

    def chat_json(system, user, **kw):
        seen.append(user)
        if kw.get("tag") == "paper-quiz-grade":
            return _grade_ok(user)
        return _tutor_items()

    monkeypatch.setattr(llm, "chat_json", chat_json)
    out = tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, row["state"]["rev"])
    assert out["verdict"]["pass"] or out["verdict"]["state"] == "pending"
    grade_users = [x for x in seen if "标准：" in x]
    assert grade_users
    assert "C1 |" in grade_users[0]


def test_grade_call_uses_short_total_timeout(fake_model, monkeypatch):
    u = uid()
    sess = tutor.start(u, KIT, AID)
    calls = []

    def fetch2(req, timeout=0, idle=0, max_bytes=0):
        calls.append({"timeout": timeout, "idle": idle})
        import json
        payload = {
            "choices": [{"message": {"content":
                '{"pass": true, "reasons": ["C1 满足"], "missing": [], "feedback": "对"}'}}]
        }
        return json.dumps(payload).encode("utf-8")

    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setattr(llm, "fetch", fetch2)
    monkeypatch.setattr(llm, "enabled", lambda uid=None: True)
    monkeypatch.setattr(llm, "ready", lambda uid=None: True)
    monkeypatch.setattr(llm, "chat_json", _REAL_CHAT_JSON)
    sl = sess["slots"][0]
    tutor.turn(u, KIT, AID, sl["qid"], QUOTES["q_claim_quote"], False, sess["rev"])
    assert len(calls) == 1
    assert calls[0]["timeout"] == 30


@pytest.mark.real_auth
def test_routes_require_owner(monkeypatch):
    a = store.create_user("owner_a")
    b = store.create_user("owner_b")
    token_a = store.create_session(a["uid"], 3600)
    client = TestClient(main.app)
    h = {"Authorization": f"Bearer {token_a}"}
    r = client.get(f"/api/tutor/{AID}?uid={b['uid']}&kit={KIT}", headers=h)
    assert r.status_code in (401, 403, 404)
    r2 = client.post(f"/api/tutor/{AID}/start", json={"uid": b["uid"], "kit": KIT}, headers=h)
    assert r2.status_code in (401, 403, 404)
    bare = client.get(f"/api/tutor/{AID}?uid={a['uid']}&kit={KIT}")
    assert bare.status_code == 401
