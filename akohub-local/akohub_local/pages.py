"""Server-rendered HTML pages (contract §7). Everything that comes from a record is escaped.

Layout mirrors hub.akoflow.com in spirit: top bar (Explore, search, System/Light/Dark), cards,
``/o/<org>/<workflow>`` URLs, monospace hashes with copy buttons. Inline CSS/JS only (no CDN);
scripts carry a per-response CSP nonce.
"""
from __future__ import annotations

import html
import json
import secrets
import urllib.parse

from . import __version__
from .store import with_values

# random per process: record content cannot contain it, so only our <script> tags get the nonce
NONCE_PLACEHOLDER = "__akohub_nonce_" + secrets.token_hex(16) + "__"
RUNS_PER_PAGE = 100
MAX_FILES_SHOWN = 1000
MAX_REFS = 500
NNBSP = "\u202f"  # narrow no-break space: "1 500"


# --------------------------------------------------------------------------- helpers
def e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def q(value) -> str:
    return urllib.parse.quote(str(value), safe="")


def num(n) -> str:
    return f"{int(n or 0):,}".replace(",", NNBSP)


def human_size(n) -> str:
    n = int(n or 0)
    if n < 1000:
        return f"{n} B"
    value = float(n)
    for unit in ("kB", "MB", "GB", "TB", "PB", "EB"):
        value /= 1000.0
        if value < 999.95 or unit == "EB":
            return f"{value:.1f} {unit}"
    return f"{n} B"


def short_hash(sha: str) -> str:
    return f"{sha[:12]}…{sha[-6:]}" if sha and len(sha) > 20 else (sha or "")


def workflow_href(org, workflow_id) -> str:
    return f"/o/{q(org)}/{q(workflow_id)}"


def run_href(org, workflow_id, run_key) -> str:
    return f"{workflow_href(org, workflow_id)}/runs/{q(run_key)}"


def data_href(sha) -> str:
    return f"/data/{q(sha)}"


def safe_http_url(url):
    """The URL if it is plain http(s) with a host, else None (never link anything else)."""
    if not isinstance(url, str):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc or "@" in parts.netloc:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        return None
    return url


def copy_button(value, label="Copy") -> str:
    return (f'<button type="button" class="copy" data-copy="{e(value)}" '
            f'title="Copy to clipboard" aria-label="Copy {e(label)}">Copy</button>')


def hash_cell(sha, *, link=True, full=False) -> str:
    text = e(sha if full else short_hash(sha))
    inner = f'<a class="mono" href="{e(data_href(sha))}" title="{e(sha)}">{text}</a>' if link \
        else f'<span class="mono" title="{e(sha)}">{text}</span>'
    return f'<span class="hash">{inner}{copy_button(sha, "SHA-256")}</span>'


BADGE_CLASS = {"uploaded": "b-up", "reused": "b-re", "already-present": "b-ap"}


def badge(stored) -> str:
    return f'<span class="badge {BADGE_CLASS.get(stored, "b-ap")}">{e(stored)}</span>'


def link_cell(entry) -> str:
    """access_url as a link (http/https only), else the URI as copyable text."""
    url = safe_http_url(entry.get("access_url"))
    uri = entry.get("uri") or ""
    parts = []
    if url:
        parts.append(f'<a href="{e(url)}" rel="noopener noreferrer nofollow" target="_blank">open</a>')
    parts.append(f'<span class="mono uri" title="{e(uri)}">{e(uri)}</span>{copy_button(uri, "URI")}')
    return " ".join(parts)


def activity_label(name, activity_id, position) -> str:
    """What to call an upload's activity: its name, else its id, else "upload <n>" (its place in the run)."""
    return name or activity_id or f"upload {position}"


def kv_table(pairs) -> str:
    rows = "".join(f"<tr><th>{e(k)}</th><td>{v}</td></tr>" for k, v in pairs)
    return f'<table class="kv">{rows}</table>'


def stat(value, label, hint="") -> str:
    hint_html = f'<div class="hint">{e(hint)}</div>' if hint else ""
    return f'<div class="stat"><div class="value">{e(value)}</div><div class="label">{e(label)}</div>{hint_html}</div>'


