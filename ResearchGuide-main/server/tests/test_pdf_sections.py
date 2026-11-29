# -*- coding: utf-8 -*-
"""PDF 抽出来的正文（PsyArXiv、OpenAlex 的开放 PDF、学生导入的）：标题不带编号时也要分得出节。
心理学、生医的论文按 APA / IMRaD 写：Abstract / Introduction / Methods / Results / Discussion 各占一行，没有 1、2、3。
原来这种 PDF 被平均切成「第 1–4 部分」；局限题按宽松规则找节，正文里以 Experiment 开头的行被当成标题，
讨论段里的局限引文被判成「出自实验」。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import arxiv  # noqa: E402
import reading  # noqa: E402
import tutor  # noqa: E402

BODY = "Participants listened to two concurrently presented sounds and detected a brief temporal gap in one of them. "
LIMIT = "One limitation of the present study is that the timbre stimuli differed in several acoustic dimensions at once."
APA = "\n".join([
    "Tuned by Experience", "Jane Doe1, John Roe2", "",
    "Abstract ", BODY * 4,
    "Experiment 1 used pure tones of varying pitches, and Experiment 2 used instrument chords.",
    "Introduction ", BODY * 12,
    "Experiment 1 ", "Methods ", "Participants ", BODY * 14,
    "experiment. The loudspeakers were located at approximately 30 degrees of azimuth.",
    "Results ", BODY * 10, "Response times were 512 ms for high-probability targets and 548 ms for low-probability targets.",
    "Experiment 2  ", "Methods ", BODY * 6, "Results ", BODY * 6,
    "Discussion ", BODY * 6,
    "Experiment 2 appeared smaller overall, for sounds that are less intrinsically salient.",
    LIMIT,
    "conclusions can be drawn. Future studies could also examine different auditory characteristics.",
    BODY * 3,
    "References", "Addleman, D. A. (2019). Experience-driven auditory attention. Trends in Cognitive Sciences.",
])
PAPER = {"id": "psyarxiv:abcde", "source": "pdf", "title": "Tuned by Experience", "text": APA}


def test_unnumbered_headings_are_sections_in_pdf_text():
    secs = arxiv.sections(APA, strict=True)
    assert [n for n, _ in secs] == ["abstract", "introduction", "methods", "results", "methods", "results", "discussion", "references"]
    for name, at in secs:
        assert APA[at:].lower().startswith(name[:6]), (name, APA[at:at + 20])
    # 以 Experiment / conclusions 开头的正文行不是标题；宽松规则会认（HTML 正文一行一段，才用得着它）
    assert any(n == "experiment" for n, _ in arxiv.sections(APA))


def test_bare_headings_need_real_structure_and_do_not_override_numbers():
    thin = "A title\nAbstract\n" + BODY * 30 + "\nReferences\nDoe, J. (2020)."
    assert arxiv.sections(thin, strict=True) == []                     # 只有 Abstract / References：照旧切四块
    assert [s["label"] for s in tutor.stations({"source": "pdf", "text": thin})] == ["第 1 部分", "第 2 部分", "第 3 部分", "第 4 部分"]
    lower = "Abstract\n" + BODY * 5 + "\nintroduction\n" + BODY * 5 + "\nresults\n" + BODY * 5
    assert arxiv.sections(lower, strict=True) == []                    # 小写独占一行的不是标题（多半是折行剩下的一个词）
    numbered = "1 Introduction\n" + BODY * 5 + "\nMethods\n" + BODY * 5 + "\n2 Results\n" + BODY * 5 + "\nDiscussion\n" + BODY
    assert [n for n, _ in arxiv.sections(numbered, strict=True)] == ["introduction", "results"]  # 有带编号的就只认带编号的
    assert arxiv.sections("Materials and Methods\nx\nGeneral Discussion\ny\nResults and Discussion\nz", strict=True) == \
        [("methods", 0), ("discussion", 24), ("results", 45)]


def test_indented_heading_offsets_point_at_the_line_start():
    """页面按「这一行从哪个偏移开始」认标题（app.js 的 starts.get(off)）：标题前有缩进时也要给行首。"""
    text = "Title\n  Introduction\n" + BODY * 5 + "\n\tMethods \n" + BODY * 5 + "\n   Results\n" + BODY
    secs = arxiv.sections(text, strict=True)
    assert [n for n, _ in secs] == ["introduction", "methods", "results"]
    line_starts = {0} | {i + 1 for i, ch in enumerate(text) if ch == "\n"}
    assert all(at in line_starts for _, at in secs), secs


def test_tutor_stations_follow_the_papers_own_sections():
    sts = tutor.stations(PAPER)
    assert [(s["key"], s["label"]) for s in sts] == [("abstract", "摘要"), ("intro", "引言"), ("method", "方法"), ("exp", "实验"), ("limit", "局限")]
    by = {s["key"]: APA[s["start"]:s["end"]] for s in sts}
    assert by["method"].startswith("Methods") and "Results" not in by["method"]
    assert by["exp"].startswith("Results") and "548 ms" in by["exp"]
    assert by["limit"].startswith("Discussion") and LIMIT in by["limit"] and "References" not in by["limit"]
    plan = {p["qid"]: p["station"] for p in tutor._place_slots(sts)}
    assert plan["q_evidence"] == "exp" and plan["q_limit"] == "limit" and plan["q_method"] == "method"


def test_limitation_quote_from_the_discussion_passes_on_pdf_text():
    got = reading.check_limitation(LIMIT, PAPER)
    assert got["pass"] is True and got["section"] == "discussion", got   # 原来落在「Experiment 2 appeared…」那一行后面，被判成出自实验
    out = reading.check_limitation("Response times were 512 ms for high-probability targets and 548 ms for low-probability targets.", PAPER)
    assert out["pass"] is False and "结果" in out["reason"]              # 结果段里的句子仍然不算局限
    html = {**PAPER, "source": "html"}
    assert arxiv.section_at(APA, APA.index(LIMIT)) == "experiment"       # 宽松规则在这种文本上会错：只有 PDF 改用严格规则
    assert reading.check_limitation(LIMIT, html)["found"] is True
