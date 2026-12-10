import frappe
import os
import re
import time
import socket

import pyodbc
from frappe.utils import flt, nowdate, cint, cstr

ITEM_QRY = "SET NOCOUNT ON; SELECT ItemMstID, ItemName FROM dbo.ItemMst WHERE ItemMstID > 0"

DIAMONDSTYLE_QRY = "SET NOCOUNT ON; SELECT DiamondStyleMstID, StyleName, EffectToTradOtChrg FROM dbo.DiamondStyleMst WHERE DiamondStyleMstID > 0"

METAL_RATE_QRY = """
SET NOCOUNT ON;
SELECT r.ItemTradMstID, r.PurRate, r.SalesRate
FROM (
    SELECT ItemTradMstID, PurRate, SalesRate,
           ROW_NUMBER() OVER (PARTITION BY ItemTradMstID
                              ORDER BY TDate DESC, TodayRateMstID DESC) AS rn
    FROM dbo.TodayRateMst
    WHERE TDate <= CAST(GETDATE() AS date)
      AND ItemTradMstID IN (1003, 1002, 1006, 1008, 1009, 5001, 1001, 4001, 4003, 4004, 4005, 6005)
) r
WHERE r.rn = 1
"""

PRINTER_PORT = 9100   # raw ESC/POS port
PRINTER_COLS = 42     # use 48 if your printer fits more per line

_ESC_INIT = b"\x1b@"
_ESC_BOLD_ON = b"\x1bE\x01"
_ESC_BOLD_OFF = b"\x1bE\x00"
_ESC_CENTER = b"\x1ba\x01"
_ESC_LEFT = b"\x1ba\x00"
_ESC_DBL_ON = b"\x1d!\x11"
_ESC_DBL_OFF = b"\x1d!\x00"
_ESC_CUT = b"\n\n\n\x1dV\x42\x00"

def _estimate_bytes(data, copy_no=1):
    W = PRINTER_COLS

    def txt(v):
        return cstr(v if v is not None else "").strip()

    def n2(v):
        return "{:.2f}".format(flt(v))

    def n3(v):
        return "{:.3f}".format(flt(v))

    def lr(left, right):
        left, right = txt(left), txt(right)
        gap = W - len(left) - len(right)
        if gap < 1:
            left = left[: max(W - len(right) - 1, 0)]
            gap = 1
        return left + " " * gap + right + "\n"

    def three(a, b, c):
        a, b, c = txt(a), txt(b), txt(c)
        w1 = W // 3
        w3 = W // 3
        w2 = W - w1 - w3
        return a[:w1].ljust(w1) + b[:w2].center(w2) + c[:w3].rjust(w3) + "\n"

    rule = "-" * W + "\n"
    out = bytearray(_ESC_INIT)

    def put(s):
        out.extend(s.encode("cp437", errors="replace"))

    out += _ESC_CENTER + _ESC_BOLD_ON + _ESC_DBL_ON
    put("Estimate\n")
    out += _ESC_DBL_OFF + _ESC_BOLD_OFF + _ESC_LEFT
    put("\n")

    out += _ESC_BOLD_ON
    put(lr("CHALLAN NO. " + (txt(data.get("challan_no")) or "-"), "COPY" + str(copy_no)))
    out += _ESC_BOLD_OFF
    put(lr("Name " + (txt(data.get("customer_name")) or "GENERAL CUSTOMER"),
           "Code " + (txt(data.get("code")) or "820")))
    put(lr("Dt " + frappe.utils.formatdate(nowdate(), "dd-mm-yyyy"),
           "Rate " + n2(data.get("MetalRate"))))
    put(rule)

    label = txt(data.get("DLabelNo")) or txt(data.get("LabelNo")).replace(" ", "") or "-"
    put(three(label, "G.Weight", n3(data.get("GrossWt")) + "gms"))
    put(three("N.Weight " + n3(data.get("NetWt")) + "gms", txt(data.get("Pcs")), n2(data.get("MetalAmt"))))
    put(three("L.C.", txt(data.get("LabourPer")) + " %", n2(data.get("LabourAmount"))))
    put("\n")

    put(lr("Discount", n2(data.get("discount"))))
    put(rule)
    put(lr("Amount", n2(data.get("NetAmt"))))
    put(rule)
    put(lr("Approx GST", n2(data.get("Gst"))))
    put(rule)

    out += _ESC_BOLD_ON
    put(lr("TOTAL", n2(data.get("Total"))))
    out += _ESC_BOLD_OFF
    put(rule)
    out += _ESC_BOLD_ON
    put(lr("Split Wt.", "Split Pcs."))
    out += _ESC_BOLD_OFF
    put("." * W + "\n")

    out += _ESC_CUT
    return bytes(out)