# --------------------------------------------------------------------------- layout
THEMES = {
    "light": {"bg": "#f6f7f9", "card": "#ffffff", "fg": "#1b2230", "muted": "#5d6878", "border": "#e2e6ec",
              "accent": "#2563c9", "code": "#eef1f5", "up-bg": "#e3f4e8", "up-fg": "#1d6f37",
              "re-bg": "#e6eefc", "re-fg": "#2556a8", "ap-bg": "#eef0f3", "ap-fg": "#4a5463",
              "hero": "#eaf1fd", "warn-bg": "#fff6dd", "warn-fg": "#7a5a00"},
    "dark": {"bg": "#0e1117", "card": "#161b23", "fg": "#e5e9f0", "muted": "#9aa4b2", "border": "#262d38",
             "accent": "#6ea2ff", "code": "#1d2430", "up-bg": "#163322", "up-fg": "#7ddc9b",
             "re-bg": "#172a4a", "re-fg": "#9cc0ff", "ap-bg": "#232a35", "ap-fg": "#b5bfcc",
             "hero": "#14213a", "warn-bg": "#3a3016", "warn-fg": "#f1d27a"},
}


def _vars(theme) -> str:
    return ";".join(f"--{k}:{v}" for k, v in THEMES[theme].items())


CSS = (
    ":root{color-scheme:light;" + _vars("light") + "}"
    "@media (prefers-color-scheme:dark){:root:not([data-theme=light]){color-scheme:dark;" + _vars("dark") + "}}"
    ":root[data-theme=dark]{color-scheme:dark;" + _vars("dark") + "}"
    ":root[data-theme=light]{color-scheme:light;" + _vars("light") + "}"
    """
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.mono,code{font-family:ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",monospace;font-size:.86em}
code{background:var(--code);padding:1px 5px;border-radius:5px}
header.top{position:sticky;top:0;z-index:5;background:var(--card);border-bottom:1px solid var(--border)}
header.top .in{max-width:1200px;margin:0 auto;padding:10px 20px;display:flex;gap:18px;align-items:center;flex-wrap:wrap}
.brand{font-weight:700;font-size:17px;color:var(--fg)}.brand small{font-weight:500;color:var(--muted);margin-left:6px;font-size:12px;border:1px solid var(--border);border-radius:999px;padding:1px 8px}
nav.main a{color:var(--fg);font-weight:500}
form.search{flex:1;min-width:200px;max-width:460px}
form.search input{width:100%;padding:7px 12px;border-radius:8px;border:1px solid var(--border);background:var(--bg);color:var(--fg);font:inherit}
.theme{display:inline-flex;border:1px solid var(--border);border-radius:8px;overflow:hidden;margin-left:auto}
.theme button{border:0;background:transparent;color:var(--muted);padding:5px 10px;font:inherit;font-size:13px;cursor:pointer}
.theme button[aria-pressed=true]{background:var(--code);color:var(--fg);font-weight:600}
main{max-width:1200px;margin:0 auto;padding:20px}
.crumbs{color:var(--muted);font-size:14px;margin-bottom:8px}.crumbs a{color:var(--muted)}
h1{font-size:24px;margin:4px 0 14px}h2{font-size:18px;margin:0 0 12px}h3{font-size:15px;margin:0 0 8px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:18px;margin:0 0 16px}
.hero{background:var(--hero)}
.headline{font-size:26px;font-weight:700;letter-spacing:-.01em;margin:2px 0 6px}
.headline .sep{color:var(--muted);font-weight:400;margin:0 6px}
.sub{color:var(--muted);font-size:14px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.stat{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:12px 14px}
.stat .value{font-size:22px;font-weight:700}.stat .label{color:var(--muted);font-size:13px}.stat .hint{color:var(--muted);font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:14px}
.grid .card{margin:0}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--border);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}
td.num,th.num{text-align:right;white-space:nowrap}
table.kv th{text-transform:none;font-size:13px;letter-spacing:0;width:150px;white-space:nowrap}
.scroll{overflow-x:auto}
.badge{display:inline-block;border-radius:999px;padding:1px 9px;font-size:12px;font-weight:600;white-space:nowrap}
.b-up{background:var(--up-bg);color:var(--up-fg)}.b-re{background:var(--re-bg);color:var(--re-fg)}.b-ap{background:var(--ap-bg);color:var(--ap-fg)}
.pill{display:inline-block;border:1px solid var(--border);border-radius:999px;padding:0 8px;font-size:12px;color:var(--muted)}
.hash{display:inline-flex;gap:6px;align-items:center;white-space:nowrap}
.uri{word-break:break-all}
td.path{overflow-wrap:anywhere;min-width:170px}
.own{font-size:12px}
.own span{display:inline-block}
button.copy{border:1px solid var(--border);background:var(--bg);color:var(--muted);border-radius:6px;font-size:11px;padding:0 6px;cursor:pointer;line-height:18px}
button.copy.done{color:var(--up-fg);border-color:var(--up-fg)}
.tabs{display:flex;gap:4px;border-bottom:1px solid var(--border);margin:0 0 16px}
.tabs span,.tabs a{padding:8px 14px;color:var(--muted);border-bottom:2px solid transparent;font-weight:500}
.tabs .active{color:var(--fg);border-color:var(--accent)}.tabs .off{opacity:.5;cursor:not-allowed}
.note{background:var(--warn-bg);color:var(--warn-fg);border-radius:8px;padding:8px 12px;font-size:14px}
.cp-head{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;margin-bottom:10px}
.step{display:inline-flex;align-items:center;justify-content:center;min-width:26px;height:26px;border-radius:999px;background:var(--accent);color:#fff;font-weight:700;font-size:13px;padding:0 8px}
.muted{color:var(--muted)}
details summary{cursor:pointer;color:var(--muted)}
footer{max-width:1200px;margin:10px auto 30px;padding:0 20px;color:var(--muted);font-size:12px}
.pager{display:flex;gap:12px;margin-top:10px}
"""
)

