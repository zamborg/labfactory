# CoreWeave Sandbox compute connector

CoreWeave Sandbox is optional; agents still run in local tmux windows. Install
the `cwsandbox` Python SDK (or run via `uv run --with cwsandbox`), export
`CWSANDBOX_API_KEY`, then run:

```sh
lf provider connect cwsandbox --kind compute --doc docs/compute/cwsandbox.md \
  --env CWSANDBOX_API_KEY
```

Launch a bounded GPU job with `cwsandbox.Sandbox.run` and
`cwsandbox.ResourceOptions(requests={"cpu": "2", "memory": "4Gi"}, gpu={"count": 1})`
using a CUDA container image (for example `nvidia/cuda:12.4.1-base-ubuntu22.04`
or a PyTorch image) and a `max_lifetime_seconds` cap. Tag the sandbox with
`tags=[os.environ["LF_LAB_ID"]]` so you can attribute usage. Pass W&B
credentials (`WANDB_API_KEY`, `WANDB_ENTITY`, `WANDB_PROJECT`) via
`environment_variables` or `secrets`, call `wandb.init` inside the job, log
metrics, and return the Run URL. Use `with Sandbox.run(...) as sb:` so the
sandbox stops cleanly on exit.

Check the CoreWeave console for spend. This connector does not automatically
import CoreWeave Sandbox charges or enforce a budget.
