-- One row per valid order. A row is valid when every field satisfies the landing contract (ingestion/orders.py); a value
-- that does not parse becomes NULL, which the filter then rejects. Derived from bronze only.
with typed as (

    select
        order_id,
        customer_id,
        -- date_parse alone accepts short fields and two-digit years, so the exact shape is checked first;
        -- date_parse then rejects impossible dates and times
        case
            when regexp_like(order_ts, '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$')
                then try(date_parse(order_ts, '%Y-%m-%dT%H:%i:%sZ'))
        end as order_ts_utc,
        status,
        try_cast(amount as decimal(12, 2)) as amount,
        _source_file,
        _ingested_at
    from {{ source('bronze', 'orders') }}

),

valid as (

    select *
    from typed
    where
        order_id is not null
        and customer_id is not null
        and order_ts_utc is not null
        and status in ({{ order_statuses_sql() }})
        and amount > 0

),

ranked as (

    select
        *,
        -- duplicates are exact copies; if versions of an order ever differ, the latest load wins
        row_number() over (
            partition by order_id
            order by _ingested_at desc, _source_file desc, order_ts_utc desc, status, amount, customer_id
        ) as row_rank
    from valid

)

select
    order_id,
    customer_id,
    with_timezone(cast(order_ts_utc as timestamp(6)), 'UTC') as order_ts,
    cast(order_ts_utc as date) as order_date,
    status,
    amount,
    _source_file,
    _ingested_at
from ranked
where row_rank = 1
