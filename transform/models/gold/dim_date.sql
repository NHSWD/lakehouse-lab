-- One row per calendar day from the first to the last day of any order or page event.
with bounds as (

    select
        min(d) as first_day,
        max(d) as last_day
    from (
        select order_date as d from {{ ref('orders') }}
        union all
        select event_date from {{ ref('clickstream') }}
    )

)

select
    cast(date_format(d, '%Y%m%d') as integer) as date_key,
    d as date_day,
    year(d) as year,
    month(d) as month,
    day(d) as day_of_month,
    day_of_week(d) as day_of_week,
    day_of_week(d) in (6, 7) as is_weekend
from bounds
cross join unnest(sequence(first_day, last_day, interval '1' day)) as t (d)
