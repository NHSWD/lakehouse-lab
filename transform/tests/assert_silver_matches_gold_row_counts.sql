-- Facts keep every valid item whose order is valid, and every page view, and one current dimension row per silver key.
{{ config(meta={'dagster': {'ref': {'name': 'fct_order_items'}}}) }}

with checks as (

    select
        'fct_order_items' as model,
        (select count(*) from {{ ref('fct_order_items') }}) as gold_rows,
        (
            select count(*)
            from {{ ref('order_items') }} as i
            inner join {{ ref('orders') }} as o on i.order_id = o.order_id
        ) as silver_rows

    union all

    select
        'fct_page_views',
        (select count(*) from {{ ref('fct_page_views') }}),
        (select count(*) from {{ ref('clickstream') }} where event_type = 'page_view')

    union all

    select
        'dim_customer current',
        (select count(*) from {{ ref('dim_customer') }} where dbt_valid_to is null),
        (select count(*) from {{ ref('customers') }})

    union all

    select
        'dim_product',
        (select count(*) from {{ ref('dim_product') }}),
        (select count(*) from {{ ref('products') }})

)

select *
from checks
where gold_rows <> silver_rows
