import os, json, sqlite3, html
from contextlib import asynccontextmanager
from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

DB = os.environ.get("DB_PATH", "auditdesk.db")
BASE = os.environ.get("BASE_URL", "http://localhost:8000")
VERDICTS = ["OK", "Flag", "Missing"]

def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def init():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS audits(id INTEGER PRIMARY KEY, title TEXT, questions TEXT);
    CREATE TABLE IF NOT EXISTS entries(id INTEGER PRIMARY KEY, audit_id INT, entity TEXT, status TEXT DEFAULT 'Pending');
    CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, entry_id INT, question TEXT, answer TEXT, verdict TEXT, reason TEXT, comment TEXT DEFAULT '');
    """); c.commit(); c.close()

# ---------- MCP: the 4 actions Claude can use (no AI inside this app) ----------
mcp = FastMCP("AuditDesk", stateless_http=True, json_response=True,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

@mcp.tool()
def create_audit(title: str, questions: list[str]) -> dict:
    """Create a new audit with its list of questions. Returns the audit id and a link."""
    c = db(); cur = c.execute("INSERT INTO audits(title,questions) VALUES(?,?)", (title, json.dumps(questions)))
    c.commit(); aid = cur.lastrowid; c.close()
    return {"audit_id": aid, "review_page": f"{BASE}/audit/{aid}", "share_link": f"{BASE}/r/{aid}"}

@mcp.tool()
def save_review(audit_id: int, entity_name: str, results: list[dict]) -> dict:
    """Save Claude's review of one entity. Each result: {question, answer, verdict (OK/Flag/Missing), reason}."""
    c = db(); cur = c.execute("INSERT INTO entries(audit_id,entity) VALUES(?,?)", (audit_id, entity_name)); eid = cur.lastrowid
    for r in results:
        v = r.get("verdict", "Flag"); v = v if v in VERDICTS else "Flag"
        c.execute("INSERT INTO items(entry_id,question,answer,verdict,reason) VALUES(?,?,?,?,?)",
                  (eid, r.get("question", ""), r.get("answer", ""), v, r.get("reason", "")))
    c.commit(); c.close()
    return {"entry_id": eid, "saved": len(results), "review_page": f"{BASE}/audit/{audit_id}"}

@mcp.tool()
def list_reviews(audit_id: int) -> dict:
    """Get all saved reviews of an audit (entities, answers, verdicts, comments)."""
    c = db(); out = []
    for e in c.execute("SELECT * FROM entries WHERE audit_id=?", (audit_id,)).fetchall():
        items = [dict(i) for i in c.execute("SELECT id,question,answer,verdict,reason,comment FROM items WHERE entry_id=?", (e["id"],))]
        out.append({"entry_id": e["id"], "entity": e["entity"], "status": e["status"], "items": items})
    c.close(); return {"audit_id": audit_id, "entries": out}

@mcp.tool()
def update_verdict(item_id: int, verdict: str, comment: str = "") -> dict:
    """Change the verdict (OK/Flag/Missing) and comment of one reviewed answer."""
    if verdict not in VERDICTS: return {"error": "verdict must be OK, Flag or Missing"}
    c = db(); c.execute("UPDATE items SET verdict=?, comment=? WHERE id=?", (verdict, comment, item_id)); c.commit(); c.close()
    return {"updated": item_id}

mcp_app = mcp.streamable_http_app()

@asynccontextmanager
async def lifespan(app):
    init()
    async with mcp.session_manager.run():
        yield

app = FastAPI(lifespan=lifespan)

# ---------- Web pages: where a human checks and edits ----------
CSS = """<style>body{font-family:Calibri,Arial,sans-serif;max-width:980px;margin:24px auto;padding:0 14px;color:#1f2937}
h1{color:#1F3A5F}table{border-collapse:collapse;width:100%;margin:8px 0 22px}td,th{border:1px solid #d1d5db;padding:6px 8px;font-size:14px;vertical-align:top}
th{background:#eef2f7;text-align:left}.Flag{background:#fee2e2}.Missing{background:#fef3c7}.OK{background:#dcfce7}
.tag{padding:2px 8px;border-radius:10px;font-size:12px;background:#e5e7eb}a{color:#1F3A5F}button{cursor:pointer}</style>"""
def page(body): return HTMLResponse(f"<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'><title>AuditDesk</title>{CSS}{body}")
e = html.escape

