-- Rollback of 001_shopify_schema.sql. Drops all synced Shopify data.
DROP TABLE IF EXISTS shopify_sync_state;
DROP TABLE IF EXISTS shopify_sync_status;
DROP TABLE IF EXISTS shopify_variants;
DROP TABLE IF EXISTS shopify_products;
DROP TABLE IF EXISTS shopify_customers;
DROP TABLE IF EXISTS shopify_sales;
DROP TABLE IF EXISTS shopify_order_lines;
DROP TABLE IF EXISTS shopify_orders;
