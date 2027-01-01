"""`pipeline` — operator CLI for the GKE Autopilot chunk-batch pipelines.

Everything configurable lives in pipeline.yml (one graph, one workload at a time),
so commands carry only a layer. This drives the helm static infra and the per-layer
Indexed Jobs. Layers are operator-gated: submit one, watch it Complete, submit the
next (a layer's writes are non-idempotent).
"""

import contextlib
import dataclasses
import functools
import logging
import os
import time
from datetime import UTC, datetime

import click
import urllib3
from kubernetes.client import ApiException
from rich.console import Console
from rich.live import Live
from rich.table import Table

from . import (
    NOTE,
    config,
    contract,
    costs,
    gke,
    kube,
    log,
    manifest,
    note,
    ops,
    preflight,
    stages,
    util,
)
from .db import cost, state
from .distribution import run_and_exit
from .term import ConsoleHandler, DropTransientRetries, console


@click.group(help=__doc__, context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "-c",
    "--config",
    "config_name",
    default=None,
    help="path to a pipeline yaml; the first -c selects the session config "
    "(default: the session config, else config/pipeline.yml)",
)
@click.option(
    "-g",
    "--graph-id",
    default=None,
    help="override the config file's graph_id (e.g. test-run iterations)",
)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="debug logging, incl. every kubernetes API request",
)
@click.pass_context
def cli(ctx, config_name, graph_id, verbose):
    # Root stays at NOTE so -v doesn't unleash urllib3/kubernetes HTTP body dumps
    # (unreadable multi-KB single lines); -v only deepens our own logger.
    handler = ConsoleHandler()
    # kubernetes' urllib3 logs transient connection retries (IncompleteRead on a
    # fleet-sized pod list) at WARNING; they recover, so drop them at the sink —
    # setting the urllib3 level cannot work, see term.DropTransientRetries.
    handler.addFilter(DropTransientRetries())
    logging.basicConfig(level=NOTE, format="%(message)s", handlers=[handler])
    if verbose:
        log.setLevel(logging.DEBUG)
    ctx.obj = (config_name, graph_id)  # loaded lazily by pass_cfg: --help needs no config


def _short_path(path: str) -> str:
    """A path relative to the cwd when it sits under it — the absolute prefix of a repo
    path is context the operator already has, and it pushes the real fields off the line."""
    if not path:
        return "none"
    with contextlib.suppress(ValueError):  # different drive: no relative form exists
        rel = os.path.relpath(path)
        if not rel.startswith(".."):
            return rel
    return path


def _config(ctx) -> config.Config:
    """The session Config, loaded on first use and cached on ctx.obj; tests inject a
    prebuilt one via CliRunner(...).invoke(command, obj=cfg)."""
    if not isinstance(ctx.obj, config.Config):
        name, graph_id = ctx.obj or (None, None)
        newly_selected = name and not config.stored()
        cfg = config.resolve(name)
        if graph_id:
            cfg.graph_id = graph_id
        ctx_id = (
            f"config {_short_path(cfg.source)} | graph {cfg.graph_id} | "
            f"workload {cfg.workload} | dataset {_short_path(cfg.dataset_path)}"
        )
        if newly_selected:  # announce the session lock loudly
            note(
                f"{ctx_id}\nsession config — every command uses it until `pipeline reset`"
            )
        else:
            note(ctx_id)
        _authenticate(cfg)
        ctx.obj = cfg
    return ctx.obj


def _authenticate(cfg) -> None:
    """Drive the cluster as the graph's own worker service account, when it has a key.

    Wired at the config boundary because this is the one place that knows both which graph is
    loaded and that a cluster is about to be reached. With no key the kubeconfig is left alone,
    so a machine that never had one behaves exactly as before.
    """
    kube.authenticate_with(gke.token_source(cfg.credentials()))


def pass_cfg(fn):
    """Pass the loaded Config as the handler's first argument, loaded lazily (post --help)."""

    @click.pass_context
    def wrap(ctx, *args, **kwargs):
        return ctx.invoke(fn, _config(ctx), *args, **kwargs)

    return functools.update_wrapper(wrap, fn)


_LAYER = click.argument("layer", type=int)


