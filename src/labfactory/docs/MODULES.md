# Modules

A Module is a directory in `modules/` containing `module.toml`. The directory
is the source of truth: `lf module add` scaffolds it and `lf module ls` reads it.

```toml
title = "Lab report"
kind = "static"
entry = "index.html"
```

Set `title` and `kind`; `description` and `owner` (agent ID) are optional.

- **Static:** set `entry` (default `index.html`). Edit the files directly and
  reload the Module to see them. The Factory serves files under
  `/labs/<lab>/m/<name>/` and never runs a build.
- **URL:** set `url` to an absolute HTTP(S) URL. Use **Open in new tab** if the
  site refuses framing, as some W&B pages do.

`home` is a static Module created with every Lab. It can't be removed.
Modules keep their state within their own directory. Processes and terminal
viewers are not part of this slice.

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
