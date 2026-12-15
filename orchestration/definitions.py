"""M1 asset graph: generated_orders -> landing_files -> bronze_orders -> silver and gold (dbt). Manual runs only.

Runs in the Dagster code-location container. Everything environment-specific comes from the environment (.env through
Compose). The dbt manifest must exist before this module is imported (entrypoint-code.sh runs `dbt parse`).
"""

import os
from datetime import date
from pathlib import Path

import dagster as dg
from dagster_dbt import DagsterDbtTranslator, DbtCliResource, DbtProject, dbt_assets

from ingestion import landing
from ingestion import orders as gen
from spark import bronze as bronze_job

TRANSFORM_DIR = Path(__file__).resolve().parents[1] / "transform"
dbt_project = DbtProject(project_dir=TRANSFORM_DIR, profiles_dir=TRANSFORM_DIR)


class GenerateConfig(dg.Config):
    """Run config of `generated_orders`; the defaults are the generator's. `orders` is the scale knob."""

    orders: int = gen.DEFAULT_ORDERS
    seed: int = gen.Config.seed
    days: int = gen.DEFAULT_DAYS
    start_date: str = gen.DEFAULT_START_DATE.isoformat()
    day: int = gen.Config.day  # simulated day to land up to; 0 = history only


@dg.asset(group_name="landing", kinds={"python", "s3"})
def generated_orders(config: GenerateConfig) -> dg.MaterializeResult:
    """Synthetic orders and order items added to the immutable landing bucket; the same input is a no-op."""
    cfg = gen.Config(
        seed=config.seed,
        orders=config.orders,
        days=config.days,
        start_date=date.fromisoformat(config.start_date),
        day=config.day,
    )
    manifests = gen.write_orders(cfg, landing.S3Sink())
    return dg.MaterializeResult(
        metadata={
            f"{entity}_{name}": value
            for entity, man in manifests.items()
            for name, value in (
                ("rows_written", man["rows_written"]),
                ("duplicates_injected", man["duplicates_injected"]),
                ("invalid_injected", man["invalid_injected"]),
                ("files", len(man["files"])),
            )
        }
    )


@dg.asset(deps=[generated_orders], group_name="landing", kinds={"s3"})
def landing_files() -> dg.MaterializeResult:
    """The landed CSV files, checked against the manifests (checksums and row totals)."""
    sink = landing.S3Sink()
    mans = {entity: landing.verify_landing(sink, entity) for entity in gen.ENTITY_COLUMNS}
    return dg.MaterializeResult(
        metadata={
            f"{e}_{k}": v for e, m in mans.items() for k, v in (("files", len(m["files"])), ("rows", m["rows_written"]))
        }
    )


@dg.asset(deps=[landing_files], group_name="bronze", kinds={"spark", "iceberg"})
def bronze_orders() -> dg.MaterializeResult:
    """Iceberg bronze.orders, loaded by the Spark job through Spark Connect."""
    return dg.MaterializeResult(metadata=bronze_job.run(os.environ, "orders"))


@dg.asset(deps=[landing_files], group_name="bronze", kinds={"spark", "iceberg"})
def bronze_order_items() -> dg.MaterializeResult:
    """Iceberg bronze.order_items, loaded by the same Spark job."""
    return dg.MaterializeResult(metadata=bronze_job.run(os.environ, "order_items"))


class Translator(DagsterDbtTranslator):
    """Maps the dbt source bronze.orders onto the Spark asset, so lineage runs end to end."""

    def get_asset_key(self, dbt_resource_props):
        props = dbt_resource_props
        if props["resource_type"] == "source" and (props["source_name"], props["name"]) == ("bronze", "orders"):
            return bronze_orders.key
        return super().get_asset_key(props)

    def get_group_name(self, dbt_resource_props):
        return dbt_resource_props.get("config", {}).get("schema")  # silver, gold


@dbt_assets(manifest=dbt_project.manifest_path, project=dbt_project, dagster_dbt_translator=Translator())
def dbt_models(context: dg.AssetExecutionContext, dbt: DbtCliResource):
    """silver and gold models; dbt tests show up as asset checks."""
    yield from dbt.cli(["build"], context=context).stream()


assets = [generated_orders, landing_files, bronze_orders, bronze_order_items, dbt_models]

defs = dg.Definitions(
    assets=assets,
    jobs=[dg.define_asset_job("orders_pipeline", selection=dg.AssetSelection.all())],
    resources={"dbt": DbtCliResource(project_dir=dbt_project)},
    # one process per run: the code container has 1.5 GiB and every extra step process costs an interpreter
    executor=dg.in_process_executor,
)