@cli.command(help="install/upgrade static infra (helm) + secret")
@click.option(
    "-s", "--secrets", default="secrets", help="dir of secret files (default: secrets)"
)
@click.option(
    "--setup",
    "run_setup",
    is_flag=True,
    help="run `setup` after deploy (first-run convenience)",
)
@click.option(
    "--submit-l2",
    is_flag=True,
    help="submit the workload's first layer after setup (requires --setup); layer 2 "
    "unless job.workloads.<name>.start_layer raises it",
)
@click.option(
    "--oneshot",
    is_flag=True,
    help="build DAG; prompts for start/end depth (or --from/--to), independents in parallel",
)
@click.option(
    "--all-layers",
    "all_layers",
    is_flag=True,
    help="run all layers of the configured workload (+ its setup), nothing else",
)
@click.option("--from", "start", type=int, help="--oneshot start depth (skip the prompt)")
@click.option("--to", "end", type=int, help="--oneshot end depth (skip the prompt)")
@click.option(
    "--sequential",
    is_flag=True,
    help="run independent stages one at a time instead of in parallel",
)
@click.option(
    "--yes",
    is_flag=True,
    help="skip the --oneshot/--all-layers prompt + confirmation (unattended, full range)",
)
@pass_cfg
def deploy(
    cfg, secrets, run_setup, submit_l2, oneshot, all_layers, start, end, sequential, yes
):
    if oneshot and all_layers:
        raise SystemExit("--oneshot and --all-layers are mutually exclusive")
    if (oneshot or all_layers) and (run_setup or submit_l2):
        raise SystemExit("--oneshot/--all-layers supersede --setup/--submit-l2")
    if submit_l2 and not run_setup:
        raise SystemExit("--submit-l2 requires --setup")
    if oneshot and cfg.workload in ("migrate", "migrate_cleanup"):
        raise SystemExit(f"'{cfg.workload}' is not part of a build; use --all-layers")
    parallel = not sequential
    # before any prompt or cluster mutation; a --oneshot range is still unchosen here
    workloads = stages.build_set(cfg) if oneshot else {cfg.workload}
    preflight.Preflight.for_config(cfg, workloads).require()
    run_set = None
    if oneshot:
        run_set = ops.select_range(cfg, start, end, yes)  # DAG + start/end prompt
    elif all_layers:
        run_set = {cfg.workload}
    if run_set is not None:
        ops.confirm_run(
            cfg, run_set, parallel, yes
        )  # confirm before any cluster mutation
    ops.deploy_infra(cfg, secrets)
    ops.register_cave(cfg, secrets)  # one-shot CAVE registration when cave_config is set
    if run_set is not None:
        state.start_run(cfg, run_set, parallel, pid=os.getpid())
        ops.drive(cfg, interactive=not yes)
    elif run_setup:
        ops.setup(cfg)
        if submit_l2:
            # the workload's first layer, which start_layer may have raised above 2
            ops.submit(cfg, ops.start_layer(cfg))
        else:
            note("pipeline ready; run `pipeline submit <layer>`")


@cli.command(
    help="delete all pipeline Jobs, the helm release (incl. secret) + layer-counts cache"
)
@click.confirmation_option(
    prompt="undeploy: delete all pipeline Jobs, dataset configmaps + the helm release?"
)
@pass_cfg
def undeploy(cfg):
    ops.undeploy(cfg)


@cli.command(help="suspend every pipeline Job (0 resources; deletes nothing)")
@pass_cfg
def pause(cfg):
    ops.pause(cfg)


@cli.command(help="unsuspend the run's Jobs and continue driving where it paused")
@pass_cfg
def resume(cfg):
    ops.resume(cfg)


@cli.command(help="purge all run/stage tracking (every graph); cost db + Jobs untouched")
@click.confirmation_option(prompt="purge ALL run/stage tracking for every graph?")
@pass_cfg
def purge(cfg):
    state.purge(cfg)
    note("purged all run state")


@cli.command(help="create the graph table + meta (one-shot pod with the dataset)")
@click.option(
    "--exists", is_flag=True, help="skip (don't error) if the graph already exists"
)
@pass_cfg
def setup(cfg, exists):
    preflight.Preflight.for_config(cfg, {cfg.workload}).require()
    ops.setup(cfg, exist_ok=exists)


@cli.command(
    "mesh-meta", help="write mesh metadata once (after ingest reaches the root layer)"
)
@pass_cfg
def mesh_meta(cfg):
    preflight.Preflight.for_config(cfg, {"meshing"}).require()
    ops.mesh_meta(cfg)


@cli.command(help="submit one layer's Indexed Job and ramp parallelism")
@_LAYER
@click.option(
    "-f",
    "--force",
    is_flag=True,
    help="submit even if the layer below isn't complete — only if you're sure",
)
@pass_cfg
def submit(cfg, layer, force=False):
    preflight.Preflight.for_config(cfg, {cfg.workload}).require()
    ops.submit(cfg, layer, force=force)


