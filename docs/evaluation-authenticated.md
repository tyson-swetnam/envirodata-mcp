# EnviroData-NM: authenticated evaluation for MCP server design

This document adds to `docs/evaluation.md`, the anonymous evaluation. It records what a normal logged-in account can see and call. The capture was read-only: a login, a set of GETs, two read-only-in-effect POSTs and a logout. The analysis afterwards was done offline from the saved files, with no further network requests.

**The account.** Role list `["user"]` and a numeric user id. It has 0 projects, 0 shared projects, 0 own report templates and 0 saved maps. It can see 1 report template: `{"id":4,"name":"Default Project Report","section_count":43,"is_own":false}`.

**Evidence references.** File names refer to the capture folder (`auth/`):
- `B01` = `B01_explore.html`, `B05` = `B05_projects_page.html`, `B07` = `B07_data.html`, `A02` = `A02_home.html`, `A03` = `A03_profile.html`.
- `x_explore`, `x_data` and `home` are the anonymous captures.
- `log.json <ID>` refers to an entry in the capture log.
- `eval.md:N` is a line in `docs/evaluation.md`.

**Confidence labels.**
- **Observed**: a response was captured.
- **JS**: read from the client code. Request shapes are reliable; response shapes are what the client reads.
- **Inferred**: neither of the above.

---

## 1. Summary: what logging in changes

**What changes**
- **The Projects area becomes usable.** `/projects/` grows from a 64.5 KB login-message page to a 177 KB app with four tabs (My Projects, Shared with Me, Report Templates, Saved Maps) and about 75 KB of inline JS. That JS calls about 25 `/projects/*` endpoints: projects, revisions, documents, sharing, ownership transfer, template CRUD and saved-map CRUD. None of these endpoints appear in any public page (log.json B05, B16; B05:2849-4656).
- **The user JSON APIs answer.** Logged in, they return 200 JSON:
  - `/explore/api/user-projects` returns `[]`
  - `/explore/api/reports` returns 1 template
  - `/projects/api/saved-maps` returns `[]`

  Without a session, `/explore/api/user-projects` returns 302 to `/auth/login?next=...` (log.json B03, B04, B06, B15, Z02).
- **Explore shows two more panels:**
  - "Generate a Report": template report, Quick Report, save-as-template, and AOI tools including "Use Project AOI".
  - "Save & Share Map".

  Explore also gains a "My Projects" nav link and a profile link with logout (B01:2396, 2781-2782, 2798-2890, 15030-15071).
- **Account pages.** `/auth/profile` returns 200 (read-only display) and links to `/auth/profile/edit` (A03:797).

**What does not change**
- **Same layer catalog.** `/ogc/layers` returns the same 152 tables. Explore renders the same 140 `.data-layer-checkbox` elements and 0 `.secure-layer-checkbox` elements; `secureLayers = {}` in both pages (B01:16564; B02 has 152 layers).
- **The Explore JavaScript is byte-for-byte the same as the anonymous page.** All 6 differences are server-rendered HTML. The anonymous page already contains every authenticated function and endpoint string, so no endpoint appears only in the logged-in page. The diff is in `scratchpad/analysis/explore.diff`.
- **Blocked downloads stay blocked.** `GET /data/download/layer/298?format=geojson` returns 403 "Downloads are disabled for this layer", with or without login (log.json B13).
- **Identify and geometry are public.** `POST /ogc/identify` and `POST /ogc/geometry/{layer}` return byte-identical 200 bodies with and without a session (log.json C01=C02, C03=C04, checked with `cmp`).
- **The `/data/` catalog is unchanged.** Only the nav differs. `DB_CARDS` (6 cards) and `SEARCH_INDEX` (201 entries) are identical, and there are no admin controls (B07 vs x_data diff: lines 1126-1127, 1511-1512 only).
- **No Terms gate.** The profile shows "Accepted Terms: No" (A03:842-845), yet every user API answered 200.
- **No CSRF token anywhere.** The `session` cookie alone authorizes every POST, PATCH, PUT and DELETE. A grep for `csrf`, `X-Requested` and `credentials:` returns 0 matches in B01, B05, A02 and B07.

**Main design consequences**
- Login is worth adding only for projects, report jobs, report templates and saved maps. It does not unlock data.
- There is **no project-delete endpoint** in the UI. The state-changing test plan in eval.md §9.2 D must therefore assume that a test project cannot be removed (see §8.3).

---

## 2. Capture method and evidence

**Method.** `tools/auth_capture.py` ran once with credentials from environment variables:
- one login POST, then GETs, two read-only POSTs (C01-C04), then a logout POST;
- no redirects followed; every `Set-Cookie` attribute recorded (auth_capture.py:65-67);
- usernames and emails redacted from the saved bodies.

**Analysis.** Offline only:
- grep, sed and `python3 -I` over the saved files;
- diffs against the anonymous captures, with base64 blobs normalized out (`scratchpad/analysis/`).

**Data hygiene.** The profile capture `A03_profile.html` was only partly redacted, so it was deleted after analysis. The capture script is `scripts/auth_capture.py`.

### Request log (log.json, 20 entries)

| ID | Request | Session | Status | Type / size | Notes |
|---|---|---|---|---|---|
| A01 | POST `/auth/login` | sets | 200 | JSON, 134 B | Body `{message, status:"success", user:{id, username, email, roles:["user"]}}`. Sets `session` with flags `HttpOnly; Path=/` only. 177 ms. |
| A02 | GET `/` | yes | 200 | HTML, 55 KB | Adds a My Projects link and card; the login form is removed. |
| A03 | GET `/auth/profile` | yes | 200 | HTML, 52 KB | Read-only profile. Contains PII (see warning above). |
| B01 | GET `/explore/` | yes | 200 | HTML, 1.29 MB | Report and Save-Map panels; JS identical to the anonymous page. |
| B02 | GET `/ogc/layers` | yes | 200 | JSON, 58 KB | 152 layers, same as anonymous. |
| B03 | GET `/explore/api/user-projects` | yes | 200 | JSON, 3 B | `[]` |
| B04 | GET `/explore/api/reports` | yes | 200 | JSON, 128 B | `{reports:[{id:4, ..., section_count:43, is_own:false}]}` |
| B05 | GET `/projects/` | yes | 200 | HTML, 177 KB | Full projects app; all lists empty. |
| B06 | GET `/projects/api/saved-maps` | yes | 200 | JSON, 3 B | `[]` |
| B07 | GET `/data/` | yes | 200 | HTML, 200 KB | Same as anonymous apart from the nav. |
| B10 | GET `/projects/reports/4/edit` | yes | **404** | Werkzeug HTML | Template 4 is not owned by this user. |
| B13 | GET `/data/download/layer/298?format=geojson` | yes | **403** | Werkzeug HTML | "Downloads are disabled for this layer" |
| B15 | GET `/explore/api/user-projects` | no | **302** | → `/auth/login?next=%2Fexplore%2Fapi%2Fuser-projects` | Also sets a new `session` cookie. 5249 ms (outlier). |
| B16 | GET `/projects/` | no | 200 | HTML, 64.5 KB | Body not saved. Login message, not a redirect. |
| C01 / C02 | POST `/ogc/identify` | yes / no | 200 / 200 | JSON, 94 B | Byte-identical. |
| C03 / C04 | POST `/ogc/geometry/air_facilities_major_title_v` | yes / no | 200 / 200 | JSON, 169 B | Byte-identical. |
| Z01 | POST `/auth/logout` | yes | 200 | JSON, 51 B | `{message:"Logout successful", status:"success"}`. Clears the cookie with `Expires=1970; Max-Age=0`. |
| Z02 | GET `/explore/api/user-projects` | after logout | **302** | → `/auth/login?next=...` | Also sets a new `session` cookie. |

