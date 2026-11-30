"""把扫描版 PDF 渲染成 PNG，供 Windows OCR 使用。"""
import sys
from pathlib import Path

import pymupdf

src = Path(r"D:\AAA日志编译\布线文献\资料\11.26-26.QCR9521-2018高速铁路信号工程细部设计和工艺质量标准 - 道客巴巴.pdf")
out = Path(r"D:\dsh_work_data\daily_caht\refs\_qcr\pages")
out.mkdir(parents=True, exist_ok=True)

doc = pymupdf.open(src)
for i in range(doc.page_count):
    pix = doc[i].get_pixmap(dpi=220)
    pix.save(out / f"p{i+1:03d}.png")
print("rendered", doc.page_count, "->", out)
