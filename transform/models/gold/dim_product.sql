-- Current product attributes (type 1): one row per valid product.
select
    product_id as product_key,
    product_id,
    name,
    category,
    price,
    updated_at
from {{ ref('products') }}
