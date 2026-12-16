-- One row per valid order item whose order is valid. The customer is the version valid when the order was placed.
with customer_versions as (

    {{ customer_versions() }}

)

select
    i.order_item_id,
    i.order_id,
    c.customer_key,
    c.customer_country,
    i.product_id as product_key,
    cast(date_format(o.order_date, '%Y%m%d') as integer) as date_key,
    o.order_ts,
    o.status,
    i.quantity,
    i.unit_price,
    i.quantity * i.unit_price as line_amount
from {{ ref('order_items') }} as i
inner join {{ ref('orders') }} as o on i.order_id = o.order_id
inner join customer_versions as c
    on
        o.customer_id = c.customer_id
        and cast(o.order_ts at time zone 'UTC' as timestamp(6)) >= c.valid_from
        and (c.valid_to is null or cast(o.order_ts at time zone 'UTC' as timestamp(6)) < c.valid_to)