No response carried `Content-Disposition` or `Content-Range`.

---

## 3. Session and auth for an MCP client

**Login**
- Send `POST /auth/login` with `Content-Type: application/json` and body `{"username": <username or email>, "password": <str>}` (A02:1146-1170).
  - The form label says "E-mail or username" (home:928). Whether the server accepts an email is untested.
- Success means HTTP 200 **and** `status == "success"`. Keep `user.id` and `user.roles` (A01).
- Failure: the JS reads `data.error` (A02:1163), so the body is probably `{error}`. The status code is unobserved.
- The login form exists only on some anonymous pages: home, terms and help. On `/data/` and `/explore/` the anonymous nav only links to `/`. The MCP calls the API directly, so this does not matter to it.

**Session cookie**
- One cookie, named `session`. Flags: `HttpOnly; Path=/`.
  - No `Secure`, `SameSite`, `Expires` or `Max-Age`.
  - No `remember_token` (log.json A01).
- The server-side lifetime is unknown.
- The server also sets `session` on anonymous 302s to the login page (B15, Z02). **A `Set-Cookie` header is not proof of login.**

**Detecting an expired session**
- Call the JSON APIs with redirects disabled. A 302 whose `Location` starts with `/auth/login` means the session has expired: log in again once, then retry once.
- This 302 behaviour was observed only on `/explore/api/user-projects` (B15, Z02) and `/auth/profile` (eval.md:64). Do not assume every protected route behaves this way.
- `/projects/` returns **200** without a session (B16), so it cannot be used as a probe.
- The cheapest probe is `GET /explore/api/user-projects`: about 60-180 ms and 3 bytes for an empty account.
- The browser follows redirects silently, so in the UI an expired session shows up as JSON parse errors. The MCP client must not follow redirects.

**CSRF and headers.** None needed. The JS sends only `Content-Type: application/json` for JSON bodies, or multipart `FormData`.

**Logout.** Send `POST /auth/logout` with `Content-Type: application/json` and an empty body. Expect `{status:"success"}` and a cookie-clearing header, then empty the cookie jar locally. Flask's signed client-side session may remain replayable after logout; this was not tested and should not be tested without approval.

**Roles.** `user.roles` in the login response is the only machine-readable role source.
- `"user"` is the only value observed.
- `"admin"` is implied only by template and JS comments (B07:1522; B01:16561, 22477-22479).
- None of the saved pages contains a client-side role check (0 matches for `roles|is_admin|has_role|current_user`). Role gating happens in the server-side templates.
- Projects have separate per-project roles: the owner plus `viewer` or `editor` shares (B05:2770-2772).

**Transport.** Because the cookie lacks `Secure`, always use https. Rewrite or refuse the site's http:// 308 redirects (eval.md:468-470).

**Credentials.** Take them from environment variables or a secret store. Keep the cookie jar in memory only. Never log the cookie value, the username or the email.

**Errors to normalize**
- Werkzeug HTML 403/404 pages (B10, B13).
- JSON `{error}`.
- 302 to login.
- HTML returned where JSON was expected.

---

## 4. Authenticated API reference

**State column.**
- `no`: read-only.
- `yes`: changes persistent state.
- `temp`: creates temporary server-side state but no record.

**Wrapper flag.** Unless noted, endpoints are called with `fetch` and the session cookie. "Success via `success`" means the UI checks a JSON `success` field, not the HTTP status.

### 4.1 Projects

| Method | Path | Request | Response | State | Evidence |
|---|---|---|---|---|---|
| GET | `/projects/` | Optional hash `#shared`, `#reports` or `#maps` picks the tab (client-side). | HTML. The lists (own projects, shared projects, own templates, saved maps) are **server-rendered**; no JSON list fetch. Anonymous: 200 login message. | no | log.json B05, B16; B05:2528-2606, 4467-4501 |
| GET | `/explore/api/user-projects` | none | `[{id, title}]`. Observed `[]`; item shape from JS. 302 to login without a session. | no | log.json B03, B15, Z02; B01:21579-21628; B01:21792 |
| GET | `/projects/status` | none | Object keyed by project id (string), **non-terminal projects only** (per a code comment): `{"<id>": {status, progress_percent, progress_step, progress_completed, progress_total}}`. A missing id is treated as complete. Never called for this account. | no | B05:4169-4222 (`pollStatuses`), 4138-4167 (`updateCardProgress`), comment around 4195-4203 |
| GET | `/projects/{id}/detail` | none | `{title, description, geometry (GeoJSON, EPSG:4326, AOI of the latest revision), status, can_edit, files:[File], revisions:[Revision] (newest first)}`. On non-OK, the UI shows "Error loading project details." or "Error loading project."; the card and file-reload paths fail silently. | no | B05:3653-3775, 3877-3927, 3943-3953, 4091-4135; B01:21656 |
| POST | `/projects/create` | JSON `{title (required, ≤255 in the form), description, geometries:[Polygon\|MultiPolygon, EPSG:4326, one per shape, not unioned]}`. Explore sends `description:''` and a single unioned geometry. | `{success, project_id?, error?}`. Success via `success`. Presumably starts the PDF/SHP/KMZ background job (help page, inferred). | **yes** | B05:3205-3248; B01:21737-21830 |
| PATCH | `/projects/{id}/update` | JSON `{title (required), description}` | `{success, title, description, error?}` | **yes** | B05:3566-3605. The Edit button is hidden when `!can_edit` (3697). |
| POST | `/projects/upload-aoi` | multipart `file`. Browser limit 25 MB. Accepts `.geojson .json .zip(shp) .kml .kmz .gpkg`. | `{success, error?, mode}`. `mode:'geometries'` adds `{geometries:[4326], vertex_count, crs_original, skipped_non_polygon}`. `mode:'layers'` adds `{temp_token, filename, layers:[{name, feature_count}]}`. Parses only; nothing is saved. | temp | B05:2618, 3335-3369, 3275-3328; B01:21153-21236, 20650-20770 |
| POST | `/projects/upload-aoi/layer` | JSON `{temp_token, layer_names:[str]}`. The projects page offers a layer picker; Explore always sends `[layers[0].name]`. | Same as the `geometries` mode above. | temp | B05:3385-3420; B01:21190-21198, 20689-20697 |
| — | *(project delete)* | — | **No endpoint, button or global function** exists in the page JS or markup. Populated card markup was not seen (0 projects). | — | grep of B05 for `delete`, `deleteProject` and `onclick` |

