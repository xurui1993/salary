"""Code-owned workbook schema for abnormal-rider follow-up; no Excel template I/O."""
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

SHEETS = ('分析表',
 '10月异常骑手跟进表',
 '10月骑手绑定情况',
 '10月骑手详情表',
 '10月骑手信息表',
 '10月风神薪资方案绑定',
 '10月新蓝橙兼职价格档案',
 '10月新蓝橙骑手档案',
 '10月电动车住宿租用')

HEADERS = ('城市',
 '团队名称',
 '骑手ID',
 '骑手姓名',
 '骑手身份证',
 '骑手类型',
 '在职状态',
 '招聘来源',
 '是否寒暑假工',
 '兼职无单价报备骑手',
 '蓝橙单价',
 '蓝橙无单价日期',
 '发薪工具是否绑定',
 '10月活跃天',
 '10月完单量',
 '10月最后出勤日',
 '是否异常骑手',
 '异常原因',
 '内推已发',
 '地推已发',
 '新人奖已发',
 '兼转全已发',
 '租车天数',
 '住宿天数',
 '备注',
 '薪资方案是否绑定',
 '扣款方案是否绑定',
 '是否需跟进城市维护',
 '备注',
 '城市是否维护',
 '维护日期',
 '备注',
 '入职日期')

GROUPS = (('A1', '“新专送”10月异常骑手跟进表'),
 ('A2', '骑手信息'),
 ('S2', '已发奖励 （仅展示未满足考核需要扣回的金额）'),
 ('W2', '风神扣款天数维护'),
 ('Z2', '风神扣款维护'),
 ('AB2', '跟进动作（薪资组）'),
 ('AD2', '闭环动作（城市操作，薪资组登记记录）'))

MERGES = ('W2:Y2', 'AB2:AC2', 'Z2:AA2', 'S2:V2', 'A1:AF1', 'A2:R2')

WIDTHS = {'A': 4.75,
 'B': 36.5,
 'C': 12.875,
 'D': 19.0,
 'E': 20.5,
 'F': 9.625,
 'H': 15.875,
 'I': 11.375,
 'J': 16.75,
 'K': 12.0,
 'L': 18.0,
 'M': 30.75,
 'N': 10.0,
 'P': 13.625,
 'Q': 11.375,
 'R': 12.125,
 'S': 8.0,
 'U': 9.625,
 'W': 8.0,
 'Y': 25.75,
 'Z': 15.0,
 'AB': 9.625,
 'AC': 22.25,
 'AD': 33.0,
 'AE': 8.0,
 'AF': 4.75,
 'AG': 11.125}

HEADER_STYLES = {'A1': ('FF00B0F0', 'FFFFFFFF', 18.0, True, False, 'General'),
 'A2': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'S2': ('FFDAE3F3', 'FF000000', 10.0, False, False, 'General'),
 'W2': ('FFE2F0D9', 'FF000000', 10.0, False, False, 'General'),
 'Z2': ('FFE2F0D9', 'FF000000', 10.0, False, False, 'General'),
 'AB2': ('FFFFD966', 'FF000000', 10.0, False, False, 'General'),
 'AD2': ('FF00B0F0', 'FFFFFFFF', 10.0, False, False, 'General'),
 'A3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'B3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'C3': ('FFFBE5D6', 'FF000000', 10.0, False, False, '0'),
 'D3': ('FFFBE5D6', 'FF000000', 10.0, False, False, '0'),
 'E3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'F3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'G3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'H3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'I3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'J3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'K3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'L3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'M3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'N3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'O3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'P3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'mm-dd-yy'),
 'Q3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'R3': ('FFFBE5D6', 'FF000000', 10.0, False, False, 'General'),
 'S3': ('FFDAE3F3', 'FF000000', 10.0, False, False, 'General'),
 'T3': ('FFDAE3F3', 'FF000000', 10.0, False, False, 'General'),
 'U3': ('FFDAE3F3', 'FF000000', 10.0, False, False, 'General'),
 'V3': ('FFDAE3F3', 'FF000000', 10.0, False, False, 'General'),
 'W3': ('FFE2F0D9', 'FF000000', 10.0, False, False, 'General'),
 'X3': ('FFE2F0D9', 'FF000000', 10.0, False, False, 'General'),
 'Y3': ('FFFFD966', 'FF000000', 10.0, False, False, 'General'),
 'Z3': ('FFE2F0D9', 'FF000000', 10.0, False, False, 'General'),
 'AA3': ('FFE2F0D9', 'FF000000', 10.0, False, False, 'General'),
 'AB3': ('FFFFD966', 'FF000000', 10.0, False, True, 'General'),
 'AC3': ('FFFFD966', 'FF000000', 10.0, False, False, 'General'),
 'AD3': ('FF00B0F0', 'FFFFFFFF', 10.0, False, False, 'General'),
 'AE3': ('FF00B0F0', 'FFFFFFFF', 10.0, False, False, 'General'),
 'AF3': ('FF00B0F0', 'FFFFFFFF', 10.0, False, False, 'General'),
 'AG3': ('FFFFFF00', 'FFFF0000', 10.0, True, False, 'mm-dd-yy')}

