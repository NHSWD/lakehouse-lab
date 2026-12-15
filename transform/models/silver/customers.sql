-- One row per valid customer: the latest version by updated_at. Bronze keeps every version the API served.
-- Valid: name and email present, email shaped like an address (ingestion/shop.py INVALID_KINDS).
with typed as (

    select
        customer_id,
        name,
        email,
        phone,
        address,
        try(cast(from_iso8601_timestamp(replace(updated_at, ' ', 'T')) as timestamp(6))) as updated_at,
        _source_file,
        _ingested_at
    from {{ source('bronze', 'customers') }}

),

valid as (

    select *
    from typed
    where
        customer_id is not null
        and name is not null
        and email is not null
        and regexp_like(email, '^[^@ ]+@[^@ ]+\.[^@ ]+$')
        and updated_at is not null

),

ranked as (

    select
        *,
        row_number() over (
            partition by customer_id
            order by updated_at desc, _ingested_at desc, _source_file desc, name, email, phone, address
        ) as row_rank
    from valid

)

select
    customer_id,
    name,
    email,
    phone,
    address,
    updated_at,
    _source_file,
    _ingested_at
from ranked
where row_rank = 1
