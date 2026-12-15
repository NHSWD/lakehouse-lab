"""Asset graph: generated_orders -> landing_files -> bronze_orders/order_items -> silver and gold (dbt); the dlt shop
assets -> bronze_customers/products (ADR-0005). Manual runs only.

Runs in the Dagster code-location container. Everything environment-specific comes from the environment (.env through
Compose). The dbt manifest must exist before this module is imported (entrypoint-code.sh runs `dbt parse`).
"""

import os
from datetime import date
from pathlib import Path

import dagster as dg
from dagster_dbt import DagsterDbtTranslator, DbtCliResource, DbtProject, dbt_assets
from dagster_dlt import DagsterDltResource, DagsterDltTranslator, dlt_assets
from dagster_dlt.translator import DltResourceTranslatorData

from ingestion import landing, shop_dlt
from ingestion import orders as gen
from spark import bronze as bronze_job
from spark import clickstream as clickstream_job

# the clickstream sink and table maintenance never run together (ADR-0005 s6); dagster.yaml limits the pool to 1
ICEBERG_WRITES_POOL = "iceberg_writes"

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


class ShopDltTranslator(DagsterDltTranslator):
    """Keys `dlt_shop_customers` and `dlt_shop_products`; the REST API is not modelled as an upstream asset."""

    def get_asset_spec(self, data: DltResourceTranslatorData):
        return super().get_asset_spec(data).replace_attributes(deps=[], group_name="landing")


class ShopConfig(dg.Config):
    """Run config of the dlt shop assets."""

    day: int = 0  # simulated day the API serves (as_of_day); a later day returns the records changed since the last run


def shop_url(env=os.environ) -> str:
    return env["SHOP_API_URL"]


@dlt_assets(
    dlt_source=shop_dlt.source(shop_url()),
    dlt_pipeline=shop_dlt.pipeline(os.environ),
    name="shop",
    dagster_dlt_translator=ShopDltTranslator(),
)
def shop_dlt_assets(context: dg.AssetExecutionContext, config: ShopConfig, dlt: DagsterDltResource):
    """Customers and products from the shop API into immutable landing as Parquet, with their manifests."""
    sink = landing.S3Sink()
    sink.check()
    shop_dlt.sync_manifests(sink)  # loads that finished before an earlier crash
    results = list(
        dlt.run(
            context=context,
            dlt_source=shop_dlt.source(shop_url(), config.day),
            loader_file_format=shop_dlt.LOADER_FILE_FORMAT,
        )
    )
    manifests = shop_dlt.sync_manifests(sink)
    for entity in shop_dlt.ENTITIES:
        landing.verify_landing(sink, entity)
    for result in results:
        entity = result.asset_key.path[-1].removeprefix("dlt_shop_")
        man = manifests[entity]
        yield dg.MaterializeResult(
            asset_key=result.asset_key,
            metadata={
                **(result.metadata or {}),
                "rows_written": man["rows_written"],
                "files": len(man["files"]),
                "invalid_injected": man["invalid_injected"],
            },
        )


@dg.asset(deps=[dg.AssetKey("dlt_shop_customers")], group_name="bronze", kinds={"spark", "iceberg"})
def bronze_customers() -> dg.MaterializeResult:
    """Iceberg bronze.customers, loaded by the same Spark job from the dlt Parquet files."""
    return dg.MaterializeResult(metadata=bronze_job.run(os.environ, "customers"))


@dg.asset(deps=[dg.AssetKey("dlt_shop_products")], group_name="bronze", kinds={"spark", "iceberg"})
def bronze_products() -> dg.MaterializeResult:
    """Iceberg bronze.products, loaded by the same Spark job from the dlt Parquet files."""
    return dg.MaterializeResult(metadata=bronze_job.run(os.environ, "products"))


@dg.asset(group_name="bronze", kinds={"kafka", "spark", "iceberg"}, pool=ICEBERG_WRITES_POOL)
def bronze_clickstream() -> dg.MaterializeResult:
    """Iceberg bronze.clickstream: drains the Redpanda topic `clickstream` (Structured Streaming, availableNow)."""
    return dg.MaterializeResult(metadata=clickstream_job.run(os.environ))


BRONZE_ASSETS = {
    "orders": bronze_orders,
    "order_items": bronze_order_items,
    "customers": bronze_customers,
    "products": bronze_products,
    "clickstream": bronze_clickstream,
}


class Translator(DagsterDbtTranslator):
    """Maps the dbt sources bronze.<table> onto the Spark assets, so lineage runs end to end."""

    def get_asset_key(self, dbt_resource_props):
        props = dbt_resource_props
        if props["resource_type"] == "source" and props["source_name"] == "bronze" and props["name"] in BRONZE_ASSETS:
            return BRONZE_ASSETS[props["name"]].key
        return super().get_asset_key(props)

    def get_group_name(self, dbt_resource_props):
        return dbt_resource_props.get("config", {}).get("schema")  # silver, gold


@dbt_assets(manifest=dbt_project.manifest_path, project=dbt_project, dagster_dbt_translator=Translator())
def dbt_models(context: dg.AssetExecutionContext, dbt: DbtCliResource):
    """silver and gold models; dbt tests show up as asset checks."""
    yield from dbt.cli(["build"], context=context).stream()


assets = [
    generated_orders,
    landing_files,
    bronze_orders,
    bronze_order_items,
    shop_dlt_assets,
    bronze_customers,
    bronze_products,
    bronze_clickstream,
    dbt_models,
]

SHOP_SELECTION = dg.AssetSelection.assets(shop_dlt_assets, bronze_customers, bronze_products)
CLICKSTREAM_SELECTION = dg.AssetSelection.assets(bronze_clickstream)

defs = dg.Definitions(
    assets=assets,
    jobs=[
        dg.define_asset_job(
            "orders_pipeline", selection=dg.AssetSelection.all() - SHOP_SELECTION - CLICKSTREAM_SELECTION
        ),
        dg.define_asset_job("shop_pipeline", selection=SHOP_SELECTION),
        dg.define_asset_job("clickstream_pipeline", selection=CLICKSTREAM_SELECTION),
    ],
    resources={"dbt": DbtCliResource(project_dir=dbt_project), "dlt": DagsterDltResource()},
    # one process per run: the code container has 1.5 GiB and every extra step process costs an interpreter
    executor=dg.in_process_executor,
)
