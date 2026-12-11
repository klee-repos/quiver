# deploy/gcp

The scripts that make and update the quiver box. `docs/DEPLOY.md` is the full guide.

| Script | Where it runs | What it does |
|---|---|---|
| `bootstrap-gcp.sh` | laptop | Pushes the `.env` keys and `strategy.yaml` to Secret Manager. |
| `setup.sh` | box, as root | Provisions the box (the startup-script runs it at the first boot). |
| `sync.sh` | laptop | Copies the chat library wheel, pushes `main`, then runs `update.sh` on the box. |
| `update.sh` | box, as root | Fast-forwards, installs, runs the healthcheck, restarts the services. |
| `rh-reauth.sh` | laptop | Logs the box in to Robinhood again. |

## The chat library wheel

The chat runs on telegrammar, a private library. quiver is a public repo, so the wheel is not
in git. `requirements.lock.txt` names the file on the box and its sha256:

```
telegrammar @ file:///opt/quiver-vendor/telegrammar-<version>-py3-none-any.whl#sha256=<hex>
```

`scripts/vendor.py` in the telegrammar repo builds the wheel and writes that line. Commit the
lock file after it.

- **Each deploy:** `./deploy/gcp/sync.sh` copies `~/dev/telegrammar/dist/<wheel>` to
  `/opt/quiver-vendor/` on the box over IAP, before it runs `update.sh`. Set
  `TELEGRAMMAR_DIST` when the wheel is in a different folder. `sync.sh` stops when the laptop
  file does not match the committed lock line.
- **A fresh box:** the first `setup.sh` run stops at [5/9] with `FATAL: the chat library
  wheel ... does not match the lock file`. Copy the wheel, then run `setup.sh` again:

  ```bash
  ./deploy/gcp/sync.sh --wheel-only
  gcloud compute ssh quiver --zone us-central1-a --tunnel-through-iap \
    --command="sudo bash /opt/quiver/deploy/gcp/setup.sh"
  ```

`update.sh` reads the lock line of the new commit BEFORE the merge. When the file is missing
or its sha256 differs, it stops, names both hex values, and changes nothing.
