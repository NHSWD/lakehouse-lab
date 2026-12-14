{% macro order_statuses_sql() -%}
    {%- for s in var('order_statuses') %}'{{ s }}'{{ ", " if not loop.last }}{% endfor -%}
{%- endmacro %}