HEAD_JS = """(function(){try{var t=localStorage.getItem('akohub-theme');if(t==='light'||t==='dark'){document.documentElement.setAttribute('data-theme',t)}}catch(e){}})();"""

BODY_JS = """(function(){
var K='akohub-theme';
function mark(m){document.querySelectorAll('[data-theme-set]').forEach(function(b){b.setAttribute('aria-pressed',String(b.getAttribute('data-theme-set')===m))})}
function apply(m){var r=document.documentElement;if(m==='light'||m==='dark'){r.setAttribute('data-theme',m)}else{r.removeAttribute('data-theme');m='system'}
try{if(m==='system'){localStorage.removeItem(K)}else{localStorage.setItem(K,m)}}catch(e){}mark(m)}
var cur='system';try{cur=localStorage.getItem(K)||'system'}catch(e){}mark(cur);
function copied(b){b.classList.add('done');b.textContent='Copied';setTimeout(function(){b.classList.remove('done');b.textContent='Copy'},1200)}
function fallback(t,b){var a=document.createElement('textarea');a.value=t;a.setAttribute('readonly','');a.style.position='fixed';a.style.opacity='0';document.body.appendChild(a);a.select();try{document.execCommand('copy');copied(b)}catch(e){}document.body.removeChild(a)}
document.addEventListener('click',function(ev){
var b=ev.target.closest('[data-theme-set]');if(b){apply(b.getAttribute('data-theme-set'));return}
var c=ev.target.closest('[data-copy]');if(c){var t=c.getAttribute('data-copy');
if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(t).then(function(){copied(c)},function(){fallback(t,c)})}else{fallback(t,c)}}
});})();"""


