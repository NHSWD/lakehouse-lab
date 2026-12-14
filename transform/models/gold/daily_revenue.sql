select
    order_date,
    count(*) as order_count,
    sum(amount) as total_amount,
    -- cancelled orders earn nothing
    coalesce(sum(amount) filter (where status <> 'cancelled'), 0) as revenue
from {{ ref('orders') }}
group by order_date
