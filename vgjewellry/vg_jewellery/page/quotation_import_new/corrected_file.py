import re
from copy import copy
from difflib import get_close_matches
from io import BytesIO

import frappe
import openpyxl
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
from openpyxl.formula.tokenizer import Tokenizer
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.utils.units import pixels_to_EMU

ROW_PT = 150          # height of the item row, in points (90 pt = 120 px)
COL_WIDTH = 25       # width of the Image column (about 131 px)
MARGIN = 4           # gap around the picture, in px


ALLOWED_ITEMS = ["Bangles", "Bracelet", "Button", "Cufflink", "Pendant", "Polki", "Ring",
                 "Set", "Tops", "Chain", "Bali", "Tanmania", "Mangalsutra"]
ALLOWED_DIAMOND_SHAPES = ["Round", "Radiant", "Oval", "Pear", "Emerald", "Rose Cut", "Heart",
                          "Princess", "Baguette", "Cushion", "Marquise", "Pie Cut"]

# short forms and bad spellings that are too far off to match automatically: add more here
ITEM_ALIASES = {"blet": "Bracelet", "pendantearring": "Tops", "pendantearrings": "Tops"}
SHAPE_ALIASES = {"buggets": "Baguette", "bugget": "Baguette", "buggette": "Baguette"}


def key(text):
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def match_word(value, allowed, aliases):
    """Return the allowed spelling, or None when it is not safe to guess."""
    names = {key(a): a for a in allowed}
    k = key(value)
    if k in names:
        return names[k]
    if k in aliases:
        return aliases[k]
    close = get_close_matches(k, list(names), n=1, cutoff=0.8)
    # a much longer or shorter word is a different thing ("Pendant Set" is not "Pendant")
    return names[close[0]] if close and abs(len(close[0]) - len(k)) <= 2 else None


def match_metal(value):
    """The karat number is never guessed: 16KT must not turn into 14KT or 18KT."""
    k = key(value)
    if get_close_matches(k, ["platinum"], cutoff=0.8):
        return "Platinum"
    found = re.fullmatch(r"([a-z]*?)(14|18)(kt|k|ct|karat|carat)?([a-z]*)", k)
    if found:
        word = found.group(1) + found.group(4)
        if get_close_matches(word, ["gold"], cutoff=0.7):
            return f"Gold {found.group(2)}KT"
    return None


COLUMNS = {
    "item": lambda v: match_word(v, ALLOWED_ITEMS, ITEM_ALIASES),
    "diamond shape": lambda v: match_word(v, ALLOWED_DIAMOND_SHAPES, SHAPE_ALIASES),
    "metal": match_metal,
}


REQUIRED_COLUMNS = [
    "Vendor Code", "Vendor", "Image", "Item", "Vendor Design Number", "Metal", "Gr Wt", "Net Wt",
    "Gold Value", "Diamond Shape", "Diamond Size", "Diamond Pcs", "Diamond Wt", "Diamond Rate",
    "Diamond Amt", "Stone Pcs", "Stone Wt", "Stone rate", "Stone Amt", "Labour Rate",
    "Total Labour", "Total Amt",
]
# other ways vendors write the same word
WORD_ALIASES = {"gross": "gr", "grs": "gr", "weight": "wt", "wgt": "wt", "amount": "amt", "amnt": "amt",
                "pieces": "pcs", "piece": "pcs", "pc": "pcs", "no": "number", "num": "number",
                "dia": "diamond", "diam": "diamond", "labor": "labour", "ttl": "total", "tot": "total"}
HEADER_WORDS = sorted({w for name in REQUIRED_COLUMNS for w in name.lower().split()})


def header_key(text):
    """Compare headings word by word, so 'Dimond Wt' can never be read as 'Diamond Amt'."""
    words = []
    for w in re.findall(r"[a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", str(text)).lower()):
        w = WORD_ALIASES.get(w, w)
        if w not in HEADER_WORDS and len(w) >= 4:
            close = get_close_matches(w, HEADER_WORDS, n=1, cutoff=0.74)
            w = close[0] if close else w
        words.append(w)
    return "".join(words)


