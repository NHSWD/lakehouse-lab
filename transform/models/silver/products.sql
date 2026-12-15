-- One row per valid product: the latest version by updated_at. Valid: name present, price > 0.
with typed as (

    select
        product_id,
        name,
        category,
        try_cast(price as decimal(12, 2)) as price,
        try(cast(from_iso8601_timestamp(replace(updated_at, ' ', 'T')) as timestamp(6))) as updated_at,
        _source_file,
        _ingested_at
    from {{ source('bronze', 'products') }}

),

valid as (

    select *
    from typed
    where product_id is not null and name is not null and price > 0 and updated_at is not null

),

ranked as (

    select
        *,
        row_number() over (
            partition by product_id
            order by updated_at desc, _ingested_at desc, _source_file desc, name, category, price
        ) as row_rank
    from valid

)

select
    product_id,
    name,
    category,
    price,
    updated_at,
    _source_file,
    _ingested_at
from ranked
where row_rank = 1