@cli.command(help="resize the running layer's workers (set Job parallelism)")
@_LAYER
@click.argument("parallelism", type=int)
@pass_cfg
def scale(cfg, layer, parallelism):
    ops.scale(cfg, layer, parallelism)


@cli.command(
    help="apply pipeline.yml edits to running layers (resize pods, set parallelism)"
)
@pass_cfg
def apply(cfg):
    ops.reconcile(cfg)


@cli.command(help="run N workers on scattered chunks of a layer to size CPU/memory")
@_LAYER
@click.argument("count", type=int)
@pass_cfg
def sample(cfg, layer, count):
    preflight.Preflight.for_config(cfg, {cfg.workload}).require()
    ops.sample(cfg, layer, count)


@cli.command(
    "image-preflight",
    help="check a PCG image against the image contract (default: the config's images.pcg)",
)
@click.argument("image", required=False)
@click.pass_context
def image_preflight(ctx, image):
    """Read IMAGE from Docker Hub and check every contract clause for every contract
    workload; with no IMAGE, the session config's images.pcg, allowing its `env:` block."""
    workloads = tuple(contract.WORKLOADS)
    if image:
        check = preflight.Preflight(image, workloads)
    else:
        check = preflight.Preflight.for_config(_config(ctx), workloads)
    check.require()


@cli.command(help="delete the layer's Job and pods")
@_LAYER
@click.confirmation_option(prompt="delete this layer's Job and pods?")
@pass_cfg
def delete(cfg, layer):
    ops.delete(cfg, layer)


@cli.command(help="forget the session config; the next -c selects a new one")
def reset():
    config.forget()
    note("session config cleared")


@cli.command(help="list a layer's failed indexes; add an index for its pod log")
@_LAYER
@click.argument("index", type=int, required=False)
@pass_cfg
def inspect(cfg, layer, index):
    """List a layer's failed indexes; with an index, show that index's pod log."""
    name = manifest.job_name(cfg, layer)
    if index is None:
        job = kube.read_job(cfg.namespace, name)
        if job is None:
            note(f"no job '{name}' in ns '{cfg.namespace}'")
            return
        s = job.status
        note(
            f"{name}: {s.succeeded or 0} ok, {s.active or 0} active, "
            f"{s.failed or 0} failed pod attempts"
        )
        why = util.bad_input(cfg, job)
        if why:
            note(f"ended on bad input: {why}")
            return
        failed_idx = getattr(s, "failed_indexes", None)
        if failed_idx:
            note(f"permanently-failed indexes: {failed_idx}")
            note(f"`pipeline inspect {layer} <index>` for a failed index's log")
        else:
            note(
                "no permanently-failed indexes (failed attempts retried + recovered); "
                f"`pipeline events {layer}` shows preemptions/retries"
            )
        return
    pods_ = (
        kube.core()
        .list_namespaced_pod(
            cfg.namespace,
            label_selector=f"batch.kubernetes.io/job-name={name},"
            f"batch.kubernetes.io/job-completion-index={index}",
        )
        .items
    )
    if not pods_:
        note(f"no pod for index {index} of {name}")
        return
    for pod in pods_:
        note(f"== {pod.metadata.name} ({pod.status.phase}) ==")
        try:
            note(
                kube.core().read_namespaced_pod_log(
                    pod.metadata.name, cfg.namespace, tail_lines=40
                )
            )
        except Exception as exc:  # noqa: BLE001 - best-effort log fetch
            note(exc)


@cli.command(help="list the layer's pods (index, phase, node)")
@_LAYER
@pass_cfg
def pods(cfg, layer):
    """List the layer's pods: index, phase, node, scheduling reason."""
    name = manifest.job_name(cfg, layer)
    table = Table(title=name)
    for col in ("index", "phase", "node", "reason"):
        table.add_column(col)
    for pod in sorted(
        kube.pods_of(cfg.namespace, name),
        # unknown index sorts last, matching `top`; -1 would float it above task 0
        key=lambda p: (util.pod_index(p) is None, util.pod_index(p) or 0),
    ):
        idx = util.pod_index(pod)
        reason = next(
            (
                c.reason
                for c in pod.status.conditions or []
                if c.type == "PodScheduled" and c.status != "True"
            ),
            "",
        )
        table.add_row(
            "?" if idx is None else str(idx),
            pod.status.phase or "?",
            pod.spec.node_name or "-",
            reason or "",
        )
    Console().print(table)


