import json
import re
from html import escape
from pathlib import Path


STYLE = """
* { box-sizing: border-box; }
body { margin: 0; background: #f7f8fa; color: #233044; font: 14px Arial, sans-serif; }
header { height: 66px; padding: 0 max(calc((100% - 1600px) / 2), 24px); display:flex; align-items:center; gap:12px; background:#1b1b1b; color:#fff; }
.logo { display:grid; place-items:center; width:32px; height:32px; border-radius:6px; background:#80c900; color:#132000; font-weight:bold; }
main { width:calc(100% - 64px); max-width:1600px; margin:30px auto; padding:0 10px 40px; }
.eyebrow { color:#718198; font-size:11px; font-weight:bold; letter-spacing:1px; }
h1 { margin:8px 0; font-size:27px; }
.intro, .muted { color:#718198; }
.stats { display:grid; grid-template-columns:repeat(5,1fr); gap:10px; margin:24px 0 16px; }
.stat { min-height:88px; padding:14px; border:1px solid #dce2e9; border-top:3px solid #516579; border-radius:5px; background:#fff; }
.stat.pass { border-top-color:#35c58b; } .stat.fail { border-top-color:#ef4444; } .stat.error { border-top-color:#f59e0b; } .stat.skip { border-top-color:#d49b20; }
.stat strong { display:block; margin-top:8px; font-size:24px; }
.toolbar { display:flex; gap:10px; margin:18px 0 8px; }
input, select, button { min-height:38px; padding:8px 11px; border:1px solid #cbd4df; border-radius:4px; background:#fff; color:#243246; }
input { flex:1; } button { cursor:pointer; } button:hover { background:#edf4fc; }
.summary { margin:8px 0 20px; color:#718198; font-size:12px; }
.section-heading { margin:24px 0 8px; padding-bottom:8px; border-bottom:2px solid #dce2e9; font-size:18px; }
.section-heading:first-child { margin-top:8px; }
.section-count { color:#718198; font-size:12px; font-weight:normal; }
.test { margin:9px 0; border:1px solid #b9e8d1; border-radius:5px; background:#e9f7f0; overflow:hidden; }
.test.failed { border-color:#f5b5b5; background:#fff0f0; } .test.error { border-color:#f6d28b; background:#fff8e9; } .test.skipped { border-color:#e8d391; background:#fffbed; }
.test summary { display:flex; align-items:center; gap:12px; min-height:52px; padding:10px; cursor:pointer; list-style:none; }
.test summary::-webkit-details-marker { display:none; }
.badge { min-width:68px; padding:6px 8px; border-radius:3px; background:#178a58; color:white; text-align:center; font-size:11px; font-weight:bold; }
.failed .badge { background:#d33737; } .error .badge { background:#b77912; } .skipped .badge { background:#9a761b; }
.case-id { font: bold 12px monospace; color:#42546b; }
.test-title { flex:1; font-weight:bold; } .duration { color:#718198; font-size:12px; }
.details { padding:16px; border-top:1px solid #d8e2e8; background:#fff; }
.details h3 { margin:12px 0 8px; font-size:14px; }
table { width:100%; min-width:1050px; table-layout:fixed; border-collapse:collapse; margin:8px 0 16px; }
th, td { padding:11px; border:1px solid #dce2e9; text-align:left; vertical-align:top; overflow-wrap:anywhere; }
th { background:#f0f3f7; } pre { margin:0; white-space:pre-wrap; overflow-wrap:anywhere; font:12px/1.5 monospace; }
.table-wrap { width:100%; overflow-x:auto; }
.api-column { width:23%; } .status-column { width:9%; } .inputs-column { width:28%; } .message-column { width:40%; }
table th:nth-child(1), table td:nth-child(1) { width:23%; }
table th:nth-child(2), table td:nth-child(2) { width:28%; }
table th:nth-child(3), table td:nth-child(3) { width:9%; }
table th:nth-child(4), table td:nth-child(4) { width:40%; }
table.with-body th:nth-child(1), table.with-body td:nth-child(1) { width:18%; }
table.with-body th:nth-child(2), table.with-body td:nth-child(2) { width:20%; }
table.with-body th:nth-child(3), table.with-body td:nth-child(3) { width:9%; }
table.with-body th:nth-child(4), table.with-body td:nth-child(4) { width:30%; }
table.with-body .body-column { width:23%; }
.message { min-width:0; } .status-code { font-weight:bold; }
.comparison-checks { margin: 12px 0 16px; padding: 12px; border: 1px solid #dce2e9; border-radius: 4px; background: #f7f9fc; }
.comparison-checks h3 { margin: 0 0 8px; }
.comparison-checks ul { margin: 0; padding-left: 20px; }
.comparison-checks li { margin: 5px 0; }
.failure { padding:10px; border-left:3px solid #d33737; background:#fff5f5; color:#a51d1d; white-space:pre-wrap; }
@media (max-width:720px) { main { width:calc(100% - 24px); margin-top:20px; } .stats { grid-template-columns:repeat(2,1fr); } .toolbar { flex-wrap:wrap; } .test summary { flex-wrap:wrap; } }
"""


