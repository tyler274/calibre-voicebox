"""Standalone CPU worker. Its stdout carries one JSON record per PDF page."""
import json
import re
from dataclasses import dataclass
import sys
from functools import cache
from pathlib import Path

import pymupdf as pdf


@cache
def engine():
    import cv2
    import onnxruntime
    import rapidocr

    cv2.setNumThreads(2)
    onnxruntime.disable_telemetry_events()
    models = Path(rapidocr.__file__).parent / 'models'
    params = {'Global.log_level': 'error', 'EngineConfig.onnxruntime.intra_op_num_threads': 4,
              'EngineConfig.onnxruntime.inter_op_num_threads': 1}
    for stage, name in [('Det', 'PP-OCRv6_det_small'), ('Rec', 'PP-OCRv6_rec_small'),
                        ('Cls', 'ch_ppocr_mobile_v2.0_cls_mobile')]:
        path = models / (name + '.onnx')
        if not path.is_file():
            raise FileNotFoundError(path)
        params[stage + '.model_path'] = str(path)
    return rapidocr.RapidOCR(params=params)


@dataclass
class Line:
    rect: pdf.Rect
    text: str
    score: float | None = None
    table: bool = False


def reading_order(lines, width):
    # A spanning line separates independent column runs. Keep labelled table rows horizontal.
    ordered = []
    columns = [[], []]
    def flush():
        left, right = columns
        if left and right and right[-1].rect.y1 < left[0].rect.y0:
            ordered.extend(right + left)
        else:
            ordered.extend(left + right)
        left.clear()
        right.clear()

    table = False
    previous = None
    for line in sorted(lines, key=lambda item: (item.rect.y0, item.rect.x0)):
        r = line.rect
        label = re.match(r'Table\s+\w+', line.text, re.I)
        if table and not label and r.y0 - previous.y1 < r.height:
            line.table = True
            if previous.y0 + r.height / 2 > r.y0:
                row = ordered[-1]
                row.text += '\t' + line.text
                row.rect |= r
                scores = [s for s in (row.score, line.score) if s is not None]
                row.score = min(scores, default=None)
                continue
        else:
            table = bool(label)
        previous = r
        gap = min((r.y0 - col[-1].rect.y1 for col in columns if col), default=0)
        if gap > 3 * r.height:
            flush()
        if not table and (r.x1 <= width * .51 or r.x0 >= width * .49):
            columns[r.x0 >= width * .49].append(line)
        else:
            flush()
            ordered.append(line)
    flush()
    return ordered


def recognize(page):
    scale = min(3, 2000 / max(page.rect.width, page.rect.height))

    def detect(angle):
        matrix = pdf.Matrix(scale, scale).prerotate(angle)
        pix = page.get_pixmap(matrix=matrix, annots=False)
        result = engine()(pix.tobytes('png'), use_cls=not angle)
        lines = []
        for box, text, score in zip(result.boxes if result.boxes is not None else (),
                                    result.txts or (), result.scores or (), strict=True):
            rect = pdf.Rect(*map(float, box.min(axis=0)), *map(float, box.max(axis=0)))
            lines.append(Line(rect * pdf.Matrix(1 / scale, 1 / scale), text, float(score)))
        return lines

    lines = detect(0)
    if not lines or sum(line.rect.height > line.rect.width for line in lines) > len(lines) / 2:
        # Compare sideways orientations without the per-line 180 degree correction.
        def quality(candidate):
            return sum(len(line.text) * line.score for line in candidate[0])
        rotated, angle = max(((detect(a), a) for a in (90, 270)), key=quality)
        if rotated:
            return rotated, angle
    return lines, 0


def read_page(page):
    blocks = page.get_text('dict', flags=pdf.TEXTFLAGS_DICT & ~pdf.TEXT_PRESERVE_IMAGES)['blocks']
    lines = []
    damaged = []
    for block in blocks:
        for line in block['lines']:
            text = ''.join(span['text'] for span in line['spans']).strip()
            if not text:
                continue
            region = Line(pdf.Rect(line['bbox']) * page.rotation_matrix, text)
            if '\ufffd' in text or any('\ue000' <= ch <= '\uf8ff' for ch in text):
                damaged.append(region)
            else:
                lines.append(region)
    scan = bool(damaged or page.get_image_info()) or (not lines and bool(page.get_drawings()))
    detected, angle = recognize(page) if scan else ([], 0)
    rotate = pdf.Matrix(angle)
    bounds = page.rect * rotate
    rotate.e -= bounds.x0
    rotate.f -= bounds.y0
    native = [line.rect * rotate for line in lines]
    for line, rect in zip(lines, native):
        line.rect = rect
    for line in detected:
        rect = line.rect
        if not any((rect & area).get_area() > .5 * min(area.get_area(), rect.get_area()) for area in native):
            lines.append(line)
    for line in damaged:
        line.rect *= rotate
        if not any(line.rect.intersects(other.rect) for other in lines):
            lines.append(line)
    regions = [{'text': line.text, 'bbox': list(line.rect * ~rotate), 'confidence': line.score,
                'table': line.table} for line in reading_order(lines, bounds.width)]
    if not regions:
        # Only a white render proves the absence of ink. OCR silence alone does not.
        scale = min(2, 1600 / max(page.rect.width, page.rect.height))
        pix = page.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY, annots=False)
        if pix.width and pix.height and pix.samples.count(b'\xff') == pix.width * pix.height:
            return None, scan
    return regions, scan


if __name__ == '__main__':
    with pdf.open(sys.argv[1]) as document:
        for page in document:
            print(json.dumps(read_page(page)), flush=True)