def connect():
    value = os.getenv("sjodbc")
    if not value:
        frappe.throw("Environment variable 'sjodbc' is not set")
    conn = pyodbc.connect(value, autocommit=True)
    conn.set_attr(pyodbc.SQL_ATTR_TXN_ISOLATION, pyodbc.SQL_TXN_READ_UNCOMMITTED)
    return conn

def fetch_map(cursor, qry):
    """Run a 2-column query (id, name) and return {id: name}."""
    cursor.execute(qry)
    return {r[0]: clean(r[1]) for r in cursor.fetchall()}

def clean(value):
    if isinstance(value, str):
        return value.strip()
    return value

@frappe.whitelist()
def search_items(search_text):

    if not search_text or len(search_text) < 1:
        return []

    qry= f"""
        select LabelNo FROM dbo.LabelBalance lb WHERE  REPLACE(lb.LabelNo, ' ', '') like '{search_text}%'
    """
    con = connect()
    cursor = con.cursor()
    cursor.execute(qry)
    label_rows = cursor.fetchall()
    return [
        {
            "label_no": row[0],
            "display_label": row[0].replace(" ", "") if row[0] else ""
        }
        for row in label_rows
    ]


@frappe.whitelist()
def get_label_details(label_no):

    if not label_no:
        return []


    qry = """
        select Top(1) *  from dbo.LabelTransaction lb  where lb.LabelNo =?  order by VouDate desc,  VouTranID desc
    """

    con = connect()
    cursor = con.cursor()
    
    items = fetch_map(cursor, ITEM_QRY)

    cursor.execute(DIAMONDSTYLE_QRY)
    diamond_style_rows = cursor.fetchall()
    diamond_style = {r[0]: clean(r[1]) for r in diamond_style_rows}

    cursor.execute(METAL_RATE_QRY)
    metal_rate = {}
    silver_sale_rate = {}
    for row in cursor.fetchall():
        metal_rate[row[0]] = row[1]/10


    cursor.execute(qry, (label_no,))

    columns = [column[0] for column in cursor.description]

    rows = cursor.fetchall()

    result = []

    for row in rows:
        data = dict(zip(columns, row))
        data["DLabelNo"]=data.get("LabelNo").replace(" ", "")
        data["Item"] = items.get(data.get("ItemMstID"))
        if data.get("ItemTradMstId")==6005:
            data["MetalRate"]="";
            data["MetalAmt"]=data.get("MRP")
        else:    
            data["MetalRate"]= metal_rate[data.get('ItemTradMstId')]
            data["MetalAmt"]= data["MetalRate"] * data.get("NetWt")
        if data.get("LabourOn").strip() == "BN":
            data["LabourRate"]= round(data.get("LabourPer") * data["MetalRate"] /100)
            data["LabourAmount"]=float(data["LabourRate"]) * float(data.get("NetWt"))


        qryl = """ select * from dbo.LabelTransactionStudded lts where lts.LabelTransID=?  and IsBase='N' """
        cursor.execute(qryl, (data.get("LabelTransID"),))
        columnsl = [column[0] for column in cursor.description]
        rowsl = cursor.fetchall()
        details=[]

        other_detail = 0
        for rowl in rowsl:
            data_l = dict(zip(columnsl, rowl))
            data_l["Style"] = diamond_style.get(data_l.get("StyleID"))
            details.append(data_l)
            if data_l.get("StyleID")== 20 or data_l.get("StyleID")== 29:
                omr= metal_rate[data_l.get('TradID')]
                oth= (float(omr) * float(data_l.get("NetWt")))
                other_detail += oth
                data_l["SalesRate"]=omr
                data_l["SalesAmount"]= oth

        data["details"]= details

        data["NetAmt"]=float(data["MetalAmt"])+float(data.get("DiamondAmt"))+float(data.get("StoneAmt"))+float(data.get("OtherCharge"))+float(data.get("LabourAmount"))+ float(other_detail)
        data["Igst"]=round(data.get("NetAmt")*0.015);
        data["Cgst"]=round(data.get("NetAmt")*0.015);
        data["Gst"]= data["Igst"]+data["Cgst"]
        data["Total"]=data.get("NetAmt")+data.get("Gst")

        result.append(data)
    
    cursor.close()
    con.close()
    
    return result

