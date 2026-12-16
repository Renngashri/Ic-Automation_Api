"""Shared report destinations and the standalone ORM/ORU report tabs."""
import os
import shutil
from html import escape
from pathlib import Path
from uuid import uuid4


SUITE_FOLDERS = {
    'IC_modules_API_tests': 'ic_modules_API_results',
    'ORM_ORU_test': 'ORM_oru_results',
    'Analytics_test': 'Analytics_result',
}
WORKFLOW_TABS = (('case', 'Case Create'), ('orm', 'ORM'), ('oru', 'ORU'))


def atomic_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            os.chmod(temporary, 0o600)
            stream.write(text)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _merge_directory(source, destination):
    """Move legacy outputs without discarding files when names collide."""
    if not source.is_dir():
        return
    destination.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        target = destination / item.name
        if item.is_dir() and target.is_dir():
            _merge_directory(item, target)
        else:
            if target.exists():
                target = destination / (item.stem + '_legacy_' + uuid4().hex + item.suffix)
            shutil.move(str(item), str(target))
    source.rmdir()


def prepare_layout(root):
    root = Path(root)
    for folder in SUITE_FOLDERS.values():
        (root / folder).mkdir(parents=True, exist_ok=True)
    for old, new in SUITE_FOLDERS.items():
        _merge_directory(root / old, root / new)
    _merge_directory(root / 'ORM_ORU', root / SUITE_FOLDERS['ORM_ORU_test'])
    # Developer checks are separate from the three product result folders.
    _merge_directory(root / 'checks', root.parent / '.report-checks')
    _merge_directory(root / 'artifacts', root / SUITE_FOLDERS['IC_modules_API_tests'] / 'artifacts')
    organize_workflow_history(root / SUITE_FOLDERS['ORM_ORU_test'])


def organize_workflow_history(folder):
    """Keep the report entrypoint visible and retain supporting files in history."""
    folder = Path(folder)
    history = folder / 'history'
    history.mkdir(parents=True, exist_ok=True)
    for item in folder.iterdir():
        if item.name in ('logs', 'artifacts') and item.is_dir():
            _merge_directory(item, history / item.name)
        elif item.is_file() and item.name != 'report.html' and item.suffix in ('.html', '.xlsx'):
            target = history / item.name
            if target.exists():
                target = history / (item.stem + '_legacy_' + uuid4().hex + item.suffix)
            shutil.move(str(item), str(target))


def write_workflow_report(folder, entrypoint=None, html=None, *, reports=None):
    """Embed the latest result of each stage into one portable HTML report."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    history = folder / 'history'
    history.mkdir(parents=True, exist_ok=True)
    if entrypoint is not None:
        if entrypoint not in dict(WORKFLOW_TABS):
            raise ValueError('Unknown workflow: ' + str(entrypoint))
        atomic_text(history / (entrypoint + '_latest.html'), html)
    for stage, content in (reports or {}).items():
        if stage not in dict(WORKFLOW_TABS):
            raise ValueError('Unknown workflow stage: ' + str(stage))
        atomic_text(history / (stage + '_latest.html'), content)
    buttons, panels = [], []
    for index, (key, label) in enumerate(WORKFLOW_TABS):
        latest = history / (key + '_latest.html')
        if not latest.exists():
            candidates = list(history.glob(key + '_execution_results_*.html')) + list(folder.glob(key + '_execution_results_*.html'))
            if candidates:
                newest = max(candidates, key=lambda path: path.stat().st_mtime_ns)
                atomic_text(latest, newest.read_text(encoding='utf-8'))
        content = latest.read_text(encoding='utf-8') if latest.exists() else (
            '<!doctype html><html><meta charset="utf-8"><body style="font:16px system-ui;padding:32px">'
            '<h2>' + label + '</h2><p>No execution results yet. Run this workflow to see its report.</p></body></html>')
        buttons.append('<button role="tab" id="tab-{key}" aria-controls="panel-{key}" '
                       'aria-selected="{selected}" tabindex="{tabindex}" onclick="selectTab(\'{key}\')">{label}</button>'.format(
                           key=key, selected=str(index == 0).lower(), tabindex=0 if index == 0 else -1, label=label))
        panels.append('<section role="tabpanel" id="panel-{key}" aria-labelledby="tab-{key}" {hidden}>'
                      '<iframe title="{label} report" sandbox="allow-scripts allow-downloads" srcdoc="{content}"></iframe></section>'.format(
                          key=key, label=label, hidden='hidden' if index else '', content=escape(content, quote=True)))
    report = '''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>ORM / ORU Results</title>
<style>body{margin:0;font:15px system-ui;color:#263748;background:#f6f8fb}header{padding:20px 28px;background:#17212b;color:white}h1{font-size:23px;margin:0}nav{display:flex;gap:8px;padding:16px 24px;border-bottom:1px solid #ccd7e5}button{font:inherit;padding:12px 28px;border:1px solid #becddd;border-radius:6px;background:white;cursor:pointer}button[aria-selected=true]{background:#e4f0ff;color:#0758b4;border-bottom:3px solid #2679dc}button:focus-visible{outline:3px solid #2679dc}iframe{display:block;width:100%;height:calc(100vh - 150px);border:0;background:white}[hidden]{display:none}</style>
<header><h1>ORM / ORU Execution Results</h1></header><nav role="tablist" aria-label="Workflow reports">@@BUTTONS@@</nav>@@PANELS@@
<script>
function selectTab(key){document.querySelectorAll('[role=tab]').forEach(tab=>{const active=tab.id==='tab-'+key;tab.setAttribute('aria-selected',String(active));tab.tabIndex=active?0:-1;document.getElementById(tab.getAttribute('aria-controls')).hidden=!active});}
document.querySelector('[role=tablist]').addEventListener('keydown',event=>{const tabs=[...document.querySelectorAll('[role=tab]')];const current=tabs.indexOf(document.activeElement);let next;if(event.key==='ArrowRight')next=(current+1)%tabs.length;else if(event.key==='ArrowLeft')next=(current+tabs.length-1)%tabs.length;else if(event.key==='Home')next=0;else if(event.key==='End')next=tabs.length-1;else return;event.preventDefault();tabs[next].click();tabs[next].focus()});
</script></html>'''.replace('@@BUTTONS@@', ''.join(buttons)).replace('@@PANELS@@', ''.join(panels))
    atomic_text(folder / 'report.html', report)
    return folder / 'report.html'