### 4.2 Revisions, outputs and documents

| Method | Path | Request | Response | State | Evidence |
|---|---|---|---|---|---|
| POST | `/projects/{id}/revise` | Same body as create. | `{success, error?}` | **yes** | B05:3221-3223, 3629-3651 (`startRevision`). The button shows only when `status ∈ {complete, done}` and `can_edit` (3690-3702). |
| POST | `/projects/{id}/revisions/{revision_number}/requeue` | No body. The URL uses `revision_number`, not a revision id. | `{success, error?}` | **yes** | B05:3720-3722, 3747-3765. The retry button depends **only** on `rev.status === 'error'`, with **no** `can_edit` check, so viewers see it too and only the server can refuse them. |
| GET | `{File.download_url}` | Link navigation. The URL pattern is server-built and has not been seen. | The file: PDF report, Shapefile zip, KMZ, attached PDFs, CSV or a user document. | no | B05:3615-3627 (`renderRevisionFiles`), 3856-3869 (`renderFileCard`), 4105-4117 (card pills: first file of each type pdf, shapefile, kmz) |
| POST | `/projects/{id}/files/upload` | multipart `file`. The page only offers `.pdf .doc .docx .xls .xlsx .ppt .pptx .csv .txt .png .jpg .jpeg`. No browser size check. | `{success, file?:{file_name,...}, error?}`. Fails if `!resp.ok \|\| !success`. | **yes** | B05:2680-2682, 2735-2740, 3956-3980, 4009-4060 (`triggerCardUpload`) |
| DELETE | `/projects/{id}/files/{file_id}` | none | `{success, error?}` | **yes** | B05:3983-4003. The × is shown only when `can_edit && file.deletable` (3863-3866). |
| POST | `/explore/api/add-file-to-project` | multipart `{project_id, file, filename, file_type}`. `file_type` is one of `report_pdf`, `map_pdf`, `csv`, `shapefile`; filenames as set by Explore (`report.pdf` or the Content-Disposition name, `<title>_<YYYY-MM-DD>.pdf`, `attributes_export.csv`, `attributes_export.zip`). | Any 2xx is success; the body is ignored. Non-2xx returns `{error}`. | **yes** | B01:21706-21734, 21852-21937, 22075-22103 |

### 4.3 Sharing (owner and editor controls; no client-side permission check)

| Method | Path | Request | Response | State | Evidence |
|---|---|---|---|---|---|
| GET | `/projects/search-users?q={q}` | `q` of at least 2 characters (the UI debounces 300 ms). | `[{id, username, email, name?}]`. **Returns other users' emails (PII).** | no | B05:4263-4284, 4384-4405 |
| GET | `/projects/{id}/shares` | none | `{owner:{username}, shares:[{id (share id), username, email, role}]}` | no | B05:4321-4381 |
| POST | `/projects/{id}/shares` | JSON `{user_id, role:'viewer'\|'editor'}` (default viewer) | `{success, error?}` | **yes** | B05:2770-2774, 4286-4319 |
| PATCH | `/projects/{id}/shares/{share_id}` | JSON `{role}` | Not read by the UI. | **yes** | B05:4357-4365 |
| DELETE | `/projects/{id}/shares/{share_id}` | none | `{success}` | **yes** | B05:4368-4377 |
| POST | `/projects/{id}/transfer-ownership` | JSON `{user_id}` | `{success, new_owner, error?}`. The old owner keeps editor access. | **yes, effectively irreversible** | B05:2787-2801, 4407-4437 |

The share and transfer modal is opened without any client-side `can_edit` or owner check (`openShareModal`, B05:4241). Server-side enforcement has not been observed.

### 4.4 Report templates

| Method | Path | Request | Response | State | Evidence |
|---|---|---|---|---|---|
| GET | `/explore/api/reports` | none | `{reports:[{id, name, description, section_count, is_own}]}` | no | log.json B04; B01:20786-20830 |
| POST | `/projects/api/reports` | JSON `{name (required, ≤255), description, status:'draft'\|'active'}` | Success = `res.ok`; the body is not read (maybe `{id}`). Error body `{error}`. | **yes** | B05:2819-2842, 4507-4552 |
| GET | `/projects/api/reports/{id}` | none | `{name, description, status}`. Error `{error}`; the text "Report not found" is the **client's fallback**, not a server body. | no | B05:4554-4568 |
| PUT | `/projects/api/reports/{id}` | JSON `{name, description, status}`. `active` = "visible in Explore when logged in". | Success = `res.ok`; else `{error}`. | **yes** | B05:4530-4533, 2833-2834 |
| DELETE | `/projects/api/reports/{id}` | none | Success = `res.ok`; else `{error}`. The confirm dialog says "Delete this report template and all its sections?" | **yes** | B05:4570-4584 |
| GET | `/projects/reports/{id}/edit` | none | HTML section editor (layer, fields, filters, style). **404 for a non-owned template.** Its JSON API is unknown. | no | log.json B10; B05:2844-2845 (comment) |
| POST | `/explore/api/quick-report/save` | JSON `{name (default 'My Report', trimmed, required), layer_ids, secure_layer_ids}` | `{report_id, edit_url?}` or `{error}`. The UI then navigates to `edit_url` or `/projects/reports/{id}/edit`. Creates a template **with sections**. | **yes** | B01:21429-21467 |

The Report Templates tab lists **own templates only**. Template 4 (`is_own:false`) appears in Explore's list but not in the tab, which showed its empty state (B05:2582-2584 vs B04).

### 4.5 Report jobs (template report and quick report)

| Method | Path | Request | Response | State | Evidence |
|---|---|---|---|---|---|
| POST | `/explore/api/reports/{template_id}/generate` | JSON `{bbox:"minLon,minLat,maxLon,maxLat" (string, extent of the AOI), aoi_geojson: bare Polygon\|MultiPolygon in 4326}` | 2xx `{job_id}`; non-2xx `{error}` | **yes** (server job) | B01:21243-21299 |
| POST | `/explore/api/quick-report/generate` | JSON `{bbox, aoi_geojson, layer_ids:[int>0, checked and visible DB layers], secure_layer_ids:[int>0]}`. The UI requires `layer_ids` **or** `secure_layer_ids` to be non-empty. | `{job_id, skipped?, error?}`. The UI requires `resp.ok && job_id`. | **yes** (server job) | B01:21350-21358, 21376-21426 |
| GET | `/explore/api/reports/jobs/{job_id}/status` | none | `{status, percent, current_step, completed_steps, total_steps, error}`. Only `done` and `error` are handled; any other value means keep polling. | no | B01:21487-21528 (`pollReportJob`) |
| GET | `/explore/api/reports/jobs/{job_id}/result` | none | PDF blob. Filename from Content-Disposition (`filename="?([^"]+)"?`), default `report.pdf`. | no | B01:21305-21334, 21361-21373 |

