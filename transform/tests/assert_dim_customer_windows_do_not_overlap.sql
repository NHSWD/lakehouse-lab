-- SCD2: the versions of one customer are in sequence, each ending where the next begins. Returns every violation:
-- a window that ends before it starts, a window that overlaps the next one, or a gap or second open version.
{{ config(meta={'dagster': {'ref': {'name': 'dim_customer'}}}) }}

with ordered as (

    select
        customer_id,
        dbt_valid_from,
        dbt_valid_to,
        lead(dbt_valid_from) over (partition by customer_id order by dbt_valid_from) as next_valid_from
    from {{ ref('dim_customer') }}

)

select *
from ordered
where
    dbt_valid_to <= dbt_valid_from
    or (next_valid_from is not null and dbt_valid_to is distinct from next_valid_from)
    or (next_valid_from is null and dbt_valid_to is not null)