@cli.command(help="show the layer's Job + pod events")
@_LAYER
@pass_cfg
def events(cfg, layer):
    """Recent events for the layer's Job and pods (scheduling, scale-up, failures)."""
    name = manifest.job_name(cfg, layer)
    for e in kube.job_events(cfg.namespace, name):
        when = e.last_timestamp or e.event_time or e.metadata.creation_timestamp
        note(
            f"{when:%H:%M:%S} {e.type:7} {e.reason:22} "
            f"{e.involved_object.kind}/{e.involved_object.name}: {e.message}"
        )


@cli.command(
    help="describe a layer's Job: status, conditions, and the pods holding it back"
)
@_LAYER
@pass_cfg
def describe(cfg, layer):
    """Why a layer isn't progressing: Job counts + conditions, each not-yet-done pod's
    state/reason, and recent Warning events (scheduling, image pulls, OOM)."""
    name = manifest.job_name(cfg, layer)
    job = kube.read_job(cfg.namespace, name)
    if job is None:
        note(f"no job '{name}' in ns '{cfg.namespace}'")
        return
    s = job.status
    note(
        f"{name}: {s.succeeded or 0} succeeded, {s.active or 0} active, {s.failed or 0} "
        f"failed | completions {job.spec.completions}, parallelism {job.spec.parallelism}"
        + (" | SUSPENDED" if job.spec.suspend else "")
    )
    for c in s.conditions or []:
        note(f"  {c.type}={c.status} {c.reason or ''}: {c.message or ''}".rstrip(": "))
    for pod in kube.unfinished_pods(cfg.namespace, name):
        idx = util.pod_index(pod)
        idx = "?" if idx is None else idx
        node = pod.spec.node_name or "-"
        note(
            f"  task {idx} [{pod.status.phase}] on {node}: {util.pod_reason(pod) or '-'}"
        )
    for e in [e for e in kube.job_events(cfg.namespace, name) if e.type == "Warning"][
        -10:
    ]:
        note(f"  ! {e.reason}: {e.message}")


@cli.command(help="live cpu/memory distribution for a layer (needs metrics-server)")
@_LAYER
@click.option("-o", "--once", is_flag=True, help="print one snapshot and exit")
@click.option(
    "-i", "--interval", type=float, default=5.0, help="refresh seconds (default 5)"
)
@click.option(
    "-n",
    "--rows",
    type=int,
    default=util.USAGE_ROWS,
    help=f"pods per band (default {util.USAGE_ROWS}); 0 lists every pod",
)
@pass_cfg
def top(cfg, layer, once, interval, rows):
    """Percentiles, then the busiest, middle and idlest pods; Ctrl-C to stop."""
    name = manifest.job_name(cfg, layer)
    if once:
        Console().print(util.usage_view(cfg, name, layer, rows))
        return
    try:
        with Live(console=console, refresh_per_second=4) as live:
            while True:
                live.update(util.usage_view(cfg, name, layer, rows))
                time.sleep(interval)
    except KeyboardInterrupt:
        pass


def _cost_note(cfg, workloads) -> None:
    """Estimated spend so far across `workloads`: compute summed, cluster fee charged once."""
    rate_table = costs.load_table()
    if not (cfg.region and rate_table):
        return
    try:
        now = datetime.now(UTC).timestamp()
        run = state.get_run(cfg)
        run_id = run.run_id if run else ""  # this deploy's spend, not all past runs'
        compute, jobs = 0.0, []
        for w in workloads:
            cfg_w = dataclasses.replace(cfg, workload=w)
            per_layer, _ = util.recorded_costs(cfg_w, rate_table, run_id)
            compute += sum(agg["total"] for agg in per_layer.values())
            jobs += cost.jobs(cfg_w, run_id, w)
        total = compute + costs.fee(rate_table, cfg.region, jobs, now)
        note(f"estimated cost so far ~{costs.fmt_dollars(total)} (incl. cluster fee)")
    except Exception as exc:  # noqa: BLE001 - cost is auxiliary, never fatal
        note(f"cost unavailable: {exc}")