**How the UI builds and polls a job**
- **AOI.** The browser builds it with Turf:
  - Shapes are merged by sequential `turf.union`. If the union fails, the UI silently keeps only the **last** shape (B01:20833-20866).
  - Point and line buffers are in **feet**: `turf.buffer(..., {units:'feet'})` (B01:21000). The default is 1000. The input has min 100, but the code accepts any finite value above 0, falling back to 1000 (B01:20990-20993).
  - The server never receives the point, line or buffer distance, only the resulting polygon.
- **Polling.**
  - A chained 1000 ms `setTimeout` after each response.
  - At most 900 polls, counting failed ones.
  - 5 consecutive failures abort the job, and the failure counter resets on success.
  - Individual requests have no timeout.
- **Zero templates.** All AOI tools sit inside `#report-aoi-section`, which the UI hides when the template list is empty (B01:2820, 20820). Quick Report is then unreachable in the browser, although its buttons sit outside that section (B01:2884, 2887).

### 4.6 Saved maps

| Method | Path | Request | Response | State | Evidence |
|---|---|---|---|---|---|
| GET | `/projects/api/saved-maps` | none | JSON array (`[]` observed). Item fields are inferred: `{id, uuid, name, ...}`. | no | log.json B06; B05:4587-4641 (function parameters) |
| POST | `/projects/api/saved-maps` | JSON `{name, state}`. `state = {version:1, center_4326:[lon,lat], zoom, basemap:'satellite'\|'terrain'\|'topo'\|'streets'\|'lightgray'\|'natgeo'\|'osm', layers:[{id, visible, opacity}]}` covering **all 140** DB layer checkboxes, hidden ones included. | `{uuid, share_url?}` or `{error}`. The UI falls back to `origin + '/explore/?map=' + uuid`. | **yes** | B01:22180-22205 (`gatherMapState`), 22207-22245 (`saveCurrentMap`) |
| GET | `/projects/api/saved-maps/by-uuid/{uuid}` | none | `{state}`. Non-OK is ignored. An unknown uuid returns 404 JSON anonymously (eval.md:417). | no | B01:22264-22301 (`applySavedMapFromUrl`, which runs on anonymous and logged-in pages) |
| PUT | `/projects/api/saved-maps/{map_id}` | JSON `{name}` (non-empty) | Success = `res.ok`; else `{error}`. | **yes** | B05:4605-4625 (`renameSavedMap`) |
| DELETE | `/projects/api/saved-maps/{map_id}` | none | Success = `res.ok`; else `{error}`. The confirm dialog says "The shared link will stop working." | **yes** | B05:4627-4641 (`deleteSavedMap`) |
| GET | `/explore/?map={uuid}` | query | The Explore page restores the saved state. | no | B05:4587-4603 (`openSavedMap`, `copySavedMapLink`) |

Rename and delete use the numeric `id`; sharing and loading use the `uuid`. External layers, uploaded layers, secure layers, the AOI and annotations are **not** saved. Saved maps use **short** basemap keys, whereas `make-map` uses display names such as `'Esri World Topo'`; do not mix the two (B01:21985-21992).

### 4.7 Account and profile

| Method | Path | Request | Response | State | Evidence |
|---|---|---|---|---|---|
| POST | `/auth/login` | JSON `{username, password}` | 200 `{message:"Login successful", status:"success", user:{id, username, email, roles}}` plus the `session` cookie. Failure is probably `{error}` (status code unobserved). | session | log.json A01; A02:1146-1170 |
| POST | `/auth/logout` | JSON content type, empty body | 200 `{message:"Logout successful", status:"success"}`; cookie cleared. | session | log.json Z01; A02:1197-1215; B05:4885-4905 |
| POST | `/auth/reset_email` | JSON `{identifier}` | The UI checks only `res.ok` and always shows the same message. Sends an email. Not called. | **yes** (email) | A02:1260-1297 |
| GET | `/auth/profile` | none | HTML, read-only. Shows username, email, member since, account status, first and last name, organization, phone, fax, time zone, address, location and Accepted Terms. Anonymous: 302 to login. | no | log.json A03; A03:791-848; eval.md:64 |
| GET | `/auth/profile/edit` | none | Not captured. The submit endpoint is unknown. | no | A03:797 (link) |
| GET / POST | `/auth/signup`, `/auth/register` | Registration (see eval.md:459) | Not part of the authenticated capture. | yes | eval.md:38, 62, 459 |
| GET | `/terms` | none | HTML. No accept control was found, but only an anonymous copy is saved. | no | A02:758; pg_terms.html |

**Not found anywhere:** change-password (other than the reset email), change-email, delete-account, API-token, or accept-terms endpoints.

### 4.8 Other endpoints relevant to auth (unchanged by login, or admin-only)

| Method | Path | Notes | Evidence |
|---|---|---|---|
| POST | `/ogc/identify` | JSON `{lon, lat, buffer_meters, layers:[names]}` → `{results:{<layer>:[props]}}`. **Public**: identical with and without a session. | log.json C01, C02; B01:22572-22580 |
| POST | `/ogc/geometry/{layer}` | JSON `{ids:[...], aoi?}` → `{features:[{id, geometry}]}`. **Public.** The overlay path sends `ids` in batches of 1000 with 3 concurrent requests; the add-to-project and SHP path sends all ids (up to 50,000) in one request. | log.json C03, C04; B01:19630-19656, 19952-19980 |
| GET | `/data/download/layer/{id}?format=` | Blocked layers stay 403 after login. | log.json B13 |
| GET | `/explore/api/secure-layer/{id}/geojson?bbox=` | Admin-only according to JS comments. No secure layers are rendered for a user-role account. | B01:16561-16632, 22477-22479 |
| POST | `/explore/api/make-map` | GeoPDF. The panel is shown anonymously too; whether it needs login is untested. Needs a browser-rendered PNG. | B01:21953-22047; x_explore:14824 |
| POST/GET | `/data/update-icon/{id}`, `/data/list_uploads`, `/data/upload_image` | Admin JS ships to everyone, but no controls are rendered. `#uploadForm` is missing, so B07:2295 throws at load. | B07:2137-2192, 2295-2310 |

---

## 5. Data models and status enums

**Project** (from `/projects/{id}/detail`)
- Fields: `{title:str(≤255), description:str, geometry:GeoJSON 4326, status:ProjectStatus, can_edit:bool, files:[File], revisions:[Revision]}`.
- The id is an integer, used in URLs and in `data-project-id`.
- List items from `/explore/api/user-projects` are `{id, title}` (shape inferred from B01:21792).

