"""高速 OOXML 兼职价格重刷引擎：仅修改「日单量」「配送所得表」和 styles.xml，其余超大子表原样字节透传。"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from datetime import datetime
import os
from pathlib import Path
import re
import struct
import xml.etree.ElementTree as ET
import zipfile

MAIN_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
ET.register_namespace('', MAIN_NS)
ET.register_namespace('r', REL_NS)

_M = f'{{{MAIN_NS}}}'
_R = f'{{{REL_NS}}}'
_CELL_REF_RE = re.compile(r'^([A-Z]+)(\d+)$')


def _col_letters_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - 64)
    return idx


def _idx_to_col_letters(idx: int) -> str:
    chars: list[str] = []
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(65 + rem))
    return ''.join(reversed(chars))


def _norm_single_val(s: str) -> str:
    s = s.strip()
    if not s or s.lower() in ('none', 'nan'):
        return ''
    try:
        f = float(s)
        if f.is_integer():
            return str(int(f))
        return f'{f:.6f}'.rstrip('0').rstrip('.')
    except ValueError:
        return s


def _norm_compare(val) -> str:
    if val is None:
        return ''
    s = str(val).strip()
    if not s or s.lower() in ('none', 'nan'):
        return ''
    if ';' in s or '；' in s:
        parts = [_norm_single_val(p) for p in re.split(r'[;；]', s) if p.strip()]
        return ';'.join(parts)
    return _norm_single_val(s)


def _fmt_price_label(val) -> str:
    norm = _norm_compare(val)
    return norm if norm else '无单价'


def _has_existing_price(val) -> bool:
    """判断原蓝橙单价是否为有效单价（空值或「无单价」均视为无原单价）。"""
    norm = _norm_compare(val)
    return bool(norm) and norm != '无单价'


REMARK_PREFIX_COLOR = 'FF374151'  # 深灰加粗：【调价】
REMARK_OLD_COLOR = 'FFDC2626'     # 红色删除线：旧值
REMARK_ARROW_COLOR = 'FF6B7280'   # 灰色： → 
REMARK_NEW_COLOR = 'FF15803D'     # 深绿加粗：新值


def _is_summary_row(col1_val, col2_val, col3_val) -> bool:
    for v in (col1_val, col2_val, col3_val):
        s = str(v or '').strip()
        if any(k in s for k in ('合计', '总计', '小计')):
            return True
    return False


def _values_changed(old_val, new_val) -> bool:
    return _norm_compare(old_val) != _norm_compare(new_val)


def _cell_value(cell: ET.Element, shared_strings: list[str] | None = None):
    t = cell.attrib.get('t', '')
    if t == 's':
        v_el = cell.find(f'{_M}v')
        if v_el is None or v_el.text is None or not shared_strings:
            return ''
        try:
            idx = int(v_el.text)
            return shared_strings[idx] if 0 <= idx < len(shared_strings) else ''
        except (ValueError, IndexError):
            return ''
    if t == 'inlineStr':
        is_el = cell.find(f'{_M}is')
        if is_el is None:
            return ''
        parts = [el.text or '' for el in is_el.iter(f'{_M}t')]
        return ''.join(parts)
    v_el = cell.find(f'{_M}v')
    if v_el is None or v_el.text is None:
        return None
    raw = v_el.text
    if t in ('str', 'e', 'b'):
        return raw
    try:
        f = float(raw)
        return int(f) if f.is_integer() else f
    except ValueError:
        return raw


def _set_cell_value(cell: ET.Element, value) -> None:
    # 清除原有公式/值/inlineStr子节点
    for tag in (f'{_M}f', f'{_M}v', f'{_M}is'):
        el = cell.find(tag)
        if el is not None:
            cell.remove(el)
    if value is None or value == '':
        cell.attrib.pop('t', None)
        return
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        cell.attrib.pop('t', None)
        v_el = ET.SubElement(cell, f'{_M}v')
        v_el.text = str(value)
    else:
        cell.attrib['t'] = 'inlineStr'
        is_el = ET.SubElement(cell, f'{_M}is')
        t_el = ET.SubElement(is_el, f'{_M}t')
        text = str(value)
        if text != text.strip() or '\n' in text:
            t_el.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
        t_el.text = text


def _set_price_change_remark_cell(
    cell: ET.Element,
    old_label: str,
    new_label: str,
    font_name: str | None = None,
    font_size: str | None = None,
) -> None:
    """写入高辨识度富文本调价备注：【调价】旧值(红+删除线) → 新值(深绿+加粗)。"""
    for tag in (f'{_M}f', f'{_M}v', f'{_M}is'):
        el = cell.find(tag)
        if el is not None:
            cell.remove(el)
    cell.attrib['t'] = 'inlineStr'
    is_el = ET.SubElement(cell, f'{_M}is')

    runs = (
        ('【调价】', REMARK_PREFIX_COLOR, True, False),
        (old_label, REMARK_OLD_COLOR, False, True),
        (' → ', REMARK_ARROW_COLOR, False, False),
        (new_label, REMARK_NEW_COLOR, True, False),
    )
    for text, color_rgb, is_bold, is_strike in runs:
        r_el = ET.SubElement(is_el, f'{_M}r')
        rpr = ET.SubElement(r_el, f'{_M}rPr')
        # 严格遵循 OOXML CT_RPrElt 顺序：rFont -> b -> strike -> color -> sz
        if font_name:
            ET.SubElement(rpr, f'{_M}rFont', {'val': str(font_name)})
        if is_bold:
            ET.SubElement(rpr, f'{_M}b')
        if is_strike:
            ET.SubElement(rpr, f'{_M}strike')
        ET.SubElement(rpr, f'{_M}color', {'rgb': color_rgb})
        if font_size:
            ET.SubElement(rpr, f'{_M}sz', {'val': str(font_size)})
        t_el = ET.SubElement(r_el, f'{_M}t')
        if text != text.strip() or '\n' in text:
            t_el.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
        t_el.text = text


def build_openpyxl_price_change_remark(old_label: str, new_label: str, base_font=None):
    """构造与 OOXML 路径完全一致的 openpyxl 富文本调价备注。"""
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont

    font_name = getattr(base_font, 'name', None) if base_font is not None else None
    font_size = (
        (getattr(base_font, 'sz', None) or getattr(base_font, 'size', None))
        if base_font is not None
        else None
    )
    common = {}
    if font_name:
        common['rFont'] = font_name
    if font_size:
        common['sz'] = font_size

    return CellRichText(
        TextBlock(InlineFont(b=True, color=REMARK_PREFIX_COLOR, **common), '【调价】'),
        TextBlock(InlineFont(strike=True, color=REMARK_OLD_COLOR, **common), old_label),
        TextBlock(InlineFont(color=REMARK_ARROW_COLOR, **common), ' → '),
        TextBlock(InlineFont(b=True, color=REMARK_NEW_COLOR, **common), new_label),
    )


def _get_or_create_cell(row_el: ET.Element, row_idx: int, col_idx: int) -> ET.Element:
    target_ref = f'{_idx_to_col_letters(col_idx)}{row_idx}'
    existing = list(row_el.findall(f'{_M}c'))
    insert_pos = len(existing)
    for pos, c in enumerate(existing):
        ref = c.attrib.get('r', '')
        if ref == target_ref:
            return c
        m = _CELL_REF_RE.match(ref)
        if m and _col_letters_to_idx(m.group(1)) > col_idx:
            insert_pos = pos
            break
    cell = ET.Element(f'{_M}c', {'r': target_ref})
    row_el.insert(insert_pos, cell)
    return cell


def _row_cells_map(row_el: ET.Element) -> dict[int, ET.Element]:
    out: dict[int, ET.Element] = {}
    fallback = 1
    for c in row_el.findall(f'{_M}c'):
        ref = c.attrib.get('r', '')
        m = _CELL_REF_RE.match(ref)
        if m:
            col_idx = _col_letters_to_idx(m.group(1))
            fallback = col_idx + 1
        else:
            col_idx = fallback
            fallback += 1
        out[col_idx] = c
    return out


class _StyleAppender:
    """在原 styles.xml 末尾追加红字/无背景样式，不改变任何已有 style index（0..N-1）。"""

    def __init__(self, styles_bytes: bytes):
        self.root = ET.fromstring(styles_bytes)
        self.fonts_el = self.root.find(f'{_M}fonts')
        self.fills_el = self.root.find(f'{_M}fills')
        self.xfs_el = self.root.find(f'{_M}cellXfs')
        self.fonts = list(self.fonts_el.findall(f'{_M}font')) if self.fonts_el is not None else []
        self.fills = list(self.fills_el.findall(f'{_M}fill')) if self.fills_el is not None else []
        self.xfs = list(self.xfs_el.findall(f'{_M}xf')) if self.xfs_el is not None else []
        self._red_font_cache: dict[int, int] = {}
        self._red_xf_cache: dict[int, int] = {}
        self._nofill_xf_cache: dict[int, int] = {}
        self.modified = False

    def _is_red_fill_id(self, fill_id: int) -> bool:
        if not (0 <= fill_id < len(self.fills)):
            return False
        pf = self.fills[fill_id].find(f'{_M}patternFill')
        if pf is None or pf.attrib.get('patternType') in (None, '', 'none'):
            return False
        for tag in (f'{_M}fgColor', f'{_M}bgColor'):
            el = pf.find(tag)
            if el is not None:
                rgb = str(el.attrib.get('rgb') or '').upper()
                if rgb in ('FFFF0000', '00FF0000', 'FF0000'):
                    return True
        return False

    def _ensure_red_font(self, font_id: int) -> int:
        if font_id in self._red_font_cache:
            return self._red_font_cache[font_id]
        if self.fonts_el is None:
            self.fonts_el = ET.SubElement(self.root, f'{_M}fonts', {'count': '0'})
        if 0 <= font_id < len(self.fonts):
            new_font = deepcopy(self.fonts[font_id])
        else:
            new_font = ET.Element(f'{_M}font')
        for old_c in list(new_font.findall(f'{_M}color')):
            new_font.remove(old_c)
        ET.SubElement(new_font, f'{_M}color', {'rgb': 'FFFF0000'})
        new_id = len(self.fonts)
        self.fonts.append(new_font)
        self.fonts_el.append(new_font)
        self.fonts_el.set('count', str(len(self.fonts)))
        self._red_font_cache[font_id] = new_id
        self.modified = True
        return new_id

    def red_font_style(self, orig_s: int) -> int:
        if orig_s in self._red_xf_cache:
            return self._red_xf_cache[orig_s]
        if self.xfs_el is None:
            self.xfs_el = ET.SubElement(self.root, f'{_M}cellXfs', {'count': '0'})
        if 0 <= orig_s < len(self.xfs):
            new_xf = deepcopy(self.xfs[orig_s])
        else:
            new_xf = ET.Element(f'{_M}xf', {'numFmtId': '0', 'fontId': '0', 'fillId': '0', 'borderId': '0'})
        old_font_id = int(new_xf.attrib.get('fontId', '0') or '0')
        new_font_id = self._ensure_red_font(old_font_id)
        new_xf.set('fontId', str(new_font_id))
        new_xf.set('applyFont', '1')
        new_s = len(self.xfs)
        self.xfs.append(new_xf)
        self.xfs_el.append(new_xf)
        self.xfs_el.set('count', str(len(self.xfs)))
        self._red_xf_cache[orig_s] = new_s
        self.modified = True
        return new_s

    def no_fill_style(self, orig_s: int) -> int:
        """仅清除原本为红色的单元格填充，保留模板自带的非红色背景（如蓝色汇总行等）。"""
        if orig_s in self._nofill_xf_cache:
            return self._nofill_xf_cache[orig_s]
        if not (0 <= orig_s < len(self.xfs)):
            return orig_s
        cur_xf = self.xfs[orig_s]
        fill_id = int(cur_xf.attrib.get('fillId', '0') or '0')
        if fill_id == 0 or not self._is_red_fill_id(fill_id):
            self._nofill_xf_cache[orig_s] = orig_s
            return orig_s
        new_xf = deepcopy(cur_xf)
        new_xf.set('fillId', '0')
        new_xf.set('applyFill', '1')
        new_s = len(self.xfs)
        self.xfs.append(new_xf)
        self.xfs_el.append(new_xf)
        self.xfs_el.set('count', str(len(self.xfs)))
        self._nofill_xf_cache[orig_s] = new_s
        self.modified = True
        return new_s

    def font_metrics(self, orig_s: int) -> tuple[str | None, str | None]:
        """读取原单元格样式的字体名与字号，供富文本 run 继承。"""
        if not (0 <= orig_s < len(self.xfs)):
            return None, None
        font_id = int(self.xfs[orig_s].attrib.get('fontId', '0') or '0')
        if not (0 <= font_id < len(self.fonts)):
            return None, None
        font_el = self.fonts[font_id]
        name_el = font_el.find(f'{_M}name')
        sz_el = font_el.find(f'{_M}sz')
        name = name_el.attrib.get('val') if name_el is not None else None
        sz = sz_el.attrib.get('val') if sz_el is not None else None
        return name, sz

    def to_bytes(self) -> bytes:
        return ET.tostring(self.root, encoding='utf-8', xml_declaration=True)


def _rewrite_zip_fast(src_path: str, dst_path: str, replacements: dict[str, bytes]) -> None:
    """使用标准 zipfile 重写压缩包：替换少量修改的 XML，其余条目原样流式复制（compresslevel=1 极速兼容）。"""
    with zipfile.ZipFile(src_path, 'r') as zin, zipfile.ZipFile(
        dst_path, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1
    ) as zout:
        for info in zin.infolist():
            if info.filename in replacements:
                zout.writestr(info.filename, replacements[info.filename], compress_type=zipfile.ZIP_DEFLATED)
                continue
            new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
            new_info.compress_type = zipfile.ZIP_DEFLATED
            new_info.external_attr = info.external_attr
            new_info.create_system = info.create_system
            with zin.open(info, 'r') as src_stream, zout.open(new_info, 'w', force_zip64=(info.file_size > zipfile.ZIP64_LIMIT)) as dst_stream:
                while True:
                    chunk = src_stream.read(1024 * 1024)
                    if not chunk:
                        break
                    dst_stream.write(chunk)


def can_use_fast_ooxml_refresh(salary_file: str) -> bool:
    """检查工作簿是否适合走高速 OOXML 局部替换路径（兼容有/无 sharedStrings.xml）。"""
    try:
        with zipfile.ZipFile(salary_file, 'r') as z:
            names = set(z.namelist())
            if 'xl/styles.xml' not in names:
                return False
            return 'xl/workbook.xml' in names and 'xl/_rels/workbook.xml.rels' in names
    except Exception:
        return False


def _load_shared_strings_list(z: zipfile.ZipFile) -> list[str]:
    if 'xl/sharedStrings.xml' not in z.namelist():
        return []
    root = ET.fromstring(z.read('xl/sharedStrings.xml'))
    return [''.join(t.text or '' for t in si.iter(f'{_M}t')) for si in root.findall(f'{_M}si')]


def _resolve_sheet_paths(z: zipfile.ZipFile) -> dict[str, str]:
    wb_xml = ET.fromstring(z.read('xl/workbook.xml'))
    rels_xml = ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
    rmap = {el.attrib['Id']: el.attrib['Target'] for el in rels_xml}
    out: dict[str, str] = {}
    for sh in wb_xml.findall(f'.//{_M}sheet'):
        name = sh.attrib.get('name', '')
        rid = sh.attrib.get(f'{_R}id', '')
        tgt = rmap.get(rid, '').lstrip('/')
        if not tgt.startswith('xl/'):
            tgt = 'xl/' + tgt
        out[name] = tgt
    return out


def _norm_date(val) -> str:
    if val is None:
        return ''
    s = str(val).strip().split(' ')[0].replace('/', '-')
    try:
        parts = s.split('-')
        if len(parts) >= 3:
            return f'{parts[0]}-{int(parts[1]):02d}-{int(parts[2]):02d}'
    except Exception:
        pass
    return s


def _format_dates_streak(date_strs: list[str]) -> str:
    if not date_strs:
        return ''
    d_objs = []
    for d in date_strs:
        try:
            d_objs.append(datetime.strptime(d, '%Y-%m-%d'))
        except Exception:
            pass
    if not d_objs:
        return '；'.join(date_strs)
    d_objs = sorted(set(d_objs))
    streaks = []
    cur = [d_objs[0]]
    for i in range(1, len(d_objs)):
        if (d_objs[i] - cur[-1]).days == 1:
            cur.append(d_objs[i])
        else:
            streaks.append(cur)
            cur = [d_objs[i]]
    streaks.append(cur)
    parts = []
    for st in streaks:
        if st[0] == st[-1]:
            parts.append(f'{st[0].day}日')
        else:
            parts.append(f'{st[0].day}日-{st[-1].day}日')
    return '、'.join(parts)


def _to_numeric(val_str: str):
    if not val_str:
        return val_str
    try:
        f = float(val_str)
        return int(f) if f.is_integer() else f
    except ValueError:
        return val_str


def apply_fast_price_refresh(
    salary_file: str,
    price_mapping_idcard: dict[str, str],
    price_mapping_id: dict[str, str],
    price_mapping_name: dict[str, str],
    *,
    price_site_by_date_core: dict | None = None,
) -> tuple[bool, str, dict[str, int]]:
    """
    高速刷新工资表中「日单量」和「配送所得表」蓝橙单价与备注：
    - 仅变动单元格字体标红（保留原字体样式）
    - 清除「配送所得表 → 薪资方案」列红色背景填充
    - 其余超大子表按原始压缩字节直接透传
    """
    with zipfile.ZipFile(salary_file, 'r') as z:
        sheet_paths = _resolve_sheet_paths(z)
        daily_sheet_name = '日单量' if '日单量' in sheet_paths else ('蓝橙单价报备' if '蓝橙单价报备' in sheet_paths else '')
        if not daily_sheet_name or '配送所得表' not in sheet_paths:
            return False, '工资表缺少必选子表（日单量/蓝橙单价报备 或 配送所得表）', {}
        daily_path = sheet_paths[daily_sheet_name]
        income_path = sheet_paths['配送所得表']
        daily_bytes = z.read(daily_path)
        income_bytes = z.read(income_path)
        styles_bytes = z.read('xl/styles.xml')
        shared_strings = _load_shared_strings_list(z)

    _raw_cell_value = globals()['_cell_value']
    def _cell_value(cell: ET.Element):
        return _raw_cell_value(cell, shared_strings)

    styles = _StyleAppender(styles_bytes)

    # 1. 处理「日单量」
    daily_root = ET.fromstring(daily_bytes)
    daily_sheet_data = daily_root.find(f'{_M}sheetData')
    if daily_sheet_data is None:
        return False, '日单量子表结构异常', {}

    daily_rows = list(daily_sheet_data.findall(f'{_M}row'))
    header_map: dict[int, str] = {}
    if daily_rows:
        for col_idx, cell in _row_cells_map(daily_rows[0]).items():
            header_map[col_idx] = str(_cell_value(cell) or '').strip()

    max_col = max(header_map.keys()) if header_map else 9
    header_vals = [header_map.get(c, '') for c in range(1, max_col + 1)]
    date_col = next((i + 1 for i, c in enumerate(header_vals) if '日期' in c or '账单' in c or '时间' in c or ('列' in c and i == 0)), 1)
    team_col = next(
        (i + 1 for i, c in enumerate(header_vals) if c in ('团队名称', '站点名称', '所属站点', '配送站点ID')),
        next((i + 1 for i, c in enumerate(header_vals) if '团队名称' in c or '站点' in c or ('团队' in c and 'id' not in c.lower()) or ('列' in c and i == 1)), 2),
    )
    idcard_col = next((i + 1 for i, c in enumerate(header_vals) if '身份证' in c or '证件' in c), None)
    id_col = next(
        (i + 1 for i, c in enumerate(header_vals) if c.lower() in ('骑手id', '员工id', '风神骑手id')),
        next((i + 1 for i, c in enumerate(header_vals) if ('id' in c.lower() or '编号' in c) and '站点' not in c and '团队' not in c), 3),
    )
    name_col = next((i + 1 for i, c in enumerate(header_vals) if ('名' in c and ('骑手' in c or '员工' in c)) or c == '姓名' or ('列' in c and i == 3)), 4)
    price_col = next((i + 1 for i, c in enumerate(header_vals) if '价格' in c or '单价' in c or '蓝橙' in c), 9)
    strategy_col = next((i + 1 for i, c in enumerate(header_vals) if '匹配策略' in c), None)

    rider_prices_dict: dict[str, set[str]] = defaultdict(set)
    rider_price_dates_dict: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    no_price_records: list[tuple[str, str, str, str]] = []
    daily_changed = 0
    daily_filled = 0
    daily_adjusted = 0

    for row_el in daily_rows[1:]:
        r_idx = int(row_el.attrib.get('r', '0') or '0')
        if r_idx < 2:
            continue
        cmap = _row_cells_map(row_el)
        b_date_raw = str((_cell_value(cmap[date_col]) if date_col in cmap else '') or '').strip()
        if not b_date_raw or b_date_raw == 'None':
            continue
        b_date = _norm_date(b_date_raw)
        team_name = str((_cell_value(cmap[team_col]) if team_col in cmap else '') or '').replace(' ', '').replace('\u3000', '').replace('\xa0', '').replace('\n', '').replace('\t', '').strip()
        r_id = str((_cell_value(cmap[id_col]) if id_col in cmap else '') or '').replace('.0', '').strip()
        r_name = str((_cell_value(cmap[name_col]) if name_col in cmap else '') or '').strip()
        idcard = str((_cell_value(cmap[idcard_col]) if (idcard_col and idcard_col in cmap) else '') or '').strip().upper()

        from fengshen_processor import XIAOXIANG_STATION_KEYWORD_MAP
        from price_matching import resolve_price_station

        alt_team = resolve_price_station(
            b_date, team_name, price_site_by_date_core, XIAOXIANG_STATION_KEYWORD_MAP,
        )
        station_candidates = [team_name] if alt_team == team_name else [team_name, alt_team]
        price = None
        match_strategy = ''
        for cand_site in station_candidates:
            suffix = '(关键字)' if cand_site != team_name else ''
            if idcard:
                price = price_mapping_idcard.get(f'{b_date}_{cand_site}_{idcard}')
                if price:
                    match_strategy = f'【日期 + 站点名称 + 身份证{suffix}】'
            if not price:
                price = price_mapping_id.get(f'{b_date}_{cand_site}_{r_id}')
                if price:
                    match_strategy = f'【日期 + 站点名称 + 风神骑手ID{suffix}】'
            if not price:
                price = price_mapping_name.get(f'{b_date}_{cand_site}_{r_name}')
                if price:
                    match_strategy = f'【日期 + 站点名称 + 骑手姓名{suffix}】'
            if price:
                break

        if price is not None and str(price).strip() != '' and str(price).lower() != 'nan':
            try:
                pf = float(price)
                if pf == 0.0:
                    price = '无单价'
                    match_strategy = ''
                else:
                    price = int(pf) if pf.is_integer() else pf
            except ValueError:
                pass
        else:
            price = '无单价'
            match_strategy = ''
        if not price or str(price).strip() == '' or str(price).lower() == 'nan':
            price = '无单价'
            match_strategy = ''

        p_cell = cmap.get(price_col) or _get_or_create_cell(row_el, r_idx, price_col)
        old_val = _cell_value(p_cell)
        _set_cell_value(p_cell, price)
        if _values_changed(old_val, price):
            orig_s = int(p_cell.attrib.get('s', '0') or '0')
            p_cell.set('s', str(styles.red_font_style(orig_s)))
            daily_changed += 1
            if not _has_existing_price(old_val) and _has_existing_price(price):
                daily_filled += 1
            else:
                daily_adjusted += 1
        if strategy_col is not None:
            s_cell = cmap.get(strategy_col) or _get_or_create_cell(row_el, r_idx, strategy_col)
            if str(_cell_value(s_cell) or '').strip() != match_strategy:
                _set_cell_value(s_cell, match_strategy)

        rider_key = f'{team_name}_{r_id}'
        rider_prices_dict[rider_key].add(str(price))
        rider_price_dates_dict[rider_key][str(price)].append(b_date)
        if price == '无单价':
            no_price_records.append((b_date, team_name, r_id, r_name))

    grouped = defaultdict(list)
    for rec in no_price_records:
        grouped[(rec[1], rec[2], rec[3])].append(rec[0])
    noprice_lookup = {f'{k[0]}_{k[1]}': _format_dates_streak(v) + '无单价' for k, v in grouped.items()}

    # 2. 处理「配送所得表」
    income_root = ET.fromstring(income_bytes)
    income_sheet_data = income_root.find(f'{_M}sheetData')
    if income_sheet_data is None:
        return False, '配送所得表结构异常', {}

    income_rows = list(income_sheet_data.findall(f'{_M}row'))
    remark_col_idx = -1
    leishen_price_col_idx = -1
    plan_col_idx = -1

    for row_el in income_rows:
        r_idx = int(row_el.attrib.get('r', '0') or '0')
        if r_idx > 5:
            break
        for c_idx, cell in _row_cells_map(row_el).items():
            txt = str(_cell_value(cell) or '').strip()
            if '备注' in txt:
                remark_col_idx = c_idx
            elif '蓝橙单价' in txt:
                leishen_price_col_idx = c_idx
            elif '薪资方案' in txt and plan_col_idx == -1:
                plan_col_idx = c_idx

    income_price_changed = 0
    income_remark_changed = 0
    riders_filled = 0
    riders_adjusted = 0
    changed_riders: list[dict[str, str]] = []

    for row_el in income_rows:
        r_idx = int(row_el.attrib.get('r', '0') or '0')
        if r_idx < 4:
            continue
        cmap = _row_cells_map(row_el)
        col1_val = _cell_value(cmap[1]) if 1 in cmap else None
        team_val = str((_cell_value(cmap[2]) if 2 in cmap else '') or '').strip()
        id_val = str((_cell_value(cmap[3]) if 3 in cmap else '') or '').replace('.0', '').strip()
        name_val = str((_cell_value(cmap[4]) if 4 in cmap else '') or '').strip()
        if id_val.lower() == 'none':
            id_val = ''
        if team_val.lower() == 'none':
            team_val = ''
        if name_val.lower() == 'none':
            name_val = ''

        # 跳过合计/总计/小计行以及无骑手ID的非数据行；若合计行蓝橙单价列残留「无单价」则自动清空
        if _is_summary_row(col1_val, team_val, id_val) or not id_val:
            if leishen_price_col_idx != -1 and leishen_price_col_idx in cmap:
                sum_price_cell = cmap[leishen_price_col_idx]
                if str(_cell_value(sum_price_cell) or '').strip() == '无单价':
                    _set_cell_value(sum_price_cell, '')
            continue

        if plan_col_idx != -1 and plan_col_idx in cmap:
            p_cell = cmap[plan_col_idx]
            orig_s = int(p_cell.attrib.get('s', '0') or '0')
            clean_s = styles.no_fill_style(orig_s)
            if clean_s != orig_s:
                p_cell.set('s', str(clean_s))

        lookup_key = f'{team_val}_{id_val}'
        price_changed = False
        old_p = None
        final_price = '无单价'

        if lookup_key in rider_prices_dict:
            prices_set = set(rider_prices_dict[lookup_key])
            prices_set.discard('无单价')
            if not prices_set:
                final_price = '无单价'
            else:
                plist = sorted(prices_set)
                final_price = _to_numeric(plist[0]) if len(plist) == 1 else ';'.join(str(_to_numeric(str(x))) for x in plist)

        if leishen_price_col_idx != -1:
            ic_cell = cmap.get(leishen_price_col_idx) or _get_or_create_cell(row_el, r_idx, leishen_price_col_idx)
            old_p = _cell_value(ic_cell)
            if _values_changed(old_p, final_price):
                _set_cell_value(ic_cell, final_price)
                orig_s = int(ic_cell.attrib.get('s', '0') or '0')
                ic_cell.set('s', str(styles.red_font_style(orig_s)))
                income_price_changed += 1
                price_changed = True
                old_has = _has_existing_price(old_p)
                new_has = _has_existing_price(final_price)
                if not old_has and new_has:
                    riders_filled += 1
                    change_type = '补齐'
                else:
                    riders_adjusted += 1
                    change_type = '调价'
                changed_riders.append({
                    'team': team_val,
                    'rider_id': id_val,
                    'rider_name': name_val,
                    'change_type': change_type,
                    'old_price': _fmt_price_label(old_p) if old_has else '无单价',
                    'new_price': _fmt_price_label(final_price) if new_has else '无单价',
                })

        if remark_col_idx != -1:
            if price_changed and _has_existing_price(old_p):
                old_label = _fmt_price_label(old_p)
                new_label = _fmt_price_label(final_price)
                rm_cell = cmap.get(remark_col_idx) or _get_or_create_cell(row_el, r_idx, remark_col_idx)
                orig_s = int(rm_cell.attrib.get('s', '0') or '0')
                font_name, font_size = styles.font_metrics(orig_s)
                _set_price_change_remark_cell(rm_cell, old_label, new_label, font_name, font_size)
                income_remark_changed += 1
            else:
                rm_cell = cmap.get(remark_col_idx)
                old_remark = str(_cell_value(rm_cell) or '').strip() if rm_cell is not None else ''
                new_noprice = noprice_lookup.get(lookup_key, '')
                if ('无单价' in old_remark) or (not old_remark and new_noprice):
                    if old_remark != new_noprice:
                        target_rm = rm_cell or _get_or_create_cell(row_el, r_idx, remark_col_idx)
                        _set_cell_value(target_rm, new_noprice)
                        income_remark_changed += 1

    replacements = {
        daily_path: ET.tostring(daily_root, encoding='utf-8', xml_declaration=True),
        income_path: ET.tostring(income_root, encoding='utf-8', xml_declaration=True),
    }
    if styles.modified:
        replacements['xl/styles.xml'] = styles.to_bytes()

    tmp_out = f'{salary_file}.fast_refresh_tmp.xlsx'
    try:
        _rewrite_zip_fast(salary_file, tmp_out, replacements)
        os.replace(tmp_out, salary_file)
    finally:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass

    remaining_no_price_riders = len(grouped)
    stats = {
        'daily_changed': daily_changed,
        'daily_filled': daily_filled,
        'daily_adjusted': daily_adjusted,
        'income_price_changed': income_price_changed,
        'income_remark_changed': income_remark_changed,
        'riders_filled': riders_filled,
        'riders_adjusted': riders_adjusted,
        'remaining_no_price_riders': remaining_no_price_riders,
        'changed_riders': changed_riders[:200],
        'changed_riders_total': len(changed_riders),
    }
    if riders_filled == 0 and riders_adjusted == 0 and daily_changed == 0:
        summary = f'单价核对完成：全部骑手单价无变化，剩余无单价 {remaining_no_price_riders} 人'
    else:
        summary = (
            f'单价核对完成：补齐无单价 {riders_filled} 人（{daily_filled} 条），'
            f'调价变更 {riders_adjusted} 人（{daily_adjusted} 条），'
            f'剩余无单价 {remaining_no_price_riders} 人'
        )
    return True, summary, stats
