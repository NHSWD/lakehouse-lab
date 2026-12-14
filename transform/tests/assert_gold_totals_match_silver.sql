-- Every gold table adds up to silver. Returns one row per gold table that does not.
-- A test over several models becomes a Dagster asset check only when it names the model it belongs to.
{{ config(meta={'dagster': {'ref': {'name': 'daily_revenue'}}}) }}

with silver as (

    select
        count(*) as order_count,
        sum(amount) as total_amount,
        sum(amount) filter (where status <> 'cancelled') as revenue
    from {{ ref('orders') }}

),

gold as (

    select
        'daily_revenue' as model,
        sum(order_count) as order_count,
        sum(total_amount) as total_amount,
        sum(revenue) as revenue
    from {{ ref('daily_revenue') }}

    union all

    select
        'orders_by_status' as model,
        sum(order_count),
        sum(total_amount),
        sum(total_amount) filter (where status <> 'cancelled')
    from {{ ref('orders_by_status') }}

)

select gold.*
from gold
cross join silver
where
    gold.order_count is distinct from silver.order_count
    or gold.total_amount is distinct from silver.total_amount
    or gold.revenue is distinct from silver.revenue