@cli.command(help="live progress: the recorded run's stages, or the configured workload")
@click.option("-o", "--once", is_flag=True, help="print one snapshot and exit")
@click.option(
    "-i", "--interval", type=float, default=5.0, help="refresh seconds (default 5)"
)
@pass_cfg
def status(cfg, once, interval):
    """Live progress. With a recorded run: each stage as a table while running, a one-line
    summary once done. With no run: the configured workload's per-layer table. Until Ctrl-C."""
    run = state.get_run(cfg)
    if run is None and not kube.list_jobs(cfg.namespace, cfg.workload):
        note(f"no recorded run and no {cfg.workload} jobs in ns '{cfg.namespace}'")
        return
    # Totals (per-layer chunk counts) only enrich the table — they fill in the layers not
    # yet submitted. Read them from the local cache *each render*, so a transient miss never
    # poisons the session: a running driver writes the cache and the view self-heals.
    if run is None:  # standalone status has no driver to fill the cache — warm it once
        util.try_layer_counts(cfg)  # one clean line on failure, never a remote traceback
    if run is not None:
        order = [w for level in ops.dag_batches(run.stage_set) for w in level]

        def render():
            run_now = state.get_run(cfg)
            if (
                run_now is None
            ):  # run cleared (undeploy/purge) mid-watch — stop gracefully
                return None
            current = state.states(cfg)
            for w in order:
                if current.get(w) == state.RUNNING:
                    cost.sample_async(dataclasses.replace(cfg, workload=w))
            return util.run_view(
                cfg, run_now, order, current, util.cached_layer_counts(cfg)
            )
    else:
        order = [cfg.workload]

        def render():
            cost.sample_async(cfg)
            return util.status_table(
                cfg, util.cached_layer_counts(cfg), start_layer=cfg.job.start_layer
            )

    if once:
        view = render()
        if view is not None:
            Console().print(view)
        return
    try:
        with Live(console=console, refresh_per_second=4) as live:
            while True:  # stays up across layers; Ctrl-C to stop
                view = render()
                if view is None:  # the watched run was cleared (undeploy/purge)
                    break
                live.update(view)
                time.sleep(interval)
    except KeyboardInterrupt:
        pass
    _cost_note(cfg, order)


@cli.command("costs", help="the layer's recorded spot cost (sampled runtimes x rates)")
@_LAYER
@pass_cfg
def show_costs(cfg, layer):
    """A layer's Autopilot spot cost from recorded pod runtimes x current rates."""
    rate_table = costs.load_table()
    if not cfg.region or not rate_table:
        note(
            f"no cost rates (region '{cfg.region}'); set `region:` in config/pipeline.yml "
            f"or run `python -m cave_pipeline.rates`"
        )
        return
    cost.sample(cfg)
    run = state.get_run(cfg)
    run_id = run.run_id if run else ""  # this deploy's spend, not all past runs'
    try:
        per_layer, _ = util.recorded_costs(cfg, rate_table, run_id)
    except Exception as exc:  # noqa: BLE001 - cost is auxiliary, never fatal
        note(f"cost unavailable: {exc}")
        return
    if layer not in per_layer:
        note(f"no recorded cost for layer {layer} in this run")
        return
    note(f"{manifest.job_name(cfg, layer)}: {costs.format_cost(per_layer[layer])}")


@cli.command(help="every recorded run in the cost db (newest first); --graph to filter")
@click.option("--graph", default=None, help="only this graph's runs (default: all)")
@pass_cfg
def runs(cfg, graph):
    """List recorded runs from the durable cost db (survives undeploy)."""
    table = util.runs_table(cfg, costs.load_table(), graph)
    if not table.rows:
        note("no recorded runs in the cost db")
        return
    Console().print(table)


@cli.command(help="one run's recorded cost, broken down by workload and layer")
@click.argument("run_id")
@pass_cfg
def run(cfg, run_id):
    """Break one run's recorded cost down by (workload, layer) from the cost db."""
    table = util.run_breakdown(cfg, costs.load_table(), run_id)
    if not table.rows:
        note(f"no recorded jobs for run '{run_id}'")
        return
    Console().print(table)


def _dispatch(argv):
    try:
        cli.main(args=argv, prog_name="pipeline")
    except ApiException as exc:
        body = (exc.body or "").strip()
        raise SystemExit(
            f"kubernetes API error {exc.status} {exc.reason}"
            + (f": {body[:300]}" if body else "")
            + " — rerun with -v for the full exchange"
        )
    except urllib3.exceptions.HTTPError as exc:
        raise SystemExit(
            f"cannot reach the cluster: {exc} — check kubeconfig "
            f"(terraform output kubernetes_cluster_context), rerun with -v"
        )


def main(argv=None):
    # os._exit after flushing, like the workers: the kubernetes + websocket + urllib3
    # C/SSL extensions can segfault or hang during interpreter teardown (notably 3.14).
    run_and_exit(lambda: _dispatch(argv))
