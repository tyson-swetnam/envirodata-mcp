#!/usr/bin/env python3
"""Read-only authenticated capture of EnviroData-NM (plan step 2, sections A-C).

- Sequential, ~1 req/s, never follows redirects.
- Credentials from .env; never printed or saved. Cookie VALUES never saved.
- Username/email/password redacted from every saved body.
- Only POSTs: /auth/login, /auth/logout, and query-only /ogc/identify, /ogc/geometry.
"""
import http.cookiejar, json, os, re, sys, time, urllib.error, urllib.request

ENV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env")
OUT = sys.argv[1]  # output dir for redacted captures (keep it outside the repo)
BASE = "https://envirodata-nm.unm.edu"
UA = "envirodata-mcp-eval/0.1"

creds = {}
for line in open(ENV):
    line = line.strip()
    if "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        creds[k.strip()] = v.strip().strip('"').strip("'")
USER, PW = creds["ENVIRODATA_USERNAME"], creds["ENVIRODATA_PASSWORD"]
SECRETS = [s for s in {USER, PW} if s]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def redact(s: str) -> str:
    for sec in SECRETS:
        s = s.replace(sec, "[REDACTED]")
    return EMAIL_RE.sub("[EMAIL]", s)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


jar = http.cookiejar.CookieJar()
auth_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect)
anon_opener = urllib.request.build_opener(NoRedirect)
_last = [0.0]
log = []


def req(name, method, path, body=None, ctype=None, auth=True, headers=None, save=True, maxbytes=3_000_000):
    wait = 1.0 - (time.monotonic() - _last[0])
    if wait > 0:
        time.sleep(wait)
    h = {"User-Agent": UA, "Accept": "application/json, text/html;q=0.9, */*;q=0.5"}
    if ctype:
        h["Content-Type"] = ctype
    h.update(headers or {})
    data = body.encode() if isinstance(body, str) else body
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    t0 = time.monotonic()
    try:
        resp = (auth_opener if auth else anon_opener).open(r, timeout=60)
        status, hdrs, raw = resp.status, resp.headers, resp.read(maxbytes)
    except urllib.error.HTTPError as e:
        status, hdrs, raw = e.code, e.headers, e.read(maxbytes)
    _last[0] = time.monotonic()
    ms = int((time.monotonic() - t0) * 1000)
    ct = hdrs.get("Content-Type")
    set_cookies = []
    for sc in hdrs.get_all("Set-Cookie") or []:
        name_, _, rest = sc.partition("=")
        flags = [p.strip() for p in rest.split(";")[1:]]
        set_cookies.append({"name": name_, "flags": flags})
    is_text = ct is None or any(x in (ct or "") for x in ("json", "text", "html", "xml", "javascript"))
    text = redact(raw.decode("utf-8", "replace")) if is_text else None
    fname = None
    if save and text is not None:
        ext = "json" if ct and "json" in ct else "html"
        fname = f"{name}.{ext}"
        open(f"{OUT}/{fname}", "w").write(text)
    entry = {"name": name, "method": method, "path": redact(path), "auth": auth, "status": status,
             "content_type": ct, "location": redact(hdrs.get("Location") or ""), "bytes": len(raw),
             "content_disposition": hdrs.get("Content-Disposition"), "content_range": hdrs.get("Content-Range"),
             "ms": ms, "set_cookie": set_cookies, "file": fname}
    log.append(entry)
    print(f"{status} {method} {redact(path)} auth={auth} {ct} {len(raw)}B {ms}ms {entry['location']}", flush=True)
    j = None
    if text and ct and "json" in ct:
        try:
            j = json.loads(text)
        except ValueError:
            pass
    return status, text, j


# ---- A. login ----
s, t, j = req("A01_login", "POST", "/auth/login", json.dumps({"username": USER, "password": PW}),
              "application/json", save=True)