def remap_formula(formula, moved):
    """Point a formula at the new column letters after columns are moved."""
    def new_letter(letter):
        i = column_index_from_string(letter)
        return get_column_letter(moved.get(i, i))

    def new_ref(ref):
        m = re.fullmatch(r"(\$?)([A-Z]{1,3})(\$?\d+)(?::(\$?)([A-Z]{1,3})(\$?\d+))?", ref)
        if not m:
            return ref
        d1, c1, r1, d2, c2, r2 = m.groups()
        if c2 is None:
            return d1 + new_letter(c1) + r1
        cols = sorted(moved.get(i, i) for i in range(column_index_from_string(c1),
                                                      column_index_from_string(c2) + 1))
        runs = []
        for c in cols:
            if runs and c == runs[-1][1] + 1:
                runs[-1][1] = c
            else:
                runs.append([c, c])
        return ",".join(f"{get_column_letter(a)}{r1}:{get_column_letter(b)}{r2}" for a, b in runs)

    tok = Tokenizer(formula)
    return "=" + "".join(new_ref(t.value) if t.type == "OPERAND" and t.subtype == "RANGE" else t.value
                         for t in tok.items)


def fix_columns(wb, log):
    """Correct the headings and put the columns in the required order. No data is deleted."""
    wanted = {header_key(name): name for name in REQUIRED_COLUMNS}
    for ws in wb.worksheets:
        found, extra = {}, []
        for c in range(1, ws.max_column + 1):
            text = ws.cell(1, c).value
            name = wanted.get(header_key(text)) if text else None
            if name and name not in found:
                found[name] = c
            elif any(ws.cell(r, c).value not in (None, "") for r in range(1, ws.max_row + 1)):
                extra.append(c)
        if len(found) < 5:            # not a quotation sheet
            continue

        order = [found.get(name) for name in REQUIRED_COLUMNS] + extra   # None = missing column
        for name, c in found.items():
            if str(ws.cell(1, c).value) != name:
                log.append([ws.title, "Heading", str(ws.cell(1, c).value), name, "Corrected"])
        for name in REQUIRED_COLUMNS:
            if name not in found:
                log.append([ws.title, "Heading", "", name, "MISSING - empty column added, fill it"])
        for c in extra:
            log.append([ws.title, "Heading", str(ws.cell(1, c).value or ""), "", "Extra column - moved to the end"])

        moved = {old: new for new, old in enumerate(order, 1) if old}
        if any(old != new for old, new in moved.items()) or None in order:
            log.append([ws.title, "Columns", "", "", "Arranged in the required order"])
            rows, item_col = ws.max_row, found.get("Item", 1)
            snap = {(r, c): (ws.cell(r, c).value, copy(ws.cell(r, c)._style))
                    for r in range(1, rows + 1) for c in range(1, ws.max_column + 1)}
            widths = {}
            for dim in ws.column_dimensions.values():
                if dim.min and dim.width:
                    for c in range(dim.min, min(dim.max, ws.max_column) + 1):
                        widths[c] = dim.width
            merges = [m.bounds for m in ws.merged_cells.ranges]
            for m in list(ws.merged_cells.ranges):
                ws.unmerge_cells(str(m))
            ws.delete_cols(1, ws.max_column)
            ws.column_dimensions.clear()
            for new, old in enumerate(order, 1):
                ws.column_dimensions[get_column_letter(new)].width = widths.get(old, 13)
                for r in range(1, rows + 1):
                    value, style = snap[(r, old or item_col)]
                    if not old:
                        value = None
                    elif isinstance(value, str) and value.startswith("="):
                        value = remap_formula(value, moved)
                    cell = ws.cell(r, new, value)
                    cell._style = style
            for c1, r1, c2, r2 in merges:
                new_cols = sorted(moved[c] for c in range(c1, c2 + 1) if c in moved)
                if new_cols and new_cols == list(range(new_cols[0], new_cols[-1] + 1)):
                    ws.merge_cells(start_row=r1, end_row=r2, start_column=new_cols[0], end_column=new_cols[-1])
        for new, name in enumerate(REQUIRED_COLUMNS, 1):
            ws.cell(1, new).value = name


