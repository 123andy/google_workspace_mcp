# Artifact hosting (optional)

Lets people publish small client-side web pages ("artifacts") to Google Drive and share a link that renders them for signed-in colleagues. **Everything here is off unless you switch it on**: with none of the variables below set, the server loads the same services and serves the same routes as before.

## What it adds

- **`register_artifact`** (tool): publishes a bundle folder you own at `Claude/Artifacts/<bundle>` in your My Drive, after checking the folder's ownership and location and scanning its files against the content policy. Returns the viewer link and any warnings. Needs only the Drive read-only scope.
- **`get_artifact_policy`** (tool): returns the content policy (allowed hosts per resource type, size limits, what the sandbox forbids, a rules block for the model that builds the artifact).
- **`list_my_artifacts`** (tool): lists your own registered bundles (title, viewer link, Drive folder and whether it still exists, registration date) with a retirement notice and the migration steps. Read-only; it cannot move anything.
- **`mark_artifact_moved`** (tool): the registrant points an old artifact at its new Scientist Pages page (`https://<allowed host>/p/<page id>`); leave the link empty to clear it. See *Retiring artifacts*.
- **Viewer routes** (when the viewer is on): `/a/<hash>-<slug>/<path>` shows the sandboxed page behind sign-in; `/c/<token>/<path>` serves the files on a separate host; `/csp-report` receives policy violation reports.

A *bundle* is a Drive folder with an `index.html` at its top level and other pages and assets beside or below it, referenced by relative paths. The owner registers it; only registered bundles are served, and a path is resolved by walking down from the registered folder, so nothing outside it can be addressed.

## Switches

| Variable | Effect |
| --- | --- |
| `WORKSPACE_MCP_ARTIFACTS=true` | Adds the `artifacts` service to the default service set. It can also be chosen with `--tools artifacts` or `--permissions artifacts:readonly`, which request only the Drive read-only scope. |
| `WORKSPACE_MCP_ARTIFACTS_VIEWER=true` | Mounts the viewer, content and report routes and allows `Origin: null` on content reads only. Refuses to start if the instance requests any scope beyond Drive read and sign-in. |
| `WORKSPACE_MCP_ARTIFACTS_ALLOW_WRITE_WITH_SERVING=true` | Lets the viewer start on an instance with other scopes. Not recommended: the viewer opens user-authored script. |
| `WORKSPACE_MCP_ARTIFACTS_VIEWER_URL` | Public base URL of the viewer (links returned to users; allowed to frame the content). |
| `WORKSPACE_MCP_ARTIFACTS_CONTENT_URL` | Public base URL of the content host. |
| `WORKSPACE_MCP_ARTIFACTS_BRANDING_FILE` | Optional YAML or JSON file for the viewer's look and wording (below). |
| `WORKSPACE_MCP_ARTIFACTS_TOKEN_KEY` | Secret (at least 16 characters) used to encrypt content tokens. |
| `WORKSPACE_MCP_ARTIFACTS_TOKEN_TTL_SECONDS` | Token lifetime, 60 to 86400 (default 3600). |
| `WORKSPACE_MCP_ARTIFACTS_REGISTRY_PATH` | SQLite file for the registry (default: `artifacts.sqlite` in the credentials directory). |
| `WORKSPACE_MCP_ARTIFACTS_PAGES_REDIRECT` | `off` (default: no change), `soft` or `hard`. See *Retiring artifacts*. Anything else is treated as `off`. |
| `WORKSPACE_MCP_ARTIFACTS_MOVED_HOSTS` | Extra comma-separated hosts a moved artifact may forward to (default: `scientistpages.com` only; exact host, https, no port). |
| `WORKSPACE_MCP_ARTIFACTS_CSP_PROFILE` | JSON file replacing the default host lists (`script`, `style`, `font`, `img`, `connect`), `allow_unsafe_eval` and `limits`. Hosts where anyone can publish content (for example `*.github.io`) are refused. |

## Retiring artifacts

`WORKSPACE_MCP_ARTIFACTS_PAGES_REDIRECT` steers people to Scientist Pages without breaking what exists. Nothing changes until it is set.

| Mode | `register_artifact` | `get_artifact_policy` and tool descriptions |
| --- | --- | --- |
| `off` | As before. | As before. |
| `soft` | Does not register unless called with `legacy_publish=true`; without it, it tells the model to use the Scientist Pages connector (`create_page`) if its tools exist, else to tell the user to connect Scientist Pages and call again with the flag. With the flag it registers and adds a retirement notice. | Add "If Scientist Pages tools are available, use the Scientist Pages connector (create_page) instead." The policy stays valid JSON and gains a `say_to_user` key. |
| `hard` | Always refuses with the redirect, whatever the flag. | As `soft`. |

