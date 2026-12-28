"""KSE 국내 쉽먼트 라벨(인박스 부착) PDF 생성 — 150x100mm, 1건 1페이지.

KSE OMS 가 주는 쉽먼트 라벨(예: 261202_1차_KSE쉽먼트라벨.pdf, mPDF 생성)과 같은 배치.
값은 전부 데이터 입력이며, 바코드는 KSE 접수번호(K번호)를 CODE128 로 그린다.

폰트: 원본은 Arial Unicode MS(상용 — 레포 배포 불가). 가장 비슷한 무료 조합으로 대체(2026-12-28 결정):
  - 영문·숫자 = Helvetica (Arial 과 글자 폭 동일, PDF 기본 폰트)
  - 한글·일본어 = 레포 번들 Noto Sans KR Regular (OFL, 한글+가나+한자 포함)
  - 순서: font_path 인자 > 환경변수 KSE_LABEL_FONT > 레포 Noto Sans KR > 레포 NanumGothic(일본어 누락)

코너(qoo10jp + KSE 로고 + 国際エキスプレス)는 원본에서 뜬 이미지 assets/kse_corner.png.

label dict 키:
  order_no, pack_no, box_seq('1/1'), date('2026-12-02'), lane('L3'), k_no('K...'),
  items=[{'name','option','qty'}], shipper('캐처스' — KSE OMS 실서버 라벨과 동일 표기), region('E')
"""
import io
import os
from typing import Dict, List, Optional

from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.graphics.barcode import code128

_HERE = os.path.dirname(os.path.abspath(__file__))
CORNER_IMG = os.path.join(_HERE, 'assets', 'kse_corner.png')

W, H = 425.2, 283.46            # 150mm x 100mm (pt)
CORNER = (339.5, 235.5, 414.5, 273.0)   # x0, y0, x1, y1 (top-left 기준)
MM = 72 / 25.4
# KSE 자체 팩킹라벨 규격(help.kseoms.com/self_packing_label): 바코드 폭 60~80mm, 높이 10~20mm,
# 좌우 여백 5mm 이상, 번호와 3mm 이상. → 바 폭 70mm·높이 12mm(상품명 줄과 안 겹치게), 여백은 바 바깥에 확보.
BAR_W_MM, BAR_H_MM = 70.0, 12.0
_BC_CX = (141.7 + 381.0) / 2
BARCODE = (_BC_CX - BAR_W_MM * MM / 2, 34.0 + 8.5, _BC_CX + BAR_W_MM * MM / 2, 34.0 + 8.5 + BAR_H_MM * MM)
ITEM_BLOCK_H = 28.4             # 품목 1건(상품명+옵션 2줄) 높이
TEXT_MAX_W = 374.9 - 19.8       # 상품명 줄 최대 폭

_FONT_CANDIDATES = [
    os.path.join(_HERE, 'NotoSansKR-Regular.ttf'),
    os.path.join(_HERE, 'NanumGothic.ttf'),
]
LATIN = 'Helvetica'   # ASCII 구간은 이 폰트로(원본 Arial 폭과 동일)


def _runs(s: str, cjk: str):
    """문자열을 (폰트, 조각) 구간으로 — ASCII 는 Helvetica, 그 밖은 CJK 폰트."""
    out = []
    for ch in s:
        f = LATIN if ord(ch) < 128 or cjk == LATIN else cjk
        if out and out[-1][0] == f:
            out[-1][1] += ch
        else:
            out.append([f, ch])
    return out


def _width(s: str, cjk: str, size: float) -> float:
    return sum(pdfmetrics.stringWidth(t, f, size) for f, t in _runs(s, cjk))
_registered: Dict[str, str] = {}


def resolve_font(font_path: Optional[str] = None) -> str:
    """CJK 폰트를 등록하고 reportlab 폰트명을 돌려준다."""
    cands = [font_path, os.environ.get('KSE_LABEL_FONT')] + _FONT_CANDIDATES
    for p in cands:
        if p and os.path.exists(p):
            if p in _registered:
                return _registered[p]
            name = 'KSELabelCJK%d' % len(_registered)
            pdfmetrics.registerFont(TTFont(name, p))
            _registered[p] = name
            return name
    return 'Helvetica'


def _default_bold(font_path: str) -> float:
    # Noto Regular·Helvetica 는 원본 굵기와 비슷 → 보정 없음. Nanum 만 얇아 살짝 보정
    return 0.22 if 'nanum' in os.path.basename(font_path or '').lower() else 0.0


def _fit(s: str, font: str, size: float, max_w: float) -> str:
    if _width(s, font, size) <= max_w:
        return s
    while s and _width(s + '…', font, size) > max_w:
        s = s[:-1]
    return s + '…'


