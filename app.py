import os, re, sqlite3, time, uuid, hashlib, html, smtplib
from email.mime.text import MIMEText
from functools import wraps
from flask import Flask, request, redirect, url_for, make_response, abort

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "data.db")

ADMIN_USER = "admin"
ADMIN_PASS = "HcVault-9k2L-Rm7q"

SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587") or 587)
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "") or SMTP_USER

MAX_TRIES = 3
MAX_EMAIL_RECIPIENTS = 10
app = Flask(__name__)

STATUSES = [
    ("needed", "Needed"),
    ("procured", "Procured"),
    ("still_needed", "Still needed"),
]
STATUS_LABEL = dict(STATUSES)

PAGE_CSS = """
<style>
:root{--bg:#0f172a;--card:#1e293b;--fg:#e2e8f0;--muted:#94a3b8;--accent:#a855f7;--line:#334155;--ok:#22c55e;--bad:#ef4444}
*{box-sizing:border-box}
body{background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;margin:0;padding:24px 16px;min-height:100vh;display:flex;flex-direction:column}
body.narrow-page{align-items:center;justify-content:center}
body.wide-page{align-items:stretch;justify-content:flex-start}
.wrap{max-width:560px;margin:0 auto;width:100%}
.wide{max-width:900px}
.vault-icon{font-size:2.4rem;line-height:1;margin-bottom:6px}
h1{font-size:1.4rem;margin:0 0 6px}
h2{font-size:1.1rem;margin:28px 0 10px;color:var(--fg)}
p.sub{color:var(--muted);margin:0 0 24px;font-size:.95rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px;margin-bottom:18px}
label{display:block;font-size:.85rem;color:var(--muted);margin:14px 0 6px}
input[type=text],input[type=password],input[type=email],textarea{width:100%;padding:12px 14px;border-radius:10px;border:1px solid var(--line);background:#0b1220;color:var(--fg);font-size:1rem;font-family:inherit}
textarea{resize:vertical}
button,.btn{background:var(--accent);color:#fff;border:none;border-radius:10px;padding:12px 18px;font-size:1rem;cursor:pointer;display:inline-block;text-decoration:none;margin-top:16px}
button.small,.btn.small{padding:6px 12px;font-size:.85rem;margin:0}
button.danger{background:var(--bad)}
a{color:var(--accent)}
.msg-bad{color:var(--bad);font-weight:600}
.msg-ok{color:var(--ok);font-weight:600}
table{width:100%;border-collapse:collapse;font-size:.88rem;margin-top:10px}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:600}
.pill{display:inline-block;padding:3px 10px;border-radius:999px;font-size:.78rem;font-weight:600}
.pill-needed{background:#78350f;color:#fde68a}
.pill-procured{background:#14532d;color:#bbf7d0}
.pill-still_needed{background:#7f1d1d;color:#fecaca}
.topbar{display:flex;justify-content:space-between;align-items:center;margin-bottom:18px}
.topbar a{font-size:.85rem;margin-left:14px}
.item-row form{display:inline}
select{padding:6px 8px;border-radius:8px;background:#0b1220;color:var(--fg);border:1px solid var(--line)}
.email-grid{display:grid;grid-template-columns:1fr 1fr;gap:0 16px}
@media (max-width:560px){.email-grid{grid-template-columns:1fr}}
.field-help{color:var(--muted);font-size:.8rem;margin:4px 0 0}
</style>
"""

