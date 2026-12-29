# Modules

A Module is a directory in `modules/` containing `module.toml`. The directory
is the source of truth: `lf module add` scaffolds it and `lf module ls` reads it.

```toml
title = "Lab report"
kind = "static"
entry = "index.html"
```

Set `title` and `kind`; `description` and `owner` (agent ID) are optional.

- **Static:** set `entry` (default `index.html`). Edit the files directly; the
  web UI detects file updates and reloads the Module automatically. The Factory
  serves files under `/labs/<lab>/m/<name>/` and never runs a build. External
  links (`<a target="_blank" rel="noopener noreferrer">`) open in a new tab.
- **URL:** set `url` to an absolute HTTP(S) URL. Sites that send
  `X-Frame-Options` or restrictive `frame-ancestors` (including W&B and Agent
  Lens) render blank inside an iframe; build a static Module backed by their
  API or use **Open in new tab**.

`home` is a static Module created with every Lab. It can't be removed.
Modules keep their state within their own directory. For an app with its own
server, use `lf preview add NAME --port PORT` instead of a Module (see LF.md).

Module frames are sandboxed. To read the Factory API from a Module opened by
the web app, use the short-lived, Lab-scoped token in the frame URL's fragment:

```js
const params = new URLSearchParams(location.hash.slice(1));
const token = params.get("lf_read");
const lab = params.get("lab");
if (token && lab) {
  const response = await fetch(new URL("/v1/labs/" + lab + "/usage", location.href), {
    headers: { Authorization: "Bearer " + token },
  });
  const usage = await response.json();
}
```

A Module cannot use this token to write to the API. To explicitly fetch a
static asset when the browser does not send its cookie from a sandboxed frame,
use a GET request with the same Authorization header.
