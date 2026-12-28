# Modal compute connector

Modal is optional; agents still run in local tmux windows. Install Modal's
client, export `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` (and `MODAL_ENVIRONMENT`
if your workspace uses a non-default environment), then run:

```sh
lf provider connect modal --kind compute --doc docs/compute/modal.md \
  --env MODAL_TOKEN_ID --env MODAL_TOKEN_SECRET --env MODAL_ENVIRONMENT
```

Use the [Modal guide](https://modal.com/docs/guide) to select a GPU and launch a
bounded job with a timeout. Tag the app or job with `LF_LAB_ID` so you can
attribute usage. Supply W&B credentials to the remote job through a Modal Secret.
Call `wandb.init` inside the job, log metrics, and return the Run URL. Exit the
job once done and stop any app left running.

Check the provider console for spend. This connector does not automatically
import Modal charges or enforce a budget.