def _cell(value):
    return escape(str(value if value is not None else ""))


def _status(result):
    return {
        "passed": ("PASSED", "pass"),
        "failed": ("FAILED", "failed"),
        "error": ("ERROR", "error"),
        "skipped": ("SKIPPED", "skipped"),
    }.get(result, (result.upper(), "error"))


def _case_id(test):
    match = re.search(r"(?:CRI|DNR|DOC)_\d+", test["name"])
    return match.group(0) if match else "TEST"


def _section(test):
    return str(test.get("section") or "Unassigned")


def _api_rows(activity, show_body=False):
    rows = []
    shared_comparison = len(activity) == 2 and any(
        call.get("comparison_checks") for call in activity
    )

    def response_content(call):
        message = _cell(call.get("response_message")).replace("\n", "<br>")
        body = call.get("response_body")
        if body is not None:
            try:
                parsed_body = json.loads(body) if isinstance(body, str) else body
            except (TypeError, ValueError):
                parsed_body = None

            if call.get("response_fields_only") and parsed_body is not None:
                return (
                    "<pre>"
                    f"{_cell(json.dumps(parsed_body, indent=2, ensure_ascii=False))}"
                    "</pre>"
                )

            nested_content = parsed_body.get("content") if isinstance(parsed_body, dict) else None
            business_message = (
                parsed_body.get("message") if isinstance(parsed_body, dict) else None
            ) or (nested_content.get("message") if isinstance(nested_content, dict) else None)
            if isinstance(parsed_body, dict) and business_message is not None and "response" in parsed_body:
                # For update APIs, show the concise business response requested in
                # the report while omitting unrelated envelope fields.
                concise_body = {
                    "message": business_message,
                    "response": parsed_body["response"],
                }
                message = (
                    "<pre>"
                    f"{_cell(json.dumps(concise_body, indent=2, ensure_ascii=False))}"
                    "</pre>"
                )
            else:
                message += (
                    '<div class="response-body"><strong>Response body</strong>'
                    f'<pre>{_cell(body)}</pre></div>'
                )
        return message

    for index, call in enumerate(activity):
        inputs = call.get("inputs", {})
        message = response_content(call)
        if shared_comparison and index == 0:
            other_message = response_content(activity[1])
            if other_message != message:
                message = (
                    f"<strong>PHP:</strong> {message}<br><br>"
                    f"<strong>C#:</strong> {other_message}"
                )
            message_cell = f'<td class="message" rowspan="2">{message}{_comparison_checks(activity)}</td>'
        elif shared_comparison:
            message_cell = ""
        else:
            message_cell = f'<td class="message">{message}</td>'
        rows.append(
            "<tr>"
            f"<td>{_cell(call.get('operation'))}<br><code>{_cell(call.get('method'))} "
            f"{_cell(call.get('url'))}</code></td>"
            f"<td><pre>{_cell(json.dumps(inputs, indent=2, ensure_ascii=False) if inputs is not None else '')}</pre></td>"
            f"<td class=\"status-code\">{_cell(call.get('http_status'))}</td>"
            f"{message_cell}"
            "</tr>"
        )
    if not rows:
        return '<tr><td colspan="4" class="muted">No API calls recorded.</td></tr>'
    return "".join(rows)


def _comparison_checks(activity):
    checks = next((call.get("comparison_checks") for call in activity
                   if call.get("comparison_checks")), None)
    if not checks:
        return ""
    items = []
    for line in checks.splitlines():
        if not line:
            continue
        if " — Response message: PHP: " in line and "; C#: " in line:
            label, messages = line.split(" PHP: ", 1)
            php, csharp = messages.split("; C#: ", 1)
            items.append(
                f"<li>{_cell(label)}<br>PHP: {_cell(php)}<br>C#: {_cell(csharp)}</li>"
            )
        else:
            items.append(f"<li>{_cell(line)}</li>")
    items = "".join(items)
    return f'<div class="comparison-checks"><h3>Comparison checks</h3><ul>{items}</ul></div>'


