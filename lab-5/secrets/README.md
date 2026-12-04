# Secrets provisioning

Secret files are mounted by Docker Compose read-only at `/run/secrets/<name>`.
They are **not** committed (see `.gitignore`); only `*.example` templates are.

```bash
openssl rand -base64 24 > secrets/db_password        # PostgreSQL password
openssl rand -base64 48 | tr -d '\n' > secrets/jwt_secret_key   # HS256 signing key
printf '%s' "$(openssl rand -base64 18)" > secrets/grafana_password.txt   # no trailing newline
chmod 600 secrets/db_password secrets/jwt_secret_key secrets/grafana_password.txt
```

| Secret | Consumed by | Purpose |
|---|---|---|
| `db_password` | postgres, orders-api, mlflow | PostgreSQL authentication |
| `jwt_secret_key` | orders-api | HS256 access-token signing |
| `grafana_password.txt` | grafana (`GF_SECURITY_ADMIN_PASSWORD__FILE`) | Grafana admin password |

Rotation: overwrite a file **in place** (`>`), not by replacing it, and restart
the consumer (`docker compose restart orders-api`). Changing `db_password`
does not change the password of an already initialised database volume
(see REPORT.md, experiment R3.4).
