{# Customer versions as a lookup: the first version of a customer is valid from the beginning of time, so an event that
   precedes its recorded updated_at (the history start) still resolves to a version. #}
{% macro customer_versions() -%}
    select
        customer_id,
        dbt_scd_id as customer_key,
        -- the region: the city that ends the address ("<street>, <city> <zip>"); not PII, so facts can carry it
        regexp_extract(address, ', ([^,]+) [0-9]{5}$', 1) as customer_country,
        case
            when row_number() over (partition by customer_id order by dbt_valid_from) = 1
                then timestamp '1970-01-01 00:00:00.000000'
            else dbt_valid_from
        end as valid_from,
        dbt_valid_to as valid_to
    from {{ ref('dim_customer') }}
{%- endmacro %}