def render_report(results, report_name="Test"):
    totals = {
        state: sum(result["result"] == state for result in results)
        for state in ("passed", "failed", "error", "skipped")
    }
    grouped = {}
    for test in results:
        grouped.setdefault(_section(test), []).append(test)

    cards = []
    section_names = []
    for section, section_results in grouped.items():
        section_names.append(section)
        cards.append(
            f'<h2 class="section-heading" data-section-heading="{_cell(section)}">'
            f'{_cell(section)} '
            f'<span class="section-count">({len(section_results)} test cases)</span>'
            "</h2>"
        )
        for test in section_results:
            label, css_class = _status(test["result"])
            activity = test.get("api_activity", [])
            show_body = any("response_body" in call for call in activity)
            display_status = css_class
            filter_status = css_class
            cards.append(
                f'<details class="test {display_status}" data-status="{filter_status}" '
                f'data-section="{_cell(section)}" '
                f'data-search="{_cell(test["case_id"] + " " + test["name"] + " " + test["description"])}">'
                "<summary>"
                f'<span class="badge">{label}</span>'
                f'<span class="case-id">{_cell(test["case_id"])}</span>'
                f'<span class="test-title">{_cell(test["description"] or test["name"])}</span>'
                f'<span class="duration">{test["duration"] * 1000:.0f} ms</span>'
                "</summary>"
                '<div class="details">'
                f'<p class="muted">{_cell(test["name"])}</p>'
                "<h3>API calls, inputs and responses</h3>"
                f'<div class="table-wrap"><table><colgroup>'
                '<col class="api-column"><col class="inputs-column">'
                '<col class="status-column"><col class="message-column">'
                "</colgroup><thead><tr><th>API</th><th>Inputs</th><th>HTTP status</th>"
                f"<th>{'Response and verification' if report_name == 'Resolve_Issue' else 'Response message'}</th>"
                + f"</tr></thead><tbody>{_api_rows(activity, show_body)}</tbody></table></div>"
                + (_comparison_checks(activity) if len(activity) != 2 else "")
                + "</div></details>"
            )

    stats = [
        ("Total", len(results), "total"),
        ("Passed", totals["passed"], "pass"),
        ("Failed", totals["failed"], "fail"),
        ("Errors", totals["error"], "error"),
        ("Skipped", totals["skipped"], "skip"),
    ]
    stat_html = "".join(
        f'<div class="stat {css}">{name}<strong>{value}</strong></div>'
        for name, value, css in stats
    )
    section_options = "".join(
        f'<option value="{_cell(section)}">{_cell(section)}</option>'
        for section in section_names
    )
    report_title = f"{report_name} Test Report"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_cell(report_title)}</title><style>{STYLE}</style></head>
<body><header><span class="logo">DP</span><strong>DocPanel · Automation</strong>
<span style="margin-left:auto;font-size:12px">{_cell(report_name)} / UAT</span></header>
<main><div class="eyebrow">PYTEST API EXECUTION</div>
<h1>{_cell(report_title)}</h1>
<p class="intro">Expand a test case to review each API request, input, response message and result.</p>
<section class="stats" style="grid-template-columns:repeat(4,1fr)">{stat_html}</section>
<div class="toolbar"><input id="search" placeholder="Search test case, scenario, API, or response...">
<select id="status"><option value="">All results</option><option value="pass">Passed</option>
<option value="failed">Successfully Failed</option><option value="error">Errors</option>
<option value="skipped">Skipped</option></select>
<select id="section"><option value="">All sections</option>{section_options}</select>
<button onclick="setExpanded(true)">Expand all</button>
<button onclick="setExpanded(false)">Collapse all</button></div>
<div id="count" class="summary"></div>
<section id="tests">{"".join(cards)}</section>
</main><script>
const cards = [...document.querySelectorAll(".test")];
function filter() {{
  const query = document.getElementById("search").value.toLowerCase();
  const status = document.getElementById("status").value;
  const section = document.getElementById("section").value;
  let visible = 0;
  cards.forEach(card => {{
    const show = card.dataset.search.toLowerCase().includes(query)
      && (!status || card.dataset.status === status)
      && (!section || card.dataset.section === section);
    card.hidden = !show;
    if (show) visible++;
  }});
  document.querySelectorAll("[data-section-heading]").forEach(heading => {{
    heading.hidden = !cards.some(card =>
      !card.hidden && card.dataset.section === heading.dataset.sectionHeading);
  }});
  document.getElementById("count").textContent =
    `Showing ${{visible}} of ${{cards.length}} test cases`;
}}
function setExpanded(open) {{
  cards.filter(card => !card.hidden).forEach(card => card.open = open);
}}
document.getElementById("search").addEventListener("input", filter);
document.getElementById("status").addEventListener("change", filter);
document.getElementById("section").addEventListener("change", filter);
filter();
</script></body></html>"""


def write_report(results, report_path):
    path = Path(report_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(results, path.stem), encoding="utf-8")
    return path