**Revision**
- Fields: `{revision_number:int (1-based; used in the requeue URL), status:ProjectStatus, submit_date (parsed with new Date; ISO assumed), geometry:GeoJSON 4326, files:[File]}`.
- Ordered newest first; `revisions[0]` is the latest (B05:3703-3742, 3726).

**ProjectStatus**
- In the JS: `queued`, `in_progress`, `complete`, `done`, `error` (B05:3691, 3720, 3733, 3935, 4079).
- The CSS also styles `active` and `completed` (B05 CSS around 1087-1127); these may be legacy values.
- Terminal: `done`, `complete`, `error`.
- The UI shows Revise only from `complete` or `done`, and Requeue only from `error`.
- Display replaces `_` with a space.

**StatusPoll item** (a value in `/projects/status`)
- Fields: `{status, progress_percent:number, progress_step:str, progress_completed:int, progress_total:int}`.
- The label shows `(completed+1)/total`, so `progress_completed` is probably 0-based (B05:4138-4167).

**File**
- Fields: `{id:int, file_type, file_name, download_url (server-built), deletable:bool}` (B05:3856-3869).

**FileType**

| Value | Label (B05:3503, 3851) | Origin |
|---|---|---|
| `pdf` | PDF Report | Generated output |
| `shapefile` | Shapefile (SHP) | Generated output, **or** an attribute export attached from Explore (B01:21877-21921) |
| `kmz` | KMZ | Generated output |
| `report_pdf` | Explore Report (RPT) | Attached from Explore |
| `map_pdf` | Map PDF (MAP) | Attached from Explore |
| `csv` | CSV Export | Attached from Explore |
| `document` | Upper-cased file extension | User upload |

**AOI upload result**
- Fields: `{success, mode:'geometries'|'layers', geometries, vertex_count, crs_original, skipped_non_polygon, temp_token, filename, layers:[{name, feature_count}], error?}`.

**Share**
- Fields: `{id (share id), username, email, role:'viewer'|'editor'}`. The shares response also includes `owner:{username}`.
- Mapping `editor` to `can_edit` (edit metadata, revise, upload and delete documents) is an inference.
- After an ownership transfer, the old owner becomes an editor.

**User search result**
- Fields: `{id, username, email, name?}`. This is PII about other users.

**Report template**
- List item: `{id, name, description, section_count, is_own}`.
- Settings: `{name, description, status:'draft'|'active'}`.
- Sections: inferred only from leftover JS and CSS (B05:4453-4458, CSS 580-805). Each section has:
  - one layer;
  - selected fields;
  - filter groups, joined by OR between groups;
  - a style `{fill_color, stroke_color, stroke_width}`, default `{'#FFA500', '#FF8C00', 3}`.

  No section API is known.

**Report job**
- Status fields: `{status, percent, current_step, completed_steps, total_steps, error}`. Known status values: `done`, `error`; anything else means in progress.
- Result: a PDF with Content-Disposition.

**Saved map**
- Fields: `{id, uuid, name, ...}`, plus `state` as in §4.6.
- Share URL: `/explore/?map=<uuid>`.

**Layer ids**
- DB layers have positive ids from 17 to 332 (140 layers).
- Session-only external and uploaded layers get negative ids starting at -1 (B01:17137). They are never sent in report, saved-map or make-map payloads.

**Account**
- Login response: `{message, status, user:{id, username, email, roles:[str]}}`.
- Account roles observed: `user`. `admin` is implied only by comments.
- Project roles: owner, `viewer`, `editor`.

**Errors**
- Werkzeug HTML 403 and 404 (B10, B13).
- JSON `{error}`.
- 302 to `/auth/login?next=`.

**Browser-side constants**

| Constant | Value |
|---|---|
| AOI upload limit | 25 MB |
| Default buffer | 1000 ft (the AOI workspace on the projects page falls back to 2640) |
| Poll interval / cap | 1000 ms / 900 polls |
| Consecutive failures before abort | 5 |
| Rows for attribute export (`ATTR_EXPORT_MAX`) | 50,000 |
| Geometry batch size | 1000 ids, 3 concurrent requests (overlay path only) |

The client sets no limit on AOI area, vertex count or layer count.

---

## 6. Corrections to `docs/evaluation.md`

| Where | It says | It should say | Evidence |
|---|---|---|---|
| §5 intro (line 397) | Everything in §5 is inferred. | Login, logout, user-projects, reports, saved-maps list, the template-editor 404 and the public identify/geometry results are now **observed**. The rest is still taken from JS. | log.json |
| §5.1 "List my projects" | `[{id,title}]` | Confirmed `200 []`. With no session, or after logout, 302 to `/auth/login?next=...` **plus a new `session` cookie**. | B03, B15, Z02 |
| §5.1 "Project detail" | `{geometry, title, ...}` | `{title, description, geometry, status, can_edit, files[], revisions[]}` (§4.1). | B05:3653-3775 |
| §5.1 "Parse an AOI file" | Implied stateless. | Creates temporary server-side state (`temp_token`). The projects page offers a layer picker; Explore auto-picks the first layer. | B05:3298-3328; B01:21190 |
| §5.1 "Template editor" | HTML, not called. | **404 for a template the user does not own.** Only owners can reach it. | B10 |
| §5.1 "Save a map" / list | The list returns 302 (anonymous). | With a session: `200 []`. Rename is `PUT` and delete is `DELETE /projects/api/saved-maps/{id}` (numeric id, not uuid). | B06; B05:4605-4641 |
| §5.1 "Secure layer data" | Admin-only per a JS comment. | Confirmed in practice: a `user`-role account gets 0 secure layers, the same as anonymous. | B01:16564 |
| §5.1 (missing rows) | — | Add `/projects/status`, `revise`, `requeue`, `update`, `files/upload`, file delete, `search-users`, shares CRUD, `transfer-ownership`, `/projects/api/reports[/{id}]` CRUD, and saved-map PUT/DELETE (§4). | B05 |
| §5.2 Project lifecycle | Statuses Queued → In progress → Complete → Error; failed projects can be retried. | Values are `queued`, `in_progress`, `complete` **and** `done`, `error`. Retry is per revision (`POST .../revisions/{revision_number}/requeue`). Its button has no `can_edit` check. Revise only from complete or done. | B05:3691, 3720, 4079 |
| §5.2 Project lifecycle | (implied) projects can be deleted | **No delete-project endpoint** in the UI. | B05 grep |
| §5.2 Report templates | A template must be **Active** before it can be used. | Status is `draft` or `active`. `active` means "visible in Explore when logged in". Create, update and delete settings live on `/projects/api/reports`; sections live in the owner-only editor. | B05:2833-2834, 4507-4584 |
| §5.3 Session details | Unknown. | The cookie is named `session`. No `remember_token`. No `Secure`, `SameSite` or `Expires`. The lifetime is still unknown. **No Terms gate** ("Accepted Terms: No", yet the APIs return 200). | A01, A03:842-845, B03-B06 |
| §5.3 Layer visibility | Unknown. | Same 152 OGC tables and 140 UI layers; 0 secure layers. | B02, B01 |
| §5.3 POST auth | Unknown for identify and geometry. | `/ogc/identify` and `/ogc/geometry` are **public**. `make-map`, `upload-file-layer` and `upload-aoi` are still untested without a session. | C01-C04 |
| §5.3 Downloads | Unknown after login. | Layer 298 is still 403. | B13 |
| §6 Login | Success and failure inferred. | Success is observed (§3). Failure is still inferred. | A01 |
| §6 Detecting a lost session | "Protected GET routes return 302, including JSON APIs." | Observed only for `/explore/api/user-projects` and `/auth/profile`. Other routes are untested. | B15, Z02 |
| §8.3 `what_is_here` | Use `/ogc/identify` "if it proves to work anonymously". | It does, so it can be the primary backend. | C02 |
| §8.4 `list_projects` | `/projects/*` lists "once discovered". | There is no JSON list beyond `/explore/api/user-projects`. Whether that includes shared projects is unknown; status comes from `/projects/status` and `detail`. | B05 |
| §8.4 `parse_aoi_file` | "yes" (changes state). | temp only, not a record. | B05 |
| §9.1 Q2, Q4, Q5, Q6, Q8 | Open. | Answered or mostly answered above. Still open: the size limit on `ids`, the session lifetime, job status values, and the section API. | — |
| §9.2 D item 20 | "Delete the project if the UI allows it." | It does not (§8.3). | B05 |
| Addendum / data page | — | The `#uploadForm` handler throws for non-admins (site bug, cosmetic). | B07:2295 |

