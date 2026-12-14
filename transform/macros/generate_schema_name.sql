{# Use a model's +schema as the namespace itself (silver, gold), not <target_schema>_<schema> (ADR-0003 s3). #}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {{ custom_schema_name | trim if custom_schema_name else target.schema }}
{%- endmacro %}