def layout(title, body, crumbs=None, search_value="") -> str:
    crumb_html = ""
    if crumbs:
        crumb_html = '<div class="crumbs">' + " / ".join(
            f'<a href="{e(href)}">{e(label)}</a>' if href else e(label) for label, href in crumbs) + "</div>"
    themes = "".join(f'<button type="button" data-theme-set="{v}" aria-pressed="false">{label}</button>'
                     for v, label in (("system", "System"), ("light", "Light"), ("dark", "Dark")))
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)} · AkôHub local</title>
<link rel="icon" href="data:,">
<script nonce="{NONCE_PLACEHOLDER}">{HEAD_JS}</script>
<style>{CSS}</style></head>
<body>
<header class="top"><div class="in">
<a class="brand" href="/">AkôHub<small>local</small></a>
<nav class="main"><a href="/explore">Explore</a></nav>
<form class="search" action="/search" method="get" role="search"><input type="search" name="q" value="{e(search_value)}" placeholder="Search workflows, runs, uploads, paths or a SHA-256" aria-label="Search"></form>
<div class="theme" role="group" aria-label="Theme">{themes}</div>
</div></header>
<main>{crumb_html}{body}</main>
<footer>Local AkôHub {e(__version__)} · a test bed for <code>akoflow.metadata-uploads/v1</code> pointers · not hub.akoflow.com · API under <code>/api/v1</code></footer>
<script nonce="{NONCE_PLACEHOLDER}">{BODY_JS}</script>
</body></html>"""


def error_page(status, message) -> str:
    body = f'<div class="card"><h1>{e(status)}</h1><p>{e(message)}</p><p><a href="/">Back to the dashboard</a></p></div>'
    return layout(f"{status}", body)


# --------------------------------------------------------------------------- pages
def _workflow_cards(workflows) -> str:
    if not workflows:
        return '<p class="muted">No workflows yet. Point an upload activity at this hub, or run the synthetic demo.</p>'
    cards = []
    for wf in workflows:
        cards.append(
            f'<div class="card"><div class="muted" style="font-size:13px">{e(wf["org"])}</div>'
            f'<h3><a href="{e(workflow_href(wf["org"], wf["workflow_id"]))}">{e(wf["workflow_id"])}</a></h3>'
            f'<div class="sub">{num(wf["runs"])} runs · {num(wf["uploads"])} uploads</div>'
            f'<div class="sub">last upload {e((wf["last"] or "—")[:19].replace("T", " "))}</div></div>')
    return f'<div class="grid">{"".join(cards)}</div>'


def home(dash, auth=False) -> str:
    s, d = dash["stats"], dash["dedup"]
    saved = max(0, s["bytes_referenced"] - s["bytes_stored"])
    headline = (f'{num(d["references"])} file references<span class="sep">·</span>'
                f'{num(d["stored"])} files stored<span class="sep">·</span>{e(human_size(saved))} saved')
    ratio = f'{d["references"] / d["stored"]:.1f}' if d["stored"] else "—"
    hero = (f'<div class="card hero"><div class="sub">Deduplication by SHA-256 across all runs</div>'
            f'<div class="headline">{headline}</div>'
            f'<div class="sub">{num(d["reused"])} {"reference was" if d["reused"] == 1 else "references were"} <span class="badge b-re">reused</span> '
            f'(not uploaded) · {e(ratio)} references per stored file · counting data, derived and archive '
            f'files (the roles the uploader looks up). '
            f'{num(d["other_references"])} metadata/manifest references are listed apart: every upload '
            f'stores its own manifest, so those never deduplicate.</div></div>')
    stats = ('<div class="stats">'
             + stat(num(s["workflows"]), "workflows")
             + stat(num(s["runs"]), "runs")
             + stat(num(s["uploads"]), "uploads", "checkpoints")
             + stat(num(s["file_references"]), "file references", "all roles")
             + stat(num(s["unique_files"]), "unique files stored", "SHA-256s with a location")
             + stat(human_size(s["bytes_referenced"]), "bytes referenced", f'{num(s["bytes_referenced"])} B')
             + stat(human_size(s["bytes_stored"]), "bytes stored", f'{num(s["bytes_stored"])} B')
             + "</div>")
    rows = []
    for u in dash["recent"]:
        rows.append(
            f'<tr><td><a href="{e(run_href(u["org"], u["workflow_id"], u["run_key"]) + "#upload-" + q(u["upload_id"]))}" class="mono">{e(u["upload_id"])}</a></td>'
            f'<td><a href="{e(workflow_href(u["org"], u["workflow_id"]))}">{e(u["org"])}/{e(u["workflow_id"])}</a></td>'
            f'<td><a class="mono" href="{e(run_href(u["org"], u["workflow_id"], u["run_key"]))}">{e(u["run_key"])}</a></td>'
            f'<td>{e(activity_label(u["activity_name"], u["activity_id"], u["position"]))}</td><td><span class="pill">{e(u["driver"])}</span></td>'
            f'<td class="num">{num(u["files"])}</td><td class="num">{num(u["uploaded"])}</td>'
            f'<td class="num">{num(u["reused"])}</td><td>{e(u["received_at"][:19].replace("T", " "))}</td></tr>')
    recent = ('<div class="card"><h2>Recent uploads</h2><div class="scroll"><table><thead><tr><th>Upload</th>'
              '<th>Workflow</th><th>Run</th><th>Activity</th><th>Driver</th><th class="num">Files</th>'
              '<th class="num">Uploaded</th><th class="num">Reused</th><th>Received (UTC)</th></tr></thead><tbody>'
              + ("".join(rows) or '<tr><td colspan="9" class="muted">No uploads yet.</td></tr>')
              + "</tbody></table></div></div>")
    auth_note = ("API requires a bearer token." if auth else "API is open (no token configured).")
    body = (f'<h1>Dashboard</h1>{hero}<div class="card"><h2>Totals</h2>{stats}'
            f'<p class="sub" style="margin:10px 0 0">Same numbers as <code>GET /api/v1/stats</code>. {e(auth_note)}</p></div>'
            f'{recent}<div class="card"><h2>Workflows</h2>{_workflow_cards(dash["workflows"])}</div>')
    return layout("Dashboard", body)


def explore(workflows) -> str:
    return layout("Explore", f'<h1>Explore</h1><div class="card">{_workflow_cards(workflows)}</div>',
                  crumbs=[("Home", "/"), ("Explore", None)])


def workflow(wf, page) -> str:
    t = wf["totals"]
    runs = wf["runs"][:RUNS_PER_PAGE]
    has_next = len(wf["runs"]) > RUNS_PER_PAGE
    stats = ('<div class="stats">' + stat(num(t["runs"]), "runs") + stat(num(t["uploads"]), "uploads")
             + stat(num(t["files"]), "file references") + stat(num(t["uploaded"]), "uploaded")
             + stat(num(t["reused"]), "reused") + stat(num(t["already"]), "already present")
             + stat(human_size(t["bytes"]), "bytes referenced") + "</div>")
    rows = []
    for r in runs:
        rows.append(
            f'<tr><td><a class="mono" href="{e(run_href(wf["org"], wf["workflow_id"], r["run_key"]))}">{e(r["run_key"])}</a></td>'
            f'<td class="mono">{e(r["run_id"] or "—")}</td><td class="num">{num(r["uploads"])}</td>'
            f'<td class="num">{num(r["files"])}</td><td class="num">{num(r["uploaded"])}</td>'
            f'<td class="num">{num(r["reused"])}</td><td class="num">{e(human_size(r["bytes"]))}</td>'
            f'<td>{e(r["last"][:19].replace("T", " "))}</td></tr>')
    pager = []
    if page > 1:
        pager.append(f'<a href="?page={page - 1}">← newer runs</a>')
    if has_next:
        pager.append(f'<a href="?page={page + 1}">older runs →</a>')
    body = (f'<div class="muted">{e(wf["org"])}</div><h1>{e(wf["workflow_id"])}</h1>'
            f'<div class="card">{stats}</div>'
            f'<div class="card"><h2>Runs</h2><div class="scroll"><table><thead><tr><th>Run</th><th>Run id</th>'
            f'<th class="num">Uploads</th><th class="num">Files</th><th class="num">Uploaded</th>'
            f'<th class="num">Reused</th><th class="num">Size</th><th>Last upload (UTC)</th></tr></thead><tbody>'
            + ("".join(rows) or '<tr><td colspan="8" class="muted">No runs on this page.</td></tr>')
            + f'</tbody></table></div><div class="pager">{"".join(pager)}</div></div>')
    return layout(wf["workflow_id"], body, crumbs=[("Home", "/"), (wf["org"], None),
                                                   (wf["workflow_id"], None)])


def _source_pairs(source):
    pairs = []
    for key, value in source.items():
        if key == "driver":
            continue
        if key in ("endpoint", "base_url") and safe_http_url(value):
            cell = f'<a href="{e(value)}" rel="noopener noreferrer nofollow" target="_blank" class="mono">{e(value)}</a>'
        else:
            cell = f'<span class="mono">{e(json.dumps(value) if not isinstance(value, str) else value)}</span>'
        pairs.append((key, cell))
    return pairs


def _own_values(per_run) -> str:
    """The values that are blank in the stored file because every run has its own (a date, for example)."""
    return "".join(f'<div class="muted own">{e(name)}: <span>{e(value)}</span></div>'
                   for name, value in (per_run or {}).get("values", {}).items())


def _values_inside(entry) -> str:
    """The same for the files inside an archive."""
    members = [m for m in entry.get("contains") or [] if m.get("per_run")]
    if not members:
        return ""
    shown = "".join(f'<div class="own">{e(m["path"])}</div>{_own_values(m["per_run"])}' for m in members[:MAX_FILES_SHOWN])
    if len(members) > MAX_FILES_SHOWN:
        shown += f'<p class="note">Showing {num(MAX_FILES_SHOWN)} of {num(len(members))}. The API returns all of them.</p>'
    return (f'<details><summary class="own">values of this run for {num(len(members))} file'
            f'{"s" if len(members) != 1 else ""} inside</summary>{shown}</details>')


def _file_rows(files, *, show_origin=None):
    rows = []
    for entry in files[:MAX_FILES_SHOWN]:
        reused = ""
        rf = entry.get("reused_from")
        if entry.get("stored") == "reused" and isinstance(rf, dict):
            src = f'via {e(rf.get("via"))}'
            if rf.get("upload_id"):
                src += f' · <a class="mono" href="/uploads/{e(q(rf["upload_id"]))}">{e(rf["upload_id"])}</a>'
            reused = f'<div class="muted" style="font-size:12px">{src}</div>'
        origin = f'<td class="mono">{e(show_origin(entry))}</td>' if show_origin else ""
        rows.append(
            f'<tr><td class="mono path">{e(entry.get("path"))}{_own_values(entry.get("per_run"))}'
            f'{_values_inside(entry)}</td>{origin}'
            f'<td>{badge(entry.get("stored"))}{reused}</td><td><span class="pill">{e(entry.get("role"))}</span></td>'
            f'<td class="num" title="{e(num(entry.get("size")))} B">{e(human_size(entry.get("size")))}</td>'
            f'<td>{hash_cell(entry.get("sha256"))}</td><td>{link_cell(entry)}</td></tr>')
    more = ""
    if len(files) > MAX_FILES_SHOWN:
        more = (f'<p class="note">Showing {num(MAX_FILES_SHOWN)} of {num(len(files))} files. '
                'The API returns all of them.</p>')
    origin_head = "<th>Upload</th>" if show_origin else ""
    return ('<div class="scroll"><table><thead><tr><th>Path</th>' + origin_head + '<th>Stored</th><th>Role</th>'
            '<th class="num">Size</th><th>SHA-256</th><th>Location</th></tr></thead><tbody>'
            + ("".join(rows) or f'<tr><td colspan="{7 if show_origin else 6}" class="muted">No files.</td></tr>')
            + "</tbody></table></div>" + more)


def run(run_view) -> str:
    org, wf_id, run_key = run_view["org"], run_view["workflow_id"], run_view["run_key"]
    uploads, meta = run_view["uploads"], run_view["meta"]
    merged = run_view["files"]
    counts = {"uploaded": 0, "reused": 0, "already-present": 0}
    for entry in merged:
        counts[entry.get("stored")] = counts.get(entry.get("stored"), 0) + 1
    run_id = next((u.get("run_id") for u in uploads if u.get("run_id")), None)
    header = kv_table([
        ("Run key", f'<span class="hash"><span class="mono">{e(run_key)}</span>{copy_button(run_key, "run key")}</span>'),
        ("Run id", f'<span class="mono">{e(run_id or "— (no AKOFLOW_RUN_ID)")}</span>'),
        ("Workflow", f'<a href="{e(workflow_href(org, wf_id))}">{e(org)}/{e(wf_id)}</a>'),
        ("Uploads", f"{num(len(uploads))} checkpoint{'s' if len(uploads) != 1 else ''}"),
        ("Files (complete list)", f'{num(len(merged))} · {badge("uploaded")} {num(counts["uploaded"])} · '
                                  f'{badge("reused")} {num(counts["reused"])} · {badge("already-present")} '
                                  f'{num(counts["already-present"])}'),
        ("API", f'<a class="mono" href="/api/v1/runs/{e(q(run_key))}">/api/v1/runs/{e(run_key)}</a>'),
    ])
    tabs = ('<div class="tabs"><span class="off" title="Not part of the local hub">Workflow</span>'
            '<span class="off" title="Not part of the local hub">Executions</span>'
            '<span class="active">Data</span></div>')
    cards = []
    total = len(uploads)
    for i, (record, row) in enumerate(zip(uploads, meta), start=1):
        source = record.get("source") or {}
        manifest = record.get("manifest") or {}
        files = [with_values(f, record.get("per_run_values")) for f in record.get("files") or []]
        n_up = sum(1 for f in files if f.get("stored") == "uploaded")
        n_re = sum(1 for f in files if f.get("stored") == "reused")
        label = activity_label(record.get("activity_name"), record.get("activity_id"), i)
        pairs = [("Upload id", f'<span class="hash"><span class="mono">{e(record.get("upload_id"))}</span>'
                               f'{copy_button(record.get("upload_id"), "upload id")}</span>'),
                 ("Activity", f'{e(label)}'
                              f'{" · id " + e(record.get("activity_id")) if record.get("activity_name") and record.get("activity_id") else ""}'),
                 ("Created", f'<span class="mono">{e(record.get("created_at"))}</span>'),
                 ("Source", f'<span class="pill">{e(source.get("driver"))}</span>')]
        pairs += _source_pairs(source)
        if manifest:
            pairs.append(("Manifest", f'<span class="mono uri">{e(manifest.get("uri"))}</span> '
                                      f'{hash_cell(manifest.get("sha256"), link=False)}'))
        cards.append(
            f'<div class="card" id="upload-{e(record.get("upload_id"))}"><div class="cp-head">'
            f'<span class="step">{i}</span><h2 style="margin:0">Checkpoint {i} of {total}</h2>'
            f'<span class="muted">{e(label)}</span>'
            f'<span class="muted">{num(len(files))} files · {num(n_up)} uploaded · {num(n_re)} reused</span>'
            f'</div>{kv_table(pairs)}<h3 style="margin-top:14px">Files</h3>{_file_rows(files)}</div>')
    upload_of = {}
    for record in uploads:
        for entry in record.get("files") or []:
            upload_of[entry.get("path")] = record.get("upload_id")
    merged_card = (f'<div class="card"><details><summary>Complete file list: latest entry per path across '
                   f'all checkpoints ({num(len(merged))} files)</summary><div style="margin-top:10px">'
                   f'{_file_rows(merged, show_origin=lambda entry: upload_of.get(entry.get("path")))}'
                   f'</div></details></div>')
    body = (f'<div class="muted">{e(org)} / {e(wf_id)}</div><h1>Run <span class="mono">{e(run_key)}</span></h1>'
            f'<div class="card">{header}</div>{tabs}{"".join(cards)}{merged_card}')
    return layout(f"Run {run_key}", body, crumbs=[("Home", "/"), (org, None), (wf_id, workflow_href(org, wf_id)),
                                                  ("runs", workflow_href(org, wf_id)), (run_key, None)])


def data_object(obj) -> str:
    sha = obj["sha256"]
    refs = obj["references"]
    n_refs = obj.get("reference_count", len(refs))
    by_stored = {}
    for ref in refs:
        by_stored[ref["stored"]] = by_stored.get(ref["stored"], 0) + 1
    head = kv_table([
        ("SHA-256", f'<span class="hash"><span class="mono">{e(sha)}</span>{copy_button(sha, "SHA-256")}</span>'),
        ("Size", f'{e(human_size(obj["size"]))} <span class="muted">({num(obj["size"])} B)</span>'),
        ("Locations", num(len(obj["locations"]))),
        ("References", num(n_refs)),
        ("API", f'<a class="mono" href="/api/v1/data/{e(sha)}">/api/v1/data/{e(short_hash(sha))}</a>'),
    ])
    loc_rows = []
    for i, loc in enumerate(obj["locations"], start=1):
        public = {True: "public", False: "private", None: "unknown"}.get(loc["public"], "unknown")
        loc_rows.append(
            f'<tr><td class="num">{i}</td><td><span class="pill">{e(loc["driver"])}</span></td>'
            f'<td>{link_cell(loc)}</td><td>{e(public)}</td>'
            f'<td><a class="mono" href="/uploads/{e(q(loc["upload_id"]))}">{e(loc["upload_id"])}</a></td>'
            f'<td class="mono">{e(loc["run_key"])}</td><td>{e(loc["registered_at"][:19].replace("T", " "))}</td></tr>')
    locations = ('<div class="card"><h2>Locations</h2><p class="sub">Oldest first: the uploader points to the '
                 'first one (or the first with its own driver).</p><div class="scroll"><table><thead><tr>'
                 '<th class="num">#</th><th>Driver</th><th>Where</th><th>Public</th><th>Registered by upload</th>'
                 '<th>Run</th><th>Registered (UTC)</th></tr></thead><tbody>'
                 + ("".join(loc_rows) or '<tr><td colspan="7" class="muted">No location: this SHA-256 is only '
                    'referenced (reused from somewhere the hub did not register).</td></tr>')
                 + "</tbody></table></div></div>")
    own = any(ref.get("per_run") for ref in refs)
    ref_rows = []
    for ref in refs:
        values = f'<td class="mono path">{_own_values(ref.get("per_run"))}</td>' if own else ""
        ref_rows.append(
            f'<tr><td><a href="{e(workflow_href(ref["org"], ref["workflow_id"]))}">{e(ref["workflow_id"])}</a></td>'
            f'<td><a class="mono" href="{e(run_href(ref["org"], ref["workflow_id"], ref["run_key"]))}">{e(ref["run_key"])}</a></td>'
            f'<td><a class="mono" href="{e(run_href(ref["org"], ref["workflow_id"], ref["run_key"]) + "#upload-" + q(ref["upload_id"]))}">{e(ref["upload_id"])}</a></td>'
            f'<td class="mono path">{e(ref["path"])}</td>{values}<td>{badge(ref["stored"])}</td></tr>')
    more = ""
    if n_refs > len(refs):
        more = (f'<p class="note">Showing the first {num(len(refs))} of {num(n_refs)} references. '
                'The API returns all of them.</p>')
    summary = " · ".join(f"{badge(k)} {num(v)}" for k, v in sorted(by_stored.items()))
    references = ('<div class="card"><h2>Runs that reference it</h2>'
                  f'<p class="sub">{summary}</p><div class="scroll"><table><thead><tr><th>Workflow</th><th>Run</th>'
                  '<th>Upload</th><th>Path</th>' + ('<th title="Blank in the stored file, because every run has '
                  'its own">Values of that run</th>' if own else '') + '<th>Stored</th></tr></thead><tbody>'
                  + "".join(ref_rows) + f"</tbody></table></div>{more}</div>")
    body = f'<h1>Data object</h1><div class="card">{head}</div>{locations}{references}'
    return layout(f"Data {short_hash(sha)}", body, crumbs=[("Home", "/"), ("data", None), (short_hash(sha), None)])


def search(query, results) -> str:
    if results is None:
        body = '<h1>Search</h1><div class="card muted">Type a workflow, run key, upload id, path or SHA-256.</div>'
        return layout("Search", body, crumbs=[("Home", "/"), ("Search", None)])
    wf = "".join(f'<li><a href="{e(workflow_href(r["org"], r["workflow_id"]))}">{e(r["org"])}/{e(r["workflow_id"])}</a></li>'
                 for r in results["workflows"])
    runs = "".join(f'<li><a class="mono" href="{e(run_href(r["org"], r["workflow_id"], r["run_key"]))}">{e(r["run_key"])}</a>'
                   f' <span class="muted">{e(r["org"])}/{e(r["workflow_id"])}</span></li>' for r in results["runs"])
    files = "".join(
        f'<tr><td class="mono path">{e(r["path"])}</td><td>{badge(r["stored"])}</td>'
        f'<td class="num">{e(human_size(r["size"]))}</td><td>{hash_cell(r["sha256"])}</td>'
        f'<td><a class="mono" href="{e(run_href(r["org"], r["workflow_id"], r["run_key"]))}">{e(r["run_key"])}</a></td></tr>'
        for r in results["files"])
    body = (f'<h1>Search: <span class="mono">{e(query)}</span></h1>'
            f'<div class="card"><h2>Workflows</h2><ul>{wf or "<li class=muted>none</li>"}</ul></div>'
            f'<div class="card"><h2>Runs and uploads</h2><ul>{runs or "<li class=muted>none</li>"}</ul></div>'
            f'<div class="card"><h2>Files</h2><div class="scroll"><table><thead><tr><th>Path</th><th>Stored</th>'
            f'<th class="num">Size</th><th>SHA-256</th><th>Run</th></tr></thead><tbody>'
            f'{files or "<tr><td colspan=5 class=muted>none</td></tr>"}</tbody></table></div></div>')
    return layout("Search", body, crumbs=[("Home", "/"), ("Search", None)], search_value=query)
