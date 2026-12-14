select
    status,
    count(*) as order_count,
    sum(amount) as total_amount
from {{ ref('orders') }}
group by status