---

## 7. Updated MCP tool mapping (authenticated)

### 7.1 Read-only (no confirmation)

| Tool | Backing endpoint(s) | Notes |
|---|---|---|
| `whoami` | Cached login response | Returns `{id, roles}` only. Never return or parse the profile HTML (PII). |
| `list_projects` | `GET /explore/api/user-projects` | `[{id, title}]`. Shared projects may be missing; check before relying on it. |
| `get_project` | `GET /projects/{id}/detail` | AOI, status, `can_edit`, revisions, files with `download_url`. |
| `get_project_status` | `GET /projects/status`, then `detail` | A missing id means terminal; call `detail` to tell `complete` from `error`. Poll at 1 Hz or slower. |
| `download_project_file` | `File.download_url`, used as given | Size cap; stream to a temp path. Do not build the URL yourself. |
| `list_report_templates` | `GET /explore/api/reports` | Include `is_own`. |
| `get_report_template` | `GET /projects/api/reports/{id}` | Settings only. Readability for non-owners is unknown. |
| `get_report_job` | `GET .../jobs/{job_id}/status` and `/result` | MCP progress from `percent`, `current_step`, `completed_steps`/`total_steps`. Allow at least 15 min; tolerate 5 transient failures. |
| `list_saved_maps` | `GET /projects/api/saved-maps` | |
| `get_saved_map` | `GET /projects/api/saved-maps/by-uuid/{uuid}` | Resolve layer ids against the catalog. Whether it needs a session is still to be tested. |
| `parse_aoi_file` | `POST /projects/upload-aoi` (+ `/layer`) | Creates temporary state only. Return the layer list and let the caller choose layers, unlike Explore. A local parser (GeoPandas/Fiona) is an alternative that sends no file. |

### 7.2 State-changing (explicit user confirmation for every call)

| Tool | Backing endpoint(s) | Preconditions and guards |
|---|---|---|
| `generate_report` | `POST /explore/api/reports/{id}/generate`, then poll and fetch the result | Build the AOI locally: buffer in feet with shapely/pyproj, union reliably, **fail rather than drop shapes**, send `bbox` as the string `minLon,minLat,maxLon,maxLat`. Apply local caps on AOI area and vertex count. Warn that template 4 has 43 sections. |
| `quick_report` | `POST /explore/api/quick-report/generate` | Positive DB layer ids only; cap the number of layers; report `skipped`. |
| `save_report_template` | `POST /explore/api/quick-report/save` | Creates a template with sections; returns `report_id`. |
| `create_report_template` / `update_report_template` / `delete_report_template` | `POST`/`PUT`/`DELETE /projects/api/reports[/{id}]` | Settings only (`name`, `description`, `draft`/`active`). Delete also removes the sections. |
| `create_project` | `POST /projects/create` | Check `success`, not just the HTTP status. **Cannot be undone** (no delete). Starts a background job. |
| `update_project` | `PATCH /projects/{id}/update` | Requires `can_edit`. |
| `revise_project` | `POST /projects/{id}/revise` | Requires `status ∈ {complete, done}` and `can_edit`. |
| `requeue_revision` | `POST /projects/{id}/revisions/{n}/requeue` | Requires `status == error`. Enforce `can_edit` in the MCP, because the UI does not. |
| `upload_project_document` / `delete_project_document` | `POST .../files/upload`, `DELETE .../files/{file_id}` | Extension allow-list as in §4.2. Delete only when `deletable`. |
| `attach_report_to_project` | Job `result`, then `POST /explore/api/add-file-to-project` | Two steps: the PDF passes through the MCP host. |
| `save_map_view` / `rename_saved_map` / `delete_saved_map` | `POST /projects/api/saved-maps`; `PUT`/`DELETE .../{id}` | Send every DB layer as `{id, visible, opacity}`, `version:1`, short basemap keys. Deleting breaks any shared link. |

### 7.3 Excluded from version 1

- **`search_users`**: leaks other users' emails.
- **Share add, change and remove; `transfer_ownership`**: high impact, and ownership transfer cannot be undone by the user. Add later only as separately enabled tools with double confirmation, and return only `id` and `username`.
- **`make_map_pdf`**: needs a browser-rendered PNG.
- **Session-only upload layers and `external-service-check`.**
- **`reset_password`, registration and profile editing.**
- **Admin `/data/*` and secure layers**: hide unless `roles` contains `admin`.
- **Project delete**: no endpoint exists.

**Cross-cutting rules**
- **Treat every server string as untrusted data.** The site itself inserts usernames, emails, names and statuses into `innerHTML` without escaping (B05:4276-4279, 4339-4342, 4397-4400, 3719), so these strings may contain markup or prompt-injection text.
- Attach the Terms disclaimers (eval.md §7) to report outputs.

**For the site operators (not for the MCP to exploit)**
- No CSRF token, combined with a cookie that has no `SameSite` attribute.
- `search-users` exposes other users' emails to any logged-in account.
- Unescaped `innerHTML` (locations above).
- No Terms gate.
- The `#uploadForm` error at load (B07:2295).

---

## 8. Remaining unknowns and follow-ups

### 8.1 Open questions