def _printer_host_port(raw):
    """Clean whatever is stored in the printer's ip field into (host, port)."""
    s = str(raw or "").strip()
    s = re.sub(r"^[a-zA-Z]+://", "", s)        # drop tcp:// http:// etc
    s = s.split("/")[0].strip()                # drop any path
    host, port = s, PRINTER_PORT
    m = re.match(r"^\[(.+)\](?::(\d+))?$", s)  # [ipv6]:port
    if m:
        host, port = m.group(1), int(m.group(2) or PRINTER_PORT)
    elif s.count(":") == 1:                    # host:port
        h, p = s.split(":")
        host, port = h.strip(), (int(p) if p.strip().isdigit() else PRINTER_PORT)
    return host.strip(), port


@frappe.whitelist(methods=["POST"])
def print_estimate(label_no, printer, copies=1):
    copies = min(max(cint(copies), 1), 5)

    # Prices are read again on the server, not taken from the browser
    data = get_label_details(label_no)
    if isinstance(data, (list, tuple)):
        data = data[0] if data else None
    if not data:
        frappe.throw("No details found for label {0}".format(frappe.utils.escape_html(cstr(label_no))))

    # Same printer list as Client Visit, so only configured printers can be used
    result = frappe.get_attr("pms.client_visit.get_printers")(name="") or {}
    selected = next((p for p in result.get("printers", []) if p.get("name") == printer), None)
    if not selected or not cstr(selected.get("ip")).strip():
        frappe.throw("This printer is not set up with an IP address.")

    host, port = _printer_host_port(selected.get("ip"))
    payload = b"".join(_estimate_bytes(data, i + 1) for i in range(copies))
    try:
        with socket.create_connection((host, port), timeout=5) as conn:
            conn.sendall(payload)
    except OSError as e:
        frappe.log_error(
            title="Estimate printing failed",
            message="printer={0!r} raw_ip={1!r} -> {2}:{3} error={4!r}".format(
                printer, selected.get("ip"), host, port, e),
        )
        frappe.throw("Printer is not reachable at {0}:{1} ({2}).".format(
            frappe.utils.escape_html(host), port, frappe.utils.escape_html(str(e))))

    return {"printed": copies}

@frappe.whitelist(methods=["POST"])
def print_estimate123(label_no, printer, copies=1):
    copies = min(max(cint(copies), 1), 5)

    # Prices are read again on the server, not taken from the browser
    data = get_label_details(label_no)
    if isinstance(data, (list, tuple)):
        data = data[0] if data else None
    if not data:
        frappe.throw("No details found for label {0}".format(frappe.utils.escape_html(cstr(label_no))))

    # Same printer list as Client Visit, so only configured printers can be used
    result = frappe.get_attr("pms.client_visit.get_printers")(name="") or {}
    selected = next((p for p in result.get("printers", []) if p.get("name") == printer), None)
    if not selected or not selected.get("ip"):
        frappe.throw("This printer is not set up with an IP address.")

    payload = b"".join(_estimate_bytes(data, i + 1) for i in range(copies))
    try:
        with socket.create_connection((selected["ip"], PRINTER_PORT), timeout=5) as conn:
            conn.sendall(payload)
    except OSError:
        frappe.log_error(title="Estimate printing failed")
        frappe.throw("Printer is not reachable.")

    return {"printed": copies}

    