def fix_spelling(wb, log):
    """Correct Item, Diamond Shape and Metal. Anything unknown is marked red and listed."""
    for ws in wb.worksheets:
        head = {str(c.value).strip().lower(): c.column for c in ws[1] if c.value}
        for name, matcher in COLUMNS.items():
            if name not in head:
                continue
            for r in range(2, ws.max_row + 1):
                cell = ws.cell(r, head[name])
                old = cell.value
                if old in (None, "") or not str(old).strip():
                    continue
                new = matcher(old)
                if new is None:
                    cell.fill = PatternFill("solid", fgColor="F4B6B6")
                    log.append([ws.title, cell.coordinate, str(old), "", "NOT VALID - correct by hand"])
                    continue
                if key(new) != key(old):          # a real change, not just capital letters
                    cell.fill = PatternFill("solid", fgColor="E2EFDA")
                    log.append([ws.title, cell.coordinate, str(old), new, "Corrected"])
                cell.value = new


def write_check(wb, log):
    if log:
        sheet = wb.create_sheet("Check")
        sheet.append(["Sheet", "Cell", "Old value", "New value", "Status"])
        for row in log:
            sheet.append(row)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for letter, width in zip("ABCDE", (12, 8, 24, 18, 30)):
            sheet.column_dimensions[letter].width = width


def fix(source, target):
    wb = openpyxl.load_workbook(source)
    if "Check" in wb.sheetnames:          # from an earlier run
        del wb["Check"]
    log = []
    fix_columns(wb, log)
    for ws in wb.worksheets:
        if not ws._images or ws.title == "Check":
            continue
        head = {str(c.value).strip().lower(): c.column for c in ws[1] if c.value}
        item_col, img_col = head["item"], head["image"]
        item_rows = [r for r in range(2, ws.max_row + 1) if ws.cell(r, item_col).value]
        if not item_rows:
            raise KeyError("Item")
        # Excel can store one width for a block of columns; split it so only Image changes
        for key, dim in list(ws.column_dimensions.items()):
            if dim.min and dim.max and dim.max > dim.min:
                lo, hi, width = dim.min, dim.max, dim.width
                del ws.column_dimensions[key]
                for i in range(lo, hi + 1):
                    letter = get_column_letter(i)
                    ws.column_dimensions[letter].width = width
        ws.column_dimensions[get_column_letter(img_col)].width = COL_WIDTH
        used = set()
        for img in ws._images:
            top = img.anchor._from.row + 1                     # anchor rows count from 0
            row = max((r for r in item_rows if r <= top), default=item_rows[0])
            if row in used:
                raise ValueError(f"Two pictures belong to row {row}; check the file")
            used.add(row)
            scale = min((COL_WIDTH * 7 + 5 - 2 * MARGIN) / img.width,
                        (ROW_PT * 4 / 3 - 2 * MARGIN) / img.height)
            w, h = int(img.width * scale), int(img.height * scale)
            start = AnchorMarker(img_col - 1, pixels_to_EMU(MARGIN), row - 1, pixels_to_EMU(MARGIN))
            end = AnchorMarker(img_col - 1, pixels_to_EMU(MARGIN + w), row - 1, pixels_to_EMU(MARGIN + h))
            # twoCell = picture moves and resizes with its row (sort, filter, hide)
            img.anchor = TwoCellAnchor(editAs="twoCell", _from=start, to=end)
            ws.row_dimensions[row].height = ROW_PT
            for c in ws[row]:
                a = c.alignment
                c.alignment = Alignment(horizontal=a.horizontal, vertical="center", wrap_text=a.wrap_text)
    fix_spelling(wb, log)
    write_check(wb, log)
    wb.save(target)


@frappe.whitelist()
def get_corrected_file(file_url):
    src = frappe.get_doc("File", {"file_url": file_url})
    src.check_permission("read")

    output = BytesIO()
    try:
        fix(BytesIO(src.get_content()), output)
    except KeyError:
        frappe.throw("Row 1 must have the headings Item and Image")

    frappe.local.response.filename = "Corrected - " + src.file_name
    frappe.local.response.filecontent = output.getvalue()
    frappe.local.response.type = "binary"