PARTTIME_SHEETS = (
 '分析表',
 '10月异常骑手跟进表',
 '10月骑手绑定情况',
 '10月骑手详情表',
 '10月骑手信息表',
 '10月新蓝橙兼职价格档案',
 '10月新蓝橙骑手档案',
)

PARTTIME_HEADERS = (
 '城市',
 '团队名称',
 '骑手ID',
 '骑手姓名',
 '骑手身份证',
 '骑手类型',
 '在职状态',
 '招聘来源',
 '是否寒暑假工',
 '兼职无单价报备骑手',
 '蓝橙单价',
 '蓝橙无单价日期',
 '发薪工具是否绑定',
 '10月活跃天',
 '10月完单量',
 '10月最后出勤日',
 '入职日期',
)

PARTTIME_GROUPS = (
 ('A1', '“新专送”10月异常骑手跟进表'),
 ('A2', '骑手信息'),
)

PARTTIME_MERGES = ('A1:P1', 'A2:P2')

PARTTIME_WIDTHS = {
 'A': 4.75,
 'B': 36.5,
 'C': 12.875,
 'D': 19.0,
 'E': 20.5,
 'F': 9.625,
 'H': 15.875,
 'I': 11.375,
 'J': 16.75,
 'K': 12.0,
 'L': 18.0,
 'M': 30.75,
 'N': 10.0,
 'P': 13.625,
 'Q': 11.125,
}

PARTTIME_HEADER_STYLES = {
 'A1': HEADER_STYLES['A1'],
 'A2': HEADER_STYLES['A2'],
 **{f'{col}3': HEADER_STYLES[f'{col}3'] for col in ('A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'L', 'M', 'N', 'O', 'P')},
 'Q3': ('FFFFFF00', 'FFFF0000', 10.0, True, False, 'mm-dd-yy'),
}


def create_followup_workbook(month, mode='fulltime'):
    """Keep the established sheet order, columns and three header rows."""
    parttime_only = str(mode or '').strip().lower() == 'parttime'
    sheets = PARTTIME_SHEETS if parttime_only else SHEETS
    headers = PARTTIME_HEADERS if parttime_only else HEADERS
    groups = PARTTIME_GROUPS if parttime_only else GROUPS
    merges = PARTTIME_MERGES if parttime_only else MERGES
    widths = PARTTIME_WIDTHS if parttime_only else WIDTHS
    header_styles = PARTTIME_HEADER_STYLES if parttime_only else HEADER_STYLES

    label = f'{int(str(month).split("-")[1])}月'
    book = Workbook()
    book.remove(book.active)
    for title in sheets:
        book.create_sheet(title.replace('10月', label))
    main = next(ws for ws in book.worksheets if ws.title.endswith('异常骑手跟进表'))
    for address, value in groups:
        main[address] = value.replace('10月', label)
    for column, value in enumerate(headers, 1):
        main.cell(3, column, value.replace('10月', label))
    border = Border(**{edge: Side(style='thin') for edge in ('left', 'right', 'top', 'bottom')})
    for address, (fill, color, size, bold, wrap, number_format) in header_styles.items():
        cell = main[address]
        cell.fill = PatternFill('solid', fgColor=fill)
        cell.font = Font(name='微软雅黑', size=size, bold=bold, color=color)
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=wrap)
        cell.border = border
        cell.number_format = number_format
    for merged in merges:
        main.merge_cells(merged)
    for column, width in widths.items():
        main.column_dimensions[column].width = width
    for row, height in ((1, 24.75), (2, 16.5), (3, 33)):
        main.row_dimensions[row].height = height
    main.freeze_panes = 'A4'
    return book