In `soft` and `hard`, every answer from the artifacts tools also ends with a line telling the model to tell the user that Scientist Artifacts is being replaced. Existing artifacts and their links keep working in every mode, and `list_my_artifacts` and `mark_artifact_moved` are available in every mode. All wording, including the migration steps, is in `artifacts_migration.txt`; editing it needs no code change.

A server cannot see whether the caller's client has the Scientist Pages connector. The check, the advice to connect it and the fall back to `legacy_publish=true` are instruction text for the model, not something the server verifies; the fall back is there so people who do not have the connector yet are not blocked.

**Moved artifacts.** After a page is created and checked, the registrant calls `mark_artifact_moved`. Only the registrant can set or clear it. The link must be `https`, on an allowed host, shaped `/p/<id>` (6 letters or digits, or 22 of `A-Za-z0-9_-`), with no user name, port, query or fragment, and it is checked again when served. The artifact's `/a/...` address (behind the same sign-in as before) then shows "This artifact has moved to Scientist Pages", a button and an automatic forward after 5 seconds, instead of the sandboxed content. The registrant can still reach the old content by adding `?original=1`. Content-host routes are unchanged. Old registry files gain a nullable `moved_to` column on first start; existing rows stay empty. Other registry backends need `list_by_owner` and `set_moved` (the base class raises `NotImplementedError`) and a `moved_to` field on their records.

Once the artifacts service itself is turned off, keeping these links alive needs only a small redirect-only service that looks up `moved_to` by hash and serves the forwarding page. That service is not built here.

## Deployment shape

The viewer expects a gateway that signs users in and passes a signed identity assertion (see *Trusted-gateway identity*): set `TRUST_GATEWAY_IDENTITY=true` and its JWKS and audience settings. Users grant Drive read access once through the server's normal OAuth callback.

Two public hostnames point at the same server. The gateway adds one request header to each, `x-artifacts-route: app` on the viewer host and `x-artifacts-route: content` on the content host, because the `Host` header is usually rewritten on the way in. Requests for `/a/…` are accepted only with `app` and `/c/…` and `/csp-report` only with `content` and no identity assertion header, since a request that carries one came through an authenticated route and the marker was client-supplied. Route the content host publicly (a sandboxed frame cannot send cookies), strip the `Cookie` request header there, and expose nothing else on it.

## Security notes

- Artifact pages run in `<iframe sandbox="allow-scripts allow-modals">` with no `allow-same-origin`, on a host that holds no session, under a Content-Security-Policy that also sends `sandbox allow-scripts`, so a page opened directly is sandboxed too. A content URL opened as a top-level page is redirected to the viewer.
- The policy limits where scripts, styles, fonts and images may load from and blocks other network access. It cannot stop script from navigating its own frame, so the shell shows a permanent "user-generated content, never enter a password" banner, and artifacts must not hold secrets.
- Content tokens are encrypted and expire; a leaked token reads one bundle as one user until it expires.
- Drive remains the only permission system: the viewer reads as the signed-in user, so sharing a bundle folder in Drive is what grants access.

## Branding file

`WORKSPACE_MCP_ARTIFACTS_BRANDING_FILE` points to a YAML or JSON file; every key is optional, and it is re-read
when it changes. A missing or unusable file is logged and the defaults are used.

```yaml
name: Acme Artifacts        # header and page title
color: "#1F346F"            # header colour (#rrggbb); text is white
icon: logo.png              # PNG, SVG or ICO up to 256 KB, relative to this file; favicon and header logo
notice_days: 30             # days an acknowledged first-visit notice stays dismissed; 0 turns the modal off
notice:                     # bullets under the fixed "Never enter passwords or secrets here." line
  - This content was created by people and has not been reviewed.
about:                      # bullets in the About dialog (click the logo and name)
  - Shared inside Acme only.
request_message: "Viewer access to artifact: {url} - please copy the artifact url into the message window if you approve this request"   # {url} is the viewer link
request_steps:              # numbered steps on the page shown to someone without access
  - Choose Viewer on Google's request page.
```

`notice` and `about` are HTML fragments inserted as written, so the file must be trusted configuration; the
page's script policy still refuses inline script. The headline line and the safety behaviour are not configurable.
