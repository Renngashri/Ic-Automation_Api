from html import escape
from pathlib import Path

from openpyxl import load_workbook


ROOT = Path(__file__).resolve().parent


def excel_preview(source_name, output_name):
    source = ROOT / source_name
    workbook = load_workbook(source, data_only=True)

    sections = []
    for sheet in workbook.worksheets:
        sections.append(f"<section><h2>{escape(sheet.title)}</h2>")
        sections.append('<div class="table-wrap"><table>')
        header_row = next(sheet.iter_rows(values_only=True), ())
        status_columns = {
            index for index, header in enumerate(header_row)
            if any(word in str(header).lower() for word in ("status", "result", "overall"))
        }

        for row_number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
            tag = "th" if row_number == 1 else "td"
            sections.append("<tr>")
            for index, value in enumerate(row):
                text = "" if value is None else escape(str(value))
                css = ""
                if row_number > 1 and index in status_columns:
                    normalized = str(value).strip().upper()
                    if normalized in {"PASS", "200", "HTTP 200"}:
                        css = ' class="pass"'
                    elif normalized == "FAIL" or (normalized.isdigit() and normalized != "200"):
                        css = ' class="fail"'
                sections.append(f"<{tag}{css}>{text}</{tag}>")
            sections.append("</tr>")
        sections.append("</table></div></section>")

    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(source_name)}</title>
