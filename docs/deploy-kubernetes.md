# Deploying Hivewise on Kubernetes

The Helm chart in `deploy/helm/hivewise` runs the team tier on your cluster: one `kb server` pod and, when you enable it, one `kb worker` pod, over a Postgres you run, from an image you build. This guide takes you from nothing to a running server. What the chart does not do is listed at the end, and the costs of its one-pod shape are in [the limits](limits.md#kubernetes).

## 1. What you need

- **A cluster at Kubernetes 1.25 or later.** The chart's `kubeVersion` is `>=1.25.0-0`. It has not run on any cluster in this project's tests: CI renders it, lints it and checks the rendering against the 1.25 and 1.36 schemas. Whether a vendor version such as `v1.30.2-gke.1` passes the `kubeVersion` check is untested.
- **Helm 3.22 or 4.3**, the versions CI renders the chart with (v3.22.1 and v4.3.2).
- **PostgreSQL 16 or later with the `vector` extension available**, and a database the DSN's user owns. The store refuses an older server with `postgres: the server is older than PostgreSQL 16`.
- **An OIDC provider**, with a client registered for the server whose redirect URI is `<public_url>/auth/callback`.
- **An image** of Hivewise in a registry your cluster can pull from (step 2).

**The DSN's login.** Use a non-superuser login that owns the database. What it needs for the store's first open, `CREATEROLE` or a role an admin made for it, is in the reference's [Postgres](reference.md#postgres) section; to share one cluster between deployments, see [Sharing a Postgres cluster](reference.md#sharing-a-postgres-cluster). pgvector is not a trusted extension, so that login cannot create it. A superuser, or a managed provider's admin role where the provider allows it, runs this once in that database before the first install:

```sql
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;
```

The store's own `CREATE EXTENSION IF NOT EXISTS` then finds it there.

**The connection.** The server and the worker both need a direct or session-mode connection to Postgres, never a transaction-mode pooler (PgBouncer in transaction mode, or a managed proxy of that kind). The store sets its role once per session, and such a pooler drops it, and with it the second enforcement of the scope filter. The worker's advisory lock is a session lock too. See [Postgres](limits.md#postgres) in the limits.

## 2. Build the image

No image is published. From the root of a clone of the repository, build the image the Compose tier uses and push it to your registry:

```sh
docker build -f deploy/compose/Dockerfile -t <your registry>/hivewise:1.0.0rc1 .
docker push <your registry>/hivewise:1.0.0rc1
```

The image runs `kb` as the unprivileged uid 10001 and serves on port 8787.

## 3. Make the Secret

The chart creates no Secret and holds no credential. Every credential comes from one Secret you make in the release's namespace, named by `existingSecret`. Name each key after the environment variable it fills:

| Key | When |
| --- | --- |
| `HIVEWISE_PG_DSN` | Always. The DSN of the non-superuser login above. |
| `HIVEWISE_SESSION_SECRET` | Always. At least 32 bytes. |
| `HIVEWISE_OIDC_CLIENT_SECRET` | When your OIDC provider gives the client a secret. |
| `HIVEWISE_MODEL_API_KEY` | When a model role's provider needs a key. |
| `HIVEWISE_EMBED_API_KEY` | When the embed role's provider needs a key. |
| `HIVEWISE_SLACK_BOT_TOKEN` | With `[slack]`: the worker's Slack source and notices, and the server's Slack app. |
| `HIVEWISE_SLACK_SIGNING_SECRET` | With `[slack] app`, for the server. |
| `HIVEWISE_SMTP_PASSWORD` | With a `[notifier.email] username`, for the worker. |

The values file's `secretKeys` names the key of each one. `secretKeys.pgDsn` and `secretKeys.sessionSecret` default to `HIVEWISE_PG_DSN` and `HIVEWISE_SESSION_SECRET`. Every other entry defaults to empty, which leaves its variable unset: set the entry of each optional key your Secret holds, such as `secretKeys.oidcClientSecret: HIVEWISE_OIDC_CLIENT_SECRET`. The server gets every variable but `HIVEWISE_SMTP_PASSWORD`. The worker gets the DSN, the session secret, the model keys, the bot token and the SMTP password.

Make the Secret from files, one per key, so no value is ever on a command line. `--from-file` stores a file's bytes whole, a trailing newline included, and a DSN or a session secret that ends with a newline does not work. So write each file with no trailing newline, with `printf '%s'`, never `echo`. A file saved from an editor usually ends with a newline. With the DSN in the shell variable `HIVEWISE_PG_DSN`:

```sh
umask 077
printf '%s' "$HIVEWISE_PG_DSN" > pg-dsn
printf '%s' "$(openssl rand -base64 48)" > session-secret
kubectl create secret generic hivewise -n <namespace> \
  --from-file=HIVEWISE_PG_DSN=pg-dsn \
  --from-file=HIVEWISE_SESSION_SECRET=session-secret
```

Add one `--from-file=<KEY>=<file>` for each optional key you need. Delete the files once the Secret exists.

## 4. Write `kb.toml`

Start from `deploy/compose/kb.toml`, the Compose tier's file, and change it for the cluster:

- `[store] adapter = "postgres"` and `dsn_env = "HIVEWISE_PG_DSN"` stay as they are. Every `*_env` setting must name the variable the table in step 3 gives for it: the chart sets those names and no others, so a renamed variable is never set.
- The chart runs `kb server --host 0.0.0.0 --port 8787` whatever the file says, so `[server] host` and `port` are not read.
- Set `[server] public_url` to the https URL of your ingress, and `[server] admin_emails`.
- Set `[oidc] issuer` and `client_id` to your provider's.
- Set the model roles you use. See [Model providers](reference.md#model-providers).

`kb.toml` holds names of variables, never values. The chart refuses a `config.kbToml` that holds a password, either a URL with one in it or a `password =` setting, with `config.kbToml holds a password; kb.toml names variables, never values`. It refuses an `existingSecret`, or a `secretKeys` entry, that is not a name, with `existingSecret must be a name, never a value` or `secretKeys.<entry> must be a name, never a value`. Neither message repeats the value. A `secretKeys` entry longer than 40 characters is refused whatever it holds, but a short secret made only of letters, digits and underscores cannot be told from a name: check that each entry is the name of a key of your Secret.

The chart mounts `kb.toml`, and `owners.toml` when `config.ownersToml` is set, read-only at `/config`.

## 5. Install

Write a values file. `image.repository`, `existingSecret` and `config.kbToml` are required, and so is `image.tag` or `image.digest` (a `sha256:` digest wins over the tag):

```yaml
image:
  repository: registry.example.test/hivewise
  tag: "1.0.0rc1"

existingSecret: hivewise

config:
  kbToml: |
    [store]
    adapter = "postgres"
    dsn_env = "HIVEWISE_PG_DSN"

    [server]
    public_url = "https://kb.example.test"
    session_secret_env = "HIVEWISE_SESSION_SECRET"
    admin_emails = []

    [oidc]
    issuer = "https://login.example.test"
    client_id = "hivewise"
    client_secret_env = "HIVEWISE_OIDC_CLIENT_SECRET"
```

Paste your whole `kb.toml` under `config.kbToml`, indented as above. Then install:

```sh
helm install hivewise deploy/helm/hivewise -n <namespace> -f values.yaml
```

Install the chart once per namespace: its objects have fixed names (`hivewise-server`, `hivewise-config`, `hivewise`), not names derived from the release. The server is the Service `hivewise-server`, on its port named `http` (`service.port`, 8787 by default; `service.type` is `ClusterIP` by default). Its probes call `/healthz`, which reads the store once. The store migrates on the server's first open.

## 6. The worker

`kb worker` runs the team sources, the notifier and the sweeps (see [The worker](reference.md#the-worker)). To run it, set both:

- `worker.enabled`, `true` in the values file;
- `[worker] enabled = true` in `kb.toml`. Without it `kb worker` exits 1.

The chart runs exactly one worker pod. Its root file system is read-only and `/config` is a read-only ConfigMap, so a meetings source's folder and the `[fallback] dir` must be absolute paths on volumes you add with `worker.extraVolumes` and `worker.extraVolumeMounts`:

```yaml
worker:
  enabled: true
  extraVolumes:
    - name: meetings
      persistentVolumeClaim:
        claimName: hivewise-meetings
        readOnly: true
    - name: fallback
      persistentVolumeClaim:
        claimName: hivewise-fallback
  extraVolumeMounts:
    - name: meetings
      mountPath: /data/meetings
      readOnly: true
    - name: fallback
      mountPath: /data/fallback
```

A meetings source then names `options = { folder = "/data/meetings/standup" }`, and `[fallback] dir = "/data/fallback"`. The pod runs as uid and gid 10001, so every meetings file must be readable by them.

## 7. The ingress and its rate limit

The Slack app needs an https `[server] public_url`. Turn the chart's Ingress on with `ingress.enabled`, `ingress.host`, `ingress.tlsSecretName` (a TLS Secret you make; the chart makes none) and `ingress.className` when your cluster has more than one controller.

The Ingress also requires `ingress.rateLimitAnnotations`, which must not be empty when it is on. Every unsigned request to `/slack/*` writes an audit row, and the rate limit is what bounds how many. Put your ingress controller's own rate-limit annotations there. The chart cannot check that they work, and their keys are your controller's: read its documentation for them. The shape, with a placeholder key:

```yaml
ingress:
  enabled: true
  host: kb.example.test
  tlsSecretName: hivewise-tls
  rateLimitAnnotations:
    example.test/rate-limit: "10"
```

`ingress.annotations` takes any other annotation. A rate-limit annotation wins over one of the same name there.

Without the chart's Ingress, put your own TLS-terminating proxy in front of the `hivewise-server` Service, and rate-limit `/slack/*` there.

## 8. The network policy

`networkPolicy.enabled` is on by default. It renders NetworkPolicies for ingress only:

- The server accepts connections to its port 8787 from the peers in `networkPolicy.serverFrom` (`podSelector`, `namespaceSelector` or `ipBlock` entries), and from any source when the list is empty. Name your ingress controller there, for example its namespace:

  ```yaml
  networkPolicy:
    serverFrom:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: <your ingress controller's namespace>
  ```

- The worker accepts no connection: it serves no port.
- Egress is not restricted. The model, Slack, SMTP, OIDC and Postgres endpoints are yours.

A NetworkPolicy has no effect unless the cluster's network plugin enforces it.

## 9. Upgrading and changing config

Change the values file, such as a new `image.tag` or an edited `config.kbToml`, then run:

```sh
helm upgrade hivewise deploy/helm/hivewise -n <namespace> -f values.yaml
```

The pods carry a checksum of the config, so a config change restarts them. Both Deployments use the `Recreate` strategy: the old pod stops before its replacement starts, so every upgrade and every config change is a short outage. The store migrates on the new server's first open.

## 10. What the chart does not do

- **Scale.** It runs one server pod and at most one worker pod, and no value changes that.
- **Publish an image.** You build and push it (step 2).
- **Run Postgres.** You run it (step 1).
- **Create a Secret.** You make it (step 3), and the TLS Secret too.
- **Terminate TLS.** Your ingress controller or proxy does (step 7).

The costs of the one-pod shape, what happens when a node is drained or lost, and the probe windows are in [Kubernetes](limits.md#kubernetes) in the limits.
