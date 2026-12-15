-- One row per valid order item (ingestion/orders.py): ids present, quantity an integer >= 1, unit_price > 0.
with typed as (

    select
        order_item_id,
        order_id,
        product_id,
        try_cast(quantity as integer) as quantity,
        try_cast(unit_price as decimal(12, 2)) as unit_price,
        _source_file,
        _ingested_at
    from {{ source('bronze', 'order_items') }}

),

valid as (

    select *
    from typed
    where
        order_item_id is not null
        and order_id is not null
        and product_id is not null
        and quantity >= 1
        and unit_price > 0

),

ranked as (

    select
        *,
        row_number() over (
            partition by order_item_id
            order by _ingested_at desc, _source_file desc, order_id, product_id, quantity, unit_price
        ) as row_rank
    from valid

)

select
    order_item_id,
    order_id,
    product_id,
    quantity,
    unit_price,
    _source_file,
    _ingested_at
from ranked
where row_rank = 1