<style>
body{{margin:0;background:#f4f7fb;font-family:Arial,sans-serif;color:#1f2937}}header{{background:#fff;border-bottom:1px solid #dbe3ef;padding:18px 32px}}header a{{color:#2563eb;text-decoration:none;font-weight:bold}}
main{{max-width:1600px;margin:auto;padding:24px}}section{{background:#fff;border:1px solid #dbe3ef;border-radius:8px;margin-bottom:24px;padding:18px}}h1{{font-size:24px;margin:0}}h2{{font-size:18px}}.table-wrap{{overflow:auto;max-height:760px}}table{{border-collapse:collapse;width:max-content;min-width:100%;font-size:13px}}th,td{{border:1px solid #d8dee4;padding:8px 10px;text-align:left;white-space:nowrap}}tr:first-child th{{background:#4472c4;color:#fff;position:sticky;top:0;z-index:2}}
tr:nth-child(even) td{{background:#f8fafc}}td.pass{{background:#dcfce7!important;color:#166534;font-weight:bold}}td.fail{{background:#fee2e2!important;color:#991b1b;font-weight:bold}}
</style></head><body><header><a href="swagger_api_report.html">← Back to API Report</a></header><main><h1>{escape(source_name)}</h1>{''.join(sections)}</main></body></html>"""

    (ROOT / output_name).write_text(html, encoding="utf-8")


def id_preview(source_name, output_name):
    source = ROOT / source_name
    if not source.exists():
        return

    workbook = load_workbook(source, data_only=True)
    sheet = workbook.active
    rows = list(sheet.iter_rows(values_only=True))
    matching_rows = [rows[0]] + [
        row for row in rows[1:]
        if any("Location ID" in str(value) for value in row if value is not None)
    ]

    table_rows = []

    if output_name == "sending_preference_id_preview.html":
        headers = ["Run Time", "Location ID", "POST Status", "GET Status", "POST Response", "GET Response", "Overall Result"]
        table_rows.append("<tr>" + "".join(f"<th>{escape(value)}</th>" for value in headers) + "</tr>")
        for row in matching_rows[1:]:
            location_text = str(row[0]).replace("Location ID ", "")
            table_rows.append("<tr>" + "".join(
                status_cell(value) if index in {2, 3, 6} else text_cell(value)
                for index, value in enumerate((row[4], location_text, row[6], row[7], row[8], row[9], row[10]))
            ) + "</tr>")
    elif output_name == "account_id_preview.html":
        headers = ["Run Time", "Location ID", "GET Status", "Address PUT Status", "Password PUT Status", "GET Response", "Address PUT Response", "Password PUT Response", "Overall Result"]
        table_rows.append("<tr>" + "".join(f"<th>{escape(value)}</th>" for value in headers) + "</tr>")
        for row in matching_rows[1:]:
            location_text = str(row[1]).replace("Location ID: ", "")
            table_rows.append("<tr>" + "".join(
                status_cell(value) if index in {2, 3, 4, 8} else text_cell(value)
                for index, value in enumerate((row[0], location_text, row[5], row[6], row[7], row[8], row[9], row[10], row[11]))
            ) + "</tr>")
    elif output_name == "peer_review_id_preview.html":
        headers = ["Run Time", "Location ID", "HTTP Status", "Response Message", "Result"]
        table_rows.append("<tr>" + "".join(f"<th>{escape(value)}</th>" for value in headers) + "</tr>")
        for row in matching_rows[1:]:
            location_text = str(row[9]).strip()
            table_rows.append("<tr>" + "".join(
                status_cell(value) if index in {2, 4} else text_cell(value)
                for index, value in enumerate((row[0], location_text, row[6], "-", row[14]))
            ) + "</tr>")
    elif output_name == "critical_finding_id_preview.html":
        headers = ["Run Time", "Location ID", "HTTP Status", "Response Message", "Result"]
        table_rows.append("<tr>" + "".join(f"<th>{escape(value)}</th>" for value in headers) + "</tr>")
        for row in matching_rows[1:]:
            location_text = str(row[1]).replace("Location ID validation: ", "")
            table_rows.append("<tr>" + "".join(
                status_cell(value) if index in {2, 4} else text_cell(value)
                for index, value in enumerate((row[0], location_text, row[8], row[9], row[10]))
            ) + "</tr>")
    else:
        for row_number, row in enumerate(matching_rows, start=1):
            tag = "th" if row_number == 1 else "td"
            table_rows.append("<tr>")
            for value in row:
                text = "" if value is None else escape(str(value))
                table_rows.append(f"<{tag}>{text}</{tag}>")
            table_rows.append("</tr>")

    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(output_name)}</title>
<style>body{{margin:0;background:#f4f7fb;font-family:Arial,sans-serif;color:#1f2937}}main{{max-width:1600px;margin:auto;padding:24px}}section{{background:#fff;border:1px solid #dbe3ef;border-radius:8px;padding:18px}}h1{{font-size:24px}}h2{{font-size:18px}}.table-wrap{{overflow:auto;max-height:760px}}table{{border-collapse:collapse;width:max-content;min-width:100%;font-size:13px}}th,td{{border:1px solid #d8dee4;padding:8px 10px;text-align:left;white-space:nowrap}}tr:first-child th{{background:#4472c4;color:#fff;position:sticky;top:0;z-index:2}}tr:nth-child(even) td{{background:#f8fafc}}td.pass{{background:#dcfce7!important;color:#166534;font-weight:bold}}td.fail{{background:#fee2e2!important;color:#991b1b;font-weight:bold}}</style>
</head><body><main><h1>ID Validation Results</h1><section><h2>{escape(sheet.title)}</h2><div class="table-wrap"><table>{''.join(table_rows)}</table></div></section></main></body></html>"""

    (ROOT / output_name).write_text(html, encoding="utf-8")


def status_class(value):
        text = str(value).strip().upper()
        if text == "PASS" or text == "FAIL":
            return text.lower()
        try:
            return "pass" if int(text) == 200 else "fail"
        except (TypeError, ValueError):
            return "fail" if text not in {"", "-", "NOT SENT", "NONE"} else "fail"


def status_cell(value):
        text = "" if value is None else escape(str(value))
        css = status_class(value)
        return f'<td class="{css}">{text}</td>'


def text_cell(value):
        text = "" if value is None else escape(str(value))
        return f"<td>{text}</td>"


for source, output in (
    ("critical_finding_validation.xlsx", "critical_finding_preview.html"),
    ("sending_preference_validation.xlsx", "sending_preference_preview.html"),
    ("peer_review_validation.xlsx", "peer_review_preview.html"),
    ("account_address_validation.xlsx", "account_address_preview.html"),
    ("account_password_validation.xlsx", "account_password_preview.html"),
):
    if (ROOT / source).exists():
        excel_preview(source, output)

for source, output in (
    ("location_id_validation.xlsx", "location_id_preview.html"),
    ("email_id_validation.xlsx", "email_id_preview.html"),
    ("phone_id_validation.xlsx", "phone_id_preview.html"),
    ("user_id_validation.xlsx", "user_id_preview.html"),
    ("critical_finding_id_validation.xlsx", "critical_finding_id_preview.html"),
):
    id_preview(source, output)

id_preview("sending_preference_validation.xlsx", "sending_preference_id_preview.html")
id_preview("account_address_validation.xlsx", "account_id_preview.html")
id_preview("peer_review_validation.xlsx", "peer_review_id_preview.html")
id_preview("critical_finding_validation.xlsx", "critical_finding_id_preview.html")
