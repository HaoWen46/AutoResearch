# -*- coding: utf-8 -*-
"""论文页按来源给标签和原文链接：不再把 OSF 的 PDF 叫「你导入的 PDF」，不再一律写 arXiv。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_card_page_labels_follow_source():
    app = (ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    for s in ("function sourceLabel(aid)", "function paperHome(aid, url)", "正文来自 PDF，引文可逐字核对",
              "你导入的 PDF · 只有你能看到", "${esc(sourceLabel(aid))} 原文 ↗", "在 ${sourceLabel(it.arxiv_id)} 读",
              '(p.lib === "html" || p.lib === "pdf") ? "有全文"', '(it.lib === "html" || it.lib === "pdf") ? "有全文"'):
        assert s in app, s
    for s in ("正在取原文（arXiv HTML 版", "在 arXiv 读\"", "稍后重试：https://arxiv.org/abs/${aid}"):
        assert s not in app, s


def test_pdf_text_flows_as_paragraphs():
    """PDF 抽出来的字每行都是硬换行：正文行排成行内接着流，新一段前垫空隙；每行仍是自己的节点（偏移、跳转不变）。"""
    app = (ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "web" / "css" / "styles.css").read_text(encoding="utf-8")
    for s in ('const pdfFlow = paper.source === "pdf";', 'node.classList.add("pdf-line");', 'pane.appendChild(el("span", "pdf-gap"));',
              "prev.length < fullLine * 0.75", "lineIndex.push({ start: offBefore, end: off, node });"):
        assert s in app, s
    assert ".paper-text p.pdf-line { display: inline; }" in css and ".paper-text .pdf-gap { display: block;" in css
