-- One row per event_id. The producer sends no invalid events; the filter guards the contract (ingestion/clickstream.py).
with parsed as (

    select
        json_extract_scalar(value, '$.event_id') as event_id,
        json_extract_scalar(value, '$.session_id') as session_id,
        json_extract_scalar(value, '$.customer_id') as customer_id,
        json_extract_scalar(value, '$.event_type') as event_type,
        json_extract_scalar(value, '$.product_id') as product_id,
        json_extract_scalar(value, '$.url') as url,
        try(cast(from_iso8601_timestamp(json_extract_scalar(value, '$.event_ts')) as timestamp(6))) as event_ts,
        kafka_partition,
        kafka_offset,
        _ingested_at
    from {{ source('bronze', 'clickstream') }}
    where try(json_parse(value)) is not null

),

valid as (

    select *
    from parsed
    where
        event_id is not null
        and session_id is not null
        and event_ts is not null
        and event_type in ('page_view', 'add_to_cart', 'purchase')

),

ranked as (

    select
        *,
        -- a replayed batch carries the same event at the same position; keep the first copy
        row_number() over (partition by event_id order by kafka_partition, kafka_offset, _ingested_at) as row_rank
    from valid

)

select
    event_id,
    session_id,
    customer_id,
    event_type,
    product_id,
    url,
    event_ts,
    cast(event_ts as date) as event_date
from ranked
where row_rank = 1
