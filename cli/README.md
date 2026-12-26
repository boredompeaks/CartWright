# cartwright-cli

Thin launcher for the Cartwright commerce core container. The image is the
product; this package only builds the docker commands.

The PyPI name `cartwright` is already taken, so the distribution is
`cartwright-cli` and the installed command is `cartwright`. It is not published
yet: install it from a source checkout, in a virtualenv.

```bash
pip install ./cli   # from the repo root

cartwright image --tag v0.1.0     # print the image reference
cartwright pull --tag v0.1.0      # docker pull it
cartwright up --tag v0.1.0        # docker compose up -d with CARTWRIGHT_IMAGE pinned
cartwright logs backend          # follow logs
cartwright down
```

Environment variables (explicit flags win):

| Variable | Default |
|---|---|
| `CARTWRIGHT_REGISTRY` | `ghcr.io/boredompeaks` |
| `CARTWRIGHT_IMAGE_NAME` | `cartwright-backend` |
| `CARTWRIGHT_VERSION` | `latest` |
| `CARTWRIGHT_COMPOSE` | `docker-compose.yml` |

`up` exports `CARTWRIGHT_IMAGE` into the compose process, so the compose file's
`${CARTWRIGHT_IMAGE:-...}` resolves to the same tag the CLI printed. Production
deployments should pin a `vX.Y.Z` tag, never `latest`. `up` auto-migrates a
provably fresh (table-less) database; on an existing database it skips migration
unless `--migrate` is given — pause capture writers before passing it.

Licensed under the Business Source License 1.1; see the repository `LICENSE`.
