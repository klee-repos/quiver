# deploy/gcp

The scripts that make and update the quiver box. `docs/DEPLOY.md` is the full guide.

| Script | Where it runs | What it does |
|---|---|---|
| `bootstrap-gcp.sh` | laptop | Pushes the `.env` keys and `strategy.yaml` to Secret Manager. |
| `setup.sh` | box, as root | Provisions the box (the startup-script runs it at the first boot). |
| `sync.sh` | laptop | Pushes `main`, then runs `update.sh` on the box. |
| `update.sh` | box, as root | Fast-forwards, installs, runs the healthcheck, restarts the services. |
| `rh-reauth.sh` | laptop | Logs the box in to Robinhood again. |

## The chat library

The chat runs on [telegrammar](https://pypi.org/project/telegrammar/), a public package on
PyPI. `requirements.lock.txt` pins one version:

```
telegrammar==0.2.1
```

- **A new release:** change the pin, run the tests, commit and run `./deploy/gcp/sync.sh`.
  `update.sh` sees the lock file change and runs `pip install -r requirements.lock.txt`, which
  fetches the new version from PyPI. The offline healthcheck (`telegrammar` check) fails when
  the installed version differs from the pin.
- **A fresh box:** `setup.sh` installs the lock file, so it fetches telegrammar like every
  other package. Nothing is copied by hand.
- **A rollback:** `git revert` the pin change and deploy again. PyPI keeps every release.

## Errors and alerts

- `lib/errlog.py` sends the stack of an unexpected error to Cloud Error Reporting (log
  `quiver_error`). The runners, `tick.py`, the desk tools and the guard call it. Off the box it
  sends nothing.
- The policy `quiver-chat-down` in `terraform/main.tf` sends an email when no `quiver-chat`
  process reports for 10 minutes. The VM is then down or hung, or the service is dead.
