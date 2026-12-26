# The cluster

[What is this for](#what-is-this-for) · [How is it made](#how-is-it-made) · [What does it hand you](#what-does-it-hand-you) · [How is it removed](#how-is-it-removed)

### What is this for
- It makes the cluster the pipelines run on, and the account their workers run as. You do it once.
- The cluster is a GKE Autopilot one: Google adds machines when there is work and takes them away after it. Between runs it has none, and only Google's fee for a cluster is left.

### How is it made
1. Sign in as a person who has the roles Kubernetes Engine Admin, Service Account Admin and Project IAM Admin, not as the workers' account:

   ```shell
   export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token)
   ```

   It lasts about an hour and is stored nowhere; run the line again when it has run out. To stay signed in, use [Google's own way](https://docs.cloud.google.com/docs/terraform/authentication), `gcloud auth application-default login`.
2. Fill in `common_name`, `project_id` and `region` in `terraform.tfvars`. Take the region your Bigtable instance is in, so the workers are close to it.
3. Make it:

   ```shell
   cd terraform/
   terraform init
   terraform apply
   ```

### What does it hand you
| what | what to do with it |
|---|---|
| `kubernetes_cluster_context`, a command | run it, and `kubectl` talks to this cluster |
| `worker_service_account`, the workers' account | put it into `pipeline.yml`, as `workload_identity.gsa_email` |
| a key to that account, a file in `secrets/` | name it under `secret_files` in `pipeline.yml` |

- The `pipeline` commands sign in with that key, not as you. So a run of many hours goes on when your own sign-in has run out.

### How is it removed
```shell
terraform destroy
```

- It removes the cluster with everything that runs in it, and the workers' account with its key.
- Bigtable and the buckets were not made here, so they stay, with every graph and mesh in them.
