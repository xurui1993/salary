"""高速 OOXML 问题单剔除引擎：仅改写「问题单」与「剔除源头」工作表 XML，其余超大子表原样字节透传。"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
import zipfile

from fast_price_refresh import (
    MAIN_NS,
    REL_NS,
    _M,
    _R,
    _col_letters_to_idx,
    _get_or_create_cell,
    _idx_to_col_letters,
    _row_cells_map,
    _set_cell_value,
)

CT_NS = 'http://schemas.openxmlformats.org/package/2006/content-types'
PKG_REL_NS = 'http://schemas.openxmlformats.org/package/2006/relationships'
WORKSHEET_REL_TYPE = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet'
WORKSHEET_CONTENT_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml'

ET.register_namespace('', MAIN_NS)
ET.register_namespace('r', REL_NS)

_SHEET_NUM_RE = re.compile(r'worksheets/sheet(\d+)\.xml$', re.IGNORECASE)
_RID_NUM_RE = re.compile(r'rId(\d+)$')


def can_use_fast_problem_exclude(salary_file: str) -> bool:
    """检查工作簿是否可走高速 OOXML 局部改写路径（兼容有/无 sharedStrings.xml）。"""
    if not str(salary_file).lower().endswith('.xlsx'):
        return False
    try:
        with zipfile.ZipFile(salary_file, 'r') as z:
            names = set(z.namelist())
            return (
                'xl/workbook.xml' in names
                and 'xl/_rels/workbook.xml.rels' in names
                and '[Content_Types].xml' in names
            )
    except Exception:
        return False


def _load_shared_strings(z: zipfile.ZipFile) -> list[str]:
    if 'xl/sharedStrings.xml' not in z.namelist():
        return []
    root = ET.fromstring(z.read('xl/sharedStrings.xml'))
    strings: list[str] = []
    for si in root.findall(f'{_M}si'):
        parts = [t.text or '' for t in si.iter(f'{_M}t')]
        strings.append(''.join(parts))
    return strings


def _read_cell_val(cell: ET.Element, shared_strings: list[str]):
    t = cell.attrib.get('t', '')
    if t == 's':
        v_el = cell.find(f'{_M}v')
        if v_el is None or v_el.text is None:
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
        return ''.join(el.text or '' for el in is_el.iter(f'{_M}t'))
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


def _resolve_sheets(z: zipfile.ZipFile) -> tuple[ET.Element, ET.Element, dict[str, str]]:
    wb_xml = ET.fromstring(z.read('xl/workbook.xml'))
    rels_xml = ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
    rmap = {el.attrib['Id']: el.attrib['Target'] for el in rels_xml}
    out: dict[str, str] = {}
    for sh in wb_xml.findall(f'.//{_M}sheet'):
        name = sh.attrib.get('name', '')
        rid = sh.attrib.get(f'{_R}id', '')
        tgt = rmap.get(rid, '').lstrip('/')
        if tgt and not tgt.startswith('xl/'):
            tgt = 'xl/' + tgt
        if name and tgt:
            out[name] = tgt
    return wb_xml, rels_xml, out


def _update_col_widths(ws_root: ET.Element, widths: dict[int, float]) -> None:
    if not widths:
        return
    cols_el = ws_root.find(f'{_M}cols')
    if cols_el is None:
        cols_el = ET.Element(f'{_M}cols')
        sheet_data = ws_root.find(f'{_M}sheetData')
        insert_idx = list(ws_root).index(sheet_data) if sheet_data is not None else len(list(ws_root))
        ws_root.insert(insert_idx, cols_el)

    existing_single: dict[int, ET.Element] = {}
    for col_el in list(cols_el.findall(f'{_M}col')):
        try:
            cmin = int(col_el.attrib.get('min', '0'))
            cmax = int(col_el.attrib.get('max', '0'))
        except ValueError:
            continue
        if cmin == cmax:
            existing_single[cmin] = col_el

    for c_idx, width in sorted(widths.items()):
        w_str = f'{width:.2f}'
        if c_idx in existing_single:
            existing_single[c_idx].set('width', w_str)
            existing_single[c_idx].set('customWidth', '1')
        else:
            ET.SubElement(
                cols_el,
                f'{_M}col',
                {
                    'min': str(c_idx),
                    'max': str(c_idx),
                    'width': w_str,
                    'customWidth': '1',
                },
            )


def _build_archive_sheet_xml(combined_rows: list[dict]) -> bytes:
    headers = ['问题单类型', '运单号', '是否剔除', '剔除原因']
    col_max_lens = [len(h.encode('gbk', errors='ignore')) for h in headers]

    rows_values: list[list[str]] = [headers]
    for item in combined_rows:
        vals = [
            str(item.get('问题单类型', '') or ''),
            str(item.get('运单号', '') or ''),
            str(item.get('是否剔除', '') or ''),
            str(item.get('剔除原因', '') or ''),
        ]
        rows_values.append(vals)
        for i, v in enumerate(vals):
            vlen = len(v.encode('gbk', errors='ignore'))
            if vlen > col_max_lens[i]:
                col_max_lens[i] = vlen

    ws = ET.Element(f'{_M}worksheet')
    sheet_pr = ET.SubElement(ws, f'{_M}sheetPr')
    ET.SubElement(sheet_pr, f'{_M}tabColor', {'rgb': 'FFFF0000'})

    sheet_views = ET.SubElement(ws, f'{_M}sheetViews')
    sheet_view = ET.SubElement(sheet_views, f'{_M}sheetView', {'workbookViewId': '0'})
    ET.SubElement(
        sheet_view,
        f'{_M}pane',
        {'ySplit': '1', 'topLeftCell': 'A2', 'activePane': 'bottomLeft', 'state': 'frozen'},
    )

    cols_el = ET.SubElement(ws, f'{_M}cols')
    for idx, max_len in enumerate(col_max_lens, start=1):
        width = max(12.0, min(max_len + 3.5, 50.0))
        ET.SubElement(
            cols_el,
            f'{_M}col',
            {'min': str(idx), 'max': str(idx), 'width': f'{width:.2f}', 'customWidth': '1'},
        )

    sheet_data = ET.SubElement(ws, f'{_M}sheetData')
    for r_idx, vals in enumerate(rows_values, start=1):
        row_el = ET.SubElement(sheet_data, f'{_M}row', {'r': str(r_idx)})
        for c_idx, val in enumerate(vals, start=1):
            ref = f'{_idx_to_col_letters(c_idx)}{r_idx}'
            cell_el = ET.SubElement(row_el, f'{_M}c', {'r': ref, 't': 'inlineStr'})
            is_el = ET.SubElement(cell_el, f'{_M}is')
            t_el = ET.SubElement(is_el, f'{_M}t')
            if val != val.strip() or '\n' in val:
                t_el.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
            t_el.text = val

    return ET.tostring(ws, encoding='utf-8', xml_declaration=True)


def _rewrite_zip_with_additions(
    src_path: str,
    dst_path: str,
    replacements: dict[str, bytes],
    additions: dict[str, bytes],
) -> None:
    with zipfile.ZipFile(src_path, 'r') as zin, zipfile.ZipFile(
        dst_path, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1
    ) as zout:
        written = set()
        for info in zin.infolist():
            if info.filename in replacements:
                zout.writestr(info.filename, replacements[info.filename], compress_type=zipfile.ZIP_DEFLATED)
                written.add(info.filename)
                continue
            new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
            new_info.compress_type = zipfile.ZIP_DEFLATED
            new_info.external_attr = info.external_attr
            new_info.create_system = info.create_system
            with zin.open(info, 'r') as src_stream, zout.open(
                new_info, 'w', force_zip64=(info.file_size > zipfile.ZIP64_LIMIT)
            ) as dst_stream:
                while True:
                    chunk = src_stream.read(1024 * 1024)
                    if not chunk:
                        break
                    dst_stream.write(chunk)
            written.add(info.filename)
        for name, data in additions.items():
            if name not in written:
                zout.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)


def _extract_note_reason(z: zipfile.ZipFile, sheet_paths: dict[str, str], shared_strings: list[str]) -> str:
    note_path = sheet_paths.get('核算资料说明')
    if not note_path or note_path not in z.namelist():
        return ''
    try:
        root = ET.fromstring(z.read(note_path))
        sheet_data = root.find(f'{_M}sheetData')
        if sheet_data is None:
            return ''
        for row_el in sheet_data.findall(f'{_M}row')[:30]:
            cmap = _row_cells_map(row_el)
            cells = [
                str(_read_cell_val(cmap[c], shared_strings) or '').strip()
                for c in sorted(cmap.keys())
            ]
            non_empty = [c for c in cells if c]
            if non_empty and non_empty[0] == '问题单':
                return ' — '.join(non_empty[1:3])
    except Exception:
        return ''
    return ''


def apply_fast_problem_exclude(
    salary_file: str,
    match_dict: dict[str, dict],
    combined_rows: list[dict],
    project_stats: dict[str, dict[str, int]],
    resolve_order_col,
    is_already_excluded_cell,
    clean_waybill_id,
) -> tuple[bool, str, dict]:
    """高速 OOXML 局部改写「问题单」并写入「剔除源头」，其余超大子表零解析字节透传。"""
    with zipfile.ZipFile(salary_file, 'r') as z:
        wb_xml, rels_xml, sheet_paths = _resolve_sheets(z)
        if '问题单' not in sheet_paths:
            return False, '工资表中未找到【问题单】子表，无法匹配！', {'code': 'no_sheet'}

        shared_strings = _load_shared_strings(z)
        wtd_path = sheet_paths['问题单']
        wtd_root = ET.fromstring(z.read(wtd_path))
        wtd_sheet_data = wtd_root.find(f'{_M}sheetData')
        if wtd_sheet_data is None:
            return False, '工资表【问题单】子表结构异常', {'code': 'invalid_sheet'}

        rows = list(wtd_sheet_data.findall(f'{_M}row'))
        header_row_num = -1
        first_non_empty_headers: list[str] = []
        type_col_idx = order_col_idx = is_rm_col_idx = reason_col_idx = deduct_col_idx = -1

        for row_el in rows:
            r_num = int(row_el.attrib.get('r', '0') or '0')
            if r_num > 5:
                break
            cmap = _row_cells_map(row_el)
            if not cmap:
                continue
            max_c = max(cmap.keys())
            row_vals = [
                str(_read_cell_val(cmap[c], shared_strings) or '').strip() if c in cmap else ''
                for c in range(1, max_c + 1)
            ]
            non_empty = [v for v in row_vals if v]
            if not non_empty:
                continue
            if not first_non_empty_headers:
                first_non_empty_headers = non_empty

            t_i = o_i = r_i = rs_i = d_i = -1
            for c_offset, val in enumerate(row_vals, start=1):
                if val in ['类型', '问题单类型']:
                    t_i = c_offset
                elif '是否剔除' in val:
                    r_i = c_offset
                elif '剔除原因' in val:
                    rs_i = c_offset
                elif '扣款金额' in val:
                    d_i = c_offset
            resolved_order_hdr = resolve_order_col(row_vals)
            if resolved_order_hdr is not None:
                o_i = row_vals.index(resolved_order_hdr) + 1
            matched_cnt = sum(1 for x in (t_i, o_i, r_i, rs_i) if x != -1)
            if matched_cnt >= 2:
                header_row_num = r_num
                type_col_idx, order_col_idx, is_rm_col_idx, reason_col_idx, deduct_col_idx = (
                    t_i, o_i, r_i, rs_i, d_i
                )
                if matched_cnt == 4:
                    break

        if not first_non_empty_headers:
            note_reason = _extract_note_reason(z, sheet_paths, shared_strings)
            detail = f'（核算资料说明：{note_reason}）' if note_reason else ''
            msg = (
                f'工资表【问题单】子表为空，本批次核算时未包含问题单数据{detail}，'
                '无需/无法执行问题单剔除。请核对是否选错批次，或补齐问题单资料后重新核算。'
            )
            return False, msg, {'code': 'empty_sheet'}

        missing_cols = []
        if type_col_idx == -1:
            missing_cols.append('类型/问题单类型')
        if order_col_idx == -1:
            missing_cols.append('运单号')
        if is_rm_col_idx == -1:
            missing_cols.append('是否剔除')
        if reason_col_idx == -1:
            missing_cols.append('剔除原因')
        if missing_cols:
            found_preview = '、'.join(first_non_empty_headers[:12])
            msg = f"工资表【问题单】子表缺少必要匹配列（缺少：{'、'.join(missing_cols)}；当前表头：{found_preview}）"
            return False, msg, {'code': 'missing_cols'}

        update_count = 0
        total_new_excluded = 0
        total_already_excluded = 0
        col_max_lens = {
            c: 0
            for c in (type_col_idx, order_col_idx, is_rm_col_idx, reason_col_idx, deduct_col_idx)
            if c != -1
        }

        for row_el in rows:
            r_num = int(row_el.attrib.get('r', '0') or '0')
            cmap = _row_cells_map(row_el)
            if r_num > header_row_num:
                c_type = str(
                    _read_cell_val(cmap[type_col_idx], shared_strings) if type_col_idx in cmap else ''
                ).strip()
                c_order = clean_waybill_id(
                    _read_cell_val(cmap[order_col_idx], shared_strings) if order_col_idx in cmap else ''
                )
                if c_type and c_order:
                    key = f'{c_type}_{c_order}'
                    if key in match_dict:
                        prev_is_rm = _read_cell_val(cmap[is_rm_col_idx], shared_strings) if is_rm_col_idx in cmap else None
                        prev_reason = _read_cell_val(cmap[reason_col_idx], shared_strings) if reason_col_idx in cmap else None
                        already_excluded = is_already_excluded_cell(prev_is_rm, prev_reason)

                        rule = match_dict[key]
                        rm_cell = cmap.get(is_rm_col_idx) or _get_or_create_cell(row_el, r_num, is_rm_col_idx)
                        _set_cell_value(rm_cell, rule['是否剔除'])
                        cmap[is_rm_col_idx] = rm_cell

                        rs_cell = cmap.get(reason_col_idx) or _get_or_create_cell(row_el, r_num, reason_col_idx)
                        _set_cell_value(rs_cell, rule['剔除原因'])
                        cmap[reason_col_idx] = rs_cell

                        if deduct_col_idx != -1:
                            d_cell = cmap.get(deduct_col_idx) or _get_or_create_cell(row_el, r_num, deduct_col_idx)
                            _set_cell_value(d_cell, 0)
                            cmap[deduct_col_idx] = d_cell

                        update_count += 1
                        stat = project_stats.setdefault(
                            c_type,
                            {'extracted': 0, 'matched': 0, 'new_excluded': 0, 'already_excluded': 0},
                        )
                        stat['matched'] += 1
                        if already_excluded:
                            stat['already_excluded'] += 1
                            total_already_excluded += 1
                        else:
                            stat['new_excluded'] += 1
                            total_new_excluded += 1

            if r_num <= 300:
                for c_idx in col_max_lens:
                    if c_idx in cmap:
                        val = _read_cell_val(cmap[c_idx], shared_strings)
                        if val is not None:
                            vlen = len(str(val).encode('gbk', errors='ignore'))
                            if vlen > col_max_lens[c_idx]:
                                col_max_lens[c_idx] = vlen

        widths = {c_idx: max(11.0, min(mlen + 3.5, 55.0)) for c_idx, mlen in col_max_lens.items()}
        _update_col_widths(wtd_root, widths)

        replacements: dict[str, bytes] = {
            wtd_path: ET.tostring(wtd_root, encoding='utf-8', xml_declaration=True),
        }
        additions: dict[str, bytes] = {}

        archive_sheet_name = '剔除源头'
        archive_bytes = _build_archive_sheet_xml(combined_rows)
        if archive_sheet_name in sheet_paths:
            replacements[sheet_paths[archive_sheet_name]] = archive_bytes
        else:
            # 新增「剔除源头」工作表并同步登记到 workbook.xml / workbook.xml.rels / [Content_Types].xml
            existing_sheet_nums = [
                int(m.group(1))
                for name in z.namelist()
                if (m := _SHEET_NUM_RE.search(name))
            ]
            next_sheet_num = max(existing_sheet_nums, default=0) + 1
            new_rel_target = f'worksheets/sheet{next_sheet_num}.xml'
            new_zip_path = f'xl/{new_rel_target}'

            existing_rids = [
                int(m.group(1))
                for el in rels_xml
                if (m := _RID_NUM_RE.match(el.attrib.get('Id', '')))
            ]
            new_rid = f'rId{max(existing_rids, default=0) + 1}'

            existing_sids = [
                int(sh.attrib.get('sheetId', '0') or '0')
                for sh in wb_xml.findall(f'.//{_M}sheet')
            ]
            new_sid = str(max(existing_sids, default=0) + 1)

            sheets_el = wb_xml.find(f'{_M}sheets')
            if sheets_el is None:
                return False, '工资表 workbook.xml 缺少 sheets 节点', {'code': 'invalid_wb'}
            ET.SubElement(
                sheets_el,
                f'{_M}sheet',
                {'name': archive_sheet_name, 'sheetId': new_sid, f'{_R}id': new_rid},
            )
            ET.SubElement(
                rels_xml,
                f'{{{PKG_REL_NS}}}Relationship',
                {'Id': new_rid, 'Type': WORKSHEET_REL_TYPE, 'Target': new_rel_target},
            )

            ct_xml = ET.fromstring(z.read('[Content_Types].xml'))
            override_part = f'/{new_zip_path}'
            if not any(el.attrib.get('PartName') == override_part for el in ct_xml.findall(f'{{{CT_NS}}}Override')):
                ET.SubElement(
                    ct_xml,
                    f'{{{CT_NS}}}Override',
                    {'PartName': override_part, 'ContentType': WORKSHEET_CONTENT_TYPE},
                )

            additions[new_zip_path] = archive_bytes
            replacements['xl/workbook.xml'] = ET.tostring(wb_xml, encoding='utf-8', xml_declaration=True)
            replacements['xl/_rels/workbook.xml.rels'] = ET.tostring(rels_xml, encoding='utf-8', xml_declaration=True)
            replacements['[Content_Types].xml'] = ET.tostring(ct_xml, encoding='utf-8', xml_declaration=True)

    tmp_out = f'{salary_file}.fast_exclude_tmp.xlsx'
    try:
        _rewrite_zip_with_additions(salary_file, tmp_out, replacements, additions)
        os.replace(tmp_out, salary_file)
    finally:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass

    return True, '', {
        'update_count': update_count,
        'total_new_excluded': total_new_excluded,
        'total_already_excluded': total_already_excluded,
    }