1. Does `/explore/api/user-projects` include projects shared with the user? Is there any JSON list for "Shared with Me"?
2. What is the `download_url` pattern, and what permission does it need?
3. Who may manage shares and transfer ownership: the owner only, or editors too? Is requeue refused for viewers?
4. What JSON API does the section editor at `/projects/reports/{id}/edit` use?
5. What do POST and PUT `/projects/api/reports` return on success?
6. What do `/projects/status` (empty account), the detail error shapes and the job error shapes look like? Are job ids UUIDs or integers? Can one user poll another user's `job_id`? How long are job results kept?
7. Job status values other than `done` and `error`, and the server-side limits on AOI area, vertex count, layer count, document size and request rate.
8. Does the server still emit the project statuses `active` and `completed`?
9. Session: how long does it last on the server, and does logout revoke the cookie value?
10. Failed login: what status code and body?
11. Do `upload-aoi`, `make-map`, `upload-file-layer` and saved-map `by-uuid` (valid uuid) need login?
12. Role vocabulary beyond `user` and `admin`. Is there an accept-terms endpoint for logged-in users?
13. Does the 64.5 KB anonymous `/projects/` body hold only the layout and a login prompt? Byte counts suggest so, but the body was not saved.

### 8.2 Additional read-only GET follow-ups

> **Status:** items 1–14 were run on 2026-12-02; results are in §9. Item 15 (session lifetime) and item 16 (user search) were not run.

Use the session, `--max-redirs 0`, one request per second, and redact before saving.