@app.get("/", response_class=HTMLResponse)
def home():
    c = db(); rows = c.execute("SELECT * FROM audits ORDER BY id DESC").fetchall()
    body = "<h1>AuditDesk</h1><p>Claude reviews audit answers. You check, edit and approve here.</p><table><tr><th>Audit</th><th>Entities</th><th>Flags</th><th>Share</th></tr>"
    for a in rows:
        n = c.execute("SELECT COUNT(*) FROM entries WHERE audit_id=?", (a["id"],)).fetchone()[0]
        f = c.execute("SELECT COUNT(*) FROM items i JOIN entries e ON e.id=i.entry_id WHERE e.audit_id=? AND i.verdict!='OK'", (a["id"],)).fetchone()[0]
        body += f"<tr><td><a href='/audit/{a['id']}'>{e(a['title'])}</a></td><td>{n}</td><td>{f}</td><td><a href='/r/{a['id']}'>report link</a></td></tr>"
    c.close(); return page(body + "</table>")

def render(aid, editable):
    c = db(); a = c.execute("SELECT * FROM audits WHERE id=?", (aid,)).fetchone()
    if not a: return page("<h1>Audit not found</h1>")
    body = f"<h1>{e(a['title'])}</h1><p><a href='/'>All audits</a> | <a href='/r/{aid}'>Share (read-only)</a></p>"
    for en in c.execute("SELECT * FROM entries WHERE audit_id=?", (aid,)).fetchall():
        body += f"<h3>{e(en['entity'])} <span class=tag>{e(en['status'])}</span></h3><table><tr><th>Question</th><th>Answer</th><th>Verdict</th><th>Reason</th><th>Comment</th></tr>"
        items = c.execute("SELECT * FROM items WHERE entry_id=? ORDER BY CASE verdict WHEN 'OK' THEN 1 ELSE 0 END, id", (en["id"],)).fetchall()
        for i in items:
            if editable:
                opts = "".join(f"<option {'selected' if v==i['verdict'] else ''}>{v}</option>" for v in VERDICTS)
                cell = f"<form method=post action='/item/{i['id']}'><input type=hidden name=aid value={aid}><select name=verdict>{opts}</select><input name=comment value='{e(i['comment'])}' placeholder='comment'><button>Save</button></form>"
                v, cm = cell, ""
            else: v, cm = e(i["verdict"]), e(i["comment"])
            body += f"<tr class='{i['verdict']}'><td>{e(i['question'])}</td><td>{e(i['answer'])}</td><td>{v}</td><td>{e(i['reason'])}</td><td>{cm}</td></tr>"
        body += "</table>"
        if editable and en["status"] != "Approved":
            body += f"<form method=post action='/entry/{en['id']}/approve'><input type=hidden name=aid value={aid}><button>Approve {e(en['entity'])}</button></form>"
    c.close(); return page(body)

@app.get("/audit/{aid}", response_class=HTMLResponse)
def audit(aid: int): return render(aid, True)

@app.get("/r/{aid}", response_class=HTMLResponse)
def report(aid: int): return render(aid, False)

@app.post("/item/{iid}")
def edit_item(iid: int, aid: int = Form(...), verdict: str = Form(...), comment: str = Form("")):
    c = db(); c.execute("UPDATE items SET verdict=?, comment=? WHERE id=?", (verdict if verdict in VERDICTS else "Flag", comment, iid)); c.commit(); c.close()
    return RedirectResponse(f"/audit/{aid}", status_code=303)

@app.post("/entry/{eid}/approve")
def approve(eid: int, aid: int = Form(...)):
    c = db(); c.execute("UPDATE entries SET status='Approved' WHERE id=?", (eid,)); c.commit(); c.close()
    return RedirectResponse(f"/audit/{aid}", status_code=303)

app.mount("/", mcp_app)   # serves /mcp
