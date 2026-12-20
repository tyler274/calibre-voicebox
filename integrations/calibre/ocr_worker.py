"""Standalone CPU worker. Its stdout carries one JSON record per PDF page."""
import json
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


def read_page(page):
    blocks = page.get_text('dict', flags=pdf.TEXTFLAGS_DICT & ~pdf.TEXT_PRESERVE_IMAGES)['blocks']
    lines = []
    damaged = False
    for block in blocks:
        for line in block['lines']:
            text = ''.join(span['text'] for span in line['spans']).strip()
            if '\ufffd' in text or any('\ue000' <= ch <= '\uf8ff' for ch in text):
                damaged = True
            elif text:
                lines.append((pdf.Rect(line['bbox']) * page.rotation_matrix, text))
    if not damaged and any(c.isalpha() for _, t in lines for c in t) and not page.get_image_info():
        return '\n'.join(t for _, t in lines), False

    # Render only one bounded page at a time. Keep native lines in preference to
    # detections over the same ink, including invisible layers in searchable scans.
    scale = min(3, 2000 / max(page.rect.width, page.rect.height))
    pix = page.get_pixmap(matrix=pdf.Matrix(scale, scale), annots=False)
    result = engine()(pix.tobytes('png'))
    native = list(lines)
    for box, text in zip(result.boxes if result.boxes is not None else (), result.txts or ()):
        x, y = box.min(axis=0) / scale
        right, bottom = box.max(axis=0) / scale
        rect = pdf.Rect(float(x), float(y), float(right), float(bottom))
        if any((rect & area).get_area() > 0.5 * min(area.get_area(), rect.get_area()) for area, _ in native):
            continue
        lines.append((rect, text))
    lines.sort(key=lambda item: (item[0].y0, item[0].x0))
    return '\n'.join(t for _, t in lines), True


if __name__ == '__main__':
    with pdf.open(sys.argv[1]) as document:
        for page in document:
            print(json.dumps(read_page(page)), flush=True)
