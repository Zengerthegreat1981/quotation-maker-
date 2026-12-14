import json, os, re, sqlite3, threading, time, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", "/data/quotations.db")
PORT = int(os.environ.get("PORT", "8080"))
LOCK = threading.Lock()
TYPES = {"events", "interviews", "commercial", "construction", "editing"}
ID_RE = re.compile(r"^[a-f0-9]{12}$")

def db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c

def init():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS quotes(
          id TEXT PRIMARY KEY, title TEXT, client TEXT, types TEXT, event_date TEXT,
          total TEXT, created TEXT, updated TEXT, search TEXT, state TEXT);
        CREATE TABLE IF NOT EXISTS revisions(
          n INTEGER PRIMARY KEY AUTOINCREMENT, quote_id TEXT, saved TEXT, state TEXT);
        """)

def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())

def meta(state, total_hint):
    """Derive title/client/types/date/search blob from a saved builder state."""
    frames = state.get("frames") or {}
    studio = state.get("studio") or {}
    inst = [i for i in studio.get("instances", []) if isinstance(i, dict)]
    types = []
    for i in inst:
        if i.get("type") in TYPES and i["type"] not in types:
            types.append(i["type"])
    for k in frames:
        t = k.split("--")[-1]
        if t in TYPES and t not in types and not inst:
            types.append(t)
    title = client = date = ""
    words = []
    dates = []
    for key, fr in frames.items():
        if inst and key not in {(i["id"] if i["id"] == i["type"] else f'{i["id"]}--{i["type"]}') for i in inst if "id" in i and "type" in i}:
            continue
        for f in fr.get("fields", []):
            n, v, t = f.get("name") or f.get("id") or "", f.get("value"), f.get("type")
            if t in ("checkbox", "radio") or not isinstance(v, str) or not v.strip():
                continue
            if re.search(r"(password|token)", n, re.I):
                continue
            words.append(v.strip())
            if not title and n in ("eventName", "projectName"):
                title = v.strip()
            if not client and re.fullmatch(r"(client|clientName)", n):
                client = v.strip()
            if n in ("eventDate", "projectDate", "date") and re.match(r"^\d{4}-\d{2}-\d{2}", v):
                dates.append(v[:10])
        for d in fr.get("dates", []) or []:
            if isinstance(d, str) and re.match(r"^\d{4}-\d{2}-\d{2}", d):
                dates.append(d[:10])
    client = (studio.get("client") or "").strip() or client
    date = min(dates) if dates else ""
    return {
        "title": title or client or "Untitled quotation",
        "client": client, "types": ",".join(types), "event_date": date,
        "search": " \n".join([title, client, " ".join(types), " ".join(words)]).lower(),
    }

def row_out(r, full=False):
    d = {k: r[k] for k in ("id", "title", "client", "types", "event_date", "total", "created", "updated")}
    d["types"] = [t for t in (d["types"] or "").split(",") if t]
    if full:
        d["state"] = json.loads(r["state"])
    return d

def save(qid, state, total, copy_of=None):
    m = meta(state, total)
    t = now()
    with LOCK, db() as c:
        if qid and c.execute("SELECT 1 FROM quotes WHERE id=?", (qid,)).fetchone():
            old = c.execute("SELECT state FROM quotes WHERE id=?", (qid,)).fetchone()["state"]
            c.execute("INSERT INTO revisions(quote_id,saved,state) VALUES(?,?,?)", (qid, t, old))
            c.execute("DELETE FROM revisions WHERE quote_id=? AND n NOT IN (SELECT n FROM revisions WHERE quote_id=? ORDER BY n DESC LIMIT 30)", (qid, qid))
            c.execute("UPDATE quotes SET title=?,client=?,types=?,event_date=?,total=?,updated=?,search=?,state=? WHERE id=?",
                      (m["title"], m["client"], m["types"], m["event_date"], total, t, m["search"], json.dumps(state), qid))
        else:
            qid = uuid.uuid4().hex[:12]
            c.execute("INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (qid, m["title"], m["client"], m["types"], m["event_date"], total, t, t, m["search"], json.dumps(state)))
    return qid

def query(p):
    q = (p.get("q", [""])[0] or "").lower().split()
    sql, args = "SELECT * FROM quotes WHERE 1=1", []
    for w in q:
        sql += " AND search LIKE ?"; args.append("%" + w + "%")
    if p.get("type", [""])[0] in TYPES:
        sql += " AND (',' || types || ',') LIKE ?"; args.append("%," + p["type"][0] + ",%")
    if p.get("client", [""])[0]:
        sql += " AND client = ?"; args.append(p["client"][0])
    basis = {"created": "created", "updated": "updated", "event": "event_date"}.get(p.get("basis", ["updated"])[0], "updated")
    if p.get("from", [""])[0]:
        sql += f" AND substr({basis},1,10) >= ?"; args.append(p["from"][0])
    if p.get("to", [""])[0]:
        sql += f" AND substr({basis},1,10) <= ?"; args.append(p["to"][0])
    order = {"updated": "updated DESC", "created": "created DESC", "title": "title COLLATE NOCASE ASC",
             "client": "client COLLATE NOCASE ASC", "event": "event_date DESC"}.get(p.get("sort", ["updated"])[0], "updated DESC")
    with db() as c:
        return [row_out(r) for r in c.execute(sql + " ORDER BY " + order + " LIMIT 1000", args)]

def inject(html, state):
    js = json.dumps(state).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    tag = '<script id="saved-quotation-state" type="application/json">' + js + "</script>"
    return html.replace("<body>", "<body>" + tag, 1)

def read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()

class H(BaseHTTPRequestHandler):
    server_version = "q"
    def log_message(self, *a): pass
    def send(self, code, body, ctype="application/json; charset=utf-8"):
        b = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")
    def route(self, method):
        u = urlparse(self.path); p = parse_qs(u.query); path = u.path.rstrip("/") or "/"
        HTML = "text/html; charset=utf-8"
        if method == "GET" and path == "/":
            qid = p.get("q", [""])[0]
            html = read("index.html")
            if ID_RE.match(qid):
                with db() as c:
                    r = c.execute("SELECT state FROM quotes WHERE id=?", (qid,)).fetchone()
                if r:
                    html = inject(html, json.loads(r["state"]))
                    html = html.replace("<head>", f'<head><script>window.QUOTE_ID="{qid}";</script>', 1)
            return self.send(200, html, HTML)
        if method == "GET" and path == "/log":
            return self.send(200, read("log.html"), HTML)
        if method == "GET" and path == "/api/quotes":
            return self.send(200, query(p))
        if method == "GET" and path == "/api/clients":
            with db() as c:
                return self.send(200, [r[0] for r in c.execute("SELECT DISTINCT client FROM quotes WHERE client<>'' ORDER BY client COLLATE NOCASE")])
        if method == "POST" and path == "/api/quotes":
            b = self.body()
            if not isinstance(b.get("state"), dict): return self.send(400, {"error": "state"})
            qid = b.get("id") if ID_RE.match(b.get("id") or "") and not b.get("copy") else None
            return self.send(200, {"id": save(qid, b["state"], str(b.get("total") or "")[:80])})
        m = re.match(r"^/api/quotes/([a-f0-9]{12})(/revisions)?$", path)
        if m:
            qid = m.group(1)
            if method == "DELETE" and not m.group(2):
                with LOCK, db() as c:
                    c.execute("DELETE FROM quotes WHERE id=?", (qid,)); c.execute("DELETE FROM revisions WHERE quote_id=?", (qid,))
                return self.send(200, {"ok": True})
            if method == "GET" and not m.group(2):
                with db() as c:
                    r = c.execute("SELECT * FROM quotes WHERE id=?", (qid,)).fetchone()
                return self.send(200, row_out(r, True)) if r else self.send(404, {"error": "not found"})
        return self.send(404, {"error": "not found"})
    def do_GET(self): self.safe("GET")
    def do_POST(self): self.safe("POST")
    def do_DELETE(self): self.safe("DELETE")
    def safe(self, m):
        try: self.route(m)
        except Exception as e:
            try: self.send(500, {"error": str(e)})
            except Exception: pass

if __name__ == "__main__":
    init()
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
