"""从同一份本地资源表读取卡片、配方和制作材料 ID。"""

from function.common.resource_excel import INVALID_URL_VALUES, URL_COLUMNS, read_xlsx_rows


def read_card_and_crafting_item_names(workbook):
    """卡片必须有图片来源，配方与材料由合成规则引用，再由调用方核对模板。"""
    cards, items = {}, {}
    for row in read_xlsx_rows(workbook)[1:]:
        identity = row.get('A', '').strip().lower()
        name = row.get('B', '').strip()
        if not name:
            continue
        if identity.startswith('0x11') and any(
                row.get(column, '').strip() not in INVALID_URL_VALUES for column in URL_COLUMNS):
            cards[identity] = name
        elif identity.startswith(('0x1241', '0x1242')):
            items[identity] = name
    return cards, items
