"""Fill a converted course-report template with the verified frontend report.

Run with the document runtime's Python (python-docx and Pillow required):
  python scripts/build_frontend_report.py --template converted-template.docx
Refresh the native Word TOC before final PDF/page inspection.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from pathlib import Path
import re

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.shared import Cm, Pt
from docx.text.paragraph import Paragraph
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / 'docs' / '前端设计'


def build(template: Path, output: Path):
    document = Document(template)
    original = list(document.paragraphs)
    if len(original) < 233 or '项目名称' not in original[4].text:
        raise ValueError('This builder expects the supplied course-report template.')
    patterns = {'body':original[41], 'h1':original[40], 'h2':original[42], 'h3':original[92], 'caption':original[96]}
    cover = [deepcopy(p._p) for p in original[:13]]
    toc_title = deepcopy(original[14]._p)
    # Preserve the template's heading formatting while removing its stale TOC
    # field/result runs. The title and the live TOC field must be separate
    # paragraphs or Word may display the field instruction beside the title.
    for child in list(toc_title):
        if child.tag != qn('w:pPr'):
            toc_title.remove(child)
    title_run = OxmlElement('w:r')
    title_text = OxmlElement('w:t')
    title_text.text = '目录'
    title_run.append(title_text)
    toc_title.append(title_run)
    first_boundary = deepcopy(original[39]._p)
    for child in list(first_boundary):
        if child.tag != qn('w:pPr'):
            first_boundary.remove(child)
    body_section = deepcopy(document.sections[1]._sectPr)
    # The source's third section contains only an accidental trailing blank page.
    # Keep its actual report section's geometry/header/footer, not the blank tail.
    body = document._element.body
    for child in list(body):
        body.remove(child)
    for item in cover:
        for page_break in item.xpath('.//w:br[@w:type="page"] | .//w:lastRenderedPageBreak'):
            page_break.getparent().remove(page_break)
        body.append(item)
    project = document.paragraphs[4]
    if len(project.runs) > 1:
        project.runs[0].text = '项目名称    '
        project.runs[1].text = 'VidNote 创作者经验知识库'
        for run in project.runs[2:]:
            run.text = ''
    else:
        project.runs[0].text = '项目名称    VidNote 创作者经验知识库'
    body.append(toc_title)
    toc_paragraph = Paragraph(toc_title, document._body)
    toc_paragraph.paragraph_format.page_break_before = True
    body.append(body_section)

    def paragraph(kind, text='', *, append=True):
        pattern = patterns[kind]
        node = deepcopy(pattern._p)
        for child in list(node):
            if child.tag != qn('w:pPr'):
                node.remove(child)
        para = Paragraph(node, document._body)
        reference_run = next((r for r in pattern.runs if r.text.strip()), None)
        run = para.add_run(text)
        if reference_run is not None and reference_run._r.rPr is not None:
            run._r.insert(0, deepcopy(reference_run._r.rPr))
        para.paragraph_format.keep_with_next = kind.startswith('h')
        para.paragraph_format.widow_control = True
        if append:
            body.insert(len(body)-1, node)
        return para

    toc = paragraph('body', '[[VIDNOTE_TOC_FIELD]]')
    toc.paragraph_format.first_line_indent = Pt(0)
    for child in toc._p.pPr.xpath('./w:ind'):
        child.attrib.pop(qn('w:firstLineChars'), None)
    body.insert(len(body)-1, first_boundary)

    bookmark_start = OxmlElement('w:bookmarkStart')
    bookmark_start.set(qn('w:id'), '9100')
    bookmark_start.set(qn('w:name'), 'DVAReportBody')
    bookmark_end = OxmlElement('w:bookmarkEnd')
    bookmark_end.set(qn('w:id'), '9100')
    first_heading = None

    def code_paragraph(text):
        p = paragraph('body', text)
        p.paragraph_format.first_line_indent = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.line_spacing = 1.1
        for ind in p._p.pPr.xpath('./w:ind'):
            ind.attrib.pop(qn('w:firstLineChars'), None)
        for run in p.runs:
            run.font.name = 'Consolas'
            run.font.size = Pt(9)
            run._r.get_or_add_rPr().get_or_add_rFonts().set(qn('w:eastAsia'), '宋体')
        return p

    def table(rows):
        count = len(rows[0])
        result = document.add_table(rows=0, cols=count)
        result.autofit = False
        body.remove(result._tbl)
        body.insert(len(body)-1, result._tbl)
        widths = [2.4, 3.7, 4.4, 3.3] if count == 4 else [6.2, 7.6] if count == 2 else [13.8/count]*count
        for column,width in zip(result.columns,widths):
            column.width = Cm(width)
        properties = result._tbl.tblPr
        borders = OxmlElement('w:tblBorders')
        for side in ('top','left','bottom','right','insideH','insideV'):
            edge = OxmlElement('w:'+side)
            for key,value in {'val':'single','sz':'4','color':'D9D9D9'}.items():
                edge.set(qn('w:'+key),value)
            borders.append(edge)
        properties.append(borders)
        for index,values in enumerate(rows):
            row = result.add_row()
            if index == 0:
                row._tr.get_or_add_trPr().append(OxmlElement('w:tblHeader'))
            row._tr.get_or_add_trPr().append(OxmlElement('w:cantSplit'))
            for cell,width,value in zip(row.cells,widths,values):
                cell.width = Cm(width)
                p = cell.paragraphs[0]
                p.paragraph_format.space_after = Pt(4)
                p.paragraph_format.space_before = Pt(4)
                p.paragraph_format.line_spacing = 1.1
                run = p.add_run(re.sub(r'[`*]', '', value))
                run.font.name = '宋体'
                run.font.size = Pt(10.5)
                run._r.get_or_add_rPr().get_or_add_rFonts().set(qn('w:eastAsia'), '宋体')
                run.bold = index == 0
                if index == 0:
                    shade = OxmlElement('w:shd')
                    shade.set(qn('w:fill'),'F0F0F0')
                    cell._tc.get_or_add_tcPr().append(shade)

    lines = (REPORT/'VidNote前端设计报告.md').read_text('utf-8').splitlines()
    in_body, index = False, 0
    while index < len(lines):
        line = lines[index].strip()
        if line.startswith('# 1 '):
            in_body = True
        if not in_body or not line:
            index += 1
            continue
        image = re.match(r'!\[([^]]+)\]\(([^)]+)\)',line)
        heading = re.match(r'^(#{1,3})\s+(.+)$',line)
        if heading:
            p = paragraph('h'+str(len(heading[1])), heading[2])
            if len(heading[1]) == 1:
                p.paragraph_format.page_break_before = True
            elif heading[2].startswith('4.5 '):
                # Keep the closing scope and delivery notes together rather
                # than leaving their final paragraph alone on the next page.
                p.paragraph_format.page_break_before = True
            if first_heading is None:
                p._p.insert(1, bookmark_start)
                first_heading = p
        elif image:
            path = REPORT / image[2]
            if not path.is_file():
                raise FileNotFoundError(path)
            width,height = Image.open(path).size
            p = paragraph('caption')
            p.runs[0].text = ''
            p.paragraph_format.keep_with_next = True
            p.paragraph_format.space_before = Pt(8)
            p.paragraph_format.line_spacing = 1
            picture = p.add_run().add_picture(str(path), width=Cm(min(13.8,20*width/height)))
            picture._inline.docPr.set('descr',image[1])
            caption = paragraph('caption',image[1])
            caption.paragraph_format.keep_with_next = False
            caption.paragraph_format.space_after = Pt(8)
        elif line.startswith('```'):
            index += 1
            while index < len(lines) and not lines[index].strip().startswith('```'):
                p = code_paragraph(lines[index])
                p.paragraph_format.keep_with_next = index+1<len(lines) and not lines[index+1].strip().startswith('```')
                index += 1
        elif line.startswith('|'):
            rows=[]
            while index < len(lines) and lines[index].strip().startswith('|'):
                cells = [cell.strip() for cell in lines[index].strip().strip('|').split('|')]
                if not all(re.fullmatch(r'[-: ]+',cell) for cell in cells):
                    rows.append(cells)
                index += 1
            table(rows)
            continue
        else:
            paragraph('body',re.sub(r'[`*]', '', line))
        index += 1
    last = document.paragraphs[-1]
    last._p.append(bookmark_end)
    update = document.settings.element.find(qn('w:updateFields'))
    if update is None:
        update = OxmlElement('w:updateFields')
        document.settings.element.append(update)
    update.set(qn('w:val'),'true')
    # Release example image relationships removed from the report body. The
    # source cover image and any header/footer assets are retained.
    relationship_namespace = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    used={value for element in document._element.iter() for key,value in element.attrib.items()
          if key.startswith('{'+relationship_namespace+'}')}
    for key,relationship in list(document.part.rels.items()):
        if relationship.reltype == RT.IMAGE and key not in used:
            document.part.drop_rel(key)
    document.core_properties.title='VidNote 创作者经验知识库前端设计报告'
    document.core_properties.subject='前端设计基础课程项目报告'
    document.core_properties.author=''
    document.core_properties.last_modified_by=''
    document.core_properties.language='zh-CN'
    output.parent.mkdir(parents=True,exist_ok=True)
    document.save(output)
    print(f'Report saved: {output}')


if __name__ == '__main__':
    import sys
    sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser()
    parser.add_argument('--template',type=Path,required=True)
    parser.add_argument('--output',type=Path,default=REPORT/'VidNote前端设计报告.docx')
    arguments=parser.parse_args()
    build(arguments.template,arguments.output)