1. `GET /projects/status`: the body and content type for an account with 0 projects.
2. `GET /projects/api/reports`: is there a GET list, or does it return 405?
3. `GET /projects/api/reports/4`: are non-owned template settings readable, or 404/403?
4. `GET /projects/999999/detail`: error shape for a missing project.
5. `GET /projects/999999/shares`: error shape for the shares API.
6. `GET /projects/create`, `GET /projects/upload-aoi`, `GET /explore/api/quick-report/save`: confirm 405 when logged in (route exists).
7. `GET /explore/api/reports/jobs/00000000-0000-0000-0000-000000000000/status`, then `GET /explore/api/reports/jobs/1/status`: error shape and id format.
8. `GET /explore/api/reports/jobs/00000000-0000-0000-0000-000000000000/result`
9. `GET /projects/api/saved-maps/by-uuid/00000000-0000-0000-0000-000000000000`: compare with the anonymous 404.
10. `GET /explore/api/secure-layer/1/geojson?bbox=-106.7,35.0,-106.6,35.1`: how a user-role account is refused.
11. `GET /admin/`: how a missing role is signalled (302, 403 or 404).
12. `GET /data/list_uploads`: is this admin helper role-gated?
13. `GET /auth/profile/edit`: form fields and submit target. **Do not submit. Do not save the body unredacted**; extract the form action and field names only.
14. `GET /terms` (with session): is there an accept control or endpoint?
15. `GET /explore/api/user-projects`, repeated about 60 minutes after login with the same cookie: empirical session lifetime.
16. **Avoid** `GET /projects/search-users?q=...` (other users' PII). If its shape is needed, query only the account's own username and redact the result.

### 8.3 State-changing tests still awaiting user approval (eval.md §9.2 D)

None of these have been run. The current request ("ok it's there now, try again") does **not** approve them. Run each one only after explicit approval, one at a time.

**Suggested order:** 23 → T1 → 17 → 18 → 19/T3 → 21 → (20 → 22/T2/T4) only if a permanent test project is acceptable → 25.

**17. Quick report.** `POST /explore/api/quick-report/generate` with a 1000 ft buffer around one point and 1-2 small layers; poll the status, then GET the result.
- Records: status values, timing, PDF size, Content-Disposition.
- Cleanup: none possible. There is no job-delete endpoint, so the job record stays on the server. Impact is low; keep it to a single run.

**18. Template report.** `POST /explore/api/reports/{id}/generate`.
- Use **the account's own one-section template from item 23**, not template 4, which has 43 sections and would be an expensive job.
- Cleanup: none for the job. Delete the template afterwards (see 23).

**19. Saved map.** `POST /projects/api/saved-maps` named `mcp-test`.
- Then `GET /projects/api/saved-maps` to get its numeric `id`, and `GET .../by-uuid/{uuid}` **without** a cookie to test whether share links are public.
- Cleanup: `DELETE /projects/api/saved-maps/{id}`, then check that the list is `[]` again.

**20. Project.** `POST /projects/create` named `mcp-test (please delete)` with one small polygon.
- **Cleanup is not possible:** there is no delete-project endpoint, so the project and its PDF/SHP/KMZ outputs remain permanently.
- Recommendation: skip it, or get explicit acceptance of a permanent test project and ask the operators (nhnm@unm.edu) to remove it.
- If it is run, it captures: populated card markup, `download_url`, the `/projects/status` progress payloads and the revision shape.

**21. AOI upload.** `POST /projects/upload-aoi` with a tiny GeoJSON polygon, plus a two-layer GPKG to exercise `/layer`.
- Cleanup: none available. The `temp_token` expiry is unknown; impact is negligible.

**22. Attach a file.** `POST /explore/api/add-file-to-project` with a small CSV (needs the project from item 20).
- Cleanup: `DELETE /projects/{id}/files/{file_id}` if `deletable` is true. Whether it is true for `csv` files is unknown; otherwise the file stays with the permanent project.

**23. Template with sections.** `POST /explore/api/quick-report/save` named `mcp-test` with one layer.
- Then **GET `/projects/reports/{id}/edit`, read-only**, to capture the section-editor JS (the main unknown API).
- Then `GET /projects/api/reports/{id}`.
- Cleanup: `DELETE /projects/api/reports/{id}`, then check that `/explore/api/reports` no longer lists it.

**New items found in this pass:**
- **T1.** `POST /projects/api/reports` with `{name:'mcp-test', status:'draft'}` to learn the success body, then `PUT` to `active` and back.
  - Cleanup: `DELETE /projects/api/reports/{id}`.
- **T2.** `POST /projects/{id}/files/upload` with a tiny `.txt` (needs item 20).
  - Cleanup: `DELETE /projects/{id}/files/{file_id}`.
- **T3.** `PUT /projects/api/saved-maps/{id}` to rename (needs item 19).
  - Cleanup: covered by item 19's delete.
- **T4.** `PATCH /projects/{id}/update` (needs item 20).
  - Cleanup: PATCH the original title and description back.

**24. Still excluded, needs separate approval:**
- sharing, share role changes and ownership transfer (these also need a second consenting account);
- `search-users`;
- `make-map` and `upload-file-layer`;
- `/admin/create_issue`, `/auth/register` and `/auth/reset_email`;
- any `/data/*` admin endpoint;
- `requeue`, unless a test revision is actually in `error`;
- replaying the old cookie after logout.

**25. Finish.** `POST /auth/logout`, delete the cookie jar, and scrub the saved captures (especially `A03_profile.html`) before anything leaves the scratchpad.

---

## 9. Follow-up GET results (observed, 2026-12-02)

These were captured in a second logged-in session: one login, 17 GETs, one logout, at one request per second without following redirects. The profile-edit page was reduced to form, field and endpoint names before saving.

| # | Request (with session) | Status | Body | What it settles |
|---|---|---|---|---|
| 1 | GET `/projects/status` | 200 | `{}` | An empty object when no project is running. |
| 2 | GET `/projects/api/reports` | 200 | `[]` | **A JSON list of the user's own templates exists.** It is the source for `list_my_report_templates`. `/explore/api/reports` remains the list of templates usable in Explore, and includes non-owned template 4. |
| 3 | GET `/projects/api/reports/4` | 404 | `{"error":"Report not found"}` | The settings of a template the user does not own are not readable. The server sends this body itself; it is not just the client fallback. |
| 4 | GET `/projects/999999/detail` | 404 | `{"error":"Project not found"}` | JSON error shape for projects. |
| 5 | GET `/projects/999999/shares` | 404 | `{"error":"Project not found"}` | Same shape. |
| 6 | GET `/projects/create`, `/projects/upload-aoi`, `/explore/api/quick-report/save` | 405 | Werkzeug HTML | The routes exist and are POST-only. |
| 7 | GET `/explore/api/reports/jobs/{zero-uuid}/status` and `/jobs/1/status` | 404 | `{"error":"Job not found"}` | Unknown jobs return 404 JSON. The id format is still unknown, because neither form exists. |
| 8 | GET `/explore/api/reports/jobs/{zero-uuid}/result` | 404 | `{"error":"Job not found"}` | Same. |
| 9 | GET `/projects/api/saved-maps/by-uuid/{zero-uuid}` | 404 | `{"error":"Saved map not found"}` | The same response as anonymous. |
| 10 | GET `/explore/api/secure-layer/1/geojson?bbox=…` | **403** | `{"error":"Forbidden"}` | A user-role account gets a JSON 403 here, not a redirect. Secure layers are confirmed admin-only. |
| 11 | GET `/admin/` | **302 → `/`** | — | A non-admin who is logged in is sent to the homepage. Anonymous users are sent to the login page instead. |
| 12 | GET `/data/list_uploads` | **200** | A JSON array of 2 uploaded image file names | This admin helper is **not role-gated**. Minor; report it to the operators. The MCP server should not use it. |
| 13 | GET `/auth/profile/edit` | 200 | Form names only | Two forms. **Profile:** `username, email, first_name, last_name, organization, phone_number, fax_number, time_zone, address, address_line_2, city, state_province, zip_code`, submitted by POST to `/auth/profile/update`. **Password:** `current_password, new_password, confirm_password`, submitted by POST to `/auth/change-password`. Neither is in MCP scope. |
| 14 | GET `/terms` | 200 | Same as the anonymous page apart from the nav | There is no accept control or endpoint. "Accepted Terms: No" in the profile has no effect on API access. |

**Session signals for the client**
- Missing session on a user API: 302 to `/auth/login?next=…`.
- Logged in but not allowed: JSON 403 `{"error":"Forbidden"}`, or a 302 to `/` for the admin pages.
- Object not found or not owned: JSON 404 `{"error":"… not found"}`.
- Wrong method: Werkzeug HTML 405.

The second login took 10.2 s, another instance of the intermittent stalls, so login needs a generous timeout.

**Updates to §8.1:** Q5 is answered for GET only (non-owned templates return 404). Q6 is partly answered: the error shapes are known, but the job id format is not. Q12 is answered: there is no accept-terms endpoint, and admin pages redirect non-admins to `/`. Still open: the session lifetime, the shared-project list, the `download_url` pattern, the section-editor API, the job id format and status values, and the server-side limits.

## 10. Approved state-changing captures (observed 2026-12-03)

The user approved two captures, run one at a time with cleanup: **#19 (saved map)** and **T1 (draft report template)**. The quick report (#17), the template report (#18) and the test project (#20) were **not** run. There were 19 requests, one per second, with no redirects followed. Usernames, emails and cookies were not recorded. Both test objects were deleted, and the lists were checked afterwards: the saved-map list and the own-template list are `[]` again.

**Saved map (#19)**

| Step | Request | Result |
|---|---|---|
| Create | `POST /projects/api/saved-maps` `{name, state}`, with `state = {version:1, center_4326, zoom, basemap:"topo", layers:[140 × {id, visible, opacity}]}` | **201** `{success:true, saved_map:{id, uuid, name, description:"", created_by:<user id>, created_at, updated_at}, uuid, share_url}`. `share_url` uses **`http://`**, e.g. `http://envirodata-nm.unm.edu/explore/?map=<uuid>`. Timestamps are ISO-8601 with microseconds and `+00:00`. |
| List | `GET /projects/api/saved-maps` | 200, a JSON array of `{id, uuid, name, description, created_by, created_at, updated_at, share_url}` (the same `http://` share URL). |
| By uuid, **no cookie** | `GET /projects/api/saved-maps/by-uuid/{uuid}` | **200** `{name, state}`. **Share links are public**: anyone with the uuid can read the map's name and state. The state round-trips exactly (center, zoom, basemap, 140 layers, visible ids). |
| By uuid, with session | same | 200, byte-identical. |
| Delete | `DELETE /projects/api/saved-maps/{id}` | **200** `{success:true}` |
| After delete | list; by-uuid without a cookie | `[]`; **404** `{"error":"Saved map not found"}` |

**Draft report template (T1)**

| Step | Request | Result |
|---|---|---|
| Create | `POST /projects/api/reports` `{name, description, status:"draft"}` | **201** `{success:true, report:{id, name, description, status:"draft", created_by:<user id>, created_at, updated_at, creator_username, section_count:0}}` |
| Own list | `GET /projects/api/reports` | 200, a JSON **array** of the same item shape. Each item includes **`creator_username`**, which the PII scrubber must handle. |
| Explore list | `GET /explore/api/reports` | **The draft is not listed**; only template 4 is. Presumably only `active` templates appear (§4.4). |
| Get | `GET /projects/api/reports/{id}` | 200 `{id, name, description, status, created_by, created_at, updated_at, creator_username, sections:[], groups:[]}` |
| Edit page | `GET /projects/reports/{id}/edit` | 200 HTML (144 KB). Its scripts build API paths dynamically under `/projects/api`. The section API is still unknown. |
| Delete | `DELETE /projects/api/reports/{id}` | **200** `{success:true}`. The own list is `[]` again afterwards. |

**Consequences for the MCP server**
- `get_saved_map` can return the map's `name` (user-written, so under `untrusted_text`). `list_saved_maps` items have `created_at` and a server `share_url`; the local `https://` link stays authoritative.
- `save_map_view` and `delete_saved_map`: success is 201 or 200 **and** `success:true`. The id and uuid come from `saved_map`.
- The PII scrubber must treat `creator_username`, and any other `*_username` key, as an identity key.
- `list_report_templates(scope="own")`: the item shape is now observed, and it includes `status` and `section_count`.
