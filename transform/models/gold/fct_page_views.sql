-- One row per page_view event. Anonymous sessions have no customer_key; non-product pages have no product_key.
with customer_versions as (

    {{ customer_versions() }}

)

select
    e.event_id,
    e.session_id,
    c.customer_key,
    c.customer_country,
    e.product_id as product_key,
    cast(date_format(e.event_date, '%Y%m%d') as integer) as date_key,
    e.event_ts,
    e.url
from {{ ref('clickstream') }} as e
left join customer_versions as c
    on
        e.customer_id = c.customer_id
        and e.event_ts >= c.valid_from
        and (c.valid_to is null or e.event_ts < c.valid_to)
where e.event_type = 'page_view'