def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_db():
    conn = db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS members(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            code1 TEXT NOT NULL,
            code2 TEXT NOT NULL,
            created REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS items(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'needed',
            notes TEXT DEFAULT '',
            created REAL NOT NULL,
            updated REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS attempts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            visitor TEXT NOT NULL,
            code1_in TEXT NOT NULL,
            code2_in TEXT NOT NULL,
            result TEXT NOT NULL,
            member_name TEXT DEFAULT '',
            created REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS unlocks(
            visitor TEXT PRIMARY KEY,
            cleared REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sent_emails(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipients TEXT NOT NULL,
            subject TEXT NOT NULL,
            sent_ok TEXT DEFAULT '',
            sent_failed TEXT DEFAULT '',
            created REAL NOT NULL
        );
        """
    )
    # Members may already exist from before email was added; add the column if missing.
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(members)").fetchall()]
    if "email" not in cols:
        conn.execute("ALTER TABLE members ADD COLUMN email TEXT DEFAULT ''")
    conn.commit()
    conn.close()

def norm(s):
    return re.sub(r"\s+", "", str(s or "")).upper()

def get_visitor():
    v = request.cookies.get("hvv", "")
    if re.fullmatch(r"[0-9a-f]{32}", v or ""):
        return v, False
    return uuid.uuid4().hex, True

def visitor_tries(conn, visitor):
    since_row = conn.execute("SELECT cleared FROM unlocks WHERE visitor=?", (visitor,)).fetchone()
    since = since_row["cleared"] if since_row else 0
    row = conn.execute(
        "SELECT COUNT(*) c FROM attempts WHERE visitor=? AND result='wrong' AND created > ?",
        (visitor, since),
    ).fetchone()
    return row["c"]

def vault_token(member_id):
    raw = f"hv:{member_id}:{ADMIN_PASS}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]

def admin_token():
    return hashlib.sha256(f"hvadmin:{ADMIN_PASS}".encode()).hexdigest()[:32]

def require_admin(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if request.cookies.get("hvadmin") != admin_token():
            return redirect(url_for("admin_login"))
        return fn(*a, **kw)
    return wrapper

def page(body, wide=False):
    cls = "wrap wide" if wide else "wrap"
    body_cls = "wide-page" if wide else "narrow-page"
    return f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Heather Cheny Vault</title>{PAGE_CSS}</head><body class='{body_cls}'><div class='{cls}'>{body}</div></body></html>"

def is_valid_email(addr):
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr or ""))

SENDER_NAME = os.environ.get("SENDER_NAME", "Heather Cheny Agency")
SENDER_WEBSITE = os.environ.get("SENDER_WEBSITE", "heatherchenyagency.com")

def email_signature():
    return (
        "\n\n--\n"
        f"{SENDER_NAME}\n"
        f"{SENDER_WEBSITE}\n"
        "This message was sent to you because you're a client of ours."
    )

def send_one_email(to_addr, subject, body_text):
    """Send one email through Brevo (or whatever SMTP_* settings are set). Returns '' on success, or an error message."""
    if not SMTP_HOST or not SMTP_FROM:
        return "Email is not set up yet (missing SMTP settings)."
    try:
        full_body = body_text.rstrip() + email_signature()
        msg = MIMEText(full_body)
        msg["Subject"] = subject
        msg["From"] = f"{SENDER_NAME} <{SMTP_FROM}>"
        msg["To"] = to_addr
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
            server.starttls()
            if SMTP_USER:
                server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM, [to_addr], msg.as_string())
        return ""
    except Exception as exc:
        return str(exc)

@app.get("/")
def member_page():
    conn = db()
    visitor, is_new = get_visitor()
    tries = visitor_tries(conn, visitor)
    conn.close()

    if tries >= MAX_TRIES:
        body = """
        <div class="card">
            <h1>Vault locked</h1>
            <p class="sub">Too many wrong attempts. Please contact the agency so they can check and unlock your access.</p>
        </div>
        """
        resp = make_response(page(body))
        if is_new:
            resp.set_cookie("hvv", visitor, httponly=True, samesite="Lax")
        return resp

    body = """
    <div class="card">
        <div class="vault-icon">🗂️🔐</div>
        <h1>Heather Cheny &mdash; Sourcing Vault</h1>
        <p class="sub">Enter your two codes to view the current items list.</p>
        <form method="post" action="/check">
            <label>Code 1</label>
            <input type="text" name="c1" autocomplete="off" required>
            <label>Code 2</label>
            <input type="text" name="c2" autocomplete="off" required>
            <button type="submit">Enter vault</button>
        </form>
    </div>
    """
    resp = make_response(page(body))
    if is_new:
        resp.set_cookie("hvv", visitor, httponly=True, samesite="Lax")
    return resp

@app.post("/check")
def check():
    conn = db()
    visitor, is_new = get_visitor()
    tries = visitor_tries(conn, visitor)
    if tries >= MAX_TRIES:
        conn.close()
        return redirect(url_for("member_page"))

    c1 = norm(request.form.get("c1"))
    c2 = norm(request.form.get("c2"))

    row = conn.execute(
        "SELECT * FROM members WHERE UPPER(REPLACE(code1,' ',''))=? AND UPPER(REPLACE(code2,' ',''))=?",
        (c1, c2),
    ).fetchone()

    now = time.time()
    if row:
        conn.execute(
            "INSERT INTO attempts(visitor,code1_in,code2_in,result,member_name,created) VALUES(?,?,?,?,?,?)",
            (visitor, c1, c2, "right", row["name"], now),
        )
        conn.commit()
        conn.close()
        resp = make_response(redirect(url_for("vault", mid=row["id"], tok=vault_token(row["id"]))))
        if is_new:
            resp.set_cookie("hvv", visitor, httponly=True, samesite="Lax")
        return resp
    else:
        conn.execute(
            "INSERT INTO attempts(visitor,code1_in,code2_in,result,member_name,created) VALUES(?,?,?,?,?,?)",
            (visitor, c1, c2, "wrong", "", now),
        )
        conn.commit()
        conn.close()
        resp = make_response(redirect(url_for("member_page")))
        if is_new:
            resp.set_cookie("hvv", visitor, httponly=True, samesite="Lax")
        return resp

@app.get("/vault")
def vault():
    mid = request.args.get("mid", "")
    tok = request.args.get("tok", "")
    if not mid.isdigit() or vault_token(mid) != tok:
        abort(403)

    conn = db()
    member = conn.execute("SELECT * FROM members WHERE id=?", (mid,)).fetchone()
    if not member:
        conn.close()
        abort(403)

    groups = {}
    for key, label in STATUSES:
        rows = conn.execute("SELECT * FROM items WHERE status=? ORDER BY updated DESC", (key,)).fetchall()
        groups[key] = rows
    conn.close()

    sections = ""
    for key, label in STATUSES:
        rows = groups[key]
        if not rows:
            sections += f"<h2>{html.escape(label)}</h2><p class='sub'>Nothing here right now.</p>"
            continue
        items_html = "".join(
            f"<tr><td>{html.escape(r['name'])}</td><td>{html.escape(r['notes'] or '')}</td></tr>"
            for r in rows
        )
        sections += f"""
        <h2>{html.escape(label)}</h2>
        <table><tr><th>Item</th><th>Notes</th></tr>{items_html}</table>
        """

    body = f"""
    <div class="card">
        <h1>Welcome, {html.escape(member['name'])}</h1>
        <p class="sub">Here is the current sourcing list.</p>
        {sections}
    </div>
    """
    return page(body, wide=True)

# ---------------- Admin ----------------

@app.get("/admin/login")
def admin_login():
    body = """
    <div class="card">
        <h1>Admin login</h1>
        <form method="post" action="/admin/login">
            <label>Username</label>
            <input type="text" name="u" required>
            <label>Password</label>
            <input type="password" name="p" required>
            <button type="submit">Log in</button>
        </form>
    </div>
    """
    return page(body)

@app.post("/admin/login")
def admin_login_post():
    u = request.form.get("u", "")
    p = request.form.get("p", "")
    if u == ADMIN_USER and p == ADMIN_PASS:
        resp = make_response(redirect(url_for("admin")))
        resp.set_cookie("hvadmin", admin_token(), httponly=True, samesite="Lax")
        return resp
    body = "<div class='card'><p class='msg-bad'>Wrong username or password.</p><p><a href='/admin/login'>Try again</a></p></div>"
    return page(body)

@app.get("/admin")
@require_admin
def admin():
    conn = db()
    members = conn.execute("SELECT * FROM members ORDER BY created DESC").fetchall()
    items = conn.execute("SELECT * FROM items ORDER BY updated DESC").fetchall()
    attempts = conn.execute("SELECT * FROM attempts ORDER BY created DESC LIMIT 300").fetchall()
    conn.close()

    members_rows = "".join(
        f"<tr><td>{html.escape(m['name'])}</td><td>{html.escape(m['code1'])}</td><td>{html.escape(m['code2'])}</td><td>{html.escape(m['email'] or '')}</td></tr>"
        for m in members
    ) or "<tr><td colspan='4' class='sub'>No members yet.</td></tr>"

    status_opts = "".join(f"<option value='{k}'>{v}</option>" for k, v in STATUSES)
    items_rows = ""
    for it in items:
        opts = "".join(
            f"<option value='{k}'{' selected' if k==it['status'] else ''}>{v}</option>" for k, v in STATUSES
        )
        items_rows += f"""
        <tr class="item-row">
            <td>{html.escape(it['name'])}</td>
            <td><span class="pill pill-{it['status']}">{STATUS_LABEL.get(it['status'],it['status'])}</span></td>
            <td>{html.escape(it['notes'] or '')}</td>
            <td>
                <form method="post" action="/admin/item_status">
                    <input type="hidden" name="id" value="{it['id']}">
                    <select name="status">{opts}</select>
                    <button class="small" type="submit">Update</button>
                </form>
            </td>
            <td>
                <form method="post" action="/admin/item_delete" onsubmit="return true;">
                    <input type="hidden" name="id" value="{it['id']}">
                    <button class="small danger" type="submit">Remove</button>
                </form>
            </td>
        </tr>
        """
    if not items:
        items_rows = "<tr><td colspan='5' class='sub'>No items yet.</td></tr>"

    att_rows = ""
    for a in attempts:
        cls = "msg-ok" if a["result"] == "right" else "msg-bad"
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(a["created"]))
        unlock_btn = f"""
        <form method="post" action="/admin/unlock_visitor">
            <input type="hidden" name="visitor" value="{a['visitor']}">
            <button class="small" type="submit">Unlock this visitor</button>
        </form>
        """
        att_rows += f"""
        <tr>
            <td>{ts}</td>
            <td class="{cls}">{a['result'].upper()}</td>
            <td>{html.escape(a['code1_in'])}</td>
            <td>{html.escape(a['code2_in'])}</td>
            <td>{html.escape(a['member_name'])}</td>
            <td>{a['visitor'][:8]}</td>
            <td>{unlock_btn}</td>
        </tr>
        """
    if not attempts:
        att_rows = "<tr><td colspan='7' class='sub'>No attempts yet.</td></tr>"

    body = f"""
    <div class="topbar"><h1>Heather Cheny Vault — Admin</h1><div><a href="/admin/email">✉️ Email clients</a><a href="/admin/logout">Log out</a></div></div>

    <div class="card">
        <h2 style="margin-top:0">Add a member</h2>
        <form method="post" action="/admin/add_member">
            <label>Name</label>
            <input type="text" name="name" required>
            <label>Email (optional, needed to use "Email clients")</label>
            <input type="email" name="email">
            <label>Code 1</label>
            <input type="text" name="c1" required>
            <label>Code 2</label>
            <input type="text" name="c2" required>
            <button type="submit">Add member</button>
        </form>
        <h2>Members</h2>
        <table><tr><th>Name</th><th>Code 1</th><th>Code 2</th><th>Email</th></tr>{members_rows}</table>
    </div>

    <div class="card">
        <h2 style="margin-top:0">Add an item</h2>
        <form method="post" action="/admin/add_item">
            <label>Item name</label>
            <input type="text" name="name" required>
            <label>Status</label>
            <select name="status">{status_opts}</select>
            <label>Notes (optional)</label>
            <input type="text" name="notes">
            <button type="submit">Add item</button>
        </form>
        <h2>Items</h2>
        <table><tr><th>Item</th><th>Status</th><th>Notes</th><th></th><th></th></tr>{items_rows}</table>
    </div>

    <div class="card">
        <h2 style="margin-top:0">All attempts</h2>
        <table><tr><th>Time</th><th>Result</th><th>Code 1 typed</th><th>Code 2 typed</th><th>Matched name</th><th>Visitor</th><th></th></tr>{att_rows}</table>
    </div>
    """
    return page(body, wide=True)

@app.get("/admin/logout")
def admin_logout():
    resp = make_response(redirect(url_for("admin_login")))
    resp.set_cookie("hvadmin", "", expires=0)
    return resp

@app.post("/admin/add_member")
@require_admin
def admin_add_member():
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip()
    c1 = request.form.get("c1", "").strip()
    c2 = request.form.get("c2", "").strip()
    if name and c1 and c2:
        conn = db()
        conn.execute(
            "INSERT INTO members(name,code1,code2,email,created) VALUES(?,?,?,?,?)",
            (name, c1, c2, email, time.time()),
        )
        conn.commit()
        conn.close()
    return redirect(url_for("admin"))

@app.post("/admin/add_item")
@require_admin
def admin_add_item():
    name = request.form.get("name", "").strip()
    status = request.form.get("status", "needed")
    notes = request.form.get("notes", "").strip()
    if name:
        conn = db()
        now = time.time()
        conn.execute(
            "INSERT INTO items(name,status,notes,created,updated) VALUES(?,?,?,?,?)",
            (name, status, notes, now, now),
        )
        conn.commit()
        conn.close()
    return redirect(url_for("admin"))

@app.post("/admin/item_status")
@require_admin
def admin_item_status():
    iid = request.form.get("id", "")
    status = request.form.get("status", "needed")
    if iid.isdigit():
        conn = db()
        conn.execute("UPDATE items SET status=?, updated=? WHERE id=?", (status, time.time(), iid))
        conn.commit()
        conn.close()
    return redirect(url_for("admin"))

@app.post("/admin/item_delete")
@require_admin
def admin_item_delete():
    iid = request.form.get("id", "")
    if iid.isdigit():
        conn = db()
        conn.execute("DELETE FROM items WHERE id=?", (iid,))
        conn.commit()
        conn.close()
    return redirect(url_for("admin"))

@app.post("/admin/unlock_visitor")
@require_admin
def admin_unlock_visitor():
    visitor = request.form.get("visitor", "")
    if visitor:
        conn = db()
        conn.execute(
            "INSERT INTO unlocks(visitor,cleared) VALUES(?,?) ON CONFLICT(visitor) DO UPDATE SET cleared=excluded.cleared",
            (visitor, time.time()),
        )
        conn.commit()
        conn.close()
    return redirect(url_for("admin"))

# ---------------- Email clients (up to 10 at a time) ----------------

@app.get("/admin/email")
@require_admin
def admin_email():
    conn = db()
    members = conn.execute("SELECT * FROM members WHERE COALESCE(email,'') != '' ORDER BY name").fetchall()
    recent = conn.execute("SELECT * FROM sent_emails ORDER BY created DESC LIMIT 15").fetchall()
    conn.close()

    member_opts = "".join(
        f"<label style='display:flex;gap:8px;align-items:center;font-weight:400;'><input type='checkbox' name='pick' value='{html.escape(m['email'], quote=True)}' style='width:auto;margin:0;'> {html.escape(m['name'])} &lt;{html.escape(m['email'])}&gt;</label>"
        for m in members
    ) or "<p class='sub'>No members have an email saved yet. Add one below, or add an email to a member first.</p>"

    smtp_ready = bool(SMTP_HOST and SMTP_FROM)
    smtp_warning = "" if smtp_ready else "<p class='msg-bad'>Email is not set up yet — the SMTP settings are missing. Ask whoever manages this site's hosting to add them.</p>"

    recent_rows = ""
    for r in recent:
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created"]))
        ok_n = len([x for x in r["sent_ok"].split(",") if x]) if r["sent_ok"] else 0
        fail_n = len([x for x in r["sent_failed"].split("||") if x]) if r["sent_failed"] else 0
        recent_rows += f"<tr><td>{ts}</td><td>{html.escape(r['subject'])}</td><td>{ok_n} sent{', ' + str(fail_n) + ' failed' if fail_n else ''}</td></tr>"
    if not recent:
        recent_rows = "<tr><td colspan='3' class='sub'>No emails sent yet.</td></tr>"

    body = f"""
    <div class="topbar"><h1>Email clients</h1><a href="/admin">&larr; Back to admin</a></div>
    {smtp_warning}
    <div class="card">
        <p class="sub">Send the same email to up to {MAX_EMAIL_RECIPIENTS} people at once. Each person only sees their own address, not the others.</p>
        <form method="post" action="/admin/email/send">
            <h2 style="margin-top:0">Pick from saved members</h2>
            {member_opts}
            <label>Or type other email addresses (one per line, up to {MAX_EMAIL_RECIPIENTS} in total with any picked above)</label>
            <textarea name="extra_emails" rows="3" placeholder="someone@example.com"></textarea>
            <label>Subject</label>
            <input type="text" name="subject" required>
            <label>Message</label>
            <textarea name="message" rows="8" required placeholder="Write your message here..."></textarea>
            <p class="field-help">Sent as plain text, one email per person.</p>
            <button type="submit"{' disabled' if not smtp_ready else ''}>Send</button>
        </form>
    </div>
    <div class="card">
        <h2 style="margin-top:0">Recently sent</h2>
        <table><tr><th>Time</th><th>Subject</th><th>Result</th></tr>{recent_rows}</table>
    </div>
    """
    return page(body, wide=True)

@app.post("/admin/email/send")
@require_admin
def admin_email_send():
    picked = request.form.getlist("pick")
    extra_raw = request.form.get("extra_emails", "")
    extra = [e.strip() for e in re.split(r"[\n,;]+", extra_raw) if e.strip()]
    subject = request.form.get("subject", "").strip()
    message = request.form.get("message", "").strip()

    seen, recipients = set(), []
    for addr in picked + extra:
        a = addr.strip()
        if a and a.lower() not in seen and is_valid_email(a):
            seen.add(a.lower())
            recipients.append(a)
    recipients = recipients[:MAX_EMAIL_RECIPIENTS]

    if not recipients or not subject or not message:
        body = "<div class='card'><p class='msg-bad'>Please pick or type at least one valid email address, and fill in the subject and message.</p><p><a href='/admin/email'>&larr; Back</a></p></div>"
        return page(body)

    ok, failed = [], []
    for addr in recipients:
        err = send_one_email(addr, subject, message)
        if err:
            failed.append((addr, err))
        else:
            ok.append(addr)

    conn = db()
    conn.execute(
        "INSERT INTO sent_emails(recipients,subject,sent_ok,sent_failed,created) VALUES(?,?,?,?,?)",
        (", ".join(recipients), subject, ",".join(ok), "||".join(f"{a}: {e}" for a, e in failed), time.time()),
    )
    conn.commit()
    conn.close()

    ok_html = f"<p class='msg-ok'>Sent to {len(ok)} of {len(recipients)}.</p>" if ok else ""
    fail_html = ""
    if failed:
        fail_items = "".join(f"<li>{html.escape(a)} — {html.escape(e)}</li>" for a, e in failed)
        fail_html = f"<p class='msg-bad'>Could not send to {len(failed)}:</p><ul>{fail_items}</ul>"

    body = f"""
    <div class="card">
        <h1>Email sent</h1>
        {ok_html}{fail_html}
        <p><a href="/admin/email">&larr; Send another</a> &nbsp; <a href="/admin">Back to admin</a></p>
    </div>
    """
    return page(body)

init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8912))
    app.run(host="0.0.0.0", port=port)