print("login body:", (t or "")[:300])
print("cookies in jar:", [(c.name, c.secure, c.expires is not None, c.has_nonstandard_attr("HttpOnly")) for c in jar])
if s != 200:
    json.dump(log, open(f"{OUT}/log.json", "w"), indent=1)
    sys.exit("login failed; stopping")

req("A02_home", "GET", "/")
req("A03_profile", "GET", "/auth/profile")

# ---- B. read-only GETs ----
req("B01_explore", "GET", "/explore/")
req("B02_ogc_layers", "GET", "/ogc/layers")
_, _, projects = req("B03_user_projects", "GET", "/explore/api/user-projects")
_, _, reports = req("B04_reports", "GET", "/explore/api/reports")
req("B05_projects_page", "GET", "/projects/")
_, _, saved = req("B06_saved_maps", "GET", "/projects/api/saved-maps")
req("B07_data", "GET", "/data/")

# dependent GETs on the first item of each list (if any)
def first_id(obj, keys=("id",)):
    if isinstance(obj, dict):
        for v in obj.values():
            if isinstance(v, list):
                obj = v
                break
    if isinstance(obj, list) and obj and isinstance(obj[0], dict):
        for k in keys:
            if k in obj[0]:
                return obj[0][k]
    return None

pid = first_id(projects)
if pid is not None:
    req("B08_project_detail", "GET", f"/projects/{pid}/detail")
    req("B09_project_page", "GET", f"/projects/{pid}")
tid = None
if isinstance(reports, dict):
    own = [r for r in reports.get("reports", []) if r.get("is_own")] or reports.get("reports", [])
    tid = own[0]["id"] if own else None
if tid is not None:
    req("B10_template_edit", "GET", f"/projects/reports/{tid}/edit")
uuid = first_id(saved, ("uuid",))
if uuid:
    req("B11_saved_map_auth", "GET", f"/projects/api/saved-maps/by-uuid/{uuid}")
    req("B12_saved_map_anon", "GET", f"/projects/api/saved-maps/by-uuid/{uuid}", auth=False)

# blocked download with the session: 1-byte Range
req("B13_blocked_dl_298", "GET", "/data/download/layer/298?format=geojson", headers={"Range": "bytes=0-0"})

# secure layers, if the logged-in explore page shows any
exp = open(f"{OUT}/B01_explore.html").read() if any(e["name"] == "B01_explore" and e["file"] for e in log) else ""
sec_ids = sorted(set(re.findall(r'data-secure-layer-id="(\d+)"', exp)))
print("secure layer ids:", sec_ids)
if sec_ids:
    req("B14_secure_layer", "GET", f"/explore/api/secure-layer/{sec_ids[0]}/geojson?bbox=-106.66,35.07,-106.64,35.09",
        maxbytes=200_000)

# session-expiry behaviour on GET API routes (no cookie)
req("B15_noauth_user_projects", "GET", "/explore/api/user-projects", auth=False, save=False)
req("B16_noauth_projects_page", "GET", "/projects/", auth=False, save=False)

# ---- C. query-only POSTs, with and without session ----
ident = json.dumps({"lon": -106.65, "lat": 35.08, "buffer_meters": 50, "layers": ["nm_counties_counties"]})
req("C01_identify_auth", "POST", "/ogc/identify", ident, "application/json")
req("C02_identify_anon", "POST", "/ogc/identify", ident, "application/json", auth=False)
geo = json.dumps({"ids": [1, 2]})
req("C03_geometry_auth", "POST", "/ogc/geometry/air_facilities_major_title_v", geo, "application/json")
req("C04_geometry_anon", "POST", "/ogc/geometry/air_facilities_major_title_v", geo, "application/json", auth=False)

# ---- logout ----
req("Z01_logout", "POST", "/auth/logout", "", "application/json")
req("Z02_after_logout_projects", "GET", "/explore/api/user-projects", save=False)
jar.clear()
json.dump(log, open(f"{OUT}/log.json", "w"), indent=1)
print("done; cookie jar cleared (in-memory only)")