def build_shipment_label_pdf(labels: List[dict], font_path: Optional[str] = None,
                             bold_stroke: Optional[float] = None) -> bytes:
    cjk = resolve_font(font_path)
    used_path = next((p for p, n in _registered.items() if n == cjk), '')
    bs = _default_bold(used_path) if bold_stroke is None else bold_stroke

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W, H))

    def ry(y):
        return H - y

    def txt(x, y1, size, font, s, center=False, stroke=0.0):
        """font 가 CJK 폰트면 ASCII 구간은 Helvetica 로 섞어 찍는다."""
        yb = H - y1 + 0.2 * size
        runs = _runs(s, font) if font == cjk else [[font, s]]
        x0 = x - (sum(pdfmetrics.stringWidth(t, f, size) for f, t in runs) / 2 if center else 0)
        c.setFillColorRGB(0, 0, 0)
        # Tr(렌더모드)·선굵기는 그래픽 상태라 이후 글자에 새지 않도록 save/restore
        c.saveState()
        to = c.beginText()
        to.setTextOrigin(x0, yb)
        if stroke > 0:
            to.setTextRenderMode(2)
            c.setLineWidth(stroke)
            c.setStrokeColorRGB(0, 0, 0)
        for f, t in runs:
            to.setFont(f, size)
            to.textOut(t)
        c.drawText(to)
        c.restoreState()

    for lb in labels:
        box_seq = str(lb.get('box_seq') or '1/1')
        items = lb.get('items') or []

        c.setLineWidth(0.8)
        c.setStrokeColorRGB(0, 0, 0)
        c.rect(8.5, ry(275.0), 416.7 - 8.5, 275.0 - 8.5, stroke=1, fill=0)

        txt(11.3, 19.4, 9, cjk, f"{lb.get('order_no', '')} / {lb.get('pack_no', '')} ({box_seq})",
            stroke=bs)
        txt(368.5, 19.4, 8, 'Helvetica', str(lb.get('date', '')))
        txt(399.7, 27.9, 8, 'Helvetica', str(lb.get('lane', '')))
        txt(46.0, 58.9, 20, 'Helvetica-Bold', 'KSE')

        k_no = str(lb.get('k_no', ''))
        bx0, by0, bx1, by1 = BARCODE
        txt((bx0 + bx1) / 2, 34.2, 10, 'Helvetica-Bold', k_no, center=True)
        if k_no:
            probe = code128.Code128(k_no, barHeight=by1 - by0, barWidth=1.0, humanReadable=False,
                                    quiet=False)
            code128.Code128(k_no, barHeight=by1 - by0, barWidth=(bx1 - bx0) / probe.width,
                            humanReadable=False, quiet=False
                            ).drawOn(c, bx0, ry(by1))

        for i, it in enumerate(items):
            off = i * ITEM_BLOCK_H
            name = _fit(f"{i + 1}. 상품명 :{it.get('name', '')}", cjk, 9, TEXT_MAX_W)
            opt = _fit(f"옵션명:{it.get('option', '')}", cjk, 9, TEXT_MAX_W)
            txt(19.8, 91.6 + off, 9, cjk, name, stroke=bs)
            txt(19.8, 105.8 + off, 9, cjk, opt, stroke=bs)
            txt(399.7, 102.9 + off, 13, 'Helvetica-Bold', str(it.get('qty', '')))
            c.setLineWidth(0.8)
            c.line(17.0, ry(107.7 + off), 385.5, ry(107.7 + off))

        txt(17.0, 263.2, 9, cjk, str(lb.get('shipper') or '캐처스'), stroke=bs)
        txt(212.6, 274.8, 9, 'Helvetica', box_seq)
        txt(323.7, 268.8, 11, 'Helvetica', str(lb.get('region', '')))
        c.setLineWidth(0.8)
        c.rect(320.0, ry(270.0), 15.0, 18.0, stroke=1, fill=0)

        if os.path.exists(CORNER_IMG):
            x0, y0, x1, y1 = CORNER
            c.drawImage(CORNER_IMG, x0, ry(y1), width=x1 - x0, height=y1 - y0)
        c.showPage()

    c.save()
    return buf.getvalue()


def missing_glyphs(labels: List[dict], font_path: Optional[str] = None) -> Dict[str, str]:
    """라벨에 찍힐 한글·일본어 중 현재 폰트에 없는 글자 → {k_no: 빠진글자}. 비면 문제 없음."""
    name = resolve_font(font_path)
    if name == 'Helvetica':
        return {'*': '(CJK 폰트 없음)'}
    cmap = pdfmetrics.getFont(name).face.charToGlyph
    out = {}
    for lb in labels:
        texts = [str(lb.get('shipper', ''))]
        for it in lb.get('items') or []:
            texts += [str(it.get('name', '')), str(it.get('option', ''))]
        miss = sorted({ch for t in texts for ch in t if ord(ch) > 0x7F and ord(ch) not in cmap})
        if miss:
            out[str(lb.get('k_no', ''))] = ''.join(miss)
    return out


def region_code(region_name: str) -> str:
    """KSE RegionName('East Japan'/'West Japan') → 라벨 표기('E'/'W')."""
    r = (region_name or '').strip().lower()
    return 'E' if r.startswith('east') else ('W' if r.startswith('west') else '')
